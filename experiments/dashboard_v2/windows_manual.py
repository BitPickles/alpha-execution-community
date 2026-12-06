"""Install and open a manual, workspace-bound Windows Start menu entry."""
from contextlib import closing, contextmanager
from dataclasses import replace
import ctypes
from ctypes import wintypes
from functools import lru_cache
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import socket
from secrets import token_hex
import stat
import subprocess
import sys
from time import monotonic, sleep

from lib.local_paths import atomic_write, long_io
from monitoring.contracts import Problem
from monitoring.process import instance_lock
from .windows_launch_identity import listener_pid, ordinary_user, process_creation
from .windows_startup import NATIVE_COMMAND, LaunchProfile, ROOT, _system_powershell, registered_workspace, require_existing_stores


KIND = 'alpha-dashboard-manual'
IDENTITY = '/api/dashboard/v1/launch-identity'
SCHEMA = 1
COMMAND = ('-X', 'utf8', '-m', 'experiments.dashboard_v2.server')
BUSY = '这个端口正由其他程序或工作区使用。请先关闭占用程序，再打开工作台。'


def _json(data):
    return json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')


def _data(profile):
    return dict(program=str(profile.program), cwd=str(profile.cwd), arguments=list(profile.arguments),
                workspace=profile.workspace, port=profile.port)


@lru_cache(maxsize=2)
def _release(package=Path(__file__).resolve().parent):
    files = [*package.glob('*.py'),*package.glob('*.ps1'),*(package/'static').rglob('*.mjs'),
             *(package/'static').glob('*.css'), package/'static'/'index.html']
    digest = sha256()
    for path in sorted(files):
        digest.update(path.relative_to(package).as_posix().encode('utf-8')+b'\0'+sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _binding(profile, release=None):
    return sha256(_json(dict(_data(profile), release=release or _release()))).hexdigest()


def _known_folder(kind):
    value = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.shell32.SHGetFolderPathW(None, kind, None, 0, value) != 0 or not value.value:
        raise OSError('Windows 用户目录不可用。')
    return _local(Path(value.value))


def _local(path):
    if not path.is_absolute() or path.drive.startswith('\\\\') or path.resolve() != path:
        raise ValueError('工作台入口需要当前用户的本地目录。')
    io_path = long_io(path)
    if io_path.resolve() != io_path:
        raise ValueError('工作台入口需要当前用户的本地目录。')
    return path


def _bytes(path, maximum=64_000):
    path = long_io(_local(path))
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
        raise ValueError('已登记的入口文件无效。')
    with path.open('rb') as file:
        data = file.read(maximum+1)
    if len(data) > maximum:
        raise ValueError('已登记的入口文件过大。')
    return data


def shortcut_hash(path):
    return sha256(_bytes(path)).hexdigest()


def _write(path, data, *, replace):
    atomic_write(long_io(_local(path)), data, replace=replace)


_MAKE_LINK = """
$ErrorActionPreference='Stop'
$p=[Console]::In.ReadToEnd() | ConvertFrom-Json
$shell=New-Object -ComObject Shell.Application
$directory=$shell.NameSpace($p.directory)
$s=$directory.ParseName($p.name).GetLink
$s.Path=$p.target
$s.Arguments=$p.arguments
$s.WorkingDirectory=$p.folder
$s.Description='Open the registered Alpha Quant workbench'
$s.ShowCommand=1
$s.Save()
$check=$directory.ParseName($p.name).GetLink
if($check.Path -ine $p.target -or $check.WorkingDirectory -ine $p.folder -or $check.Arguments -cne $p.arguments -or $check.ShowCommand -ne 1){throw 'shortcut verification failed'}
"""


def _shortcut(manifest,profile):
    options = NATIVE_COMMAND[:2] if profile.arguments[:4] == NATIVE_COMMAND else ('-X', 'utf8')
    args = subprocess.list2cmdline([*options,'-m','experiments.dashboard_v2.windows_opening',str(manifest),
                                   profile.workspace,str(profile.port)])
    temp = manifest.parent / (token_hex(12)+'.lnk')
    # Explorer edits this private empty link using Unicode for both the file and its properties.
    temp.touch(exist_ok=False)
    try:
        data = dict(directory=str(temp.parent), name=temp.name, target=str(profile.program), arguments=args, folder=str(profile.cwd))
        subprocess.run([str(_system_powershell()),'-NoProfile','-NonInteractive','-Command',_MAKE_LINK], input=_json(data), check=True,
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=8,creationflags=subprocess.CREATE_NO_WINDOW)
        return _bytes(temp)
    finally:
        temp.unlink(missing_ok=True)


def _update_owned_link(path,expected,material):
    # An exclusive handle pins the exact file verified here. A concurrent rename or a foreign
    # replacement cannot turn the verification of our old link into an overwrite of another one.
    import msvcrt
    kernel = ctypes.windll.kernel32
    kernel.CreateFileW.restype = wintypes.HANDLE
    handle = kernel.CreateFileW(str(_local(path)),0xC0000000,0,None,3,0x00200000,None)
    if handle == wintypes.HANDLE(-1).value:
        raise OSError('Windows 正在使用该开始菜单入口。')
    with os.fdopen(msvcrt.open_osfhandle(handle,os.O_RDWR|os.O_BINARY),'r+b') as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or sha256(file.read(64_001)).hexdigest() != expected):
            raise Problem('开始菜单入口已变化，已保留现有文件。',409)
        file.seek(0)
        file.write(material)
        file.truncate()
        file.flush()
        os.fsync(file.fileno())


