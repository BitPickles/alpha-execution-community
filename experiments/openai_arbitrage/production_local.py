"""Local owner broker after the protected supervisor has been installed."""
import ctypes
from contextlib import closing
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
from experiments.dashboard_v2.m4_launch_owner import desktop_owner_uid
from .mac_workspaces import MacWorkspace


OWNER_UID = desktop_owner_uid(installed=True)
LAYOUT = MacWorkspace.from_file(__file__)
BASE = LAYOUT.base
BOOTSTRAP = BASE/'openai-owner-bootstrap'
CONTROL = BASE/'openai-operator.sock'
LABEL = LAYOUT.broker
MAX_COMMAND = 4096
CREDENTIALS = {'bitget': {'api_key':'BITGET_API_KEY','api_secret':'BITGET_API_SECRET','passphrase':'BITGET_API_PASSPHRASE'},
               'gate': {'api_key':'GATE_API_KEY','api_secret':'GATE_API_SECRET'}}


def peer_identity(stream):
    raw = stream.getsockopt(0,6,32)  # Darwin LOCAL_PEERTOKEN
    token_type = ctypes.c_uint32 * 8
    token = token_type.from_buffer_copy(raw)
    lib = ctypes.CDLL('/usr/lib/libbsm.0.dylib')
    result = {}
    for name in ('auid','euid','ruid','pid','asid'):
        getter = getattr(lib,'audit_token_to_'+name)
        getter.argtypes = [token_type]
        getter.restype = ctypes.c_uint32
        result[name] = getter(token)
    return result


def is_console_owner(identity):
    if (identity['auid']!=OWNER_UID or identity['euid']!=OWNER_UID or identity['ruid']!=OWNER_UID
            or os.stat('/dev/console').st_uid!=OWNER_UID or identity['asid'] in (0,1,0xffffffff)):
        return False
    session = ctypes.CDLL('/System/Library/Frameworks/Security.framework/Security').SessionGetInfo
    session.argtypes = [ctypes.c_uint32,ctypes.POINTER(ctypes.c_uint32),ctypes.POINTER(ctypes.c_uint32)]
    session.restype = ctypes.c_int32
    identifier,flags = ctypes.c_uint32(),ctypes.c_uint32()
    return (session(identity['asid'],ctypes.byref(identifier),ctypes.byref(flags))==0
            and identity['asid']==identifier.value and bool(flags.value&0x10) and not flags.value&0x1000)


def scoped_broker(identity, layout):
    if identity['euid']!=0 or identity.get('ruid')!=0:
        return False
    if not layout.sid:
        return True
    try:
        job = subprocess.run(['/bin/launchctl','print','system/'+layout.broker],stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL,timeout=2,check=True)
    except (OSError, subprocess.SubprocessError):
        return False
    pid=re.search(rb'^\s*pid = ([1-9][0-9]*)\s*$',job.stdout,re.M)
    return bool(pid and int(pid[1])==identity['pid'])


def root_socket(*, layout=None):
    path = layout.control if layout else CONTROL
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=0 or stat.S_IMODE(info.st_mode)!=0o666:
        raise OSError('operator socket unavailable')
    stream = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
    try:
        stream.settimeout(3)
        stream.connect(str(path))
        identity = peer_identity(stream)
        scope = layout or LAYOUT
        if identity['euid']!=0 or scope.sid and not scoped_broker(identity,scope):
            raise OSError('operator socket identity')
        return stream
    except BaseException:
        stream.close()
        raise


def send_json(stream,row):
    stream.sendall(json.dumps(row,ensure_ascii=True,separators=(',', ':')).encode()+b'\n')


def receive_json(stream,limit=MAX_COMMAND):
    with stream.makefile('rb') as source:
        raw = source.readline(limit+1)
    if not raw.endswith(b'\n') or len(raw)>limit:
        raise ValueError('local message length')
    return json.loads(raw)


def operator_rpc(row, *, layout=None):
    with closing(root_socket(layout=layout) if layout else root_socket()) as stream:
        send_json(stream,row)
        return receive_json(stream)


def keychain_values():
    """Read the allow-listed entries using the macOS tool trusted by the login keychain."""
    login = Path.home() / 'Library/Keychains/login.keychain-db'
    values = {}
    for venue, accounts in CREDENTIALS.items():
        values[venue] = {}
        for field, label in accounts.items():
            try:
                result = subprocess.run(
                    ['/usr/bin/security', 'find-generic-password', '-s', 'openai-arb',
                     '-a', label, '-w', str(login)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    cwd='/', timeout=10, check=True,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            value = result.stdout.rstrip(b'\r\n')
            if not 0 < len(value) <= 512 or not all(32 <= byte <= 126 for byte in value):
                return None
            values[venue][field] = value.decode('ascii')
    return values


def credential_message(row):
    return (type(row) is dict and row.keys()==CREDENTIALS.keys()
            and all(type(row[v]) is dict and row[v].keys()==fields.keys()
                    and all(type(value) is str and 0<len(value)<=512 and value.isascii() and value.isprintable()
                            for value in row[v].values()) for v,fields in CREDENTIALS.items()))
