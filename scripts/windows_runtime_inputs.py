"""Construct the Windows interpreter and native dependencies from public, content-addressed inputs."""
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import shutil
import tarfile
import zipfile

from lib.local_paths import long_io


PYTHON_ARCHIVE = 'cpython-3.12.16+20261026-x86_64-pc-windows-msvc-install_only_stripped.tar.gz'
PYTHON_SHA = '1f2ab53880fc67ea323398c6388e05af28addc99a8e389209f08a51fdff4b149'
NODE_ARCHIVE = 'node-v24.14.1-win-x64.zip'
NODE_ARCHIVE_SHA = '6e50ce5498c0cebc20fd39ab3ff5df836ed2f8a31aa093cecad8497cff126d70'
NODE_SHA = '58e74bf02fc5bbacc41dcb8bef089961cd5bddd37830b87784e4fc624d145d1f'
NODE_DEPENDENCIES_SHA = '4269a882dbbc12450cdf93965931479a4f1c88a113310e8941f757612a397e79'
CURL_SHA = 'a6092ef37a7f41cc7cf1a8ff1192aa294e82c73fda0fd2143d813c46b81e55a2'
CURL_LICENSE_SHA = '82f2f4427d6545ee5aaac4f0b80428da6cc8ba41c2cf5da3a03680ec327b9681'
PYTHON_PATHS = b'Lib\nDLLs\n.\nLib\\site-packages\n..\\..\n'
RUNTIME_SHA = 'e8808cf4c396311a9d072fd8e7f76bc89d3704a75525b9d1c894373055c6f0d8'
ROOT_FILES = {'python.exe', 'pythonw.exe', 'python312.dll', 'python3.dll', 'vcruntime140.dll',
              'vcruntime140_1.dll', 'LICENSE.txt'}


def encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')


def file_hash(path):
    with long_io(path).open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


_INVALID_NAME = re.compile(r'[\x00-\x1f<>:"\\|?*]')
_DEVICES = {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$'} | {
    prefix + digit for prefix in ('COM', 'LPT') for digit in '123456789¹²³'}


def relative_name(name):
    if (not isinstance(name, str) or _INVALID_NAME.search(name)
            or any(not p or p.endswith((' ', '.')) or p.partition('.')[0].rstrip(' ').upper() in _DEVICES
                   for p in name.split('/'))):
        raise ValueError('发行文件路径无效。')
    return name


def wheel_inputs(directory, lock):
    pins = {}
    for entry in re.split(r'\n(?=\S)', lock.read_text(encoding='utf8')):
        match = re.match(r'([\w.-]+)==([\w.+-]+) ', entry)
        if match:
            pins[(match[1].replace('-', '_').lower(), match[2])] = set(re.findall(r'--hash=sha256:([a-f0-9]{64})', entry))
    wheels = {}
    for path in sorted(directory.glob('*.whl')):
        pieces = path.name.split('-')
        key = (pieces[0].lower(), pieces[1])
        if key not in pins:
            continue
        if (key in wheels or file_hash(path) not in pins[key] or
                not (path.name.endswith('-win_amd64.whl') or path.name.endswith('-none-any.whl'))):
            raise ValueError('Windows 原生依赖与锁文件不符。')
        wheels[key] = path
    if not pins or wheels.keys() != pins.keys():
        raise ValueError('Windows 原生依赖不完整。')
    return list(wheels.values())


def assemble_runtime(inputs, lock, output=None):
    """Return identical hashes from wheel/CPython bytes regardless of build host or extraction directory."""
    output = long_io(output) if output is not None else None
    archive = inputs / PYTHON_ARCHIVE
    if file_hash(archive) != PYTHON_SHA:
        raise ValueError('CPython 发行包校验失败。')
    entries = {}
    used = set()

    def add(name, stream):
        relative_name(name)
        if name.casefold() in used:
            raise ValueError('Windows 原生组件文件名重复。')
        used.add(name.casefold())
        digest = sha256()
        out = None
        if output is not None:
            dest = output / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            out = dest.open('xb')
        try:
            for block in iter(lambda: stream.read(1 << 20), b''):
                digest.update(block)
                if out is not None:
                    out.write(block)
        finally:
            if out is not None:
                out.close()
        entries[name] = digest.hexdigest()

    with tarfile.open(archive, 'r|gz') as tg:
        for item in tg:
            if item.isdir():
                continue
            if not item.isfile() or not item.name.startswith('python/'):
                raise ValueError('CPython 发行内容无效。')
            name = relative_name(item.name.removeprefix('python/'))
            if name.startswith('Lib/site-packages/') or '__pycache__' in name.split('/') or name.endswith(('.pyc', '.pyo')):
                continue
            if name in ROOT_FILES or name.startswith(('DLLs/', 'Lib/', 'tcl/')):
                add(name, tg.extractfile(item))
    for wheel in wheel_inputs(inputs / 'wheels', lock):
        with zipfile.ZipFile(wheel) as package:
            for item in package.infolist():
                if item.is_dir():
                    continue
                if '.data/' in item.filename or item.filename.endswith(('.pth', '.pyc', '.pyo')):
                    raise ValueError('依赖安装需要未经核对的解释器路径。')
                with package.open(item) as stream:
                    add('Lib/site-packages/' + relative_name(item.filename), stream)
    from io import BytesIO
    add('python312._pth', BytesIO(PYTHON_PATHS))
    raw = encoded(entries)
    if output is not None and sha256(raw).hexdigest() != RUNTIME_SHA:
        raise ValueError('Windows 原生组件与已核验的运行清单不一致。')
    return raw


def copy_tools(inputs, output, curl):
    package = inputs / NODE_ARCHIVE
    if file_hash(package) != NODE_ARCHIVE_SHA or file_hash(curl) != CURL_SHA:
        raise ValueError('Windows Node 或 HTTPS 工具与已核验版本不符。')
    (output / 'bin').mkdir(parents=True)
    with zipfile.ZipFile(package) as z:
        for name, dest in (('node.exe', output/'bin/node.exe'), ('LICENSE', output/'NODE-LICENSE')):
            with z.open('node-v24.14.1-win-x64/' + name) as source, dest.open('xb') as target:
                shutil.copyfileobj(source, target)
    if file_hash(output / 'bin/node.exe') != NODE_SHA:
        raise ValueError('Windows Node 程序校验失败。')
    if file_hash(inputs/'CURL-LICENSE') != CURL_LICENSE_SHA:
        raise ValueError('HTTPS 工具的发行许可文件不匹配。')
    shutil.copyfile(inputs/'CURL-LICENSE', output/'CURL-LICENSE')
    shutil.copyfile(curl, output / 'bin/curl.exe')
