"""Validate a portable Windows build and retain read-only OS handles for the executing service."""
import ctypes
from ctypes import wintypes
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
from threading import RLock
from types import ModuleType

from scripts.windows_runtime_inputs import CURL_LICENSE_SHA, CURL_SHA, NODE_SHA, NODE_DEPENDENCIES_SHA, RUNTIME_SHA, encoded, file_hash, long_io, relative_name
from scripts.install_openai_observer_m4 import SIGNER_FILES


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = 'WINDOWS-MANIFEST.json'
ENTRY = '打开工作台.cmd'
MIN_CAPTURE_COUNTS = {'test_production_service':55, 'test_workspace_strategy':11, 'test_windows_signed_transport':1,
                      'test_windows_workspace':16, 'tests.dashboard_v2.test_windows_first_live_http':3,
                      'test_windows_upgrade_scope.PreviousReleaseTests':10,
                      'test_workspace_lease_recovery.WorkspaceLeaseRecoveryTests':9,
                      'test_windows_workspaces.PortfolioTests':1,'test_paired_native_sizing.NativeSizingTests':9,
                      'test_paired_order_observation.PairedOrderObservationTests':3,
                      'tests.dashboard_v2.test_trade_denial_delivery':1,
                      'tests.dashboard_v2.test_trade_history_portfolio':5,
                      'test_workspace_capital_retry.WorkspaceCapitalRetryTests':3,
                      'test_windows_remainder.RemainderRecoveryTests':8,
                      'test_workspace_capital_retry.NativeCapitalEvidenceTests.test_offline_service_preserves_denied_receipts_and_rejects_another_strategy':1}
CAPTURES = tuple(MIN_CAPTURE_COUNTS)
# These six existing scenarios explicitly require the macOS root authority or its POSIX ledger.
# Their Windows replacements use NTFS, current-user DPAPI, the Windows transport and a new native ledger.
MAC_AUTHORITY_CAPTURES = (
    'test_account_observer_recovers_transient_read_without_clearing_durable_halt',
    'test_dashboard_equity_excludes_account_cash_outside_budget_and_needs_fresh_evidence',
    'test_dashboard_reads_native_fills_without_mutating_orders_or_exposing_account_ids',
    'test_expired_write_grant_and_restarted_worker_cannot_dispatch',
    'test_opportunity_window_deduplicates_repeated_books_and_survives_restart',
    'test_production_activation_cannot_be_claimed_again_after_restart',
)
_SEAL = object()


class ReleaseFileMismatch(ValueError):
    def __init__(self, name):
        self.name = name
        super().__init__('工作台发行文件校验失败：' + name)


class ReleaseChanged(ValueError):
    """A change notification invalidated the held release snapshot."""


def workspace_fingerprint(roots):
    if set(roots) != {'monitor', 'terminal', 'accounts', 'operations'}:
        raise ValueError('工作区来源不完整。')
    normalized = {}
    for kind, value in roots.items():
        if not value or not Path(value).is_absolute() or str(value).startswith(('\\\\', '//')):
            raise ValueError('工作区须使用本机绝对路径。')
        normalized[kind] = os.path.normcase(str(Path(value).resolve()))
    return sha256(encoded(normalized)).hexdigest()


def git_object(kind, data):
    return sha1(kind + b' ' + str(len(data)).encode('ascii') + b'\0' + data).digest()


def git_tree(entries):
    """Reproduce Git's directory sort and tree framing from path, mode and raw blob ID."""
    tree = {}
    for name, (mode, blob) in entries.items():
        parent = tree
        parts = relative_name(name).split('/')
        for part in parts[:-1]:
            parent = parent.setdefault(part, {})
        if parts[-1] in parent or mode not in ('100644', '100755') or len(blob) != 20:
            raise ValueError('发布源码的 Git 文件模式无效。')
        parent[parts[-1]] = (mode, blob)

    def digest(node):
        raw = bytearray()
        for name, item in sorted(node.items(), key=lambda pair: (pair[0] + ('/' if isinstance(pair[1], dict) else '')).encode('utf8')):
            mode, oid = ('40000', digest(item)) if isinstance(item, dict) else item
            raw.extend(mode.encode('ascii') + b' ' + name.encode('utf8') + b'\0' + oid)
        return git_object(b'tree', raw)
    return digest(tree).hex()


