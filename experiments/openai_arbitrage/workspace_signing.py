"""A short credential-version lease for the exact installed signers, independent of permission to open a group."""
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import re
from secrets import token_hex
import socket
import sqlite3
import stat
from threading import Lock
from time import monotonic,time_ns

from monitoring.contracts import Problem
from .production_local import is_console_owner,peer_identity,receive_json,send_json
from .production_risk import ProductionBlocked,require
from .workspace_binding import canonical,challenge


SIGNING_REQUIRED = 'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED'
MAX_LEASE_MS = 1_600


def _now():
    return time_ns()//1_000_000


def _digest(row):
    return sha256(canonical(['alpha-current-signer-lease-v1',row['scope'],row['nonce'],row['expiresAtMs']])).hexdigest()


def issue(accounts,spec,row):
    require(type(row) is dict and row.keys()=={'scope','nonce','expiresAtMs'} and spec
            and row['scope']==challenge(spec) and type(row['nonce']) is str and re.fullmatch('[0-9a-f]{32}',row['nonce'])
            and type(row['expiresAtMs']) is int and 0<row['expiresAtMs']-_now()<=MAX_LEASE_MS,SIGNING_REQUIRED)
    with accounts.hold_live_legs(spec['legs'],challenge=_digest(row),lease_until_ms=row['expiresAtMs']) as proofs:
        return dict(row,proofs=proofs)


def _path(scope):
    require(type(scope) is str and re.fullmatch('[0-9a-f]{64}',scope),SIGNING_REQUIRED)
    return Path('/private/tmp')/('alpha-ws-key-'+scope+'.sock')


def request(row):
    path = _path(row['scope'])
    with closing(socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)) as stream:
        stream.settimeout(1.2)
        stream.connect(str(path))
        require(is_console_owner(peer_identity(stream)),SIGNING_REQUIRED)
        send_json(stream,row)
        return receive_json(stream,1024)


class SignerLease:
    def __init__(self,scope,ids,signers,exchange=request):
        self.scope,self.ids,self.signers,self.exchange = scope,ids,signers,exchange
        self.lock = Lock()
        self.until,self.monotonic_until = 0,0.

    def valid(self):
        return 0 < self.until-_now() <= MAX_LEASE_MS and monotonic()<self.monotonic_until

    def at_dispatch(self):
        # After the native journal commits the attempt, a refresh could outlive the final market check.
        require(self.valid(),SIGNING_REQUIRED)

    def check(self):
        with self.lock:
            now = _now()
            if self.valid() and self.until-now>200:
                return
            deadline = monotonic()+MAX_LEASE_MS/1000
            row = dict(scope=self.scope,nonce=token_hex(16),expiresAtMs=now+MAX_LEASE_MS)
            try:
                signed = self.exchange(row)
            except (OSError,ValueError,RuntimeError,Problem):
                raise ProductionBlocked(SIGNING_REQUIRED) from None
            proofs = signed.get('proofs') if type(signed) is dict else None
            require(type(proofs) is dict and signed==dict(row,proofs=proofs)
                    and proofs.keys()==self.signers.keys()==self.ids.keys()=={'gate','bitget'}
                    and all(s.matches(_digest(row),self.ids[v],proofs[v]) for v,s in self.signers.items())
                    and _now()<row['expiresAtMs'] and monotonic()<deadline,SIGNING_REQUIRED)
            self.until,self.monotonic_until = row['expiresAtMs'],deadline


def _worker(stream):
    import grp,pwd
    peer = peer_identity(stream)
    account = pwd.getpwnam('alpha_openai_exec')
    return (peer['euid']==peer['ruid']==account.pw_uid==account.pw_gid and account.pw_uid>=620
            and account.pw_shell=='/usr/bin/false' and grp.getgrgid(account.pw_gid).gr_name=='alpha_openai_exec'
            and grp.getgrnam('admin').gr_gid not in os.getgrouplist(account.pw_name,account.pw_gid))


def _serve(server,stop,accounts,current,scope,worker_channel=None):
    while not stop.is_set():
        try:
            stream,_ = server.accept()
        except TimeoutError:
            spec = current()
            if not spec or challenge(spec)!=scope:
                return
            continue
        with stream:
            try:
                stream.settimeout(1.2)
                if _worker(stream):
                    if worker_channel is not None:
                        worker_channel._verify(stream)
                    send_json(stream,issue(accounts,current(),receive_json(stream,512)))
            except (OSError,ValueError,RuntimeError,KeyError,sqlite3.Error):
                continue


def owner_listener(accounts,current,stop,*,layout=None):
    """Only the owner workbench holding this installed scope serves the dedicated native process."""
    from .workspace_channel import WorkerChannel
    worker_channel=WorkerChannel(layout) if layout is not None else None
    while not stop.is_set():
        try:
            spec = current()
            if spec:
                scope = challenge(spec)
                path = _path(scope)
                with closing(socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)) as server:
                    if os.path.lexists(path):
                        old = path.lstat()
                        require(stat.S_ISSOCK(old.st_mode) and old.st_uid==os.getuid(),SIGNING_REQUIRED)
                        with closing(socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)) as probe:
                            probe.settimeout(.15)
                            try:
                                probe.connect(str(path))
                            except ConnectionRefusedError:
                                if path.lstat().st_ino==old.st_ino:
                                    path.unlink()
                            else:
                                raise OSError('credential listener already running')
                    server.bind(str(path))
                    owned = path.lstat()
                    try:
                        os.chmod(path,0o666)
                        server.listen(8)
                        server.settimeout(.5)
                        _serve(server,stop,accounts,current,scope,worker_channel)
                    finally:
                        if os.path.lexists(path) and path.lstat().st_ino==owned.st_ino:
                            path.unlink()
        except (OSError,ValueError,RuntimeError,KeyError,sqlite3.Error):
            pass
        stop.wait(.75)
