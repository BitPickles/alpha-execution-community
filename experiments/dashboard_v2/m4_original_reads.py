"""Owner-initiated M4 original-order read receipts, separate from execution and recovery."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import sqlite3
import stat
import subprocess
from threading import Lock, Thread
from time import time_ns

from .m4_native_launch import native_authorization


API = '/api/live/original-reads'
GROUP = re.compile(r'grp-[a-f0-9]{20}')
REVISION = re.compile(r'[a-f0-9]{40}')
SCOPE = re.compile(r'[a-f0-9]{64}')
REQUEST_ID = re.compile(r'[a-f0-9]{32}')
WORKER_SHA256 = '590b46589688d719ff2e1d07df4b0c2ff338a3408c9f1ceb9a2b34fe325cb474'
TOOL_DIR = Path('/Library/AlphaExecutionCommunity/openai-original-read')
REASONS = {'GROUP_CHANGED', 'INSTALLED_BUILD_REQUIRED', 'NATIVE_LEDGER_REQUIRED', 'LOCAL_KEYCHAIN_REQUIRED', 'READ_ONLY_PREFLIGHT_REQUIRED',
           'PROTECTED_READER_UNAVAILABLE', 'READ_TOOL_NOT_INSTALLED', 'WORKSPACE_CREDENTIALS_REQUIRED'}


def _matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def active_read_group(status):
    status = status or {}
    stamp = status.get('lastSampleAtMs')
    pending = status.get('unfinishedPair')
    group = ((status.get('operator') or {}).get('recovery') or {}).get('group')
    if (status.get('source') == 'M4_SIGNED_SPOT_RUNTIME' and status.get('mode') == 'PROTECTED_READ_ONLY'
            and status.get('writeEnabled') is False and status.get('state') not in ('STARTING', 'STOPPED')
            and type(stamp) is int and 0 <= time_ns() // 1_000_000 - stamp <= 15_000
            and _matches(status.get('sourceRevision'), REVISION) and _matches(group, GROUP)
            and type(pending) is dict and pending and pending.get('group', group) == group):
        return group, status['sourceRevision']
    return None


# Only already installed, root-owned code can handle the owner's native peer or Keychain handoff.
# The independent diagnostic is a literal SHA-256 pin in this launcher and runs as the executor.
_CONSOLE_SETUP = """
from hashlib import sha256
import grp, json, os, pwd, re, resource, stat, subprocess, sys
from pathlib import Path
from types import ModuleType
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
os.umask(0o077)
ROOT = Path('/Library/AlphaExecutionCommunity/openai-production')
def need(ok, reason):
    if not ok: raise ValueError(reason)