def _record(path):
    record = json.loads(_bytes(path))
    if not isinstance(record,dict) or record.get('kind') != KIND or record.get('schema') != SCHEMA:
        raise ValueError('已登记的入口配置无效。')
    args = record.get('arguments')
    if (not isinstance(args,list) or not all(isinstance(x,str) and '\0' not in x for x in args)
            or tuple(args[:4]) not in (COMMAND, NATIVE_COMMAND) or len(args) < 11 or args[4:6] != ['--dashboard-access','local']
            or args[6:8] != ['--port',str(record.get('port'))] or args[8] != '--operations-dir'
            or args[10] != '--windows-background' or type(record.get('port')) is not int or not 1 <= record['port'] <= 65535
            or not re.fullmatch('[0-9a-f]{24}',str(record.get('workspace')))
            or not re.fullmatch('[0-9a-f]{64}',str(record.get('linkHash')))):
        raise ValueError('已登记的工作区或启动端口无效。')
    profile = LaunchProfile(_local(Path(record['program'])), _local(Path(record['cwd'])), tuple(args),
                            record['workspace'],record['port'])
    release = record.get('release')
    _local(Path(args[9]))
    if (profile.program.name.lower() != 'pythonw.exe' or not isinstance(release,str) or not re.fullmatch('[0-9a-f]{64}',release)
            or record.get('binding') != _binding(profile,release)):
        raise ValueError('工作台的安装位置或数据目录已更改。')
    return record, profile


