"""Authorize an installed local trading service or a reviewed update on macOS."""

from contextlib import ExitStack
import json
from hashlib import sha256
import os
from pathlib import Path
import re
from select import select
import shlex
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic


_RUNTIME = '/Library/AlphaExecutionCommunity/openai-spot-once/runtime/bin/python3.12'
_OWNER_PROGRAM = Path(__file__).with_name('m4_launch_owner.py')
_KEYCHAIN_FIELDS = {'bitget': {'api_key':'BITGET_API_KEY', 'api_secret':'BITGET_API_SECRET',
                              'passphrase':'BITGET_API_PASSPHRASE'},
                    'gate': {'api_key':'GATE_API_KEY', 'api_secret':'GATE_API_SECRET'}}
_APPLESCRIPT = """on run argv
    try
        with timeout of 540 seconds
            return do shell script (item 1 of argv) with administrator privileges
        end timeout
    on error errText number errNumber
        if errNumber is -128 then return "{\\"status\\":\\"CANCELLED\\"}"
        return "{\\"status\\":\\"NATIVE_AUTHORIZATION_FAILED\\"}"
    end try
end run
"""


def start_with_macos(revision, duration):
    try:
        # The browser may choose a duration. The command and code are fixed by the Dashboard release.
        report = native_authorization(_OWNER_PROGRAM.read_text(encoding='utf-8'), revision, duration)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {'status': 'NATIVE_AUTHORIZATION_FAILED'}
    if type(report) is not dict or report.get('status') not in (
            'CANCELLED', 'NATIVE_AUTHORIZATION_FAILED', 'BLOCKED', 'START_REQUESTED', 'MONITOR_READY'):
        return {'status': 'NATIVE_AUTHORIZATION_FAILED'}
    public = {'status': report['status']}
    reason = report.get('reason')
    if public['status'] == 'BLOCKED' and isinstance(reason, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{1,95}', reason):
        public['reason'] = reason
    return public


def install_with_macos(stage):
    return _operator_with_macos(stage)


def update_with_macos(stage, revision, confirming):
    return _operator_with_macos(stage, revision, confirming)


def update_depth_first_with_macos(stage, revision, confirming):
    return _operator_with_macos(stage, revision, confirming, mode='depth-first')


def update_first_venue_close_with_macos(stage, revision, confirming):
    return _operator_with_macos(stage, revision, confirming, mode='first-venue-close')


def _operator_with_macos(stage, revision=None, confirming=None, *, mode=None, workspace_handoff=None, replace_idle_legacy=False):
    from .m4_launch_owner import HELPERS

    target, expected = stage
    try:
        if mode not in (None, 'depth-first', 'first-venue-close') or mode and revision is None:
            raise ValueError('unsupported operator mode')
        if revision is not None and not re.fullmatch('[a-f0-9]{40}',revision):
            raise ValueError('installed revision')
        raw = (target/'source/SOURCE-MANIFEST.json').read_bytes()
        if sha256(raw).hexdigest()!=expected:
            raise ValueError('operator source digest')
        entries = json.loads(raw)
        relative = 'experiments/dashboard_v2/m4_launch_owner.py'
        owner = _OWNER_PROGRAM.read_bytes()
        if sha256(owner).hexdigest()!=entries[relative]:
            raise ValueError('operator entry digest')
        pins = {name:entries['scripts/'+name+'.py'] for name in HELPERS}
        if workspace_handoff is not None:
            from scripts.install_openai_observer_m4 import SIGNER_FILES
            scripts = Path(__file__).resolve().parents[2]/'scripts'
            if (any(sha256((scripts/(name+'.py')).read_bytes()).hexdigest()!=pin for name,pin in pins.items())
                    or any(entries.get('sealed_legacy/'+k)!=v for k,v in SIGNER_FILES.items())):
                raise ValueError('workspace execution sources do not match this release')
        program = owner.decode().split("if __name__ == '__main__':",1)[0]+_INSTALL_OPERATOR
        prompt = ('Alpha Execution · 更新 OpenAI 实盘后台。自动核对后按原授权继续。' if revision else
                  'Alpha Execution · 安装本机实盘控制。保持交易暂停。')
        revision_arg = f'{mode}:{revision}' if mode else revision or '-'
        if workspace_handoff is not None:
            if revision or mode:
                raise ValueError('workspace install mode')
            revision_arg = 'workspace-install'
            prompt = 'Alpha Execution · 为此策略准备本机执行服务。交易保持暂停，稍后在工作台单独确认开启。'
            if replace_idle_legacy:
                prompt = 'Alpha Execution · 保留已暂停的原执行服务配置，为此策略建立空账本。若有待处理交易，交接会中止。新策略保持暂停。'
        if mode == 'depth-first':
            prompt = 'Alpha Execution · 更新薄盘优先和自动配平。后台会重新核对现有订单、交易授权和风险限额。'
        elif mode == 'first-venue-close':
            prompt = ('Alpha Execution · 启用首腿交易所保本平仓。'
                      '核实另一腿撤单与成交后，只平剩余敞口，限价须覆盖手续费。')
        options = {}
        if workspace_handoff is not None:
            # A new installation has no protected Python yet. The OS interpreter can only stage
            # the reviewed SDK, then exec the pinned, root-owned runtime for the private handoff.
            from scripts.install_openai_observer_m4 import RUNTIME_SHA
            sealed_boot = owner.decode().split("if __name__ == '__main__':",1)[0]+_BOOTSTRAP_RUNTIME
            options = {'workspace_handoff':workspace_handoff,'executable':'/usr/bin/python3'}
            sealed_boot += '\nbootstrap_workspace('+repr(program)+','+repr(RUNTIME_SHA)+','+repr(_RUNTIME)+')\n'
            program = sealed_boot
        result = native_authorization(program,str(target),expected,json.dumps(pins),revision_arg,
                                      prompt=prompt,confirming=confirming,**options)
        if type(result) is dict and result.get('status') in (
                'OPERATOR_INSTALLED','OPERATOR_UPDATED','BLOCKED','CANCELLED','NATIVE_AUTHORIZATION_FAILED'):
            return result
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):
        pass
    return dict(status='BLOCKED',reason='PRODUCTION_OPERATOR_UPDATE_UNVERIFIED' if revision else
                'PRODUCTION_OPERATOR_INSTALL_UNVERIFIED')