def no_acl(paths):
    trusted = [p for p in paths if p == ROOT.parent or p.is_relative_to(ROOT.parent)]
    result = subprocess.run(['/bin/ls', '-ldeb', *map(str, trusted)], stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C'}, timeout=10)
    lines = result.stdout.splitlines()
    need(result.returncode == 0 and len(lines) == len(trusted) and
         all(b'+' not in line.split(maxsplit=1)[0] for line in lines), 'INSTALLED_BUILD_REQUIRED')
def root_bytes(path, limit):
    for parent in reversed(path.parents):
        meta = parent.lstat()
        need(stat.S_ISDIR(meta.st_mode) and meta.st_uid == 0 and not meta.st_mode & 0o022, 'INSTALLED_BUILD_REQUIRED')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as f:
        no_acl([*reversed(path.parents), path])
        meta = os.fstat(f.fileno())
        need(stat.S_ISREG(meta.st_mode) and meta.st_uid == 0 and meta.st_nlink == 1
             and not meta.st_mode & 0o022 and meta.st_size <= limit, 'INSTALLED_BUILD_REQUIRED')
        data = f.read(limit + 1)
        need(len(data) <= limit, 'INSTALLED_BUILD_REQUIRED')
        return data
try:
    revision, group, path, pid = sys.argv[1:]
    need(re.fullmatch('[a-f0-9]{40}', revision) and re.fullmatch('grp-[a-f0-9]{20}', group), 'GROUP_CHANGED')
    grant = json.loads(root_bytes(ROOT/'preflight.json', 16384))
    digest = grant['source']
    need(grant['revision'] == revision and re.fullmatch('[a-f0-9]{64}', digest)
         and grant['scope'] == {'bitget':'PREOPAIUSDT','gate':'OPENAI_USDT'}
         and grant['runtime'] == '9eb9a7823fc2555b7e5f2c4df2e1b61300117766ef99a311c13b10b5dec5fd07',
         'INSTALLED_BUILD_REQUIRED')
    once = ROOT.parent/'openai-spot-once'
    runtime = root_bytes(once/'RUNTIME-MANIFEST.json', 16777216)
    executable = Path(sys.executable)
    need(sha256(runtime).hexdigest() == grant['runtime'] and executable == once/'runtime/bin/python3.12'
         and sha256(root_bytes(executable, 33554432)).hexdigest() == json.loads(runtime)['bin/python3.12'],
         'INSTALLED_BUILD_REQUIRED')
    package = ROOT/'releases'/digest
    manifest = root_bytes(package/'SOURCE-MANIFEST.json', 16777216)
    need(sha256(manifest).hexdigest() == digest, 'INSTALLED_BUILD_REQUIRED')
    relative = 'experiments/dashboard_v2/m4_launch_owner.py'
    source = root_bytes(package/relative, 131072)
    need(sha256(source).hexdigest() == json.loads(manifest)[relative], 'INSTALLED_BUILD_REQUIRED')
    helper = ModuleType('_sealed_m4_owner')
    helper.__file__ = str(package/relative)
    exec(compile(source, helper.__file__, 'exec'), helper.__dict__)
    tool_dir = ROOT.parent/'openai-original-read'
    tool_file = tool_dir/(EXPECTED_WORKER + '.py')
    with helper.connect_owner(path, pid) as owner:
"""
_INSTALL = """
        import tempfile
        need(sha256(CANDIDATE).hexdigest() == EXPECTED_WORKER, 'INSTALLED_BUILD_REQUIRED')
        helper.check_owner_peer(owner, int(pid))
        try:
            tool_dir.mkdir(mode=0o755)
        except FileExistsError:
            pass
        else:
            tool_dir.chmod(0o755)
        info = tool_dir.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022, 'INSTALLED_BUILD_REQUIRED')
        no_acl([*reversed(tool_dir.parents), tool_dir])
        # Content-addressed, no existing tool or running service is replaced.
        if not os.path.lexists(tool_file):
            with tempfile.NamedTemporaryFile(dir=tool_dir, delete=False) as output:
                candidate = Path(output.name)
                try:
                    output.write(CANDIDATE)
                    output.flush()
                    os.fchmod(output.fileno(), 0o444)
                    os.fsync(output.fileno())
                    no_acl([candidate])
                    try: os.link(candidate, tool_file)
                    except FileExistsError: pass
                finally:
                    candidate.unlink(missing_ok=True)
            fd = os.open(tool_dir, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
        need(sha256(root_bytes(tool_file, 65536)).hexdigest() == EXPECTED_WORKER, 'INSTALLED_BUILD_REQUIRED')
        result = dict(status='INSTALLED')
"""
_READ = """
        try:
            code = root_bytes(tool_file, 65536)
        except FileNotFoundError:
            raise ValueError('READ_TOOL_NOT_INSTALLED') from None
        need(sha256(code).hexdigest() == EXPECTED_WORKER, 'INSTALLED_BUILD_REQUIRED')
        identity = pwd.getpwnam('alpha_openai_exec')
        uid, gid = identity.pw_uid, identity.pw_gid
        need(uid == gid and uid >= 620 and grp.getgrgid(gid).gr_name == 'alpha_openai_exec'
             and identity.pw_shell == '/usr/bin/false' and grp.getgrnam('admin').gr_gid not in
             os.getgrouplist('alpha_openai_exec', gid), 'INSTALLED_BUILD_REQUIRED')
        def check_scope():
            private = ROOT/'workspace-install.json'
            public = ROOT.parent/'openai-workspace-install.json'
            need(not os.path.lexists(ROOT/'workspace-reconfiguring'), 'WORKSPACE_CREDENTIALS_REQUIRED')
            if EXPECTED_SCOPE is None:
                need(not os.path.lexists(private) and not os.path.lexists(public), 'WORKSPACE_CREDENTIALS_REQUIRED')
            else:
                marker = json.loads(root_bytes(private,4096))
                need(marker == json.loads(root_bytes(public,4096)) and marker['scopeDigest'] == EXPECTED_SCOPE
                     and marker['source'] == digest, 'WORKSPACE_CREDENTIALS_REQUIRED')
        check_scope()
        helper.check_owner_peer(owner, int(pid))
        if EXPECTED_SCOPE is None:
            fields = helper.owner_keychain(owner)
        else:
            owner.settimeout(15)
            owner.sendall(b'workspace-original-read\\n')
            with owner.makefile('rb') as secrets:
                raw = secrets.readline(8193)
            need(0 < len(raw) <= 8192, 'WORKSPACE_CREDENTIALS_REQUIRED')
            fields = json.loads(raw)
            need(isinstance(fields,dict) and fields.keys() == {'gate','bitget'}, 'WORKSPACE_CREDENTIALS_REQUIRED')
        check_scope()
        helper.check_owner_peer(owner, int(pid))
        child = subprocess.run([sys.executable, '-I', '-B', '-c', code.decode('utf-8'), str(package), revision, group],
                     cwd='/', env={'PATH':'/usr/bin:/bin:/usr/sbin:/sbin', 'LC_ALL':'C', 'HOME':'/var/empty',
                     'TMPDIR':'/private/tmp'}, user=uid, group=gid, extra_groups=[gid], umask=0o077,
                     input=json.dumps(fields, ensure_ascii=True).encode('ascii'), stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, timeout=165, check=True)
        need(0 < len(child.stdout) <= 65536, 'PROTECTED_READER_UNAVAILABLE')
        result = json.loads(child.stdout)
"""
_FINISH = """
except Exception as error:
    result = dict(status='UNAVAILABLE',reason={'M4_LOCAL_KEYCHAIN_ACCESS_REQUIRED':'LOCAL_KEYCHAIN_REQUIRED',
        'INSTALLED_BUILD_REQUIRED':'INSTALLED_BUILD_REQUIRED','GROUP_CHANGED':'GROUP_CHANGED','READ_TOOL_NOT_INSTALLED':'READ_TOOL_NOT_INSTALLED',
        'WORKSPACE_CREDENTIALS_REQUIRED':'WORKSPACE_CREDENTIALS_REQUIRED'}.get(
            str(error),'PROTECTED_READER_UNAVAILABLE'))
print(json.dumps(result, allow_nan=False))
"""


def component_state():
    path = TOOL_DIR / (WORKER_SHA256 + '.py')
    try:
        for parent in reversed(path.parents):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return 'UNVERIFIED'
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1 and not info.st_mode & 0o022
                    and info.st_size <= 65536 and sha256(stream.read(65537)).hexdigest() == WORKER_SHA256):
                paths = [p for p in [*reversed(path.parents), path] if p == TOOL_DIR.parent or p.is_relative_to(TOOL_DIR.parent)]
                listing = subprocess.run(['/bin/ls', '-ldeb', *map(str, paths)], stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C'}, timeout=3)
                lines = listing.stdout.splitlines()
                if listing.returncode == 0 and len(lines) == len(paths) and all(b'+' not in line.split(maxsplit=1)[0] for line in lines):
                    return 'READY'
    except FileNotFoundError:
        return 'INSTALL_REQUIRED'
    except (OSError, AttributeError, subprocess.SubprocessError):
        pass
    return 'UNVERIFIED'


def _with_macos(revision, group, *, install, scope=None, selected=None):
    if not _matches(revision, REVISION) or not _matches(group, GROUP):
        raise ValueError('invalid read scope')
    try:
        header = 'EXPECTED_WORKER = ' + repr(WORKER_SHA256) + '\n'
        if install:
            path = Path(__file__).with_name('m4_original_read_worker.py')
            with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)), 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                    return dict(status='UNAVAILABLE', reason='INSTALLED_BUILD_REQUIRED')
                raw = stream.read(65537).replace(b'\r\n', b'\n')
            if sha256(raw).hexdigest() != WORKER_SHA256:
                return dict(status='UNAVAILABLE', reason='INSTALLED_BUILD_REQUIRED')
            program = header + 'CANDIDATE = ' + repr(raw) + '\n' + _CONSOLE_SETUP + _INSTALL + _FINISH
            return native_authorization(program, revision, group,
                prompt='Alpha Execution · 安装原单只读核验组件 ' + WORKER_SHA256[:12] + '。本次仅封存程序。',
                confirming=lambda: None, with_keychain=False)
        header += 'EXPECTED_SCOPE = ' + repr(scope) + '\n'
        return native_authorization(header + _CONSOLE_SETUP + _READ + _FINISH, revision, group,
            prompt='Alpha Execution · 只读核对本组 Bitget、Gate 绑定账户、Key 权限、现货原单及逐笔成交。',
            with_keychain=selected is None, workspace_read=selected)
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict(status='UNAVAILABLE', reason='PROTECTED_READER_UNAVAILABLE')


def read_with_macos(revision, group):
    return _with_macos(revision, group, install=False)


def read_workspace_with_macos(strategies, accounts, revision, group):
    from .workspace_install import locator
    unavailable = dict(status='UNAVAILABLE',reason='WORKSPACE_CREDENTIALS_REQUIRED')
    try:
        marker = locator()
        if marker is None:
            return read_with_macos(revision,group)
        spec = strategies.installed_spec(marker)
        if spec is None or accounts is None or not _matches(marker.get('scopeDigest'),SCOPE):
            return unavailable
        def selected(deliver):
            if locator()!=marker or strategies.installed_spec(marker)!=spec:
                raise ValueError('WORKSPACE_CREDENTIALS_REQUIRED')
            accounts.handoff_live_legs(spec['legs'],challenge=marker['scopeDigest'],original_read=True,
                                       install=lambda keys,_:deliver(keys))
        return _with_macos(revision,group,install=False,scope=marker['scopeDigest'],selected=selected)
    except (KeyError,OSError,ValueError,RuntimeError,sqlite3.Error):
        return unavailable


def install_with_macos(revision, group):
    return _with_macos(revision, group, install=True)


def _sample(raw, kind, start, end):
    if type(raw) is not dict:
        raise ValueError()
    state = raw.get('state')
    if state in ('NOT_CHECKED', 'NOT_DISPATCHED', 'LOCAL_ID_CONFLICT') and kind != 'account':
        if kind == 'fills' and state != 'NOT_CHECKED':
            raise ValueError()
        return dict(state=state)
    stamp = raw.get('atMs')
    if (type(stamp) is not int or not start <= stamp <= end or state not in ('UNCONFIRMED', 'VERIFIED', 'LOCAL_RECEIPT_CONFLICT')
            or state == 'LOCAL_RECEIPT_CONFLICT' and kind == 'account'):
        raise ValueError()
    result = dict(state=state, atMs=stamp)
    if state == 'UNCONFIRMED':
        code = raw.get('httpStatus')
        if type(code) is int and 400 <= code <= 599:
            result['httpStatus'] = code
    elif state == 'LOCAL_RECEIPT_CONFLICT':
        return result
    elif kind == 'order':
        status, quantity = raw.get('status'), raw.get('filledQuantity')
        if status not in ('ACCEPTED','PARTIALLY_FILLED','FILLED','CANCELED','REJECTED','EXPIRED') or not (
                isinstance(quantity, str) and re.fullmatch(r'[0-9]{1,14}(?:\.[0-9]{1,16})?', quantity)):
            raise ValueError()
        result.update(status=status, filledQuantity=quantity)
    elif kind == 'fills':
        count = raw.get('count')
        if type(count) is not int or not 0 <= count <= 100_000:
            raise ValueError()
        result['count'] = count
    return result


def _permission(venue, raw, account, start, end, now):
    coverage = 'UTA_TRADING' if venue == 'bitget' else 'SPOT_PAIR_ALLOWLIST'
    missing = dict(state='NOT_CHECKED', coverage=coverage, freshness='UNKNOWN')
    if type(raw) is not dict or raw.get('coverage') != coverage:
        return missing
    state, at = raw.get('state'), raw.get('atMs')
    if state not in ('VERIFIED','READ_ONLY','LOOKUP_DENIED','UNVERIFIED','UNAVAILABLE') or (
            type(at) is not int or not start <= at <= end or type(raw.get('validUntilMs')) is not int
            or raw['validUntilMs'] != at + 30_000):
        return missing
    if (venue == 'bitget' and (account.get('atMs') != at or
            state in ('VERIFIED','READ_ONLY') and account['state'] != 'VERIFIED')
            or venue == 'gate' and at < account['atMs']):
        return missing
    http = raw.get('httpStatus')
    if (venue == 'bitget' and http != account.get('httpStatus') or
            http is not None and (type(http) is not int or not 400 <= http <= 599 or state not in ('LOOKUP_DENIED','UNAVAILABLE'))
            or (http in (401,403)) != (state == 'LOOKUP_DENIED')):
        return missing
    already_historical = raw.get('freshness') == 'LAST_OBSERVED'
    if at > now and not already_historical:
        return missing
    result = dict(state=state, coverage=coverage, atMs=at, validUntilMs=at+30_000,
                  freshness='LAST_OBSERVED' if already_historical or now > at+30_000 else 'CURRENT')
    if http is not None:
        result['httpStatus'] = http
    return result


def public_result(raw, revision, group, start, end, *, include_order_aliases=True, now_ms=None):
    if type(raw) is dict and raw.get('status') == 'CANCELLED':
        return {'status': 'CANCELLED'}
    invalid = dict(status='UNAVAILABLE', reason='PROTECTED_READER_UNAVAILABLE')
    if type(raw) is not dict or raw.get('status') != 'OBSERVED':
        if type(raw) is dict and raw.get('reason') in REASONS:
            invalid['reason'] = raw['reason']
        return invalid
    try:
        if (raw['group'] != group or raw['sourceRevision'] != revision
                or raw['venues'].keys() != {'bitget', 'gate'}):
            return invalid
        venues, seen, now = {}, set(), time_ns() // 1_000_000 if now_ms is None else now_ms
        for name, row in raw['venues'].items():
            account = _sample(row['account'], 'account', start, end)
            legs = []
            if type(row['orders']) is not list or len(row['orders']) > 64:
                return invalid
            for leg in row['orders']:
                alias, side = leg.get('id'), leg['side']
                if side not in ('BUY', 'SELL'):
                    return invalid
                if include_order_aliases or 'id' in leg:
                    if not isinstance(alias, str) or not re.fullmatch('ord-[a-f0-9]{20}', alias) or alias in seen:
                        return invalid
                    seen.add(alias)
                order = _sample(leg['order'], 'order', start, end)
                fills = _sample(leg['fills'], 'fills', start, end)
                item = dict(side=side, order=order, fills=fills)
                if include_order_aliases:
                    item['id'] = alias
                if order['state'] in ('VERIFIED', 'UNCONFIRMED','LOCAL_RECEIPT_CONFLICT'):
                    if account['state'] != 'VERIFIED' or leg.get('queryBy') not in ('VENUE_ID', 'ORIGINAL_CLIENT_ID'):
                        return invalid
                    item['queryBy'] = leg['queryBy']
                if fills['state'] != 'NOT_CHECKED' and order['state'] != 'VERIFIED':
                    return invalid
                legs.append(item)
            venues[name] = dict(account=account, permission=_permission(name,row.get('permission'),account,start,end,now), orders=legs)
        return dict(status='OBSERVED', venues=venues)
    except (KeyError, TypeError, ValueError, AttributeError):
        return invalid


class OriginalReads:
    def __init__(self, directory, runner=read_with_macos, *, inspect_component=component_state,
                 installer=install_with_macos, directory_guard=None):
        self.directory = Path(directory)
        self.directory_guard = directory_guard
        self.runner = runner
        self.lock = Lock()
        self.session = token_hex(16)
        self.active = None
        self.inspect_component, self.installer = inspect_component, installer
        self.installation = None

    def component(self):
        with self.lock:
            return self._component()

    def _component(self):
        state = self.inspect_component()
        phase = 'INSTALLED' if state == 'READY' else (self.installation or {}).get('status', 'IDLE')
        return dict(state=state, phase=phase, version=WORKER_SHA256[:12])

    def request_install(self, data, current):
        if (type(data) is not dict or data.keys() != {'id', 'group', 'sourceRevision'} or not
                (_matches(data['id'], REQUEST_ID) and _matches(data['group'], GROUP) and _matches(data['sourceRevision'], REVISION))):
            return 400, {'status':'INVALID_REQUEST'}
        with self.lock:
            if self.installation and self.installation['id'] == data['id']:
                if not all(self.installation[key] == data[key] for key in data):
                    return 409, {'status':'GROUP_CHANGED'}
                return 200, self._component()
            if active_read_group(current) != (data['group'], data['sourceRevision']):
                return 409, {'status':'GROUP_CHANGED'}
            view = self._component()
            if view['state'] == 'READY':
                return 200, view
            if view['state'] != 'INSTALL_REQUIRED' or self.active or view['phase'] == 'INSTALLING':
                return 409, view
            self.installation = dict(data, status='INSTALLING')
            Thread(target=self._install, args=(data['sourceRevision'], data['group']), daemon=True).start()
            return 202, self._component()

    def _install(self, revision, group):
        try:
            result = self.installer(revision, group)
            phase = 'INSTALLED' if self.inspect_component() == 'READY' else (
                'CANCELLED' if result.get('status') == 'CANCELLED' else 'UNAVAILABLE')
        except Exception:
            phase = 'UNAVAILABLE'
        with self.lock:
            self.installation['status'] = phase

    @contextmanager
    def _db(self, *, read_only=False, timeout=3):
        directory = self.directory
        try:
            if os.name == 'nt':
                from experiments.openai_arbitrage.windows_private import checked_location
                directory = checked_location(directory)
                checked_location(directory / 'reads.sqlite3')
            if self.directory_guard is not None:
                self.directory_guard(directory, read_only)
            elif not read_only:
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        except RuntimeError as error:
            raise OSError('owner directory required') from error
        folder = directory.lstat()
        if (not stat.S_ISDIR(folder.st_mode) or directory.resolve(strict=True) != directory.absolute()
                or os.name == 'posix' and (folder.st_uid != os.getuid() or folder.st_mode & 0o077)):
            raise OSError('owner directory required')
        path = directory / 'reads.sqlite3'
        flags = os.O_RDONLY if read_only else os.O_CREAT | os.O_RDWR
        fd = os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0), 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or os.name == 'posix' and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
                raise OSError('private read receipts required')
        finally:
            os.close(fd)
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro' if read_only else path, uri=read_only, timeout=timeout)) as db, db:
            if read_only:
                db.execute('PRAGMA query_only=ON')
            else:
                db.execute('CREATE TABLE IF NOT EXISTS reads (id TEXT PRIMARY KEY, group_id TEXT NOT NULL, '
                           'revision TEXT NOT NULL, session TEXT NOT NULL, started INTEGER NOT NULL, result TEXT)')
            yield db

    def _view(self, row):
        request, group, revision, session, started, result = row
        outcome = json.loads(result) if result else dict(status='CHECKING' if session == self.session
                                                          and self.active == request else 'INTERRUPTED')
        if outcome.get('status') == 'OBSERVED':
            now = time_ns() // 1_000_000
            for venue, evidence in outcome['venues'].items():
                evidence['permission'] = _permission(venue, evidence.get('permission'), evidence['account'],
                                                     started, outcome['finishedAtMs'], now)
        return dict(id=request, group=group, sourceRevision=revision, startedAtMs=started, **outcome)

    def _receipt(self, db, row):
        if row and row[5]:
            original = json.loads(row[5]).get('follow')
            if original:
                linked = db.execute('SELECT * FROM reads WHERE id=? AND group_id=? AND revision=?',
                                    (original, row[1], row[2])).fetchone()
                if not linked:
                    raise ValueError('original read receipt missing')
                return dict(self._view(linked), requestedId=row[0])
        return self._view(row) if row else None

    def latest(self, group, revision, request=None, *, opportunistic=False):
        if not _matches(group, GROUP) or not _matches(revision, REVISION) or request is not None and not _matches(request, REQUEST_ID):
            raise ValueError()
        if not self.lock.acquire(blocking=not opportunistic):
            raise TimeoutError('original read receipt is being updated')
        try:
            if not (self.directory / 'reads.sqlite3').exists():
                return None
            with self._db(read_only=True, timeout=0.05 if opportunistic else 3) as db:
                if request:
                    row = db.execute('SELECT * FROM reads WHERE group_id=? AND revision=? AND id=?', (group, revision, request)).fetchone()
                else:
                    row = db.execute('SELECT * FROM reads WHERE group_id=? AND revision=? ORDER BY rowid DESC LIMIT 1',
                                     (group, revision)).fetchone()
                return self._receipt(db, row)
        finally:
            self.lock.release()

    def request(self, data, current):
        if (type(data) is not dict or data.keys() != {'id', 'group', 'sourceRevision'}
                or not _matches(data['group'], GROUP) or not _matches(data['sourceRevision'], REVISION)
                or not _matches(data['id'], REQUEST_ID)):
            return 400, {'status': 'INVALID_REQUEST'}
        request, group, revision = data['id'], data['group'], data['sourceRevision']
        with self.lock:
            with self._db() as db:
                row = db.execute('SELECT * FROM reads WHERE id=?', (request,)).fetchone()
                if row:
                    if (row[1], row[2]) != (group, revision):
                        return 409, {'status': 'GROUP_CHANGED'}
                    return 200, self._receipt(db, row)
                if active_read_group(current) != (group, revision):
                    return 409, {'status': 'GROUP_CHANGED'}
                if self.inspect_component() != 'READY':
                    return 409, {'status': 'READ_TOOL_NOT_INSTALLED'}
                if self.active:
                    active = db.execute('SELECT * FROM reads WHERE id=? AND group_id=? AND revision=?',
                                        (self.active, group, revision)).fetchone()
                    if not active:
                        return 409, {'status': 'READ_IN_PROGRESS'}
                    db.execute('INSERT INTO reads VALUES(?,?,?,?,?,?)',
                               (request, group, revision, self.session, active[4], json.dumps({'follow':active[0]})))
                    return 200, dict(self._view(active), requestedId=request)
                started = time_ns() // 1_000_000
                row = (request, group, revision, self.session, started, None)
                db.execute('INSERT INTO reads VALUES(?,?,?,?,?,?)', row)
            self.active = request
            Thread(target=self._run, args=(request, group, revision, started), daemon=True).start()
            return 202, self._view(row)

    def _run(self, request, group, revision, started):
        try:
            raw = self.runner(revision, group)
            finished = time_ns() // 1_000_000
            outcome = public_result(raw, revision, group, started, finished)
        except Exception:
            finished = time_ns() // 1_000_000
            outcome = dict(status='UNAVAILABLE', reason='PROTECTED_READER_UNAVAILABLE')
        with self.lock:
            try:
                with self._db() as db:
                    db.execute('UPDATE reads SET result=? WHERE id=? AND session=?',
                               (json.dumps(dict(outcome, finishedAtMs=finished)), request, self.session))
            finally:
                self.active = None