class StartMenu:
    def __init__(self, profile, *, home=None, programs=None, release=None):
        self.profile = profile
        self.release = release
        key = str(profile.port)+'-'+profile.workspace
        self.directory = _local(Path(home) if home is not None else _known_folder(28)) / 'AlphaExecutionCommunity' / 'StartMenu' / key
        programs = _local(Path(programs) if programs is not None else _known_folder(2))
        self.name = 'Alpha Quant 工作台' + ('' if profile.port == 8913 else ' ('+str(profile.port)+')')
        self.link = programs / (self.name+'.lnk')
        self.manifest = self.directory / 'profile.json'

    def _state(self):
        if not self.manifest.exists():
            return ('CONFLICT' if self.link.exists() else 'ABSENT'), None
        try:
            record, previous = _record(self.manifest)
            if previous.workspace != self.profile.workspace or previous.port != self.profile.port:
                return 'CONFLICT', None
            if not self.link.exists():
                return 'ABSENT', record
            actual = shortcut_hash(self.link)
            if actual == record.get('previousLinkHash'):
                return 'UPDATE',dict(record, linkHash=actual)
            if record['linkHash'] != actual:
                return 'CONFLICT', None
            return ('INSTALLED' if record['binding'] == _binding(self.profile, self.release) else 'UPDATE'), record
        except (OSError, KeyError, TypeError, ValueError):
            return 'CONFLICT', None

    def read(self):
        return dict(state=self._state()[0], name=self.name, location='开始菜单')

    def _save(self, digest, previous=None):
        profile = self.profile
        release = self.release or _release()
        record = dict(kind=KIND,schema=SCHEMA,linkHash=digest,release=release,binding=_binding(profile,release),**_data(profile))
        if previous and previous != digest:
            record['previousLinkHash'] = previous
        _write(self.manifest,_json(record),replace=self.manifest.exists())

    def install(self):
        if not ordinary_user():
            raise Problem('请以当前 Windows 用户的普通权限添加工作台入口。',403)
        _local(self.directory).mkdir(parents=True,exist_ok=True)
        try:
            with instance_lock(self.directory/'registration.lock'):
                state, record = self._state()
                if state == 'CONFLICT':
                    raise Problem('同名开始菜单入口或配置属于其他工作台。已保留原入口。',409)
                if state == 'UPDATE' and 'previousLinkHash' not in record and (
                        record['program'],record['cwd']) == (str(self.profile.program),str(self.profile.cwd)):
                    self._save(record['linkHash'])
                elif state == 'UPDATE':
                    material = _shortcut(self.manifest,self.profile)
                    digest = sha256(material).hexdigest()
                    self._save(digest,record['linkHash'])
                    _update_owned_link(self.link,record['linkHash'],material)
                    self._save(digest)
                elif state == 'ABSENT':
                    _local(self.link.parent).mkdir(parents=True,exist_ok=True)
                    material = _shortcut(self.manifest,self.profile)
                    self._save(sha256(material).hexdigest())
                    try:
                        _write(self.link,material,replace=False)
                    except FileExistsError as error:
                        raise Problem('同名开始菜单入口已存在。已保留原入口。',409) from error
        except Problem:
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise Problem('无法保存当前用户的开始菜单入口，请重新读取。',503) from error
        return self.read()

    def refresh_installed(self):
        if self._state()[0] == 'UPDATE':
            self.install()


def _identity(profile,pid,release=None):
    return dict(kind=KIND,schema=SCHEMA,binding=_binding(profile,release),pid=pid)


@contextmanager
def running_workbench(server):
    if not ordinary_user():
        yield
        return
    instance = server.operations.instance_file
    try:
        profile = server.windows_startup.profile
        identity = _identity(profile,os.getpid())
        created = process_creation(os.getpid())
        instance.truncate(1)
        instance.write(_json(dict(identity,created=created)))
        instance.flush()
        server.windows_identity = identity
        server.windows_menu = StartMenu(profile)
        server.windows_menu.refresh_installed()
    except (OSError, ValueError, Problem):
        # A missing/blocked Start menu must not stop an otherwise valid Dashboard.
        pass
    try:
        yield
    finally:
        instance.truncate(1)
        instance.flush()


def _probe(profile, *, starting=False, release=None):
    pid = listener_pid(profile.port)
    if not pid:
        return 'EMPTY'
    expected = _identity(profile,pid,release)
    path = _local(Path(profile.arguments[9])/'operations.lock')
    try:
        with path.open('rb') as lock:
            lock.seek(1)  # byte zero is exclusively held by the normal operations runtime
            marker = json.loads(lock.read(1025))
        matches = marker == dict(expected,created=process_creation(pid))
    except (OSError, ValueError):
        matches = False
    if not matches:
        if starting:
            return 'STARTING'
        raise ValueError(BUSY)
    try:
        with closing(HTTPConnection('127.0.0.1',profile.port,timeout=1.5)) as client:
            client.request('GET',IDENTITY)
            response = client.getresponse()
            if response.status != 200:
                raise ValueError(BUSY)
            identity = json.loads(response.read(1025))
    except (TimeoutError,ConnectionRefusedError):
        return 'STARTING'
    except (OSError, ValueError, HTTPException) as error:
        raise ValueError(BUSY) from error
    if listener_pid(profile.port) != pid or identity != expected:
        raise ValueError(BUSY)
    return 'READY'


