"""Current-user Windows startup for the running local Dashboard."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock

from monitoring.contracts import Problem, fields
from .agent_access import AgentConnections
from .operations_api import runtime_storage


ROOT = Path(__file__).resolve().parents[2]
NATIVE_SCRIPT = Path(__file__).with_name('windows_startup.ps1')
RETRY_MINUTES = 1
RETRIES = 10
NATIVE_COMMAND = ('-I', '-B', '-m', 'experiments.dashboard_v2.m4_runtime')


@dataclass(frozen=True)
class LaunchProfile:
    program: Path
    cwd: Path
    arguments: tuple
    workspace: str
    port: int

    @classmethod
    def from_running(cls, server, args):
        if (server.dashboard_access.mode != 'local' or server.server_address[0] != '127.0.0.1'
                or server.operations is None):
            raise ValueError('只允许当前可信本机工作台设置后台启动。')
        # These directories come from the actual opened stores, including CLI defaults.
        directory = server.operations.workspace.platform.directory.resolve(strict=True)
        expected_directory, audience = runtime_storage(args)
        connections = server.operations.connections.path.resolve(strict=True)
        if (directory != expected_directory.resolve(strict=True) or not connections.is_file()
                or connections != AgentConnections.database_path(directory, audience).resolve(strict=True)):
            raise ValueError('当前授权和配对数据与启动配置不一致。')
        store_dirs = {'operations': directory, 'connections': connections}
        port = server.server_port
        host = getattr(server, 'workbench_platform', None)
        command = NATIVE_COMMAND if host is not None else ('-X', 'utf8', '-m', 'experiments.dashboard_v2.server')
        argv = [*command, '--dashboard-access', 'local', '--port', str(port),
                '--operations-dir', str(directory), '--windows-background']
        if host is not None:
            argv.extend(['--revision', host.package.revision])
        for prefix, runtime, mode, actual in (
            ('monitor', server.monitoring, args.monitor_mode,
             server.monitoring.directory if server.monitoring is not None else None),
            ('trade-terminal', server.trade_terminal, args.trade_terminal_mode,
             server.trade_terminal.plans.directory if server.trade_terminal is not None else None),
            ('account-center', server.account_center, args.account_center_mode,
             server.account_center.store.path.parent if server.account_center is not None else None),
        ):
            if runtime is None and mode is None:
                continue
            active = Path(actual).resolve(strict=True) if actual is not None else None
            if not active or not active.is_dir() or active.name.lower() != mode:
                raise ValueError('后台目录与当前打开的数据来源不一致。')
            if prefix == 'trade-terminal' and mode != 'simulation':
                raise ValueError('当前后台启动仅支持本机模拟交易终端。')
            argv.extend([f'--{prefix}-mode', mode, f'--{prefix}-dir', str(active.parent)])
            store_dirs[prefix] = active
        if args.operations_m4_status_file:
            # The old filename only identifies its workspace. Never resolve or reach that location.
            argv.extend(['--operations-m4-status-file', os.path.abspath(args.operations_m4_status_file)])
        if args.demo_quote_port:
            argv.extend(['--demo-quote-port', str(args.demo_quote_port)])
        if server.monitoring is not None:
            argv.extend(['--monitor-scan-seconds', str(args.monitor_scan_seconds), '--monitor-agent-id', args.monitor_agent_id])
            for grant in args.monitor_agent_grant:
                argv.extend(['--monitor-agent-grant', grant])
            for flag in ('deliver', 'quant_events', 'bark_p1'):
                if getattr(args, 'monitor_' + flag):
                    argv.append('--monitor-' + flag.replace('_', '-'))
            if args.monitor_watch_url:
                argv.extend(['--monitor-watch-url', args.monitor_watch_url])
        interpreter = Path(sys.executable).absolute()
        windowless = interpreter.with_name('pythonw.exe')
        if interpreter.name.lower() not in ('python.exe', 'pythonw.exe') or not windowless.is_file():
            raise ValueError('当前 Python 环境缺少 Windows 后台运行入口 pythonw.exe。')
        return cls(windowless, ROOT, tuple(argv), workspace_id(store_dirs), port)

    def native_input(self):
        return dict(program=str(self.program), cwd=str(self.cwd), arguments=subprocess.list2cmdline(self.arguments),
                    workspace=self.workspace, port=self.port, retryMinutes=RETRY_MINUTES, retries=RETRIES)


def workspace_id(stores):
    identity = json.dumps({name: os.path.normcase(str(path)) for name, path in stores.items()}, sort_keys=True)
    return sha256(identity.encode('ascii')).hexdigest()[:24]


def registered_workspace(args):
    directory,audience = runtime_storage(args)
    stores = {'operations': directory.resolve(strict=True),
              'connections': AgentConnections.database_path(directory,audience).resolve(strict=True)}
    for prefix,mode,base in (('monitor',args.monitor_mode,args.monitor_dir),
                             ('trade-terminal',args.trade_terminal_mode,args.trade_terminal_dir),
                             ('account-center',args.account_center_mode,args.account_center_dir)):
        if mode:
            stores[prefix] = (base / mode).resolve(strict=True)
    return workspace_id(stores)


def require_existing_stores(args):
    """A relocated or missing ledger must never silently reopen as an empty workspace."""
    if args.dashboard_access != 'local' or args.operations_dir is None:
        raise ValueError('后台启动缺少原本机工作区。')
    directory, audience = runtime_storage(args)
    files = [directory / 'platform.sqlite3', directory / 'receipt-tape.sqlite3',
             AgentConnections.database_path(directory, audience)]
    if args.monitor_mode:
        files.append(args.monitor_dir / args.monitor_mode / 'monitoring.sqlite3')
    if args.trade_terminal_mode:
        files.append(args.trade_terminal_dir / 'simulation' / 'terminal.sqlite3')
    if args.account_center_mode:
        if args.account_center_dir is None:
            raise ValueError('后台启动缺少原账户数据目录。')
        files.append(args.account_center_dir / args.account_center_mode / 'account-center.sqlite3')
    if any(not path.is_file() or path.stat().st_size == 0 for path in files):
        raise ValueError('已登记的工作台数据缺失，无法继续后台启动。')


def _system_powershell():
    import ctypes
    buf = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
    if not 0 < length < len(buf):
        raise OSError('Windows 系统目录不可用')
    return Path(buf.value) / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'


def _native(action, profile):
    # The command is shipped product code. User-controlled data never becomes
    # PowerShell source, and the scheduler action runs Python directly.
    result = subprocess.run([str(_system_powershell()), '-NoProfile', '-NonInteractive', '-Command',
                             NATIVE_SCRIPT.read_text(encoding='utf-8')], shell=False, check=False, timeout=9,
                            input=json.dumps(dict(operation=action, **profile.native_input())).encode('ascii'),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or len(result.stdout) > 8192:
        raise OSError('Windows 计划任务服务暂不可用')
    response = json.loads(result.stdout.decode('utf-8-sig'))
    if response.get('error') == 'DENIED':
        raise Problem('Windows 拒绝当前用户管理此计划任务，请检查本机任务计划程序权限。', 403)
    if response.get('error'):
        raise Problem('Windows 计划任务服务暂不可用，请重新读取。', 503)
    if response.get('state') not in ('ABSENT', 'ENABLED', 'DISABLED', 'CHANGED', 'CONFLICT', 'PORT_RESERVED', 'VALIDATED'):
        raise ValueError('Windows 计划任务状态无效')
    return response


class WindowsStartup:
    def __init__(self, profile=None, *, native=_native, reason=None):
        self.profile = profile
        self.native = native
        self.reason = reason or '请从 Windows 本机工作台启动后设置后台运行。'
        self.lock = Lock()

    @classmethod
    def for_server(cls, server, args):
        if os.name != 'nt':
            return cls(reason='登录后后台启动适用于 Windows。')
        try:
            return cls(LaunchProfile.from_running(server, args))
        except (ValueError, OSError) as error:
            return cls(reason=str(error) if isinstance(error, ValueError) else '当前运行目录无法核对。')

    def _state(self, action):
        if self.profile is None:
            return dict(supported=False, state='UNAVAILABLE', enabled=None, reason=self.reason)
        try:
            result = self.native(action, self.profile)
        except Problem:
            raise
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise Problem('无法核对 Windows 计划任务，请重新读取。', 503) from error
        state = result['state']
        if action != 'read' and state == 'CONFLICT':
            raise Problem('同名计划任务属于其他配置，已保留原任务。', 409)
        if action == 'enable' and state == 'PORT_RESERVED':
            raise Problem('另一个工作区已登记这个登录启动端口。', 409)
        if action == 'enable' and state != 'ENABLED' or action == 'disable' and state != 'ABSENT':
            raise Problem('Windows 返回的配置与请求不同，请重新核对状态。', 409)
        return dict(supported=True, state=state, enabled=result.get('enabled'), schedulerState=result.get('schedulerState'),
                    lastRunAt=result.get('lastRunAt'), lastExitCode=result.get('lastExitCode'),
                    port=self.profile.port, retryMinutes=RETRY_MINUTES, retries=RETRIES)

    def read(self):
        with self.lock:
            return self._state('read')

    def configure(self, body):
        fields(body, ('enabled',))
        if type(body['enabled']) is not bool:
            raise Problem('后台启动设置只接受开启或关闭。')
        if self.profile is None:
            raise Problem(self.reason, 409)
        with self.lock:
            return self._state('enable' if body['enabled'] else 'disable')
