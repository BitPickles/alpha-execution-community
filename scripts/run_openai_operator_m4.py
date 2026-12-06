"""Run the protected local owner broker or the owner login Keychain agent."""
from contextlib import closing, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
from threading import Event, Lock
from time import monotonic, sleep, time_ns
from types import ModuleType

from experiments.openai_arbitrage.production_local import (
    BASE, BOOTSTRAP, CONTROL, LAYOUT, OWNER_UID, credential_message, is_console_owner,
    keychain_values, operator_rpc, peer_identity, receive_json, send_json,
)
from experiments.openai_arbitrage.mac_workspaces import gate_scope_observed, scoped_grant


HELPERS = ('install_openai_observer_m4','prepare_openai_once_m4','run_openai_once_m4_owner',
           'prepare_openai_production_m4')
ROOT = BASE/'openai-production'


def root_file(path,limit):
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_nlink!=1 or info.st_mode&0o022
                or info.st_size>limit):
            raise ValueError('protected file')
        return file.read(limit+1)


def load_deploy():
    grant = json.loads(root_file(ROOT/'preflight.json',16_384))
    package = ROOT/'releases'/grant['source']
    raw = root_file(package/'SOURCE-MANIFEST.json',16_777_216)
    if sha256(raw).hexdigest()!=grant['source']:
        raise ValueError('protected source')
    manifest = json.loads(raw)
    modules = {}
    for name in HELPERS:
        relative = 'scripts/'+name+'.py'
        source = root_file(package/relative,524_288)
        if sha256(source).hexdigest()!=manifest[relative]:
            raise ValueError('protected helper')
        module = ModuleType(name)
        module.__file__ = str(package/relative)
        sys.modules[name] = modules[name] = module
        exec(compile(source,module.__file__,'exec'),module.__dict__)
        if name in ('prepare_openai_once_m4','run_openai_once_m4_owner'):
            module.OWNER_UID = OWNER_UID
    return modules[HELPERS[-1]]


def _owner_result(row, credentials):
    if type(row) is not dict:
        return None
    if row == {'action':'workspace-protocol'}:
        return dict(status='READY',version=1)
    workspace = os.path.lexists(BASE/'openai-workspace-install.json')
    if row=={'action':'workspace-setup-status'} and workspace:
        return {'status':'IN_USE' if os.path.lexists(ROOT/'owner-grant.json') else 'UNAUTHORIZED'}
    action = 'workspace-keychain' if workspace else 'keychain'
    if row.keys()=={'action','credentials'} and row['action']==action:
        return credentials.accept_owner(row['credentials'],only_if_empty=True) if workspace else credentials.accept_owner(row['credentials'])
    if ((row.keys()=={'action','review'} and row['action']=='authorize' and not workspace)
            or (row.keys()=={'action','review','id'} and row['action']=='workspace-authorize'
                and type(row['id']) is str and re.fullmatch('[a-f0-9]{32}',row['id']))):
        return _activation(row)
    if row=={'action':'status'}:
        return dict(status='READY',keychainReady=credentials.available())
    return None


class CredentialBroker:
    def __init__(self):
        self.lock = Lock()
        self.values = None
        self.worker = None
        self.checked_worker = None

    def accept_owner(self,row,*,only_if_empty=False):
        if not credential_message(row):
            return dict(status='BLOCKED',reason='PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED')
        with self.lock:
            payload = json.dumps(row,ensure_ascii=True,sort_keys=True).encode()
            if only_if_empty and self.values is not None and self.values!=payload:
                return dict(status='BLOCKED',reason='WORKSPACE_SIGNER_MISMATCH')
            self.values = payload
        return dict(status='OK')

    def available(self):
        with self.lock:
            return self.values is not None

    def worker_payload(self,pid):
        with self.lock:
            if self.worker!=pid:
                self.worker = pid
                self.checked_worker = None
            return self.values


