"""Windows owner launch identity for one local workspace."""

import ctypes
from ctypes import wintypes
from hashlib import sha256
import hmac
import os
from pathlib import Path
import re
from secrets import token_bytes

from account_center.vault import VaultError, WindowsVault
from lib.local_paths import long_io
from .desktop_identity import check_identity, identity
from .windows_launch_identity import ordinary_user
from .windows_manual import _bytes, _known_folder, _local, _write


def _interactive_owner():
    if not ordinary_user():
        return False
    session = wintypes.DWORD()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)) or not session.value:
        return False
    station = ctypes.WinDLL('Wtsapi32')
    state, size = ctypes.c_void_p(), wintypes.DWORD()
    if not station.WTSQuerySessionInformationW(None, session, 8, ctypes.byref(state), ctypes.byref(size)):
        return False
    try:
        return size.value == ctypes.sizeof(wintypes.DWORD) and ctypes.cast(
            state, ctypes.POINTER(wintypes.DWORD)).contents.value == 0
    finally:
        station.WTSFreeMemory(state)


def _location(directory):
    import winreg

    home = _known_folder(28)
    workspace = _local(Path(directory)) if directory is not None else home / 'AlphaExecutionCommunity' / 'Workspace'
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography',
                        access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        machine = winreg.QueryValueEx(key, 'MachineGuid')[0]
    context = sha256(b'alpha-windows-owner-v1\0' + machine.encode('ascii') + b'\0' +
                     os.path.normcase(str(workspace)).encode('utf-8')).digest()
    folder = _local(home / 'AlphaExecutionCommunity' / 'Dashboard' / 'workspace-access' / context.hex())
    return folder / 'owner.dpapi', context


def workspace_access(directory=None, *, create=False):
    if not _interactive_owner():
        raise PermissionError('请从已登录的 Windows 桌面以普通用户打开工作台。')
    path, context = _location(directory)
    vault = WindowsVault()
    if create and not os.path.lexists(long_io(path)):
        long_io(path.parent).mkdir(parents=True, exist_ok=True)
        try:
            _write(path, vault.seal(token_bytes(32), context), replace=False)
        except FileExistsError:
            pass
    token = vault.unseal(_bytes(path, 16384), context)
    if len(token) != 32:
        raise VaultError()
    return token.hex()


def verify_owner(directory, authorization):
    if not isinstance(authorization, str) or not re.fullmatch(r'Bearer [0-9a-f]{64}', authorization):
        return False
    try:
        return hmac.compare_digest(authorization[7:], workspace_access(directory))
    except (OSError, ValueError, VaultError):
        return False


def launcher_identity(directory, challenge, revision, workspace, port):
    return identity(workspace_access(directory), os.getpid(), port, revision, workspace, challenge)


def verify_listener(directory, port, pid, revision, workspace):
    from .windows_launch_identity import listener_pid, process_creation
    born = process_creation(pid)
    if not born or listener_pid(port) != pid:
        raise ValueError('当前工作台进程已变化。')
    check_identity(workspace_access(directory), pid, port, revision, workspace)
    if listener_pid(port) != pid or process_creation(pid) != born:
        raise ValueError('当前端口属于其他工作台或工作区。')


def open_workspace(port, directory=None, *, route='overview'):
    """Open only after the launcher has proven which local process owns this port."""
    if type(port) is not int or not 1 <= port <= 65535 or route != 'overview':
        raise ValueError('工作台启动位置无效。')
    access = workspace_access(directory)
    try:
        os.startfile(f'http://127.0.0.1:{port}/#access=' + access,show_cmd=1)
    except OSError:
        raise ValueError('Windows 未能打开默认浏览器。请检查 HTTP 默认应用后重试。') from None