def process_image(pid):
    import ctypes.wintypes as wt
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD))
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise OSError('无法核对工作台进程。')
    try:
        buf, count = ctypes.create_unicode_buffer(32768), wt.DWORD(32768)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(count)):
            raise OSError('无法核对工作台进程。')
        return Path(buf.value).resolve(strict=True)
    finally:
        kernel.CloseHandle(handle)


def _ordinary(path, directory):
    s = path.lstat()
    if (s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or
            (not stat.S_ISDIR(s.st_mode) if directory else not stat.S_ISREG(s.st_mode) or s.st_nlink != 1)):
        raise ValueError('安装目录包含链接或异常文件。')


def _release_directory(root):
    if not root.is_absolute() or not root.drive or str(root).startswith('\\\\') or root != root.resolve(strict=True):
        raise ValueError('请从已解压的本机发行目录打开。')
    for directory in (root, *root.parents):
        _ordinary(directory, True)


class _FileInformation(ctypes.Structure):
    _fields_ = [('attributes', wintypes.DWORD), ('creation', wintypes.FILETIME), ('access', wintypes.FILETIME),
                ('write', wintypes.FILETIME), ('volume', wintypes.DWORD), ('size_high', wintypes.DWORD),
                ('size_low', wintypes.DWORD), ('links', wintypes.DWORD), ('index_high', wintypes.DWORD),
                ('index_low', wintypes.DWORD)]


class _ReadLocks:
    """Exclude writes/deletes and detect new files, renames and permission changes under the release."""
    def __init__(self, root):
        k = self.k = ctypes.WinDLL('kernel32', use_last_error=True)
        k.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        k.CreateFileW.restype = wintypes.HANDLE
        k.GetFileType.argtypes = (wintypes.HANDLE,)
        k.GetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.POINTER(_FileInformation))
        k.FindFirstChangeNotificationW.argtypes = (wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD)
        k.FindFirstChangeNotificationW.restype = wintypes.HANDLE
        k.FindCloseChangeNotification.argtypes = (wintypes.HANDLE,)
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        self.invalid = ctypes.c_void_p(-1).value
        self.handles = []
        self.watch = k.FindFirstChangeNotificationW(str(root), True, 0x11F)
        if self.watch in (None, self.invalid):
            raise OSError('不能持续核对 Windows 安装目录。')

    def lock(self, path, directory):
        flags = 0x00200000 | (0x02000000 if directory else 0)
        handle = self.k.CreateFileW(str(path), 0x80000000, 1, None, 3, flags, None)
        if handle in (None, self.invalid):
            raise OSError('安装文件正在被其他程序更改或无法锁定。')
        self.handles.append(handle)
        info = _FileInformation()
        if not self.k.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (self.k.GetFileType(handle) != 1 or info.attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DEVICE)
                or bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory or not directory and info.links != 1):
            raise ValueError('安装目录包含链接或异常文件。')

    def check(self):
        if self.watch is None or self.k.WaitForSingleObject(self.watch, 0) != 258:
            raise ReleaseChanged('已运行的工作台发行文件发生变化，请重新解压并打开。')

    def close(self):
        if self.watch is not None:
            self.k.FindCloseChangeNotification(self.watch)
            self.watch = None
        for handle in self.handles:
            self.k.CloseHandle(handle)
        self.handles.clear()


