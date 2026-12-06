"""Owner-published, revision-pinned pages for a running local workbench."""
from contextlib import closing
from functools import lru_cache
from hashlib import sha256
import hmac
from io import BytesIO
import logging
import os
from pathlib import Path
import posixpath
import re
from secrets import token_bytes
import sqlite3
import stat
from tempfile import NamedTemporaryFile
from threading import RLock
from zipfile import BadZipFile, ZipFile

from lib.local_paths import long_io, sqlite_readonly_uri
from .server import STATIC_PATH


REVISION = re.compile(r'[0-9a-f]{40}')
MAX_ARCHIVE = 12 * 1024 * 1024
_LOG = logging.getLogger(__name__)


def shell_pages(shell, files, revision, engine, control, monitor, workspace):
    document, entry = b'<html lang="zh-CN">', b'src="/app.mjs"'
    if shell.count(entry) != 1 or shell.count(document) != 1 or shell.count(b'<head>') != 1:
        raise ValueError('无法识别工作台页面入口。')
    if revision:
        # HTML root URLs must point into this exact package. ES modules and CSS resolve
        # their own relative dependencies against those same pinned URLs.
        def resource(match):
            name = match[2].decode('ascii')
            if name not in files:
                raise ValueError('页面引用了未包含的资源。')
            return match[1] + f'="/ui/{revision}/{name}"'.encode()
        shell = re.sub(rb'(href|src)="/([a-zA-Z0-9_./-]+\.(?:mjs|css|png))"', resource, shell)
        head = (f'<head><meta name="alpha-dashboard-ui-revision" content="{revision}">'
                f'<meta name="alpha-dashboard-service-revision" content="{engine}">').encode()
        shell = shell.replace(b'<head>', head)
        entry = f'src="/ui/{revision}/app.mjs"'.encode()
    original = shell.replace(document, b'<html lang="zh-CN"' + control + workspace + b'>')
    return dict(
        runtime=shell.replace(document, b'<html lang="zh-CN" data-m4-runtime' + control + monitor + workspace + b'>'),
        demo=shell.replace(document, b'<html lang="zh-CN" data-local-demo>'),
        openai=original.replace(entry, entry.replace(b'/app.mjs"', b'/m4-runtime.mjs"')),
    )


def unpack(raw):
    if not 0 < len(raw) <= MAX_ARCHIVE:
        raise ValueError('前端发布包大小无效。')
    files = {}
    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 256 or sum(entry.file_size for entry in entries) > MAX_ARCHIVE:
            raise ValueError('前端发布包大小无效。')
        for entry in entries:
            name = entry.filename
            if name in files or not (name == 'index.html' or STATIC_PATH.fullmatch(name)):
                raise ValueError('前端发布包文件名无效。')
            files[name] = archive.read(entry)
    if not {'index.html', 'app.mjs', 'm4-runtime.mjs', 'dashboard-version.mjs'} <= files.keys():
        raise ValueError('前端发布包入口不完整。')
    # Verify relative module imports before atomically selecting an update.
    for name, data in files.items():
        if name.endswith('.mjs'):
            for spec in re.findall(rb'''(?:\bfrom\s*|\bimport\s*(?:\(\s*)?)["'](\.{1,2}/[^"']+\.mjs)["']''',data):
                target = posixpath.normpath(posixpath.join(posixpath.dirname(name),spec.decode('ascii')))
                if target not in files:
                    raise ValueError('前端模块引用了未包含的资源。')
    shell_pages(files['index.html'], files, '0'*40, '0'*40, b'', b'', b'')
    return files


