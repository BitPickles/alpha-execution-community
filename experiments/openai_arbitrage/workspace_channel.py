"""Same-machine strategy decisions, authenticated at both ends with Darwin peer credentials."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, time_ns

from .production_local import is_console_owner, peer_identity, receive_json, scoped_broker, send_json
from .mac_workspaces import MacWorkspace


LAYOUT = MacWorkspace.from_file(__file__)
SOCKET = LAYOUT.socket


class WorkerChannel:
    def __init__(self, layout=None):
        self.verified = None
        self.layout = layout

    def _verify(self, stream):
        import pwd
        peer = peer_identity(stream)
        uid = pwd.getpwnam('alpha_openai_exec').pw_uid
        if peer['ruid'] != uid or peer['euid'] != uid:
            raise OSError('WORKSPACE_WORKER_IDENTITY_UNVERIFIED')
        pid = peer['pid']
        if self.verified and self.verified[0] == pid and monotonic() < self.verified[1]:
            return
        try:
            parent = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'ppid='], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=2, check=True).stdout.strip()
            job = subprocess.run(['/bin/launchctl','print','system/'+(self.layout or LAYOUT).managed],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=True)
        except subprocess.SubprocessError as error:
            raise OSError('WORKSPACE_WORKER_IDENTITY_UNVERIFIED') from error
        supervisor = re.search(rb'^\s*pid = ([1-9][0-9]*)\s*$', job.stdout, re.M)
        if not supervisor or supervisor[1] != parent:
            raise OSError('WORKSPACE_WORKER_IDENTITY_UNVERIFIED')
        self.verified = pid, monotonic() + 5

    @contextmanager
    def connected(self):
        if sys.platform != 'darwin':
            raise OSError('WORKSPACE_RUNTIME_UNAVAILABLE')
        try:
            with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as stream:
                stream.settimeout(3)
                stream.connect(str(self.layout.socket if self.layout else SOCKET))
                self._verify(stream)
                yield stream
        except (subprocess.SubprocessError, KeyError) as error:
            raise OSError('WORKSPACE_WORKER_IDENTITY_UNVERIFIED') from error

    def __call__(self, request):
        with self.connected() as stream:
            send_json(stream, request)
            observation = request.get('action') in ('workspace-history','workspace-observation','workspace-group-status',
                'workspace-group-receipt','workspace-group-original','workspace-group-control')
            result = receive_json(stream,1_048_576) if observation else receive_json(stream)
        if type(result) is not dict or result.keys() != {'code','result'} or type(result['result']) is not dict:
            raise ValueError('WORKSPACE_REPLY_UNVERIFIED')
        return result['code'], result['result']


@contextmanager
def authorization_permit(request, installed):
    """Called by the root broker only, around the single durable owner-grant write."""
    with WorkerChannel().connected() as stream:
        row = dict(action='workspace-grant-check', id=request['id'], review=request['review'],
                   source=installed['source'], revision=installed['revision'],runtime=installed['runtime'])
        send_json(stream,row)
        permit = receive_json(stream)
        now = time_ns() // 1_000_000
        if (type(permit) is not dict or permit.get('id') != row['id'] or permit.get('review') != row['review']
                or permit.get('status') != 'PERMITTED' or type(permit.get('until')) is not int
                or not 0 < permit['until'] - now <= 2_000):
            raise ValueError('WORKSPACE_GRANT_UNVERIFIED')
        yield permit['until']
        send_json(stream, dict(complete=row['id']))
        if receive_json(stream) != {'released':row['id']}:
            raise ValueError('WORKSPACE_GRANT_UNVERIFIED')


def _serve(server, stop, handle, role_of, grant):
    while not stop.is_set():
        try:
            stream, _ = server.accept()
        except TimeoutError:
            continue
        except OSError:
            return
        with stream:
            try:
                stream.settimeout(2)
                role = role_of(stream)
                if role == 'owner':
                    status, result = handle(receive_json(stream))
                    send_json(stream, dict(code=status, result=result))
                elif role == 'broker':
                    row = receive_json(stream)
                    with grant(row) as permit:
                        send_json(stream,permit)
                        stream.settimeout(max(.01,(permit['until']-time_ns()//1_000_000)/1000))
                        if receive_json(stream) != {'complete':permit['id']}:
                            raise ValueError('WORKSPACE_GRANT_UNVERIFIED')
                    send_json(stream, {'released':permit['id']})
            except (OSError, ValueError, RuntimeError, TypeError):
                continue


def _role(stream):
    identity = peer_identity(stream)
    if identity['ruid'] == identity['euid'] == 0:
        return 'broker' if scoped_broker(identity,LAYOUT) else None
    return 'owner' if is_console_owner(identity) else None


@contextmanager
def workspace_listener(operator, *, observer_request=None):
    """The worker's existing instance lock serializes acquisition and stale socket recovery."""
    if sys.platform != 'darwin':
        yield
        return
    with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as server:
        owned = None
        try:
            if os.path.lexists(SOCKET):
                old = SOCKET.lstat()
                if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
                    raise OSError('WORKSPACE_WORKER_SOCKET_OCCUPIED')
                # A live endpoint remains authoritative. Only remove our own stale socket.
                with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as probe:
                    probe.settimeout(.2)
                    try:
                        probe.connect(str(SOCKET))
                    except ConnectionRefusedError:
                        if SOCKET.lstat().st_ino == old.st_ino:
                            SOCKET.unlink()
                    else:
                        raise OSError('WORKSPACE_WORKER_SOCKET_OCCUPIED')
            server.bind(str(SOCKET))
            owned = SOCKET.lstat()
            server.listen(12)
            server.settimeout(.25)
            os.chmod(SOCKET, 0o666)
        except OSError:
            # Existing order reconciliation can still operate while the local product shows the blocked connection.
            yield
            return
        stop = Event()
        def handle(row):
            if observer_request is not None and isinstance(row,dict):
                observed=observer_request(row)
                if observed is not None:
                    return observed
            return operator.request(row)
        thread = Thread(target=_serve,args=(server, stop, handle, _role, operator.grant_permit),
                        name='native-strategy-requests',daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            server.close()
            thread.join(3)
            try:
                current = SOCKET.lstat()
                if (current.st_ino,current.st_uid) == (owned.st_ino,owned.st_uid):
                    SOCKET.unlink()
            except FileNotFoundError:
                pass