def _check_release(record):
    if record['release'] != _release():
        raise ValueError('工作台版本已变化，请从新安装的位置启动一次以更新入口。')


def _check_registration(manifest, record, profile):
    menu = StartMenu(profile)
    if (menu.manifest != manifest or _record(manifest) != (record, profile)
            or shortcut_hash(menu.link) != record['linkHash']):
        raise ValueError('已登记的开始菜单入口发生变化，请重新打开。')


def _open_running_current(profile, configuration, manifest, record):
    from account_center.vault import VaultError
    from . import windows_owner
    from scripts.launch_workspace_windows import workspace_identity
    from scripts.windows_workspace_release import process_image

    python = ROOT / 'workspace-operator/runtime/python.exe'
    images = (python, python.with_name('pythonw.exe'))
    if (not sys.flags.isolated or not sys.dont_write_bytecode or profile.program != images[1]
            or configuration.revision != ROOT.name or not re.fullmatch('[a-f0-9]{40}', ROOT.name)):
        return False

    try:
        pid = listener_pid(profile.port)
        if pid is None or process_image(os.getpid()) not in images:
            return False
        born = process_creation(pid)
        image = process_image(pid)
        # The running host bound its own sealed frontend digest to this profile at startup.
        if image not in images or _probe(profile, release=record['release']) != 'READY':
            return False
        directory, fingerprint = workspace_identity(configuration)
        windows_owner.verify_listener(directory, profile.port, pid, configuration.revision, fingerprint)
        _check_registration(manifest, record, profile)
        if listener_pid(profile.port) != pid or process_creation(pid) != born or process_image(pid) != image:
            return False
    except (OSError, ValueError, HTTPException, VaultError):
        return False
    windows_owner.open_workspace(profile.port, directory)
    return True


def _open_running_predecessor(package, profile, configuration, manifest, record, *, on_status=None):
    """An updated shortcut can open the current owner without starting or stopping any service."""
    from . import windows_owner
    from scripts.launch_workspace_windows import workspace_identity
    from scripts.windows_workspace_release import process_image, verify_execution_bundle
    pid = listener_pid(profile.port)
    if not pid:
        return False
    born = process_creation(pid)
    image = process_image(pid)
    if image in (package.python,package.python.with_name('pythonw.exe')):
        return False
    if image.name.lower()!='pythonw.exe' or len(image.parents)<3:
        raise ValueError(BUSY)
    from experiments.openai_arbitrage.windows_upgrade_scope import PREVIOUS_BUILDS, accepts_previous_build
    old_root = image.parents[2]
    if (not any(b['revision']==old_root.name for b in PREVIOUS_BUILDS) or old_root.parent!=package.root.parent
            or image!=old_root/'workspace-operator/runtime/pythonw.exe'):
        raise ValueError(BUSY)
    if on_status is not None:
        from .version import DASHBOARD_VERSION
        on_status(f'已安装 v{DASHBOARD_VERSION}。正在核对仍在运行的旧版后台，以便打开当前工作台。下次启动后台时将使用新版。')
    with verify_execution_bundle(old_root,expected_revision=old_root.name,running_predecessor=True) as old:
        identity = dict(revision=old.revision,source=old.source_digest,runtime=old.runtime_digest,technical=old.technical_digest)
        if not accepts_previous_build(identity,package):
            raise ValueError(BUSY)
        args = list(profile.arguments)
        args[args.index('--revision')+1] = old.revision
        prior = replace(profile,cwd=old.root,program=image,arguments=tuple(args))
        if _probe(prior,release=_release(old.root/'experiments/dashboard_v2'))!='READY':
            raise ValueError(BUSY)
        directory, fingerprint = workspace_identity(configuration)
        windows_owner.verify_listener(directory,profile.port,pid,old.revision,fingerprint)
        package.assert_current()
        old.assert_current()
        _check_registration(manifest, record, profile)
        if listener_pid(profile.port)!=pid or process_creation(pid)!=born or process_image(pid)!=image:
            raise ValueError(BUSY)
        windows_owner.open_workspace(profile.port,directory)
        return True