_INSTALL_OPERATOR = """
import resource
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
os.umask(0o077)
try:
    target,digest,pins,revision,path,pid=sys.argv[1:]
    with connect_owner(path,pid) as stream:
        target=Path(target)
        scripts=target/'source/scripts'
        sources={name:(scripts/(name+'.py')).read_bytes() for name in HELPERS}
        pins=json.loads(pins)
        need(all(sha256(raw).hexdigest()==pins[name] for name,raw in sources.items()),
             'PRODUCTION_ADMIN_HELPER_HASH_MISMATCH')
        for name,raw in sources.items():
            module=ModuleType(name)
            module.__file__=str(scripts/(name+'.py'))
            sys.modules[name]=module
            exec(compile(raw,module.__file__,'exec'),module.__dict__)
            if name in ('prepare_openai_once_m4','run_openai_once_m4_owner'):
                module.OWNER_UID=OWNER_UID
        deploy=sys.modules[HELPERS[-1]]
        deploy.console_owner=lambda:check_owner_peer(stream,int(pid))
        try:
            if revision=='workspace-install':
                pin_workspace_owner()
                stream.settimeout(30)
                stream.sendall(b'workspace-install\\n')
                with stream.makefile('rb') as incoming:
                    raw=incoming.readline(16_385)
                need(len(raw)<=16_384 and raw.endswith(b'\\n'),'WORKSPACE_INSTALL_SCOPE_INVALID')
                result=deploy.install_workspace_operator(target,digest,json.loads(raw))
            elif revision=='-':
                credentials=owner_keychain(stream)
                deploy.local_keychain=lambda:credentials
                result=deploy.install_operator(target,digest)
                deploy.seed_operator_credentials(credentials)
            elif revision.startswith('depth-first:'):
                result=deploy.update_managed_operator(target,digest,revision.removeprefix('depth-first:'),depth_first=True)
            elif revision.startswith('first-venue-close:'):
                result=deploy.update_managed_operator(target,digest,revision.removeprefix('first-venue-close:'),
                                                      depth_first=True,close_at_first_venue=True)
            else:
                need(re.fullmatch('[a-f0-9]{40}', revision), 'PRODUCTION_OPERATOR_UPDATE_UNVERIFIED')
                result=deploy.update_managed_operator(target,digest,revision)
        except (deploy.sealed.Blocked,sys.modules['run_openai_once_m4_owner'].Blocked) as error:
            result=dict(status='BLOCKED',reason=str(error))
except LaunchBlocked as error:
    result=dict(status='BLOCKED',reason=str(error))
except Exception as error:
    result=dict(status='BLOCKED',reason='PRODUCTION_OPERATOR_INSTALL_UNVERIFIED' if revision=='-'
                else 'PRODUCTION_OPERATOR_UPDATE_UNVERIFIED',
                stage=type(error).__name__)
print(json.dumps(result,ensure_ascii=False))
"""