def _inventory(root, locks):
    def scan(relative):
        folders, files = [], []
        prefix = relative + '/' if relative else ''
        with os.scandir(root / relative) as entries:
            for entry in entries:
                directory = entry.is_dir(follow_symlinks=False)
                locks.lock(entry.path, directory)
                name = prefix + entry.name
                if directory:
                    folders.append(name)
                else:
                    files.append(relative_name(name))
        return folders, files

    locks.lock(root, True)
    names, level = set(), ['']
    # A directory is locked and type-checked before its children are enumerated.
    # All workers finish before handles can be released, including on a failed check.
    with ThreadPoolExecutor(max_workers=16) as pool:
        while level:
            children = []
            for folders, files in pool.map(scan, level):
                children.extend(folders)
                names.update(files)
            level = children
    return names


def _mapping(raw):
    result = json.loads(raw)
    if (not isinstance(result, dict) or not result or encoded(result) != raw or
            not all(relative_name(k) == k and isinstance(v, str) and re.fullmatch('[a-f0-9]{64}', v) for k, v in result.items()) or
            len({k.casefold() for k in result}) != len(result)):
        raise ValueError('发行文件清单无效。')
    return result


def _source_hashes(path):
    with path.open('rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        content, blob = sha256(), sha1(f'blob {size}\0'.encode('ascii'))
        for block in iter(lambda: stream.read(256 * 1024), b''):
            content.update(block)
            blob.update(block)
        return content.hexdigest(), blob.digest()


def _validate(root, revision, names, *, running_predecessor=False):
    raw = (root / MANIFEST).read_bytes()
    files = _mapping(raw)
    launcher = (root / ENTRY).read_bytes()
    from scripts.stage_windows_workspace_release import release_entry
    if launcher != release_entry(sha256(raw).hexdigest(), files.get('scripts/windows_verify_release.ps1','')) or names != set(files) | {ENTRY, MANIFEST}:
        raise ValueError('工作台文件与发布清单不符。')
    git_ids = {}
    for name, digest in files.items():
        if 'workspace-operator/source/' + name in files:
            actual, git_ids[name] = _source_hashes(root / name)
        else:
            actual = file_hash(root / name)
        if actual != digest:
            raise ReleaseFileMismatch(name)
    op = root / 'workspace-operator'
    stage = json.loads((op / 'stage.json').read_bytes())
    source, runtime = (op / 'source/SOURCE-MANIFEST.json').read_bytes(), (op / 'RUNTIME-MANIFEST.json').read_bytes()
    source_sha = sha256(source).hexdigest()
    if (stage != dict(mode='PROTECTED_PREFLIGHT_ONLY', source=source_sha, runtime=RUNTIME_SHA, revision=revision) or
            sha256(runtime).hexdigest() != RUNTIME_SHA or files.get('runtime-tools/bin/curl.exe') != CURL_SHA or
            files.get('runtime-tools/bin/node.exe') != NODE_SHA or files.get('runtime-tools/CURL-LICENSE') != CURL_LICENSE_SHA):
        raise ValueError('Windows 原生组件与已核验的发布版本不匹配。')
    sources, sdk = _mapping(source), _mapping(runtime)
    def under(prefix):
        return {k.removeprefix(prefix): v for k, v in files.items() if k.startswith(prefix)}
    if (under('workspace-operator/runtime/') != sdk or
            under('workspace-operator/source/') != dict(sources, **{'SOURCE-MANIFEST.json':source_sha})):
        raise ValueError('原生组件的文件集合有改变。')
    for name, digest in SIGNER_FILES.items():
        if sources.get('sealed_legacy/' + name) != digest:
            raise ValueError('交易所签名组件不匹配。')
    modes = json.loads((op / 'git-modes.json').read_bytes())
    if set(modes) != set(sources) - {'sealed_legacy/' + name for name in SIGNER_FILES}:
        raise ValueError('发布源码清单与提交不符。')
    dependencies = {k:v for k,v in files.items() if k.startswith(('integrations/operations-mcp/node_modules/',
                                                                   'monitoring/feed/node_modules/'))}
    metadata = {'workspace-operator/' + k for k in ('stage.json','git-modes.json','git-commit','technical.json',
                                                    'RUNTIME-MANIFEST.json')}
    extras = {'.m4-dashboard-release.json','runtime-tools/bin/curl.exe','runtime-tools/bin/node.exe',
              'runtime-tools/NODE-LICENSE','runtime-tools/CURL-LICENSE'}
    dependency_hash = sha256(encoded(dependencies)).hexdigest()
    if dependency_hash != NODE_DEPENDENCIES_SHA:
        raise ValueError('Windows Node 锁定依赖的摘要不符：' + dependency_hash)
    expected = (set(modes) | set(dependencies) | metadata | extras | {'workspace-operator/runtime/' + k for k in sdk} |
                {'workspace-operator/source/' + k for k in (*sources,'SOURCE-MANIFEST.json')})
    if set(files) != expected:
        raise ValueError('Windows 启动文件集合不符：' + ', '.join(sorted(set(files) ^ expected)[:3]))
    blobs = {}
    for name, mode in modes.items():
        if files.get(name) != sources[name]:
            raise ValueError('启动程序与同一版本的源码不一致。')
        blobs[name] = (mode, git_ids[name])
    commit = (op / 'git-commit').read_bytes()
    if git_object(b'commit', commit).hex() != revision or commit.splitlines()[0] != b'tree ' + git_tree(blobs).encode('ascii'):
        raise ValueError('发布源码没有对应已选定的 Git 提交。')
    report_raw = (op / 'technical.json').read_bytes()
    return source_sha, _verify_captures(report_raw, revision, source_sha, running_predecessor=running_predecessor)


def _verify_captures(report_raw, revision, source_sha, *, running_predecessor=False):
    digest = sha256(report_raw).hexdigest()
    if running_predecessor:
        from experiments.openai_arbitrage.windows_upgrade_scope import PREVIOUS_BUILDS
        identity = dict(revision=revision, source=source_sha, runtime=RUNTIME_SHA, technical=digest)
        if identity not in PREVIOUS_BUILDS:
            raise ValueError('正在运行的旧工作台与该版本核准的发布回执不符。')
        return digest
    report = json.loads(report_raw)
    if (report.get('revision') != revision or report.get('runtime') != RUNTIME_SHA or report.get('source') != source_sha or
            report.get('macOnly') != list(MAC_AUTHORITY_CAPTURES) or
            set(report.get('captures', {})) != set(CAPTURES) or
            not all(type(n) is int and n >= MIN_CAPTURE_COUNTS[k] for k,n in report['captures'].items())):
        raise ValueError('Windows 交易执行组件缺少本版本的离线验收。')
    return digest


def _load_signed_sources(directory, prefix):
    """Load only the three fixed public signer sources, without importing an adjacent module or bytecode."""
    package = ModuleType(prefix)
    package.__path__ = []
    sys.modules[prefix] = package
    try:
        for name, expected in SIGNER_FILES.items():
            path = directory / name
            _ordinary(path, False)
            raw = path.read_bytes()
            if sha256(raw).hexdigest() != expected:
                raise ValueError('签名源不匹配。')
            fullname = prefix + '.' + path.stem
            module = ModuleType(fullname)
            module.__package__, module.__file__ = prefix, str(path)
            sys.modules[fullname] = module
            exec(compile(raw, str(path), 'exec', dont_inherit=True), module.__dict__)
            setattr(package, path.stem, module)
        return package
    except BaseException:
        for name in list(sys.modules):
            if name == prefix or name.startswith(prefix + '.'):
                sys.modules.pop(name, None)
        raise


class WindowsExecutionPackage:
    __slots__ = ('_root', '_revision', '_source_digest', '_technical_digest', '_locks', '_exchange', '_mutex')

    def __init__(self, seal, root, revision, source, technical, locks):
        if seal is not _SEAL:
            raise ValueError('仅允许由本机发行核验构造执行组件。')
        self._root, self._revision, self._source_digest, self._technical_digest = root, revision, source, technical
        self._locks, self._exchange, self._mutex = locks, None, RLock()

    root = property(lambda self: self._root)
    revision = property(lambda self: self._revision)
    source_digest = property(lambda self: self._source_digest)
    technical_digest = property(lambda self: self._technical_digest)
    runtime_digest = property(lambda self: RUNTIME_SHA)
    source = property(lambda self: self.root / 'workspace-operator/source')
    signer_dir = property(lambda self: self.source / 'sealed_legacy')
    python = property(lambda self: self.root / 'workspace-operator/runtime/python.exe')
    node = property(lambda self: self.root / 'runtime-tools/bin/node.exe')
    curl = property(lambda self: self.root / 'runtime-tools/bin/curl.exe')

    def assert_current(self):
        self._locks.check()

    def assert_execution_process(self):
        self.assert_current()
        image = process_image(os.getpid())
        spec = getattr(sys.modules['__main__'], '__spec__', None)
        if (image not in (self.python, self.python.with_name('pythonw.exe')) or not sys.flags.isolated or not sys.dont_write_bytecode
                or getattr(spec, 'name', None) != 'experiments.dashboard_v2.m4_runtime'
                or Path(spec.origin).resolve() != self.root / 'experiments/dashboard_v2/m4_runtime.py'
                or ROOT != self.root or any(not p or not Path(p).resolve().is_relative_to(self.root) for p in sys.path)):
            raise ValueError('当前进程不是此发行包的受保护工作台。')
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        kernel.GetModuleHandleW.restype = wintypes.HMODULE
        kernel.GetModuleFileNameW.argtypes = (wintypes.HMODULE,wintypes.LPWSTR,wintypes.DWORD)
        module = kernel.GetModuleHandleW('python312.dll')
        loaded = ctypes.create_unicode_buffer(32768)
        if (not module or not kernel.GetModuleFileNameW(module, loaded, len(loaded)) or
                Path(loaded.value).resolve() != self.python.parent / 'python312.dll'):
            raise ValueError('当前加载的 Python 原生组件与发行版本不一致。')
        for name, module in tuple(sys.modules.items()):
            top = name.split('.',1)[0]
            filepath = getattr(module, '__file__', None)
            if (top in {'experiments','scripts','monitoring','account_center','lib','integrations','nautilus_trader',
                        'numpy','pandas','pyarrow'} and filepath and not Path(filepath).resolve().is_relative_to(self.root)):
                raise ValueError('当前进程中存在其他安装位置加载的工作台组件。')

    def exchange(self):
        self.assert_execution_process()
        with self._mutex:
            if self._exchange is None:
                self._exchange = _load_signed_sources(self.signer_dir, '_alpha_windows_signer_' + self.revision).exchanges
            return self._exchange

    def close(self):
        with self._mutex:
            self._locks.close()

    def __enter__(self):
        try:
            self.assert_current()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_):
        self.close()


def verify_execution_bundle(root=None, *, expected_revision=None, running_predecessor=False):
    if sys.platform != 'win32':
        raise ValueError('此发行文件仅适用于 Windows x64。')
    root = Path(root if root is not None else ROOT).absolute()
    revision = root.name
    if not re.fullmatch('[a-f0-9]{40}', revision) or expected_revision is not None and expected_revision != revision:
        raise ValueError('工作台发行版本不匹配。')
    if running_predecessor and (expected_revision != revision or root == ROOT):
        raise ValueError('旧版本回执只能用于核实另一个已运行工作台。')
    _release_directory(root)
    io_root = long_io(root)
    locks = _ReadLocks(io_root)
    try:
        names = _inventory(io_root, locks)
        source, technical = _validate(io_root, revision, names, running_predecessor=running_predecessor)
        locks.check()
        return WindowsExecutionPackage(_SEAL, root, revision, source, technical, locks)
    except BaseException:
        locks.close()
        raise