def open_dashboard(manifest, *, workspace=None, port=None, open_url=None, on_status=None):
    if not ordinary_user():
        raise ValueError('请使用当前 Windows 用户的普通权限打开工作台。')
    manifest = _local(Path(manifest))
    name = re.fullmatch(r'([1-9]\d{0,4})-([0-9a-f]{24})',manifest.parent.name)
    if not name or manifest.name != 'profile.json' or (workspace is not None and workspace != name[2]) or (
            port is not None and str(port) != name[1]):
        raise ValueError('该开始菜单入口的工作区或端口已更改。')
    record, profile = _record(manifest)
    if profile.workspace != name[2] or str(profile.port) != name[1]:
        raise ValueError('该入口与保存的工作区或端口不一致。')
    if profile.cwd != ROOT or profile.program != Path(sys.executable).absolute().with_name('pythonw.exe') or not profile.program.is_file():
        raise ValueError('已登记的安装位置发生变化，请从当前版本重新打开工作台。')
    native = profile.arguments[:4] == NATIVE_COMMAND
    if native:
        from scripts.launch_workspace_windows import _configuration
        configuration = _configuration(profile.arguments[4:])
    else:
        from .server import argument_parser
        try:
            configuration = argument_parser().parse_args(profile.arguments[4:])
        except SystemExit:
            raise ValueError('已登记的工作台启动参数无效。') from None
    require_existing_stores(configuration)
    if (configuration.port != profile.port or not configuration.windows_background
            or registered_workspace(configuration) != profile.workspace):
        raise ValueError('已登记的数据目录与该开始菜单入口不匹配。')
    if native:
        from scripts.launch_workspace_windows import _opening, launch
        from scripts.windows_workspace_release import process_image, verify_execution_bundle
        # Concurrent shortcut clicks wait here, so the next click can reuse the verified new service.
        with _opening(profile.port):
            if _open_running_current(profile, configuration, manifest, record):
                return 'OPENED'
            _check_release(record)
            _check_registration(manifest, record, profile)
            with verify_execution_bundle(ROOT,expected_revision=configuration.revision) as package:
                if (not sys.flags.isolated or not sys.dont_write_bytecode
                        or process_image(os.getpid()) not in (package.python,package.python.with_name('pythonw.exe'))):
                    raise ValueError('请从完整发行包登记的开始菜单入口打开工作台。')
                if _open_running_predecessor(package,profile,configuration,manifest,record,on_status=on_status):
                    return 'OPENED'
                def profile_ready(starting):
                    _check_registration(manifest, record, profile)
                    return _probe(profile,starting=starting) == 'READY'
                launch(package,profile.arguments[4:],profile_ready=profile_ready)
        return 'OPENED'
    _check_release(record)
    deadline = monotonic()+22
    # Concurrent Start menu clicks share one cold start. The service has its own independent data locks.
    guard = instance_lock(manifest.parent/'opening.lock')
    while True:
        try:
            guard.__enter__()
            break
        except ValueError:
            if monotonic() >= deadline:
                raise ValueError('另一窗口仍在启动工作台，请稍后再试。') from None
            sleep(.1)
            guard = instance_lock(manifest.parent/'opening.lock')
    child = None
    try:
        if _record(manifest) != (record,profile):
            raise ValueError('该开始菜单入口在等待时已更改。')
        while True:
            status = _probe(profile,starting=child is not None)
            if status == 'READY':
                break
            if status == 'EMPTY' and child is None:
                with socket.socket() as vacant:
                    vacant.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
                    vacant.bind(('127.0.0.1',profile.port))
                child = subprocess.Popen([str(profile.program),*profile.arguments],cwd=profile.cwd,
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
            elif child is not None and child.poll() is not None:
                raise ValueError('工作台启动失败。请核对已登记的安装位置及原有数据目录。')
            if monotonic() >= deadline:
                raise ValueError('工作台尚未就绪，请稍后再次打开。')
            sleep(.2)
        url = 'http://127.0.0.1:'+str(profile.port)+'/#overview'
        (open_url if open_url is not None else os.startfile)(url)
        return 'OPENED'
    finally:
        guard.__exit__(None,None,None)


if __name__ == '__main__':
    from .windows_opening import main
    raise SystemExit(main())
