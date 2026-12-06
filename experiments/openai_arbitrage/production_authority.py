"""Process-scoped authority for the continuous OpenAI spot service."""
from decimal import Decimal
from hashlib import sha256
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time

from integrations.nautilus.binance_demo_deploy.seal import process_identity_matches

from .mac_readonly import _load_pinned_sources, _uid
from .once_authority import EXACT_SCOPE, ROOT as ONCE_ROOT, _directory, _load, _no_acl, _read, _tree, loaded_runtime_images
from .production_risk import ApprovedLimits, DEPTH_FIRST_HEDGE, require
from .mac_workspaces import MacWorkspace


ROOT = MacWorkspace.from_file(__file__).root
APPROVAL = ROOT/'approval.json'
PREFLIGHT = ROOT/'preflight.json'
ARMED = ROOT/'WRITE_ARMED'
HANDOFF = ROOT/'credential.sock'
RECOVERY = ROOT/'recover-read-only.json'
RECOVERY_BUY = ROOT/'recover-buy-once.json'
GATE_EXIT = ROOT/'recover-gate-exit-once.json'
OWNER_GRANT = ROOT/'owner-grant.json'
OPERATOR_LIMITS = ROOT/'operator-limits.json'
LAST_ONE_SHOT = ONCE_ROOT.parent/'openai-spot-once-public-result.json'

def is_production_authority(value):
    if type(value) is ProductionAuthority:
        return True
    if sys.platform == 'win32' and value is not None:
        from .windows_authority import WindowsProductionAuthority
        return type(value) is WindowsProductionAuthority
    return False


def _local_peer(stream):
    import ctypes

    peer = ctypes.CDLL(None).getpeereid
    uid, gid = ctypes.c_uint(),ctypes.c_uint()
    require(peer(stream.fileno(),ctypes.byref(uid),ctypes.byref(gid))==0,
            'PRODUCTION_CREDENTIAL_PEER_UNVERIFIED')
    return uid.value,gid.value


def _keychain_handoff(path, gid):
    try:
        info = path.lstat()
        require(stat.S_ISSOCK(info.st_mode) and (info.st_uid,info.st_gid,stat.S_IMODE(info.st_mode))==(0,gid,0o660),
                'PRODUCTION_CREDENTIAL_HANDOFF_UNVERIFIED')
        _no_acl([path])
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as stream:
            stream.settimeout(10)
            stream.connect(str(path))
            require(_local_peer(stream)==(0,0),'PRODUCTION_CREDENTIAL_PEER_UNVERIFIED')
            with stream.makefile('rb') as source:
                raw = source.read(8193)
        require(0<len(raw)<=8192,'PRODUCTION_CREDENTIAL_HANDOFF_UNVERIFIED')
        return _load(raw)
    except (OSError,ValueError):
        raise RuntimeError('PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED') from None


def historical_gate_trade():
    """Recognize the root-owned completed two-venue receipt without granting writes."""
    try:
        facts = _load(_read(LAST_ONE_SHOT,limit=16_384))
        trade = facts['trade']
        return (facts['status']=='PASS' and facts['write_disabled'] is True and facts['recovery_required'] is False
                and facts['dispatch_attempts']==2 and trade['filled_orders']=={'bitget':1,'gate':1}
                and trade['exposure_zero'] is True and trade['inventory_reconciled'] is True)
    except (OSError,RuntimeError,KeyError,TypeError):
        return False


