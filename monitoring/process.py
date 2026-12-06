"""Single-instance lock for workers that share one state directory."""
from contextlib import contextmanager
import os
from pathlib import Path
from shutil import which
import sys


def configure_local_node():
    """A graphical login agent can use the installation that also serves its MCP clients."""
    bundled = Path(__file__).resolve().parents[1]/'runtime-tools/bin'
    executable = 'node.exe' if sys.platform == 'win32' else 'node'
    if sys.platform in ('win32', 'darwin') and (bundled / executable).is_file():
        path = os.environ.get('PATH',os.defpath).split(os.pathsep)
        os.environ['PATH'] = os.pathsep.join([str(bundled),*(part for part in path if part!=str(bundled))])
        return
    if sys.platform == "darwin" and not which("node"):
        path = os.environ.get("PATH", os.defpath)
        executable = which("node", path="/opt/homebrew/bin:/usr/local/bin")
        if executable:
            os.environ["PATH"] = os.pathsep.join((path, os.path.dirname(executable)))


@contextmanager
def instance_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"1")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError("该监控数据目录已有运行实例") from error
        yield lock