def _seal_worker_evidence(caller,pid):
    deploy = load_deploy()
    _,gid,_ = deploy.installation(deploy.sealed)
    with deploy._control_lock():
        _,job,grant = deploy._verified_managed_daemon()
        details = deploy.sealed.command('/bin/launchctl','print',job)
        match = re.search(rb'^\s*pid = ([1-9][0-9]*)\s*$',details,re.M)
        status = json.loads(deploy.read_file(deploy.STATE/'status.json',uid=caller['euid'],mode=0o600,limit=131_072))
        if (match is None or pid!=int(match[1]) or status.get('supervisorPid')!=pid
                or status.get('pid')!=caller['pid'] or status.get('sourceRevision')!=grant['revision']
                or not gate_scope_observed(status,os.path.lexists(ROOT/'workspace-install.json'))
                or status.get('accounts')!={'bitget':'已核对','gate':'已核对'}
                or status.get('orders')!=0 or status.get('writeEnabled') is not False):
            return dict(status='BLOCKED',reason='PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED')
        if not 0<=time_ns()//1_000_000-status['accountObservedAtMs']<=30_000:
            return dict(status='BLOCKED',reason='PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED')
        evidence = dict(schema=1,source=grant['source'],runtime=grant['runtime'],scope=grant['scope'],
                        signedWire='PASS',serviceLifecycle='PASS',authenticatedReads='PASS',faultRecovery='PASS')
        path = ROOT/'technical-evidence.json'
        raw = deploy.encode(evidence)
        try:
            current = root_file(path,16_384)
        except FileNotFoundError:
            current = None
        if current==raw:
            return dict(status='VERIFIED')
        if current is not None:
            archive = ROOT/('technical-evidence-'+sha256(current).hexdigest()+'.json')
            if not os.path.lexists(archive):
                deploy.sealed.write_file(archive,current,0,gid,0o440)
        from tempfile import TemporaryDirectory
        with TemporaryDirectory(dir=ROOT,prefix='.managed-evidence-') as name:
            receipt = Path(name)/'evidence'
            deploy.sealed.write_file(receipt,raw,0,gid,0o440)
            os.replace(receipt,path)
    return dict(status='VERIFIED')


