"""Open the local owner dashboard without putting its access token in argv."""
from argparse import ArgumentParser
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from secrets import token_hex
from tempfile import TemporaryDirectory


def workspace_access(*,create=False):
    """Open the owner's private workbench before the first protected worker has been installed."""
    if (sys.platform!='darwin' or os.getuid()!=os.geteuid() or os.getuid()<500
            or os.stat('/dev/console').st_uid!=os.getuid()):
        raise PermissionError('请从本机所有者桌面打开工作台。')
    base = Path.home()/'Library/Application Support/AlphaExecutionCommunity/Dashboard/workspace-access'
    if create:
        base.mkdir(mode=0o700,parents=True,exist_ok=True)
    info = base.lstat()
    if base.resolve(strict=True)!=base or not stat.S_ISDIR(info.st_mode) or (info.st_uid,stat.S_IMODE(info.st_mode))!=(os.getuid(),0o700):
        raise PermissionError('本机工作台所有者入口不可用。')
    path = base/'owner'
    if create and not os.path.lexists(path):
        with TemporaryDirectory(dir=base) as directory:
            temp = Path(directory)/'owner'
            with temp.open('xb') as stream:
                os.fchmod(stream.fileno(),0o400)
                stream.write((token_hex(32)+'\n').encode('ascii'))
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp,path)
            except FileExistsError:
                pass
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        info = os.fstat(stream.fileno())
        raw = stream.read(66)
    if (not stat.S_ISREG(info.st_mode) or (info.st_uid,info.st_nlink,stat.S_IMODE(info.st_mode))!=(os.getuid(),1,0o400)
            or not re.fullmatch(rb'[a-f0-9]{64}\n',raw)):
        raise PermissionError('本机工作台所有者入口不可用。')
    return raw[:-1].decode('ascii')


def owner_access():
    if (sys.platform != 'darwin' or os.getuid()<500 or os.getuid()!=os.geteuid()
            or os.stat('/dev/console').st_uid!=os.getuid()):
        raise SystemExit('Open the Dashboard as the workstation owner.')
    path = Path('/Library/AlphaExecutionCommunity/openai-dashboard-owner.access')
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or (info.st_uid,info.st_nlink,stat.S_IMODE(info.st_mode))!=(os.getuid(),1,0o400):
            raise SystemExit('The private Dashboard access file is unavailable.')
        raw = source.read(66)
    if not re.fullmatch(rb'[a-f0-9]{64}\n',raw):
        raise SystemExit('The private Dashboard access file is invalid.')
    return raw[:-1].decode('ascii')


def open_workspace(port, *, observer=False):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('工作台端口无效。')
    if observer:
        try:
            access = owner_access()
        except FileNotFoundError:
            raise SystemExit('本机执行服务尚未准备。') from None
    else:
        access = workspace_access(create=True)
    cmd = f'open location "http://127.0.0.1:{port}/#access='+access+'"\n'
    result = subprocess.run(['/usr/bin/osascript','-'],input=cmd,text=True,capture_output=True,timeout=10)
    if result.returncode:
        raise SystemExit('macOS could not open the private Dashboard.')


def main():
    parser = ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--v2', action='store_true', help='open the local production Dashboard (default)')
    modes.add_argument('--observer', action='store_true', help='open the underlying observer for diagnostics')
    args = parser.parse_args()
    open_workspace(8803 if args.observer else 8913, observer=args.observer)


if __name__ == '__main__':
    main()
