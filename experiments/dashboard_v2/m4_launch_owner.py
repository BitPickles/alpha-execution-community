"""Fixed macOS-authorized entry point for the sealed M4 production launcher."""

from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
from tempfile import TemporaryDirectory
from time import time
from types import ModuleType


ROOT = Path('/Library/AlphaExecutionCommunity/openai-production')
DESKTOP_OWNER = 'openai-workspace-owner.uid'


def desktop_owner_uid(*, installed=False):
    """The kernel identifies the first desktop owner; the protected installation pins that user thereafter."""
    if sys.platform != 'darwin':
        return None
    directory = ROOT.parent
    try:
        for parent in (*reversed(directory.parents), directory):
            if parent == directory and not os.path.lexists(parent):
                break
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return None
        pin = directory / DESKTOP_OWNER
        if os.path.lexists(pin):
            with os.fdopen(os.open(pin, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
                info, raw = os.fstat(file.fileno()), file.read(12)
            if (not stat.S_ISREG(info.st_mode) or (info.st_uid, info.st_nlink, stat.S_IMODE(info.st_mode)) != (0, 1, 0o444)
                    or not re.fullmatch(rb'[1-9][0-9]{2,9}\n', raw)):
                return None
            uid = int(raw)
            return uid if 500 <= uid < 2**31 else None
        try:
            info = (directory / 'openai-dashboard-owner.access').lstat()
        except FileNotFoundError:
            if installed or os.path.lexists(ROOT):
                return None
            uid = os.stat('/dev/console').st_uid
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o400:
                return None
            uid = info.st_uid
        return uid if 500 <= uid < 2**31 else None
    except OSError:
        return None


OWNER_UID = desktop_owner_uid()


def pin_workspace_owner():
    need(OWNER_UID is not None and os.geteuid() == 0 and desktop_owner_uid() == OWNER_UID,
         'M4_OWNER_DESKTOP_REQUIRED')
    target = ROOT.parent / DESKTOP_OWNER
    if not os.path.lexists(target):
        with TemporaryDirectory(dir=ROOT.parent) as folder:
            temporary = Path(folder) / 'owner'
            with temporary.open('xb') as file:
                os.fchmod(file.fileno(), 0o444)
                file.write(f'{OWNER_UID}\n'.encode('ascii'))
                file.flush()
                os.fsync(file.fileno())
            try:
                os.link(temporary, target)
            except FileExistsError:
                pass
    need(desktop_owner_uid(installed=True) == OWNER_UID, 'M4_OWNER_DESKTOP_REQUIRED')
DURATIONS = {'1h': 3_600, '8h': 28_800, '24h': 86_400, 'open': None}
HELPERS = ('install_openai_observer_m4', 'prepare_openai_once_m4', 'run_openai_once_m4_owner',
           'prepare_openai_production_m4')


class LaunchBlocked(RuntimeError):
    pass


def need(condition, reason):
    if not condition:
        raise LaunchBlocked(reason)


def check_owner_peer(stream, expected_pid):
    import ctypes

    reason = 'M4_OWNER_DESKTOP_REQUIRED'
    need(sys.platform == 'darwin' and os.geteuid() == 0 and os.stat('/dev/console').st_uid == OWNER_UID, reason)
    # Darwin sys/un.h LOCAL_PEERTOKEN. The audit identity and session come from
    # the connected peer's kernel token, never the AppleScript or its arguments.
    token_type = ctypes.c_uint32 * 8
    raw = stream.getsockopt(0, 6, ctypes.sizeof(token_type))
    need(len(raw) == ctypes.sizeof(token_type), reason)
    token = token_type.from_buffer_copy(raw)
    audit = ctypes.CDLL('/usr/lib/libbsm.0.dylib')
    def field(name):
        getter = getattr(audit, 'audit_token_to_' + name)
        getter.argtypes = [token_type]
        getter.restype = ctypes.c_uint32
        return getter(token)
    need(field('auid') == field('euid') == field('ruid') == OWNER_UID
         and field('pid') == expected_pid, reason)
    session = ctypes.CDLL('/System/Library/Frameworks/Security.framework/Security').SessionGetInfo
    session.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
    session.restype = ctypes.c_int32
    identifier, flags = ctypes.c_uint(), ctypes.c_uint()
    audit_session = field('asid')
    need(audit_session not in (0, 1, 0xffffffff)
         and session(audit_session, ctypes.byref(identifier), ctypes.byref(flags)) == 0
         and audit_session == identifier.value
         and flags.value & 0x10 and not flags.value & 0x1000, reason)
    # A closed owner process cannot continue authorizing privileged work.
    stream.setblocking(False)
    try:
        state = stream.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        return
    finally:
        stream.settimeout(5)
    need(state != b'', reason)


def connect_owner(path, pid):
    reason = 'M4_OWNER_DESKTOP_REQUIRED'
    need(re.fullmatch(r'/private/tmp/alpha-m4-[a-z0-9_]{8}/owner.sock', path)
         and re.fullmatch(r'[1-9][0-9]{0,8}', pid), reason)
    endpoint = Path(path)
    directory = endpoint.parent.lstat()
    info = endpoint.lstat()
    need(stat.S_ISDIR(directory.st_mode) and stat.S_ISSOCK(info.st_mode)
         and directory.st_uid == info.st_uid == OWNER_UID
         and stat.S_IMODE(directory.st_mode) == 0o700, reason)
    stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        stream.settimeout(5)
        stream.connect(path)
        # The owner listener stays available until the command exits.
        check_owner_peer(stream, int(pid))
        return stream
    except BaseException:
        stream.close()
        raise


def owner_keychain(stream):
    stream.settimeout(390)
    try:
        stream.sendall(b'keychain\n')
        with stream.makefile('rb') as source:
            raw = source.readline(8193)
        if not 0 < len(raw) <= 8192:
            raise LaunchBlocked('M4_LOCAL_KEYCHAIN_ACCESS_REQUIRED')
        credentials = json.loads(raw)
        fields = {'bitget': {'api_key', 'api_secret', 'passphrase'}, 'gate': {'api_key', 'api_secret'}}
        need(type(credentials) is dict and credentials.keys() == fields.keys()
             and all(type(credentials[v]) is dict and credentials[v].keys() == keys
                     and all(type(value) is str and 0 < len(value) <= 512 and value.isascii() and value.isprintable()
                             for value in credentials[v].values()) for v, keys in fields.items()),
             'M4_LOCAL_KEYCHAIN_ACCESS_REQUIRED')
        return credentials
    except (OSError, ValueError):
        raise LaunchBlocked('M4_LOCAL_KEYCHAIN_ACCESS_REQUIRED') from None
    finally:
        stream.settimeout(5)


def sealed_file(path, limit):
    reason = 'PRODUCTION_INSTALLED_SOURCE_UNVERIFIED'
    for parent in reversed(path.parents):
        info = parent.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022, reason)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        info = os.fstat(file.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
             and info.st_nlink == 1, reason)
        raw = file.read(limit + 1)
        need(len(raw) <= limit, reason)
        return raw


def load_installed_launcher(revision):
    grant = json.loads(sealed_file(ROOT / 'preflight.json', 16_384))
    digest = grant['source']
    need((revision is None or grant['revision'] == revision) and re.fullmatch('[0-9a-f]{40}', grant['revision'])
         and re.fullmatch('[0-9a-f]{64}', digest),
         'PRODUCTION_INSTALLED_REVISION_CHANGED')
    package = ROOT / 'releases' / digest
    manifest = sealed_file(package / 'SOURCE-MANIFEST.json', 16_777_216)
    need(sha256(manifest).hexdigest() == digest, 'PRODUCTION_INSTALLED_SOURCE_UNVERIFIED')
    entries = json.loads(manifest)
    sources = {}
    for name in HELPERS:
        relative = f'scripts/{name}.py'
        raw = sealed_file(package / relative, 524_288)
        need(sha256(raw).hexdigest() == entries[relative], 'PRODUCTION_INSTALLED_SOURCE_UNVERIFIED')
        sources[name] = raw
    for name, raw in sources.items():
        module = ModuleType(name)
        module.__file__ = str(package / 'scripts' / (name + '.py'))
        sys.modules[name] = module
        exec(compile(raw, module.__file__, 'exec'), module.__dict__)
        if name in ('prepare_openai_once_m4', 'run_openai_once_m4_owner'):
            module.OWNER_UID = OWNER_UID
    return sys.modules[HELPERS[-1]], digest


def restore_unconsumed_approval(deploy, activation):
    # Roll back only the decision created by this request, with the service safely stopped.
    path = deploy.ROOT / 'approval.json'
    if os.path.lexists(path):
        raw = deploy.read_file(path, mode=0o440, limit=16_384)
        if json.loads(raw).get('activation') == activation and not os.path.lexists(deploy.STATE / (activation + '.claim')):
            deploy._stopped()
            need(not deploy._registered('system/' + deploy.LIVE_LABEL), 'PRODUCTION_DAEMON_ALREADY_REGISTERED')
            path.unlink()


def authorize_and_start(deploy, revision, digest, duration, check_owner):
    import pwd

    # Both protected operations use the same control lock. Retain it across the handoff.
    lock, owner_check = deploy._control_lock, deploy.console_owner
    with lock():
        deploy._control_lock = nullcontext
        deploy.console_owner = check_owner
        try:
            deploy._once_stopped()
            deploy._stopped()
            uid, _, _ = deploy.installation(deploy.sealed)
            _, job, grant = deploy._verified_daemon(True)
            need(grant['revision'] == revision and grant['source'] == digest,
                 'PRODUCTION_INSTALLED_REVISION_CHANGED')
            need(deploy._registered(job) and not deploy._registered('system/' + deploy.LIVE_LABEL),
                 'PRODUCTION_PROTECTED_PREFLIGHT_REQUIRED')
            facts = deploy._wait_preflight(grant, uid)
            need(facts['gateKeyScope'] == 'VERIFIED', 'PRODUCTION_GATE_MINIMUM_SCOPE_UNVERIFIED')
            limits = dict(deploy._recovery_limits(grant, uid))
            limits.pop('replaceUnusedBudget', None)
            lifetime = DURATIONS[duration]
            decision = dict(kind='OPENAI_CONTINUOUS_PRODUCTION_APPROVED', revision=revision, scope=deploy.SCOPE,
                            expiresAt=None if lifetime is None else int(time()) + lifetime, limits=limits)
            if lifetime is None:
                decision['authorizationId'] = deploy.token_hex(16)
            raw = deploy.encode(decision)
            activation = sha256(raw).hexdigest()
            deploy._archive_consumed_approval(grant, uid)
            try:
                with TemporaryDirectory(dir=deploy.ROOT, prefix='.dashboard-decision-') as name:
                    target = Path(name) / 'decision.json'
                    deploy.sealed.write_file(target, raw, OWNER_UID, pwd.getpwuid(OWNER_UID).pw_gid, 0o600)
                    result = deploy.authorize(target, activation)
                need(result == dict(status='AUTHORIZED_STOPPED', revision=revision, writeEnabled=False),
                     'PRODUCTION_OWNER_DECISION_UNVERIFIED')
                result = deploy.start()
                need(result['status'] == 'START_REQUESTED' and result['revision'] == revision,
                     'PRODUCTION_START_UNAVAILABLE')
                return
            except BaseException:
                restore_unconsumed_approval(deploy, activation)
                raise
        finally:
            deploy._control_lock = lock
            deploy.console_owner = owner_check


def start_read_only_monitor(deploy, digest):
    deploy._once_stopped()
    uid, gid, _ = deploy.installation(deploy.sealed)
    with deploy._control_lock():
        daemon, job, grant = deploy._verified_daemon(True)
        need(grant['source'] == digest, 'PRODUCTION_INSTALLED_REVISION_CHANGED')
        need(not deploy._registered(job) and not deploy._registered('system/' + deploy.LIVE_LABEL),
             'PRODUCTION_MONITOR_SUPERVISED')
        # launchd registrations disappear on reboot. Reinstate the STOP marker
        # before handing any credentials to a fresh read-only daemon.
        deploy._stop_locked(gid)
        evidence = json.loads(deploy.read_file(deploy.ROOT / 'technical-evidence.json',
                                               mode=0o440, limit=16_384))
        expected = dict(schema=1, source=digest, runtime=grant['runtime'], scope=deploy.SCOPE,
                        signedWire='PASS', serviceLifecycle='PASS', authenticatedReads='PASS', faultRecovery='PASS')
        need(evidence == expected, 'PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED')
        deploy._dashboard_access(gid)
        payload = deploy.encode(deploy.local_keychain())
        try:
            with deploy._credential_listener(gid) as server:
                deploy.sealed.command('/bin/launchctl', 'bootstrap', 'system', str(daemon))
                deploy.sealed.command('/bin/launchctl', 'kickstart', job)
                deploy._handoff_once(server, payload, job, uid, gid)
        except BaseException:
            deploy._bootout(job)
            raise


def main(revision, duration, path, pid):
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    try:
        monitor = revision == '-' and duration == 'monitor'
        need(monitor or re.fullmatch('[0-9a-f]{40}', revision) and duration in DURATIONS, 'INVALID_REQUEST')
        with connect_owner(path, pid) as stream:
            deploy, digest = load_installed_launcher(None if monitor else revision)
            deploy.local_keychain = lambda: owner_keychain(stream)
            try:
                if monitor:
                    start_read_only_monitor(deploy, digest)
                else:
                    authorize_and_start(deploy, revision, digest, duration,
                                        lambda: check_owner_peer(stream, int(pid)))
            except (deploy.sealed.Blocked, sys.modules['run_openai_once_m4_owner'].Blocked) as error:
                raise LaunchBlocked(str(error)) from None
        return {'status': 'MONITOR_READY' if monitor else 'START_REQUESTED'}
    except LaunchBlocked as error:
        return {'status': 'BLOCKED', 'reason': str(error)}
    except (OSError, KeyError, TypeError, ValueError):
        return {'status': 'BLOCKED', 'reason': 'PRODUCTION_START_UNAVAILABLE'}


if __name__ == '__main__':
    print(json.dumps(main(*sys.argv[1:])))
