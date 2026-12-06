"""M4 root-sealed authority for one OpenAI spot pair."""
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from integrations.nautilus.binance_demo_deploy.seal import process_identity_matches
from .technical_evidence import POLICY, validate_evidence

ROOT = Path('/Library/AlphaExecutionCommunity/openai-spot-once')
EXACT_SCOPE = {'bitget': 'PREOPAIUSDT', 'gate': 'OPENAI_USDT'}
CLOSE_SCOPE = {'gate': 'OPENAI_USDT', 'side': 'buy', 'time_in_force': 'fok', 'quantity': '0.0039'}
CLOSE_QUANTITY = Decimal(CLOSE_SCOPE['quantity'])
CLOSE_APPROVAL = 'close-approval.json'
CLOSE_WRITE_OPEN = 'CLOSE_WRITE_OPEN'
CLOSE_SCOPES = {'gate': CLOSE_SCOPE,
                'bitget': {'bitget': 'PREOPAIUSDT', 'side': 'buy', 'time_in_force': 'fok', 'quantity': '0.004'}}
CLOSE_CONTROLS = {'gate': (CLOSE_APPROVAL, CLOSE_WRITE_OPEN),
                  'bitget': ('bitget-close-approval.json', 'BITGET_CLOSE_WRITE_OPEN')}
_CLOSE_ORIGINAL_FIELDS = {'original_run_id', 'original_approval_sha256'}

MAX_WRITE_SECONDS = 600
MAX_RECOVERY_SECONDS = 86_400
_APPROVAL_FIELDS = {
    'schema', 'run_id', 'owner', 'source_sha256', 'runtime_sha256', 'accounts',
    'issued_at', 'write_until', 'read_until', 'max_leg_usdt', 'max_loss_usdt', 'max_rounds', 'bp_waiver',
}
_V2_FIELDS = {'policy', 'scope', 'technical_evidence_sha256'}
TECHNICAL_EVIDENCE_DIR = 'technical-evidence'
RUN_CLAIMS_DIR = 'one-shot-claims'


class OnceBlocked(RuntimeError):
    """Non-sensitive stable failure reason."""


def _need(ok, code):
    if not ok:
        raise OnceBlocked(code)


def _hex(value, length=64):
    return type(value) is str and re.fullmatch(r'[0-9a-f]{' + str(length) + '}', value) is not None


def _load(raw):
    def unique(pairs):
        result = dict(pairs)
        _need(len(result) == len(pairs), 'SEALED_JSON_DUPLICATE_FIELD')
        return result
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError, RecursionError):
        raise OnceBlocked('SEALED_JSON_UNVERIFIED') from None


def _approval_fields(raw, *, now, close_only=False, close_venue='gate', historical=False):
    grant = _load(raw)
    _need(type(grant) is dict and type(grant.get('schema')) is int, 'ONCE_APPROVAL_SCHEMA_INVALID')
    legacy = grant['schema'] == 1
    _need(grant['schema'] == 2 or (historical and legacy), 'ONCE_APPROVAL_SCHEMA_INVALID')
    fields = _APPROVAL_FIELDS | ({'review_sha256'} if legacy else _V2_FIELDS)
    if close_only:
        fields |= _CLOSE_ORIGINAL_FIELDS
    _need(set(grant) == fields
          and _hex(grant['run_id'], 32) and type(grant['owner']) is str and bool(grant['owner'].strip())
          and all(_hex(grant[field]) for field in ('source_sha256', 'runtime_sha256'))
          and grant['max_leg_usdt'] == ('5' if close_only else '20') and grant['max_loss_usdt'] == '5'
          and type(grant['max_rounds']) is int and grant['max_rounds'] == 1 and grant['bp_waiver'] is (not close_only),
          'ONCE_APPROVAL_SCOPE_INVALID')
    if legacy:
        _need(_hex(grant['review_sha256']), 'HISTORICAL_APPROVAL_DIGEST_INVALID')
    else:
        scope = CLOSE_SCOPES[close_venue] if close_only else EXACT_SCOPE
        _need(grant['policy'] == POLICY and grant['scope'] == scope
              and _hex(grant['technical_evidence_sha256']), 'ONCE_APPROVAL_SCOPE_INVALID')
    if close_only:
        _need(_hex(grant['original_run_id'], 32) and grant['original_run_id'] != grant['run_id']
              and _hex(grant['original_approval_sha256']), 'CLOSE_ORIGINAL_APPROVAL_REQUIRED')
    times = tuple(grant[k] for k in ('issued_at', 'write_until', 'read_until'))
    _need(all(type(t) is int for t in times), 'ONCE_APPROVAL_CLOCK_INVALID')
    start, write, read = times
    _need(0 < write - start <= (45 if close_only else MAX_WRITE_SECONDS) and write <= read <= start + MAX_RECOVERY_SECONDS
          and start <= now < read, 'ONCE_APPROVAL_EXPIRED')
    accounts = grant['accounts']
    _need(type(accounts) is dict and set(accounts) == set(EXACT_SCOPE)
          and all(type(uid) is str and re.fullmatch(r'[1-9][0-9]{0,29}', uid) for uid in accounts.values()),
          'ONCE_APPROVAL_ACCOUNTS_INVALID')
    return grant