def _activation(request):
    deploy = load_deploy()
    uid,gid,_ = deploy.installation(deploy.sealed)
    with deploy._control_lock():
        deploy._once_stopped()
        deploy._stopped()
        _,_,installed = deploy._verified_daemon(True)
        evidence = json.loads(root_file(ROOT/'technical-evidence.json',16_384))
        status = json.loads(deploy.read_file(deploy.STATE/'status.json',uid=uid,mode=0o600,limit=131_072))
        if (evidence.get('source')!=installed['source'] or evidence.get('runtime')!=installed['runtime']
                or status.get('sourceRevision')!=installed['revision']
                or not gate_scope_observed(status,request.get('action')=='workspace-authorize' and os.path.lexists(ROOT/'workspace-install.json'))
                or status.get('writeEnabled') is not False
                or not 0<=time_ns()//1_000_000-status.get('lastSampleAtMs',0)<=30_000):
            return dict(status='BLOCKED',reason='PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED')
        limits = json.loads(root_file(ROOT/'operator-limits.json',16_384))
        recovery = limits.get('hedgePolicy','ORIGINAL_LIMIT_ONE_FOK')
        if recovery not in ('ORIGINAL_LIMIT_ONE_FOK','DEPTH_FIRST_BOUNDED_GTC'):
            return dict(status='BLOCKED',reason='AUTHORIZATION_REVIEW_CHANGED')
        # The protected worker revalidates the same digest and all bounds.
        review = dict(strategy='OPENAI_PREMARKET_SPOT',scope=installed['scope'],accounts=installed['accounts'],
                      limits=limits,recovery=recovery)
        digest = sha256(json.dumps(review,ensure_ascii=True,separators=(',', ':'),sort_keys=True).encode()).hexdigest()
        workspace = request.get('action') == 'workspace-authorize'
        if (request.get('review') != digest or not workspace and (request!=dict(action='authorize',review=digest)
                or os.path.lexists(ROOT/'workspace-install.json'))):
            return dict(status='BLOCKED',reason='AUTHORIZATION_REVIEW_CHANGED')
        path = ROOT/'owner-grant.json'
        record = dict(schema=1,id=digest,review=review)
        if workspace and LAYOUT.sid:
            marker=json.loads(root_file(ROOT/'workspace-install.json',4096))
            if marker['strategyId']!=LAYOUT.sid:
                return dict(status='BLOCKED',reason='WORKSPACE_GRANT_UNVERIFIED')
            record=scoped_grant(record,marker,request['id'])
        approval = deploy.encode(record)
        if workspace:
            from experiments.openai_arbitrage.workspace_channel import authorization_permit
        permit = authorization_permit(request,installed) if workspace else nullcontext(None)
        try:
            with permit as deadline:
                if deadline is not None and time_ns() // 1_000_000 >= deadline:
                    return dict(status='BLOCKED',reason='WORKSPACE_GRANT_UNVERIFIED')
                if os.path.lexists(path):
                    if root_file(path,16_384)!=approval:
                        return dict(status='BLOCKED',reason='AUTHORIZATION_REVIEW_CHANGED')
                else:
                    deploy.sealed.write_file(path,approval,0,gid,0o440)
        except (OSError,RuntimeError,ValueError):
            return dict(status='BLOCKED',reason='WORKSPACE_GRANT_UNVERIFIED')
    return dict(status='AUTHORIZED')


def _ensure_worker():
    deploy = load_deploy()
    with deploy._control_lock():
        if os.path.lexists(ROOT/'workspace-reconfiguring'):
            return dict(status='PAUSED')
        deploy._stopped()
        daemon,job,_ = deploy._verified_managed_daemon()
        if not deploy._registered(job):
            deploy._bootout('system/'+deploy.LABEL)
            deploy.sealed.command('/bin/launchctl','bootstrap','system',str(daemon))
    return dict(status='MONITORING')


def _registered_supervisor(pid):
    result = subprocess.run(['/bin/launchctl','print','system/'+LAYOUT.managed],
                            capture_output=True,timeout=2)
    match = re.search(rb'^\s*pid = ([1-9][0-9]*)\s*$',result.stdout,re.M)
    return result.returncode==0 and match is not None and int(match[1])==pid


def broker():
    if os.getuid()!=0 or os.geteuid()!=0 or Path(__file__).resolve().parents[1]!=BOOTSTRAP:
        raise RuntimeError('protected operator broker required')
    worker = __import__('pwd').getpwnam('alpha_openai_exec')
    stop = Event()
    import signal
    for sig in (signal.SIGTERM,signal.SIGINT):
        signal.signal(sig,lambda *_:stop.set())
    if os.path.lexists(CONTROL):
        info = CONTROL.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=0:
            raise RuntimeError('operator socket occupied')
        CONTROL.unlink()
    credentials = CredentialBroker()
    with closing(socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)) as server:
        server.bind(str(CONTROL))
        os.chmod(CONTROL,0o666)
        server.listen(8)
        server.settimeout(1)
        ensure_at = 0
        while not stop.is_set():
            if monotonic()>=ensure_at:
                ensure_at = monotonic()+15
                try:
                    _ensure_worker()
                except Exception:
                    pass
            try:
                stream,_ = server.accept()
            except TimeoutError:
                continue
            with stream:
                try:
                    stream.settimeout(3)
                    caller = peer_identity(stream)
                    if caller['euid']==caller['ruid']==0:
                        row = receive_json(stream)
                        if type(row) is dict and row.keys()=={'action','credentials'} and row['action']=='keychain':
                            send_json(stream,credentials.accept_owner(row['credentials']))
                    elif caller['euid']==worker.pw_uid and caller['ruid']==worker.pw_uid:
                        request = receive_json(stream)
                        if request=={'action':'worker-credentials'}:
                            if _registered_supervisor(caller['pid']):
                                payload = credentials.worker_payload(caller['pid'])
                                stream.sendall((payload or b'null')+b'\n')
                        elif request=={'action':'worker-evidence'}:
                            with credentials.lock:
                                pid = credentials.worker
                                previous = credentials.checked_worker
                            if pid is None:
                                continue
                            if previous is None or previous==caller['pid']:
                                # Require evidence from two distinct children of
                                # the same installed supervisor before sealing.
                                with credentials.lock:
                                    credentials.checked_worker = caller['pid']
                                send_json(stream,dict(status='RESTART_CHECK'))
                            else:
                                send_json(stream,_seal_worker_evidence(caller,pid))
                    elif is_console_owner(caller):
                        result = _owner_result(receive_json(stream),credentials)
                        if result is not None:
                            send_json(stream,result)
                except Exception:
                    try:
                        send_json(stream,dict(status='BLOCKED',reason='PRODUCTION_OPERATOR_UNAVAILABLE'))
                    except OSError:
                        pass


def keychain_agent():
    if os.getuid()!=OWNER_UID or os.geteuid()!=OWNER_UID:
        raise RuntimeError('owner login required')
    import resource
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    while True:
        try:
            if (not os.path.lexists(BASE/'openai-workspace-install.json') and os.stat('/dev/console').st_uid==OWNER_UID
                    and operator_rpc({'action':'status'}).get('keychainReady') is False):
                values = keychain_values()
                if values is not None:
                    operator_rpc(dict(action='keychain',credentials=values))
                    del values
        except (OSError,ValueError):
            pass
        sleep(15)


if __name__=='__main__':
    if sys.argv[1:]==['broker']:
        broker()
    elif sys.argv[1:]==['keychain']:
        keychain_agent()
    else:
        raise SystemExit('invalid operator process')
