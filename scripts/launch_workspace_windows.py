"""Open the same local workbench and existing data from a verified, portable Windows release."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from time import monotonic, sleep

from scripts.windows_workspace_release import ROOT, process_image, verify_execution_bundle, workspace_fingerprint
from experiments.dashboard_v2 import windows_owner
from experiments.dashboard_v2.operations_api import runtime_storage
from experiments.dashboard_v2.windows_launch_identity import listener_pid, ordinary_user, process_creation
from experiments.dashboard_v2.windows_manual import StartMenu, _known_folder, _record
from experiments.dashboard_v2.windows_startup import NATIVE_COMMAND, registered_workspace, require_existing_stores


STARTUP_WINDOW = 90
STARTUP_LIMIT = 300


def _configuration(arguments):
    from experiments.dashboard_v2.m4_arguments import argument_parser
    try:
        return argument_parser().parse_args(arguments)
    except SystemExit:
        raise ValueError('已登记的工作台启动参数无效。') from None


def _registered_candidates(port, local, programs, scheduled):
    profiles = []
    base = local/'AlphaExecutionCommunity/StartMenu'
    for manifest in sorted(base.glob(str(port)+'-*/profile.json')):
        _, profile = _record(manifest)
        shortcut = StartMenu(profile, home=local, programs=programs)
        if shortcut.manifest != manifest or shortcut.read()['state'] == 'CONFLICT':
            raise ValueError('开始菜单中的工作区已变化。请从原工作台核对。')
        profiles.append((profile.workspace, profile.arguments))
    profiles.extend(scheduled)
    verified = {}
    for workspace, args in profiles:
        if (tuple(args[:4]) not in (NATIVE_COMMAND, ('-X','utf8','-m','experiments.dashboard_v2.server')) or
                '--port' not in args or args[args.index('--port')+1] != str(port)):
            continue
        saved = _configuration(args[4:])
        require_existing_stores(saved)
        if registered_workspace(saved) != workspace:
            raise ValueError('已登记的工作区属于其他数据目录。')
        options = ['--port',str(port),'--dashboard-access','local','--operations-dir',str(saved.operations_dir)]
        for prefix in ('monitor','trade_terminal','account_center'):
            mode = getattr(saved,prefix+'_mode')
            if mode:
                options += ['--'+prefix.replace('_','-')+'-mode',mode,
                            '--'+prefix.replace('_','-')+'-dir',str(getattr(saved,prefix+'_dir'))]
        if saved.operations_m4_status_file:
            options += ['--operations-m4-status-file',str(saved.operations_m4_status_file)]
        verified[workspace] = options
    if len(verified) > 1:
        raise ValueError('这个端口登记了多个工作区。请使用所需工作区原有的开始菜单入口。')
    return next(iter(verified.values()), None)


def _command_args(command):
    shell = ctypes.WinDLL('shell32',use_last_error=True)
    shell.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    count = ctypes.c_int()
    values = shell.CommandLineToArgvW('program '+command,ctypes.byref(count))
    if not values:
        raise ValueError('已登记的 Windows 启动参数无效。')
    try:
        return tuple(values[i] for i in range(1, count.value))
    finally:
        kernel = ctypes.WinDLL('kernel32')
        kernel.LocalFree.argtypes = (wintypes.HLOCAL,)
        kernel.LocalFree(values)


def _scheduled(port):
    # The publisher's task, interactive SID and unprivileged principal are independently checked.
    # The returned data is parsed as arguments. No command from Task Scheduler is ever executed.
    power = Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    script = (ROOT/'scripts/windows_registered_workspaces.ps1').read_text(encoding='utf8')
    result = subprocess.run([str(power),'-NoProfile','-NonInteractive','-Command',script], capture_output=True,timeout=20,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or len(result.stdout) > 65536:
        raise ValueError('无法确认原工作台登记的启动目录。')
    rows = json.loads(result.stdout.decode('utf-8-sig'))
    return [(r['workspace'],a) for r in rows for a in [_command_args(r['arguments'])]
            if '--port' in a and a[a.index('--port')+1] == str(port)]


def normal_options(revision, *, port=8913, local=None, programs=None, scheduled=None):
    local = _known_folder(28) if local is None else Path(local)
    programs = _known_folder(2) if programs is None else Path(programs)
    records = _scheduled(port) if scheduled is None else scheduled
    saved = _registered_candidates(port,local,programs,records)
    if saved is None:
        home = local/'AlphaExecutionCommunity'
        public = home/'Dashboard/public'
        saved = ['--port',str(port),'--dashboard-access','local','--monitor-mode','public','--monitor-dir',str(public/'monitoring'),
                 '--trade-terminal-mode','simulation','--trade-terminal-dir',str(public/'terminal'),
                 '--account-center-mode','private-readonly','--account-center-dir',str(home/'account-center-v1')]
    return ['--revision',revision,*saved]


@contextmanager
def _opening(port):
    k = ctypes.WinDLL('kernel32',use_last_error=True)
    k.CreateMutexW.argtypes = (wintypes.LPVOID,wintypes.BOOL,wintypes.LPCWSTR)
    k.CreateMutexW.restype = wintypes.HANDLE
    k.WaitForSingleObject.argtypes = (wintypes.HANDLE,wintypes.DWORD)
    k.ReleaseMutex.argtypes = k.CloseHandle.argtypes = (wintypes.HANDLE,)
    guard = k.CreateMutexW(None, False, 'Local\\AlphaExecutionCommunity.Workspace.Open.'+str(port))
    if not guard:
        raise OSError('当前工作台正在由另一窗口打开。')
    try:
        if k.WaitForSingleObject(guard,(STARTUP_LIMIT+STARTUP_WINDOW)*1000) not in (0,128):
            raise ValueError('另一窗口正在启动本机工作台。')
        try:
            yield
        finally:
            k.ReleaseMutex(guard)
    finally:
        k.CloseHandle(guard)


def _child_environment(package):
    env = {k:os.environ[k] for k in ('SystemRoot','WINDIR','USERPROFILE','LOCALAPPDATA','APPDATA','TEMP','TMP',
                                     'PROGRAMDATA','SESSIONNAME','USERNAME','USERDOMAIN','COMSPEC','PROCESSOR_ARCHITECTURE')
           if k in os.environ}
    env['PATH'] = os.pathsep.join((str(package.node.parent),str(Path(env['SystemRoot'])/'System32')))
    return env


def _startup_activity(child):
    kernel = ctypes.windll.kernel32
    handle = wintypes.HANDLE(int(child._handle))
    created, exited, system, user = (ctypes.c_uint64() for _ in range(4))
    if not kernel.GetProcessTimes(handle,ctypes.byref(created),ctypes.byref(exited),ctypes.byref(system),ctypes.byref(user)):
        return None
    # IO_COUNTERS holds operation counts first, followed by byte counts for reads, writes and other transfers.
    io = (ctypes.c_uint64 * 6)()
    kernel.GetProcessIoCounters(handle,ctypes.byref(io))
    return system.value + user.value, io[3], io[4]


def _startup_polls(child):
    started = monotonic()
    deadline = started + STARTUP_WINDOW
    limit = started + STARTUP_LIMIT
    previous = _startup_activity(child) if child is not None else None
    while True:
        now = monotonic()
        if now >= deadline:
            if previous is None or now >= limit:
                return
            activity = _startup_activity(child)
            if activity is None or activity == previous:
                return
            previous = activity
            deadline = min(limit,now + STARTUP_WINDOW)
        yield


def workspace_identity(args):
    operations = runtime_storage(args)[0]
    roots = dict(monitor=args.monitor_dir, terminal=args.trade_terminal_dir, accounts=args.account_center_dir,
                 operations=operations)
    return operations, workspace_fingerprint(roots)


def launch(package, options, *, open_window=True, profile_ready=None):
    if not ordinary_user():
        raise PermissionError('请从当前用户的普通桌面打开此工作台。')
    args = _configuration(options)
    if args.revision != package.revision or not 1 <= args.port <= 65535 or args.dashboard_access != 'local':
        raise ValueError('启动设置与当前发行包不符。')
    operations, fingerprint = workspace_identity(args)
    port = args.port
    with _opening(port):
        package.assert_current()
        spawned = None
        pid = listener_pid(port)
        if pid is None:
            with socket.socket() as candidate:
                candidate.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
                candidate.bind(('127.0.0.1',port))
            # The first-run owner secret is created only after confirming an empty port.
            windows_owner.workspace_access(operations,create=True)
            spawned = subprocess.Popen([str(package.python.with_name('pythonw.exe')),*NATIVE_COMMAND,*options],
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,cwd=package.root,
                    env=_child_environment(package),creationflags=subprocess.CREATE_NO_WINDOW)
        for _ in _startup_polls(spawned):
            pid = listener_pid(port)
            if spawned is not None and spawned.poll() is not None:
                raise ValueError('工作台未能启动。请检查该数据目录是否已被其他工作台打开。')
            if pid is not None:
                if spawned is not None and pid != spawned.pid:
                    raise ValueError('启动过程中端口归属发生变化。')
                born = process_creation(pid)
                if process_image(pid) not in (package.python, package.python.with_name('pythonw.exe')):
                    raise ValueError('该端口已由另一工作台版本或其他程序使用。')
                try:
                    windows_owner.verify_listener(operations,port,pid,package.revision,fingerprint)
                    if profile_ready is not None and not profile_ready(spawned is not None):
                        sleep(.25)
                        continue
                except (ConnectionError, TimeoutError):
                    sleep(.25)
                    continue
                package.assert_current()
                if listener_pid(port) != pid or process_creation(pid) != born:
                    raise ValueError('工作台已重新启动，请再打开一次。')
                if open_window:
                    windows_owner.open_workspace(port,operations)
                return pid
            sleep(.25)
    raise ValueError('等待本机工作台就绪超时。')


def main():
    with verify_execution_bundle() as package:
        if sys.argv[1:] == ['--check-bundle']:
            from importlib.metadata import version
            from nautilus_trader.live.execution_engine import LiveExecutionEngine
            from experiments.dashboard_v2.m4_runtime import verified_frontend
            print(json.dumps(dict(revision=package.revision,platform='windows-x64',sdk=version('nautilus_trader'),
                             frontend=len(verified_frontend(package.revision)),source=package.source_digest,
                             runtime=package.runtime_digest,technical=package.technical_digest)))
        elif not sys.argv[1:]:
            launch(package,normal_options(package.revision))
        elif len(sys.argv)>3 and sys.argv[1] in ('--ensure-running','--open-workspace') and sys.argv[2]=='--':
            launch(package,sys.argv[3:],open_window=sys.argv[1]=='--open-workspace')
        else:
            raise ValueError('工作台启动参数无效。')


if __name__ == '__main__':
    try:
        main()
    except (OSError,RuntimeError,ValueError,subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
