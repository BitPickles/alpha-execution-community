"""Absolute filesystem spellings for local I/O without changing stored path identities."""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote


def long_io(path):
    resolved = Path(os.path.abspath(path))
    name = str(resolved)
    if os.name == 'nt' and name[1:3] == ':\\':
        return Path('\\\\?\\' + name)
    return resolved


def sqlite_readonly_uri(path):
    local = long_io(path)
    if os.name == 'nt' and str(local).startswith('\\\\?\\'):
        # SQLite must decode the device prefix as part of the filename, not a URI host or query.
        return 'file:' + quote(str(local), safe='') + '?mode=ro'
    return local.as_uri() + '?mode=ro'


def atomic_write(path, data, *, replace=True):
    """Flush a new sibling before publishing it. Windows rename preserves an existing destination."""
    stream = NamedTemporaryFile(dir=path.parent, prefix='.', suffix='.tmp', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            temporary.rename(path)
    finally:
        temporary.unlink(missing_ok=True)