class ProductionAuthority:
    """Only the protected executable can claim a production activation."""

    close_only = False

    def __init__(self):
        raise TypeError('use a scoped production authority entry point')

    @classmethod
    def observe(cls, signer):
        require(sys.platform=='darwin' and os.getuid()==os.geteuid()==501, 'M4_OWNER_READ_ONLY_REQUIRED')
        allowed = Path.home()/'Library/Application Support/AlphaExecutionCommunity/OpenAIObserver/signers'
        require(signer is not None and signer.name=='sealed_legacy' and signer.is_absolute()
                and signer.resolve(strict=True)==signer and signer.is_relative_to(allowed),
                'PRODUCTION_LOCAL_SIGNER_REQUIRED')
        obj = object.__new__(cls)
        obj.live = False
        obj.preflight = False
        obj.claimed = False
        obj.closed = False
        obj.grant = {'accounts': {}}
        obj.limits = None
        obj.signer = signer
        obj.restart_read_only = False
        obj.supervisor_pid = None
        return obj

    @classmethod
    def open(cls, *, preflight=False, restart_read_only=False, supervisor_pid=None, managed=False, gate_exit=False):
        import pwd

        require(sys.platform=='darwin' and sys.flags.isolated and sys.dont_write_bytecode,
                'PRODUCTION_ISOLATED_RUNTIME_REQUIRED')
        worker = pwd.getpwnam('alpha_openai_exec')
        require(process_identity_matches(worker.pw_uid,worker.pw_gid), 'PRODUCTION_EXECUTOR_IDENTITY_REQUIRED')
        for folder in (*reversed(ROOT.parents),ROOT,ROOT/'releases'):
            _directory(folder)
        config = PREFLIGHT if preflight else APPROVAL
        require(not os.path.lexists(ROOT/'workspace-reconfiguring'),'WORKSPACE_PREPARATION_IN_PROGRESS')
        raw = _read(config,mode=0o440,limit=16_384)
        grant = _load(raw)
        common = {'schema','source','runtime','scope','accounts','bpWaiver'}
        keys = common|({'revision'} if preflight else {'activation','technical','limits','expiresAt'})
        digests = ('source','runtime') if preflight else ('activation','source','runtime','technical')
        require(type(grant) is dict and set(grant)==keys and type(grant['schema']) is int
                and grant['schema']==1 and grant['scope']==EXACT_SCOPE
                and grant['bpWaiver'] is False
                and type(grant['accounts']) is dict and set(grant['accounts'])==set(EXACT_SCOPE)
                and all(type(value) is str and _uid(value)==value for value in grant['accounts'].values())
                and all(type(grant[key]) is str and re.fullmatch('[0-9a-f]{64}',grant[key])
                        for key in digests), 'PRODUCTION_APPROVAL_SCOPE_INVALID')
        if preflight:
            installed = grant
            require(type(grant['revision']) is str and re.fullmatch('[0-9a-f]{40}',grant['revision'])
                    and _read(ROOT/'STOP',mode=0o440,limit=128)==b'NO_WRITE_GRANT\n'
                    and not os.path.lexists(ARMED), 'PRODUCTION_PREFLIGHT_STOP_REQUIRED')
        else:
            installed = _load(_read(PREFLIGHT,mode=0o440,limit=16_384))
            require((grant['expiresAt'] is None or type(grant['expiresAt']) is int) and type(installed) is dict
                    and all(installed.get(key)==grant[key] for key in common)
                    and type(installed.get('revision')) is str and re.fullmatch('[0-9a-f]{40}',installed['revision']),
                    'PRODUCTION_APPROVAL_SCOPE_INVALID')
        exit_permit = None
        if gate_exit:
            require(preflight and not managed and not restart_read_only and supervisor_pid is None,
                    'PRODUCTION_GATE_EXIT_PREFLIGHT_REQUIRED')
            _no_acl([GATE_EXIT])
            exit_permit = _read(GATE_EXIT,mode=0o440,limit=4096)
            permit = _load(exit_permit)
            require(type(permit) is dict and permit.keys()=={'prior','source','revision','expiresAt'}
                    and permit['prior']==sha256(raw).hexdigest() and permit['source']!=grant['source']
                    and type(permit['source']) is str and re.fullmatch('[a-f0-9]{64}',permit['source'])
                    and type(permit['revision']) is str and re.fullmatch('[a-f0-9]{40}',permit['revision'])
                    and type(permit['expiresAt']) is int and time.time()<permit['expiresAt']<=time.time()+240,
                    'PRODUCTION_GATE_EXIT_PERMIT_INVALID')
            grant = dict(grant,source=permit['source'],revision=permit['revision'])
        package = ROOT/'releases'/grant['source']
        runtime = ONCE_ROOT/'runtime'
        state = ROOT/'state'
        for folder in (package,runtime):
            _directory(folder)
        _directory(state,owner=worker.pw_uid,mode=0o700)
        _no_acl([ROOT,ROOT/'releases',package,runtime,state,config])
        require(Path(__file__).resolve()==package/'experiments/openai_arbitrage/production_authority.py'
                and Path(sys.prefix).resolve()==runtime and Path(sys.executable).resolve().is_relative_to(runtime)
                and all(Path(item).is_absolute() and any(Path(item).resolve().is_relative_to(base)
                        for base in (runtime,package)) for item in sys.path), 'PRODUCTION_INSTALLED_BUILD_REQUIRED')
        source = _read(package/'SOURCE-MANIFEST.json')
        sdk = _read(ONCE_ROOT/'RUNTIME-MANIFEST.json',limit=16_777_216)
        require((sha256(source).hexdigest(),sha256(sdk).hexdigest())==(grant['source'],grant['runtime']),
                'PRODUCTION_BUILD_EVIDENCE_MISMATCH')
        if not preflight:
            technical = _read(ROOT/'technical-evidence.json',mode=0o440,limit=16_384)
            require(sha256(technical).hexdigest()==grant['technical'] and _load(technical)=={
                'schema':1,'source':grant['source'],'runtime':grant['runtime'],'signedWire':'PASS',
                'serviceLifecycle':'PASS','authenticatedReads':'PASS','faultRecovery':'PASS',
                'scope':EXACT_SCOPE}, 'PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED')
        _tree(package,source,allowed_extra={'SOURCE-MANIFEST.json'})
        _tree(runtime,sdk)
        loaded_runtime_images(runtime)
        obj = object.__new__(cls)
        obj.live = True
        obj.preflight = preflight
        obj.closed = False
        obj.claimed = False
        obj.restart_read_only = restart_read_only
        obj.supervisor_pid = supervisor_pid
        obj.state, obj.package, obj.grant = state, package, grant
        obj.revision = installed['revision']
        obj.uid, obj.digest = worker.pw_uid, sha256(raw).hexdigest()
        obj.wall, obj.monotonic = time.time(),time.monotonic()
        obj.limits = None if preflight else ApprovedLimits.parse(grant['limits'])
        obj.managed = managed
        obj.workspace_install = None
        marker_path = ROOT/'workspace-install.json'
        if os.path.lexists(marker_path):
            _no_acl([marker_path])
            marker = _load(_read(marker_path,mode=0o440,limit=4096))
            require(type(marker) is dict and marker.keys()=={'schema','source','strategyId','strategyRevision','scopeDigest'}
                    and marker['schema']==1 and marker['source']==installed['source']
                    and isinstance(marker['strategyId'],str) and re.fullmatch(r'ls-[0-9a-f]{32}',marker['strategyId'])
                    and type(marker['strategyRevision']) is int and 1<=marker['strategyRevision']<2**31
                    and isinstance(marker['scopeDigest'],str) and re.fullmatch('[0-9a-f]{64}',marker['scopeDigest']),
                    'WORKSPACE_INSTALL_SCOPE_INVALID')
            obj.workspace_install = marker
        obj.owner_grant = None
        if managed or exit_permit is not None:
            require(preflight and (supervisor_pid is not None or exit_permit is not None),
                    'PRODUCTION_MANAGED_SUPERVISOR_REQUIRED')
            _no_acl([OPERATOR_LIMITS])
            obj.operating_limits = _load(_read(OPERATOR_LIMITS,mode=0o440,limit=16_384))
            if os.path.lexists(OWNER_GRANT):
                obj.load_managed_grant()
            else:
                ApprovedLimits.parse(obj.operating_limits)
        if exit_permit is not None:
            obj.exit_permit = exit_permit
            obj.close_only = True
            obj.exit_order = None
            obj.require_gate_exit()
        obj.require('read')
        return obj

    def load_managed_grant(self):
        from .production_controls import canonical, grant_review

        try:
            _no_acl([OWNER_GRANT])
            decision = _read(OWNER_GRANT,mode=0o440,limit=16_384)
        except FileNotFoundError:
            require(False, 'PRODUCTION_MANAGED_GRANT_UNVERIFIED')
        review = grant_review(self.grant,self.operating_limits)
        record = dict(schema=1,review=review,id=sha256(canonical(review)).hexdigest())
        saved=_load(decision)
        layout=MacWorkspace.from_file(__file__)
        if layout.sid:
            from .mac_workspaces import scoped_grant
            require(self.workspace_install and self.workspace_install['strategyId']==layout.sid and isinstance(saved,dict),
                    'PRODUCTION_MANAGED_GRANT_UNVERIFIED')
            record=scoped_grant(record,self.workspace_install,saved.get('decision'))
        require(saved==record, 'PRODUCTION_MANAGED_GRANT_UNVERIFIED')
        self.owner_grant, self.owner_grant_digest = record, sha256(decision).hexdigest()
        self.limits = ApprovedLimits.parse(review['limits'])
        self.operating_limits = review['limits']

    def require_gate_exit(self):
        require(self.live and self.preflight and not self.managed and not self.closed and self.owner_grant is not None
                and self.limits.hedge_policy==DEPTH_FIRST_HEDGE and self.limits.close_at_first_venue
                and self.digest==sha256(_read(PREFLIGHT,mode=0o440,limit=16_384)).hexdigest()
                and _read(GATE_EXIT,mode=0o440,limit=4096)==self.exit_permit
                and time.time()<_load(self.exit_permit)['expiresAt']
                and sha256(_read(OWNER_GRANT,mode=0o440,limit=16_384)).hexdigest()==self.owner_grant_digest
                and _read(ROOT/'STOP',mode=0o440,limit=128)==b'NO_WRITE_GRANT\n'
                and not os.path.lexists(ARMED)
                and _read(ONCE_ROOT/'STOP',mode=0o440,limit=128)==b'NO_NEW_ORDERS\n'
                and _read(ONCE_ROOT/'WRITE_CLOSED',mode=0o440,limit=128)==b'ONE_SHOT_WRITES_REVOKED\n',
                'PRODUCTION_GATE_EXIT_PERMIT_INVALID')

    def verify_close_wire(self, wire):
        from .production_gate_exit import verify_wire

        self.require_gate_exit()
        verify_wire(wire,self.exit_order)

    def check_managed_build(self, *, require_grant):
        require(self.managed and not self.closed and self.preflight and self.live
                and os.getppid()==self.supervisor_pid
                and _read(ROOT/'STOP',mode=0o440,limit=128)==b'NO_WRITE_GRANT\n'
                and not os.path.lexists(ARMED)
                and sha256(_read(PREFLIGHT,mode=0o440,limit=16_384)).hexdigest()==self.digest
                and _read(ONCE_ROOT/'STOP',mode=0o440,limit=128)==b'NO_NEW_ORDERS\n'
                and _read(ONCE_ROOT/'WRITE_CLOSED',mode=0o440,limit=128)==b'ONE_SHOT_WRITES_REVOKED\n',
                'PRODUCTION_MANAGED_WRITE_DISABLED')
        expected = dict(schema=1,source=self.grant['source'],runtime=self.grant['runtime'],scope=EXACT_SCOPE,
                        signedWire='PASS',serviceLifecycle='PASS',authenticatedReads='PASS',faultRecovery='PASS')
        try:
            evidence = _load(_read(ROOT/'technical-evidence.json',mode=0o440,limit=16_384))
        except FileNotFoundError:
            evidence = None
        require(evidence==expected,
                'PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED')
        if require_grant:
            require(self.owner_grant is not None
                    and sha256(_read(OWNER_GRANT,mode=0o440,limit=16_384)).hexdigest()==self.owner_grant_digest,
                    'PRODUCTION_MANAGED_GRANT_UNVERIFIED')
            if self.owner_grant.get('schema')==2:
                from .workspace_binding import BINDING, challenge
                from .production_controls import read_control
                binding = read_control(self.operator.store.load(), BINDING) or {}
                require(self.owner_grant['decision']==binding.get('decision')
                        and self.owner_grant['id']==binding.get('review')
                        and self.owner_grant['scopeDigest']==challenge(binding.get('spec') or {}),
                        'PRODUCTION_MANAGED_GRANT_UNVERIFIED')

    def bind_operator(self, controls):
        require(self.managed and controls.store.path.parent==self.state,
                'PRODUCTION_MANAGED_SUPERVISOR_REQUIRED')
        self.operator = controls

    def bind_observed_accounts(self, ids):
        require(not self.live and not self.grant['accounts'] and set(ids)==set(EXACT_SCOPE)
                and all(type(value) is str and _uid(value)==value for value in ids.values()),
                'PRODUCTION_ACCOUNT_BINDING_INVALID')
        self.grant['accounts'] = ids.copy()

    def connect(self, *, handoff=None):
        self.require('read')
        if self.live:
            exchange, _ = _load_pinned_sources(self.package/'sealed_legacy',owner=0)
            values = _keychain_handoff(HANDOFF,os.getgid()) if handoff is None else handoff
        else:
            exchange, secrets = _load_pinned_sources(self.signer)
            keychain = secrets.MacOSKeychain(allow_env_fallback=False)
            values = {venue: dict(api_key=keychain.get(venue.upper()+'_API_KEY'),
                                  api_secret=keychain.get(venue.upper()+'_API_SECRET')) for venue in EXACT_SCOPE}
            values['bitget']['passphrase'] = keychain.get('BITGET_API_PASSPHRASE')
        require(exchange._macos_securetransport_curl_available() and type(values) is dict
                and set(values)==set(EXACT_SCOPE), 'PRODUCTION_PINNED_TRANSPORT_REQUIRED')
        for venue, fields in values.items():
            require(type(fields) is dict and set(fields)==({'api_key','api_secret','passphrase'} if venue=='bitget'
                    else {'api_key','api_secret'}) and all(type(value) is str and 0<len(value)<=512
                    and value.isascii() and value.isprintable() for value in fields.values()),
                    'PRODUCTION_CREDENTIAL_SCOPE_UNVERIFIED')
        from .venue_execution import SignedSpotBridge
        bridges = {venue: SignedSpotBridge(venue,exchange,fields,authority=self,production=True) for venue,fields in values.items()}
        if getattr(self,'workspace_install',None):
            from .workspace_signing import SignerLease
            self.signing_lease = SignerLease(self.workspace_install['scopeDigest'],self.grant['accounts'],
                                            {venue:bridge.workspace_signer for venue,bridge in bridges.items()})
        return bridges

    def require_current_credentials(self):
        if getattr(self,'workspace_install',None):
            from .workspace_signing import SIGNING_REQUIRED
            lease = getattr(self,'signing_lease',None)
            require(lease is not None,SIGNING_REQUIRED)
            lease.check()

    def transport_diagnostics(self):
        from .curl_diagnostics import CurlDiagnostics
        return CurlDiagnostics(before_send=self.signing_lease.at_dispatch if getattr(self,'workspace_install',None) else None)

    def arm_once(self):
        self._require_write_marker()
        path = self.state/(self.grant['activation']+'.claim')
        try:
            with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb') as file:
                file.write(self.digest.encode('ascii')+b'\n')
                file.flush()
                os.fsync(file.fileno())
            fd = os.open(self.state,os.O_RDONLY|os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except FileExistsError:
            return False
        self.claimed = True
        return True

    def authorize_recovery_buy(self, approval):
        require(self.live and self.preflight and not self.claimed
                and (getattr(self,'managed',False) or not self.restart_read_only),
                'PRODUCTION_RECOVERY_BUY_PREFLIGHT_REQUIRED')
        self.recovery_buy = approval
        try:
            self._require_recovery_buy()
        except BaseException:
            self.recovery_buy = None
            raise

    def _require_recovery_buy(self):
        approval = self.recovery_buy
        self.require('read')
        if getattr(self,'managed',False):
            from .production_controls import COMMAND, read_control, group_alias, require_current_remainder_consent
            from .production_cover import is_cover

            store = self.operator.store
            job = read_control(store.load(),COMMAND)
            self.check_managed_build(require_grant=True)
            is_cover(approval)
            require(job is not None and job['action']=='recover' and job['status'] in ('CHECKING','WAITING')
                    and job['id']==approval['requestId'] and job['group']==group_alias(approval['group'])
                    and job.get('review')==approval.get('review')
                    and self.operator.preference()=='PAUSED' and approval['limits']==self.operating_limits,
                    'PRODUCTION_RECOVERY_BUY_AUTHORIZATION_INVALID')
            if approval.get('review'):
                fields = store.load()
                binding = self.operator.workspace.current(fields)
                group = self.operator.execution.journal.active(fields=fields)
                require(binding and group and group['group']==approval['group'] and binding['phase']=='ACTIVE'
                        and binding['decision']==group.get('strategyVersion') and job['createdAtMs']==approval['acceptedAtMs'],
                        'PRODUCTION_HEDGE_REVIEW_CHANGED')
                require_current_remainder_consent(job['createdAtMs'],self.operator.execution.clock())
            return
        _no_acl([RECOVERY_BUY])
        require(approval['operation']=='submit'
                and _load(_read(RECOVERY_BUY,mode=0o440,limit=4096))=={k:v for k,v in approval.items() if k!='group'}
                and approval['revision']==self.revision and approval['source']==self.grant['source']
                and approval['runtime']==self.grant['runtime']
                and type(approval['expiresAt']) is int and time.time()<approval['expiresAt']<=time.time()+180
                and _read(ROOT/'STOP',mode=0o440,limit=128)==b'NO_WRITE_GRANT\n'
                and not os.path.lexists(ARMED)
                and _read(ONCE_ROOT/'STOP',mode=0o440,limit=128)==b'NO_NEW_ORDERS\n'
                and _read(ONCE_ROOT/'WRITE_CLOSED',mode=0o440,limit=128)==b'ONE_SHOT_WRITES_REVOKED\n',
                'PRODUCTION_RECOVERY_BUY_AUTHORIZATION_INVALID')

    def verify_recovery_buy_wire(self, wire):
        approval = self.recovery_buy
        venue = approval.get('venue','gate')
        symbol = EXACT_SCOPE[venue]
        identifier = approval['orderPrefix']+'-'+venue
        token = sha256(f'{symbol}.{venue.upper()}:{identifier}'.encode()).hexdigest()
        payload = _load(wire.body)
        price = payload.get('price') if type(payload) is dict else None
        if venue=='gate':
            url = 'https://api.gateio.ws/api/v4/spot/orders'
            expected = dict(currency_pair=symbol,account='unified',side='buy',type='limit',amount=approval['quantity'],
                            price=price,time_in_force='fok',text='t-'+token[:28],auto_borrow=False)
        else:
            url = 'https://api.bitget.com/api/v3/trade/place-order'
            expected = dict(category='SPOT',symbol=symbol,side='buy',orderType='limit',qty=approval['quantity'],
                            price=price,timeInForce='fok',clientOid=token[:32])
        require(wire.method=='POST' and wire.scope.exchange==venue and wire.scope.market=='spot'
                and wire.scope.environment=='LIVE' and wire.scope.implementation=='openai_nautilus_production'
                and wire.channel=='REST' and wire.url==url
                and type(price) is str and re.fullmatch(r'[0-9]+(?:\.[0-9]{1,2})?',price)
                and Decimal(price)<=Decimal(approval['limit'])
                and payload==expected and (venue!='gate' or payload['auto_borrow'] is False),
                'PRODUCTION_RECOVERY_BUY_FINAL_SCOPE')

    def _require_write_marker(self):
        require(not self.preflight and not getattr(self,'restart_read_only',False),
                'PRODUCTION_PROTECTED_PREFLIGHT_ONLY')
        supervisor = getattr(self,'supervisor_pid',None)
        require(supervisor is None or os.getppid()==supervisor, 'PRODUCTION_SUPERVISOR_EXITED')
        expires = self.grant['expiresAt']
        require(expires is None or type(expires) is int and time.time()<expires,
                'PRODUCTION_WRITE_AUTHORIZATION_EXPIRED')
        require(self.live and not self.closed and not os.path.lexists(ROOT/'STOP')
                and sha256(_read(APPROVAL,mode=0o440,limit=16_384)).hexdigest()==self.digest
                and _read(ARMED,mode=0o440,limit=128)==self.digest.encode('ascii')+b'\n'
                and _read(ONCE_ROOT/'STOP',mode=0o440,limit=128)==b'NO_NEW_ORDERS\n'
                and _read(ONCE_ROOT/'WRITE_CLOSED',mode=0o440,limit=128)==b'ONE_SHOT_WRITES_REVOKED\n',
                'PRODUCTION_WRITE_DISABLED')

    def read_recovery_request(self):
        if not self.preflight or not os.path.lexists(RECOVERY):
            return None
        self.require('read')
        _no_acl([RECOVERY])
        request = _load(_read(RECOVERY,mode=0o440,limit=4096))
        fields = {'revision','halt','id','expiresAt','limits'}
        require(type(request) is dict and fields<=set(request)<=fields|{'acceptBitgetBalanceChange'}
                and ('acceptBitgetBalanceChange' not in request or (request['acceptBitgetBalanceChange'] is True
                     and request['halt']=='PRODUCTION_ACCOUNT_LEDGER_MISMATCH'))
                and request['revision']==self.revision
                and type(request['halt']) is str and re.fullmatch('[A-Z][A-Z0-9_]{1,95}',request['halt'])
                and type(request['id']) is str and re.fullmatch('[a-f0-9]{32}',request['id'])
                and type(request['expiresAt']) is int and time.time()<request['expiresAt']<=time.time()+180
                and _read(ROOT/'STOP',mode=0o440,limit=128)==b'NO_WRITE_GRANT\n'
                and not os.path.lexists(ARMED), 'PRODUCTION_RECOVERY_REQUEST_INVALID')
        return request, ApprovedLimits.parse(request['limits'])

    def require_bounded_hedge(self):
        require(getattr(self, 'managed', False) and self.limits is not None
                and self.limits.hedge_policy == DEPTH_FIRST_HEDGE
                and getattr(self, 'recovery_buy', None) is None, 'PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED')
        self.check_managed_build(require_grant=True)

    def require_strategy_cancel(self):
        from .strategy_lifecycle import scoped_cancel
        if scoped_cancel(self):
            require(self.managed and self.recovery_buy is None,'PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED')
            self.check_managed_build(require_grant=True)
            return
        self.require_bounded_hedge()

    def require(self, action):
        require(action in ('read','submit','cancel') and not self.closed, 'PRODUCTION_AUTHORITY_CLOSED')
        if self.live:
            require(os.getuid()==os.geteuid()==self.uid and abs((time.time()-self.wall)
                    -(time.monotonic()-self.monotonic))<2, 'PRODUCTION_RUNTIME_IDENTITY_CHANGED')
        if action == 'cancel':
            self.require_strategy_cancel()
        if action=='submit':
            if self.close_only:
                self.require_gate_exit()
                require(self.exit_order is not None,'PRODUCTION_GATE_EXIT_PERMIT_INVALID')
            elif getattr(self,'recovery_buy',None) is not None and self.preflight:
                self._require_recovery_buy()
            elif getattr(self,'managed',False):
                self.check_managed_build(require_grant=True)
                require(self.operator.preference()=='RUN','PRODUCTION_OPERATOR_PAUSED')
            else:
                require(self.claimed, 'PRODUCTION_FRESH_ACTIVATION_REQUIRED')
                self._require_write_marker()
            ps = subprocess.run(['/bin/ps','-axo','command='],check=True,capture_output=True,timeout=2).stdout
            require(not re.search(rb'(?:-m\s+openai_arb\.cli|openai_arb/cli\.py)\s+[^\n]*\blive(?:-once)?\b',ps),
                    'LEGACY_TRADER_RUNNING')

    def close(self):
        self.claimed = False
        self.closed = True