class FrontendDelivery:
    """Separate store, separate native publisher key; browser/MCP have no publication route."""
    def __init__(self, workspace, engine):
        if not REVISION.fullmatch(engine) or not Path(workspace).is_absolute():
            raise ValueError('请指定当前工作区和完整的执行服务版本。')
        self.directory = Path(workspace) / 'dashboard-ui'
        self.database = self.directory / 'releases.sqlite3'
        self.engine = engine
        self.key = None
        self.lock = RLock()
        self._cached = lru_cache(maxsize=3)(self._read_bundle)
        self.last_error = None

    def _publisher_key(self, create):
        with self.lock:
            if self.key is not None:
                return self.key
            directory = self.directory
            if os.name == 'nt':
                from experiments.openai_arbitrage.windows_private import PrivateState, private_path
                private = PrivateState(directory)
                if create:
                    private.directory_ready()
                else:
                    private_path(directory, private.sid, directory=True)
                name = 'publisher.dpapi'
                if create and not long_io(directory / name).exists():
                    try:
                        private.save(name, token_bytes(32).hex())
                    except FileExistsError:
                        pass
                key = bytes.fromhex(private.load(name))
            else:
                if create:
                    directory.mkdir(mode=0o700, exist_ok=True)
                info = directory.lstat()
                if (directory.resolve() != directory or not stat.S_ISDIR(info.st_mode)
                        or (info.st_uid,stat.S_IMODE(info.st_mode)) != (os.getuid(),0o700)):
                    raise ValueError('前端发布目录不属于当前本机用户。')
                path = directory / 'publisher.key'
                if create and not os.path.lexists(path):
                    with NamedTemporaryFile(dir=directory) as temporary:
                        temporary.write(token_bytes(32))
                        temporary.flush()
                        os.fsync(temporary.fileno())
                        try:
                            os.link(temporary.name,path)
                        except FileExistsError:
                            pass
                with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or (info.st_uid,stat.S_IMODE(info.st_mode)) != (os.getuid(),0o600):
                        raise ValueError('前端发布文件不属于当前本机用户。')
                    key = stream.read(33)
            if len(key) != 32:
                raise ValueError('前端发布身份校验失败。')
            self.key = key
            return key

    def _seal(self, kind, revision, data=b''):
        binding = b'\0'.join((b'alpha-workbench-ui-v1', kind.encode(), self.engine.encode(),
                              revision.encode(), sha256(data).digest()))
        return hmac.digest(self._publisher_key(False), binding, 'sha256')

    def _db(self, write=False):
        self._publisher_key(write)
        if os.path.lexists(long_io(self.database)):
            info = long_io(self.database).lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info,'st_file_attributes',0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError('前端发布记录路径无效。')
        if write:
            conn = sqlite3.connect(long_io(self.database))
        else:
            conn = sqlite3.connect(sqlite_readonly_uri(self.database), uri=True, timeout=1)
            conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,MAX_ARCHIVE+64_000)
        return conn

    def _verified(self, conn, revision):
        row = conn.execute('SELECT payload,proof FROM releases WHERE engine=? AND revision=?',
                           (self.engine, revision)).fetchone()
        if not row or not hmac.compare_digest(self._seal('release', revision, row[0]), row[1]):
            raise ValueError('前端发布包未通过本机完整性校验。')
        return unpack(row[0])

    def _read_bundle(self, revision):
        with closing(self._db()) as conn:
            return self._verified(conn, revision)

    def _report_error(self, error):
        message = type(error).__name__
        if message != self.last_error:
            _LOG.warning('dashboard_ui_release_unavailable: %s',message)
            self.last_error = message

    def current(self):
        try:
            if not long_io(self.database).is_file():
                return None
            with closing(self._db()) as conn:
                row = conn.execute('SELECT revision,proof FROM active WHERE engine=?', (self.engine,)).fetchone()
            if row is None:
                return None
            revision, proof = row
            if not REVISION.fullmatch(revision) or not hmac.compare_digest(self._seal('active',revision),proof):
                raise ValueError('未通过本机前端版本校验。')
            if revision == self.engine:
                return None
            bundle = self._cached(revision)
            self.last_error = None
            return revision, bundle
        except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError, BadZipFile) as error:
            self._report_error(error)
            return None

    def pinned(self, revision, name):
        if not REVISION.fullmatch(revision) or not STATIC_PATH.fullmatch(name):
            return None
        try:
            if not long_io(self.database).is_file():
                return None
            return self._cached(revision).get(name)
        except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError, BadZipFile):
            return None

    def select(self, revision, raw=None):
        if not REVISION.fullmatch(revision):
            raise ValueError('请指定完整的前端发布版本。')
        if raw is not None:
            if revision == self.engine:
                raise ValueError('执行服务自带页面由原发行包提供。')
            unpack(raw)
        with closing(self._db(write=True)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('CREATE TABLE IF NOT EXISTS releases (engine TEXT, revision TEXT, payload BLOB NOT NULL,'
                         ' proof BLOB NOT NULL, PRIMARY KEY(engine,revision))')
            conn.execute('CREATE TABLE IF NOT EXISTS active (engine TEXT PRIMARY KEY, revision TEXT NOT NULL, proof BLOB NOT NULL)')
            if raw is not None:
                proof = self._seal('release',revision,raw)
                prior = conn.execute('SELECT proof FROM releases WHERE engine=? AND revision=?',(self.engine,revision)).fetchone()
                if prior and not hmac.compare_digest(prior[0],proof):
                    raise ValueError('同一前端版本的发布内容发生冲突。')
                conn.execute('INSERT OR IGNORE INTO releases VALUES(?,?,?,?)',(self.engine,revision,raw,proof))
            if revision != self.engine:
                self._verified(conn,revision)
            conn.execute('INSERT OR REPLACE INTO active VALUES(?,?,?)',(self.engine,revision,self._seal('active',revision)))