def _verify_technical_evidence(raw, grant):
    _need(sha256(raw).hexdigest() == grant['technical_evidence_sha256'], 'TECHNICAL_EVIDENCE_DIGEST_MISMATCH')
    try:
        return validate_evidence(raw, grant['source_sha256'], grant['runtime_sha256'])
    except ValueError as error:
        raise OnceBlocked(str(error)) from None


def _verify_claim(path, approval_digest):
    try:
        claim = _read(path, limit=128, mode=0o440)
    except FileNotFoundError:
        raise OnceBlocked('ONE_SHOT_CLAIM_MISSING') from None
    _need(claim == (approval_digest+'\n').encode('ascii'), 'ONE_SHOT_CLAIM_MISMATCH')


def _no_acl(paths):
    for offset in range(0, len(paths), 64):
        subset = paths[offset:offset + 64]
        result = subprocess.run(['/bin/ls', '-ldeb', *map(str, subset)], check=False,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}, timeout=10)
        lines = result.stdout.splitlines()
        _need(result.returncode == 0 and len(lines) == len(subset)
              and all(b'+' not in line.split(maxsplit=1)[0] for line in lines), 'SEALED_ACL_UNVERIFIED')


def _directory(path, *, owner=0, mode=None):
    info = path.lstat()
    _need(stat.S_ISDIR(info.st_mode) and info.st_uid == owner and not info.st_mode & 0o022
          and (mode is None or stat.S_IMODE(info.st_mode) == mode), 'SEALED_DIRECTORY_UNVERIFIED')


def _read(path, *, owner=0, limit=4_194_304, mode=None):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == owner
              and not info.st_mode & 0o022 and (mode is None or stat.S_IMODE(info.st_mode) == mode)
              and info.st_size <= limit, 'SEALED_FILE_UNVERIFIED')
        data = stream.read(limit + 1)
        _need(len(data) <= limit, 'SEALED_FILE_OVERSIZE')
        return data



def _hash_sealed(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
              and not info.st_mode & 0o022, 'SEALED_BUILD_FILE_UNVERIFIED')
        value = sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
        return value.hexdigest()

def _tree(path, manifest, *, allowed_extra=()):
    entries = _load(manifest)
    _need(type(entries) is dict and entries and len(entries) <= 40_000, 'SEALED_MANIFEST_INVALID')
    paths = [path]
    found = set()
    for directory, dirs, files in os.walk(path, followlinks=False):
        base = Path(directory)
        for name in dirs:
            child = base / name
            _directory(child)
            paths.append(child)
        for name in files:
            file = base / name
            key = file.relative_to(path).as_posix()
            if key not in allowed_extra:
                expected = entries.get(key)
                _need(_hex(expected) and _hash_sealed(file) == expected,
                      'SEALED_BUILD_HASH_MISMATCH')
                found.add(key)
            paths.append(file)
    _need(found == set(entries), 'SEALED_BUILD_FILES_MISMATCH')
    _no_acl(paths)


