"""Current-user private execution state. Every envelope is bound to its path and purpose."""
import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from uuid import UUID

from account_center.vault import WindowsVault
from integrations.nautilus.phase2.isolation import _acl_metadata, current_user_sid
from lib.local_paths import long_io

from .production_risk import require


def checked_location(path):
    path = Path(path)
    require(path.is_absolute() and len(path.drive)==2 and path.drive[0].isascii() and path.drive[0].isalpha()
            and path.drive[1]==':' and '..' not in path.parts
            and all(part == part.rstrip(' .') and ':' not in part and not Path(part).is_reserved() for part in path.parts[1:]),
            'WINDOWS_WORKSPACE_LOCATION_UNVERIFIED')
    for item in (path, *path.parents):
        try:
            attributes = long_io(item).lstat().st_file_attributes
        except FileNotFoundError:
            continue
        require(not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, 'WINDOWS_WORKSPACE_LOCATION_UNVERIFIED')
    # Resolve legitimate NTFS short aliases only after checking the entire supplied path for redirects.
    resolved = Path(str(long_io(path).resolve(strict=False)).removeprefix('\\\\?\\'))
    require(resolved.anchor.casefold()==path.anchor.casefold(), 'WINDOWS_WORKSPACE_LOCATION_UNVERIFIED')
    return resolved


def private_path(path, sid, *, directory=False):
    path = checked_location(path)
    io_path = long_io(path)
    info = io_path.lstat()
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
            'WINDOWS_WORKSPACE_LOCATION_UNVERIFIED')
    acl = _acl_metadata(io_path)
    require(acl['owner'] == sid and (not directory or acl['protected'])
            and acl['entries'] and all(a['sid'] == sid for a in acl['entries'])
            and any(a['mask'] & 1 for a in acl['entries']), 'WINDOWS_WORKSPACE_ACL_UNVERIFIED')
    return path


def create_private_directory(path, sid):
    """Supply the protected DACL at creation so there is no inherited-access interval."""
    path = checked_location(path)
    if long_io(path).exists():
        return private_path(path, sid, directory=True)
    require(long_io(path.parent).is_dir(), 'WINDOWS_WORKSPACE_PARENT_REQUIRED')
    class Attributes(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('descriptor', ctypes.c_void_p), ('inherit', wintypes.BOOL)]
    adv = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    descriptor = ctypes.c_void_p()
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    kernel.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(Attributes)]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    require(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f'O:{sid}D:P(A;OICI;FA;;;{sid})',1,ctypes.byref(descriptor),None), 'WINDOWS_WORKSPACE_ACL_UNVERIFIED')
    try:
        attributes = Attributes(ctypes.sizeof(Attributes),descriptor,False)
        if not kernel.CreateDirectoryW(str(long_io(path)),ctypes.byref(attributes)):
            code = ctypes.get_last_error()
            if code != 183:
                raise ctypes.WinError(code)
    finally:
        kernel.LocalFree(descriptor)
    return private_path(path, sid, directory=True)


@contextmanager
def account_writer(venue, account):
    """Hold the exchange account across workspaces, processes and interactive Windows sessions."""
    name = sha256(json.dumps(['alpha-windows-spot-writer-v1',venue,account],
                             separators=(',',':')).encode()).hexdigest()
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p,wintypes.BOOL,wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE,wintypes.DWORD]
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateMutexW(None,False,'Global\\AlphaExecutionCommunity-Spot-'+name)
    require(bool(handle),'WINDOWS_ACCOUNT_WORKER_BUSY')
    try:
        require(kernel.WaitForSingleObject(handle,0) in (0,0x80),'WINDOWS_ACCOUNT_WORKER_BUSY')
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


class PrivateState:
    def __init__(self, directory, *, binding_directory=None):
        import winreg
        self.directory = checked_location(directory)
        self.binding_directory = checked_location(binding_directory or directory)
        self.sid = current_user_sid()
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,r'SOFTWARE\Microsoft\Cryptography',
                            access=winreg.KEY_READ|winreg.KEY_WOW64_64KEY) as key:
            self.machine = str(UUID(winreg.QueryValueEx(key,'MachineGuid')[0]))
        self.vault = WindowsVault()

    def directory_ready(self):
        return create_private_directory(self.directory, self.sid)

    def file(self, name):
        return private_path(self.directory / name, self.sid)

    def _binding(self, name):
        return sha256(json.dumps(['alpha-native-windows-v1',self.sid,self.machine,str(self.binding_directory).casefold(),name],
                                 ensure_ascii=True,separators=(',',':')).encode()).digest()

    def load(self, name):
        path = long_io(self.file(name))
        require(0 < path.stat().st_size <= 17000, 'WINDOWS_WORKSPACE_ENVELOPE_INVALID')
        return json.loads(self.vault.unseal(path.read_bytes(), self._binding(name)))

    def save(self, name, record, *, replace=False):
        private_path(self.directory,self.sid,directory=True)
        target = self.directory / name
        raw = json.dumps(record,ensure_ascii=True,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        boxed = self.vault.seal(raw,self._binding(name))
        with NamedTemporaryFile(dir=long_io(self.directory),prefix='.native-',delete=False) as tmp:
            path = Path(tmp.name)
            try:
                tmp.write(boxed)
                tmp.flush()
                os.fsync(tmp.fileno())
            except BaseException:
                tmp.close()
                path.unlink(missing_ok=True)
                raise
        try:
            private_path(self.directory/path.name,self.sid)
            if replace:
                self.file(name)
                os.replace(path,long_io(target))
            else:
                # MoveFileW on Windows refuses an existing destination.
                os.rename(path,long_io(target))
        finally:
            path.unlink(missing_ok=True)