_BOOTSTRAP_RUNTIME = """
def bootstrap_workspace(program,runtime_digest,executable):
    try:
        target,digest,pins,revision,path,pid=sys.argv[1:]
        need(os.getuid()==os.geteuid()==0 and revision=='workspace-install','MAC_OWNER_ADMIN_REQUIRED')
        with connect_owner(path,pid) as stream:
            stream.sendall(b'runtime-package\\n')
            with stream.makefile('rb') as source:
                need(source.readline(12)==b'accepted\\n','MAC_OWNER_ADMIN_REQUIRED')
        folder=Path(target)
        raw=(folder/'source/scripts/prepare_openai_once_m4.py').read_bytes()
        need(sha256(raw).hexdigest()==json.loads(pins)['prepare_openai_once_m4'],'PRODUCTION_ADMIN_HELPER_HASH_MISMATCH')
        helper=ModuleType('workspace_sdk_installer')
        exec(compile(raw,'workspace_sdk_installer','exec'),helper.__dict__)
        helper.OWNER_UID=OWNER_UID
        base=Path(executable).parents[2]
        if not os.path.lexists(base):
            helper.install_workspace_runtime(folder,digest,runtime_digest)
        else:
            helper.finish_workspace_identity()
        helper.verify_workspace_runtime(runtime_digest)
        os.execv(executable,[executable,'-I','-B','-S','-c',program,*sys.argv[1:]])
    except Exception:
        print(json.dumps(dict(status='BLOCKED',reason='WORKSPACE_RUNTIME_INSTALL_UNVERIFIED')))
"""


def native_authorization(program, *arguments, prompt='', timeout=550, confirming=None, with_keychain=False,
                         workspace_handoff=None,workspace_read=None,executable=_RUNTIME):
    script = _APPLESCRIPT
    if prompt:
        script = script.replace('with administrator privileges',
                                'with prompt ' + json.dumps(prompt, ensure_ascii=False) + ' with administrator privileges')
    with TemporaryDirectory(prefix='alpha-m4-', dir='/private/tmp') as directory:
        path = str(Path(directory) / 'owner.sock')
        # The listening process remains the console owner while AppleScript's
        # privileged child enters a separate, system security session.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(path)
            listener.listen(1)
            command = shlex.join([executable, '-I', '-B', '-S', '-c', program,
                                  *arguments, path, str(os.getpid())])
            with ExitStack() as connections, subprocess.Popen(
                                  ['/usr/bin/osascript', '-', command], stdin=subprocess.PIPE, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd='/',
                                  env={'PATH': '/usr/bin:/bin', 'HOME': str(Path.home())}) as process:
                try:
                    process.stdin.write(script)
                    process.stdin.close()
                    process.stdin = None
                    deadline = monotonic() + timeout
                    while process.poll() is None and monotonic() < deadline:
                        if select([listener], [], [], min(0.25, max(0, deadline-monotonic())))[0]:
                            stream = connections.enter_context(listener.accept()[0])
                            if confirming is not None:
                                confirming()
                            if workspace_read is not None or workspace_handoff is not None:
                                if not serve_workspace_install(stream,workspace_read or workspace_handoff,
                                                               original_read=workspace_read is not None):
                                    stream.close()
                                    continue
                            elif confirming is None or with_keychain:
                                serve_owner_keychain(stream)
                            break
                    stdout, _ = process.communicate(timeout=max(0.1, deadline-monotonic()))
                    if process.returncode:
                        raise subprocess.CalledProcessError(process.returncode, 'osascript')
                    return json.loads(stdout)
                except BaseException:
                    if process.poll() is None:
                        process.kill()
                    raise


def _root_peer(stream):
    import ctypes

    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    peer = ctypes.CDLL(None).getpeereid
    stream.settimeout(10)
    return peer(stream.fileno(),ctypes.byref(uid),ctypes.byref(gid)) == 0 and uid.value == gid.value == 0


def serve_workspace_install(stream,handoff,*,original_read=False):
    if not _root_peer(stream):
        return False
    try:
        with stream.makefile('rb') as source:
            request = source.readline(32)
            if not original_read and request == b'runtime-package\n':
                stream.sendall(b'accepted\n')
                return False
            if request != (b'workspace-original-read\n' if original_read else b'workspace-install\n'):
                return False
        handoff(lambda bundle:stream.sendall(json.dumps(bundle,ensure_ascii=True,separators=(',',':')).encode()+b'\n'))
    except (OSError,ValueError,RuntimeError):
        stream.sendall(b'{}\n')
    return True


def serve_owner_keychain(stream):
    if not _root_peer(stream):
        return
    try:
        with stream.makefile('rb') as source:
            if source.readline(10) != b'keychain\n':
                return
        fields = {}
        for venue, accounts in _KEYCHAIN_FIELDS.items():
            fields[venue] = {}
            for key, label in accounts.items():
                result = subprocess.run(['/usr/bin/security','find-generic-password','-s','openai-arb','-a',label,'-w'],
                    stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=75,check=True)
                value = result.stdout.rstrip(b'\r\n')
                if not 0 < len(value) <= 512 or not all(32 <= byte <= 126 for byte in value):
                    raise ValueError('M4_LOCAL_KEYCHAIN_ACCESS_REQUIRED')
                fields[venue][key] = value.decode('ascii')
        stream.sendall(json.dumps(fields,ensure_ascii=True).encode() + b'\n')
    except (OSError, ValueError, subprocess.SubprocessError):
        try:
            stream.sendall(b'{}\n')
        except OSError:
            pass


def prepare_workspace_install(server,spec):
    from .workspace_install import prepare
    return prepare(server,spec,_operator_with_macos)


def workspace_install_state(server,spec=None):
    from .workspace_install import state
    return state(server,spec)
