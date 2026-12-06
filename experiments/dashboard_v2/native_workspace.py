"""Attach ordinary account, strategy and MCP routes to the protected local listener."""
from hashlib import sha256
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
from uuid import UUID

from account_center.api import PREFIX as ACCOUNTS
from experiments.two_leg.api import PREFIX as TERMINAL
from monitoring.api import PREFIX as MONITOR
from monitoring.auth import Auth
from monitoring.contracts import Problem
from . import operations_api
from .access import DashboardAccess
from .operations_source import LocalExecutionRuntime
from .server import DASHBOARD_ACCESS


def installed_runtime(reader, anchor=Path('/Library/AlphaExecutionCommunity/openai-production'), *, scope=None, trade_reader=None):
    """Bind grants to this local installation, independent of frontend or worker updates."""
    try:
        info = anchor.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or anchor.resolve() != anchor:
        return None
    # A copied workspace must not transfer execution-read grants to a different Mac.
    try:
        hardware = subprocess.run(['/usr/sbin/ioreg', '-a', '-r', '-d', '1', '-c', 'IOPlatformExpertDevice'],
                                  capture_output=True, check=True, timeout=4)
        platform_id = UUID(plistlib.loads(hardware.stdout)[0]['IOPlatformUUID'])
        born = int(info.st_birthtime)
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, AttributeError,
            KeyError, IndexError, TypeError, ValueError):
        return None
    source = f'alpha-local-execution:{platform_id}:{os.getuid()}:{info.st_ino}:{born}'
    if scope is not None:
        if not isinstance(scope, str) or not re.fullmatch('[0-9a-f]{64}', scope):
            return None
        source += ':' + scope
    identity = sha256(source.encode()).hexdigest()
    return LocalExecutionRuntime(identity, reader,read_trade_history=trade_reader)


def attach_workspace(server, operations, accounts, terminal):
    server.operations = operations
    server.account_center = accounts
    server.trade_terminal = terminal
    server.windows_startup = server.windows_menu = None
    server.dashboard_access = DashboardAccess('local', server.server_port)
    authority = server.monitoring or accounts
    server.dashboard_auth = authority.auth if authority is not None else Auth(())


def serve_workspace(handler, target, verify_owner):
    """Browser requests prove local ownership in addition to session/CSRF; MCP retains its own scopes."""
    if getattr(handler.server, 'operations', None) is None:
        return False
    path = target.path
    owner_headers = handler.headers.get_all('X-Alpha-Workspace-Owner') or []
    if path.startswith(MONITOR) and owner_headers:
        dispatch = handler._monitoring
    elif path.startswith(DASHBOARD_ACCESS):
        dispatch = handler._dashboard_session
    elif path.startswith(operations_api.PREFIX):
        dispatch = handler._operations
    elif path.startswith(ACCOUNTS):
        dispatch = handler._account_center
    elif path.startswith(TERMINAL):
        dispatch = handler._trade_terminal
    else:
        return False
    try:
        handler.server.dashboard_access.check(handler, target)
        authorization = handler.headers.get_all('Authorization') or []
        agent = (path.startswith(operations_api.PREFIX) and not owner_headers and len(authorization) == 1
                 and re.fullmatch(r'Bearer alpha_ops_[0-9a-f]{64}', authorization[0]))
        if not agent and (authorization or len(owner_headers) != 1 or not re.fullmatch(r'[a-f0-9]{64}', owner_headers[0])
                          or not verify_owner('Bearer ' + owner_headers[0])):
            raise Problem('请从当前工作台的所有者入口打开。', 401)
        dispatch(target)
    except Problem as error:
        handler._json(error.status, {'error': str(error)})
    return True