def loaded_runtime_images(runtime):
    import ctypes

    process = ctypes.CDLL(None)
    get_name = process._dyld_get_image_name
    get_name.argtypes = [ctypes.c_uint32]
    get_name.restype = ctypes.c_char_p
    count = process._dyld_image_count
    count.restype = ctypes.c_uint32
    names = {Path(os.fsdecode(get_name(i))).resolve() for i in range(count()) if get_name(i)}
    trusted = (runtime, Path('/System'), Path('/usr/lib'))
    _need(all(path.is_absolute() and any(path.is_relative_to(root) for root in trusted) for path in names),
          'NATIVE_LIBRARY_OUTSIDE_REVIEWED_RUNTIME')
    return len(names)


class OnceAuthority:
    """Require a protected approval and its bound evidence for authentication."""

    close_only = False
    close_venue = 'gate'

    def __init__(self):
        raise OnceBlocked('ROOT_SEALED_APPROVAL_REQUIRED')

    @classmethod
    def open(cls, *, recovery, close_only=False, close_venue='gate'):
        _need(close_venue in CLOSE_SCOPES and (close_only or close_venue=='gate')
              and type(close_only) is bool and sys.platform == 'darwin' and type(recovery) is bool and sys.flags.isolated
              and sys.dont_write_bytecode, 'ISOLATED_M4_RUNTIME_REQUIRED')
        import pwd

        try:
            identity = pwd.getpwnam('alpha_openai_exec')
        except KeyError:
            raise OnceBlocked('DEDICATED_OPENAI_EXECUTOR_REQUIRED') from None
        uid, gid = identity.pw_uid, identity.pw_gid
        _need(uid >= 500 and gid >= 500 and process_identity_matches(uid, gid),
              'DEDICATED_OPENAI_EXECUTOR_REQUIRED')
        for path in (*reversed(ROOT.parents), ROOT):
            _directory(path)
        _no_acl([*reversed(ROOT.parents), ROOT])
        disabled = ROOT / 'LIVE_DISABLED'
        _read(disabled, limit=128)
        _no_acl([disabled])
        close_approval, _ = CLOSE_CONTROLS[close_venue]
        approval_path = ROOT / (close_approval if close_only else 'approval.json')
        raw = _read(approval_path, limit=16_384, mode=0o440)
        now = time.time()
        grant = _approval_fields(raw, now=now, close_only=close_only, close_venue=close_venue, historical=recovery)
        if grant['schema'] == 2:
            evidence_dir = ROOT / TECHNICAL_EVIDENCE_DIR
            proof = evidence_dir / (grant['source_sha256'] + '.json')
            try:
                _directory(evidence_dir)
                proof_raw = _read(proof, limit=16_384, mode=0o440)
            except FileNotFoundError:
                raise OnceBlocked('TECHNICAL_EVIDENCE_MISSING') from None
            _no_acl([evidence_dir, proof])
            _verify_technical_evidence(proof_raw, grant)
        if close_only:
            original_raw = _read(ROOT / 'approval.json', limit=16_384, mode=0o440)
            original = _approval_fields(original_raw, now=now, historical=True)
            _need(sha256(original_raw).hexdigest() == grant['original_approval_sha256']
                  and original['run_id'] == grant['original_run_id'] and original['write_until'] < now
                  and all(original[k] == grant[k] for k in ('owner', 'accounts', 'runtime_sha256')),
                  'CLOSE_ORIGINAL_APPROVAL_REQUIRED')
        releases = ROOT / 'releases'
        package = releases / grant['source_sha256']
        runtime = ROOT / 'runtime'
        state = ROOT / 'state'
        secret_dir = ROOT / 'secrets'
        for folder in (releases, package, runtime, secret_dir):
            _directory(folder)
        _directory(state, owner=uid, mode=0o700)
        _no_acl([approval_path, releases, package, runtime, state, secret_dir])
        _need(Path(__file__).resolve() == package / 'experiments/openai_arbitrage/once_authority.py'
              and Path(sys.prefix).resolve() == runtime and Path(sys.base_prefix).resolve().is_relative_to(runtime)
              and Path(sys.executable).resolve().is_relative_to(runtime),
              'REVIEWED_INSTALLATION_REQUIRED')
        source_manifest = _read(package / 'SOURCE-MANIFEST.json')
        runtime_manifest = _read(ROOT / 'RUNTIME-MANIFEST.json', limit=16_777_216)
        _need(sha256(source_manifest).hexdigest() == grant['source_sha256']
              and sha256(runtime_manifest).hexdigest() == grant['runtime_sha256'], 'REVIEWED_MANIFEST_REQUIRED')
        _no_acl([ROOT / 'RUNTIME-MANIFEST.json', package / 'SOURCE-MANIFEST.json'])
        _tree(package, source_manifest, allowed_extra={'SOURCE-MANIFEST.json'})
        _tree(runtime, runtime_manifest)
        loaded_runtime_images(runtime)
        _need(all(Path(entry).is_absolute() and any(Path(entry).resolve().is_relative_to(base)
                                                   for base in (runtime, package)) for entry in sys.path),
              'PYTHON_IMPORT_PATH_OUTSIDE_REVIEWED_RUNTIME')
        # Refuse Python/native modules resolved from user-controlled paths.
        for name, module in tuple(sys.modules.items()):
            if name.split('.', 1)[0] not in {'nautilus_trader', 'msgspec', 'experiments', 'integrations', 'lib'}:
                continue
            for entry in ([module.__file__] if getattr(module, '__file__', None) else list(getattr(module, '__path__', ()))):
                _need(any(Path(entry).resolve().is_relative_to(base) for base in (runtime, package)),
                      'MODULE_OUTSIDE_REVIEWED_INSTALLATION')
        obj = object.__new__(cls)
        obj.grant, obj.approval_digest = grant, sha256(raw).hexdigest()
        obj.uid, obj.state, obj.recovery, obj.package = uid, state, recovery, package
        obj.wall, obj.mono = time.time(), time.monotonic()
        obj.closed, obj.close_only, obj.close_venue = False, close_only, close_venue
        obj.require('read')
        return obj

    def require(self, action):
        _need(action in {'read', 'submit', 'cancel'} and not self.closed, 'ONCE_AUTHORITY_CLOSED')
        close_approval, close_marker = CLOSE_CONTROLS[self.close_venue]
        approval = ROOT / (close_approval if self.close_only else 'approval.json')
        _need(os.getuid() == os.geteuid() == self.uid and
              sha256(_read(approval, limit=16_384, mode=0o440)).hexdigest() == self.approval_digest,
              'ONCE_APPROVAL_REVOKED')
        wall, mono = time.time(), time.monotonic()
        _need(self.grant['issued_at'] <= wall < self.grant['read_until']
              and abs((wall - self.wall) - (mono - self.mono)) < 2, 'ONCE_AUTHORITY_EXPIRED')
        if action != 'read':
            _need(self.grant['schema'] == 2 and not self.recovery, 'ONCE_READ_ONLY_RECOVERY')
            claims = ROOT / RUN_CLAIMS_DIR
            _directory(claims)
            claim = claims / (self.grant['run_id'] + '.claim')
            _verify_claim(claim, self.approval_digest)
            _no_acl([claims, claim])
        if self.close_only:
            _need(_read(ROOT/'STOP', limit=128, mode=0o440) == b'NO_NEW_ORDERS\n'
                  and _read(ROOT/'WRITE_CLOSED', limit=128, mode=0o440) == b'ONE_SHOT_WRITES_REVOKED\n',
                  'CLOSE_REQUIRES_STRATEGY_STOP')
            if action != 'read':
                _need(sha256(_read(ROOT/'approval.json', limit=16_384, mode=0o440)).hexdigest()
                      == self.grant['original_approval_sha256'], 'CLOSE_ORIGINAL_APPROVAL_CHANGED')
                _need(action == 'submit' and not self.recovery and wall < self.grant['write_until'],
                      'CLOSE_WRITE_EXPIRED_OR_CANCEL_DENIED')
                _need(all(not os.path.lexists(ROOT/controls[1]) for venue,controls in CLOSE_CONTROLS.items()
                          if venue != self.close_venue),'OTHER_CLOSE_WRITES_ACTIVE')
                marker = ROOT / close_marker
                _need(os.path.lexists(marker) and _read(marker, limit=128, mode=0o440)
                      == (self.approval_digest+'\n').encode('ascii'), 'CLOSE_WRITE_NOT_OPEN')
        else:
            if action != 'read':
                _need(not self.recovery and wall < self.grant['write_until']
                      and not os.path.lexists(ROOT / 'WRITE_CLOSED'), 'ONCE_WRITE_EXPIRED')
            if action == 'submit':
                _need(not os.path.lexists(ROOT / 'STOP'), 'OWNER_STOP_ACTIVE')
        if action == 'submit':
            processes = subprocess.run(['/bin/ps', '-axo', 'command='], check=True, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, timeout=2).stdout
            _need(not re.search(rb'(?:-m\s+openai_arb\.cli|openai_arb/cli\.py)\s+[^\n]*\blive(?:-once)?\b',
                                processes), 'LEGACY_TRADER_RUNNING')

    def verify_close_wire(self, wire):
        venue = self.close_venue
        scope = CLOSE_SCOPES[venue]
        symbol, quantity = scope[venue], scope['quantity']
        identifier = self.grant['run_id'] + '-' + venue
        token = sha256(f'{symbol}.{venue.upper()}:{identifier}'.encode()).hexdigest()
        payload = _load(wire.body)
        if venue == 'bitget':
            expected = dict(category='SPOT', symbol=symbol, side='buy', orderType='limit',
                            qty=quantity, timeInForce='fok', clientOid=token[:32])
            url = 'https://api.bitget.com/api/v3/trade/place-order'
            price_pattern = r'[1-9][0-9]{0,3}(?:\.[0-9]{1,2})?'
        else:
            expected = dict(currency_pair=symbol,account='unified',side='buy',type='limit',
                            amount=quantity,time_in_force='fok',text='t-'+token[:28],auto_borrow=False)
            url = 'https://api.gateio.ws/api/v4/spot/orders'
            price_pattern = r'[1-9][0-9]{0,3}(?:\.[0-9])?'
        _need(self.close_only and wire.method=='POST' and wire.scope.exchange==venue
              and wire.scope.market=='spot' and wire.scope.environment=='LIVE'
              and wire.scope.implementation=='openai_nautilus' and wire.channel=='REST' and wire.url==url
              and type(payload) is dict and {k:v for k,v in payload.items() if k!='price'}==expected
              and (venue!='gate' or payload['auto_borrow'] is False),'CLOSE_FINAL_WIRE_SCOPE_MISMATCH')
        price = payload.get('price')
        _need(type(price) is str and re.fullmatch(price_pattern,price)
              and Decimal(quantity)*Decimal(price)<=Decimal(self.grant['max_leg_usdt']),
              'CLOSE_FINAL_WIRE_LIMIT_INVALID')

    def credentials(self):
        self.require('read')
        path = ROOT / 'secrets/openai-live.json'
        _no_acl([path])
        value = _load(_read(path, owner=self.uid, mode=0o400, limit=8192))
        _need(type(value) is dict and set(value) == set(EXACT_SCOPE), 'CREDENTIAL_SCOPE_UNVERIFIED')
        for venue, fields in value.items():
            required = {'api_key', 'api_secret', 'passphrase'} if venue == 'bitget' else {'api_key', 'api_secret'}
            _need(type(fields) is dict and set(fields) == required and
                  all(type(v) is str and 0 < len(v) <= 512 and v.isascii() and v.isprintable() for v in fields.values()),
                  'CREDENTIAL_SCOPE_UNVERIFIED')
        return value

    def close(self):
        self.closed = True
