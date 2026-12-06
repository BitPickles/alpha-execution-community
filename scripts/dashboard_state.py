"""Copy or restore stopped Dashboard SQLite stores without opening credentials."""

import argparse
from contextlib import ExitStack, closing
from hashlib import file_digest
import json
from pathlib import Path
import re
from shutil import copyfile, rmtree
import sqlite3
from tempfile import mkdtemp

from experiments.dashboard_v2.version import DASHBOARD_VERSION
from experiments.dashboard_v2.operations_api import default_workspace
from monitoring.process import instance_lock


LOCKS = {"monitor": "monitoring.lock", "terminal": "terminal.lock", "accounts": "account-center.lock",
         "operations": "operations.lock"}
FILES = {"monitor": {"monitoring.sqlite3", "market-cache.sqlite3"},
         "terminal": {"terminal.sqlite3", "plan.sqlite3", "fixture.sqlite3"},
         "accounts": {"account-center.sqlite3"},
         "operations": {"platform.sqlite3", "receipt-tape.sqlite3", "plan-lab.sqlite3", "venue-fixture.sqlite3"}}


def checked_path(path):
    path = path.absolute()
    for component in (path, *path.parents):
        if component.is_symlink() or getattr(component, "is_junction", lambda: False)():
            raise ValueError("Dashboard state paths must use ordinary local files and directories")
    if path.anchor.startswith("\\\\"):
        raise ValueError("Dashboard state paths must be local")
    return path.resolve()


def sqlite_snapshot(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original, \
            closing(sqlite3.connect(target)) as backup:
        original.backup(backup)
        if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def legal_file(store, relative):
    if relative.name not in FILES[store]:
        return False
    if store == "operations":
        if len(relative.parts) == 1:
            return relative.name in {"platform.sqlite3", "receipt-tape.sqlite3"}
        return (len(relative.parts) == 4 and relative.parts[0] == "paired"
                and re.fullmatch(r"[0-9a-f]{32}", relative.parts[1]) is not None
                and re.fullmatch(r"g-[0-9a-f]{32}", relative.parts[2]) is not None
                and relative.name in {"plan-lab.sqlite3", "venue-fixture.sqlite3"})
    if len(relative.parts) == 1:
        return relative.name not in {"plan.sqlite3", "fixture.sqlite3"}
    return (store == "terminal" and len(relative.parts) == 2 and len(relative.parts[0]) == 32
            and all(character in "0123456789abcdef" for character in relative.parts[0])
            and relative.name in {"plan.sqlite3", "fixture.sqlite3"})


def save(backup, stores):
    if backup.exists():
        raise ValueError("Choose a new backup folder")
    backup.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(mkdtemp(prefix="dashboard-backup-", dir=backup.parent))
    try:
        files = {}
        with ExitStack() as locks:
            for name, root in stores.items():
                if root.is_dir():
                    locks.enter_context(instance_lock(checked_path(root / LOCKS[name])))
            for name, root in stores.items():
                candidates = list(root.glob("*.sqlite3"))
                if name == "terminal":
                    candidates.extend(root.glob("*/*.sqlite3"))
                elif name == "operations":
                    candidates.extend(root.glob("paired/*/*/*.sqlite3"))
                for source in sorted(candidates):
                    relative = source.relative_to(root)
                    if not legal_file(name, relative):
                        continue
                    key = Path(name) / relative
                    target = stage / key
                    sqlite_snapshot(checked_path(source), target)
                    files[key.as_posix()] = digest(target)
        if not files:
            raise ValueError("No Dashboard stores found at the supplied paths")
        (stage / "manifest.json").write_text(json.dumps({"format": 1, "version": DASHBOARD_VERSION,
            "files": files}, indent=2) + "\n", encoding="utf-8")
        stage.rename(backup)
    finally:
        if stage.is_dir():
            rmtree(stage)


def restore(backup, stores):
    manifest = json.loads(checked_path(backup / "manifest.json").read_text(encoding="utf-8"))
    if manifest["format"] != 1 or not manifest["files"]:
        raise ValueError("Unrecognized Dashboard backup")
    if not any(key.startswith("operations/") for key in manifest["files"]):
        stores = {name: path for name, path in stores.items() if name != "operations"}
    if any(root.exists() for root in stores.values()):
        raise ValueError("Restore into new data directories to preserve current state")
    staged = {}
    installed = []
    try:
        for name, root in stores.items():
            root.parent.mkdir(parents=True, exist_ok=True)
            staged[name] = Path(mkdtemp(prefix="dashboard-restore-", dir=root.parent))
        for key, expected in manifest["files"].items():
            parts = Path(key).parts
            if len(parts) < 2 or parts[0] not in staged:
                raise ValueError("Invalid Dashboard backup file")
            store, relative = parts[0], Path(*parts[1:])
            if not legal_file(store, relative):
                raise ValueError("Invalid Dashboard backup file")
            source = checked_path(backup / key)
            if digest(source) != expected:
                raise ValueError("Dashboard backup checksum mismatch")
            target = staged[store] / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            copyfile(source, target)
            if digest(target) != expected:
                raise ValueError("Dashboard backup checksum mismatch")
        for name, root in stores.items():
            staged[name].rename(root)
            installed.append(name)
    except BaseException:
        for name in reversed(installed):
            stores[name].rename(staged[name])
        raise
    finally:
        for stage in staged.values():
            if stage.is_dir():
                rmtree(stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "restore"))
    parser.add_argument("backup", type=Path)
    parser.add_argument("--auto-operations", action="store_true")
    for name in LOCKS:
        parser.add_argument("--" + name, type=Path, required=name != "operations")
    args = parser.parse_args()
    try:
        backup = checked_path(args.backup)
        stores = {name: checked_path(path) for name in LOCKS if (path := getattr(args, name)) is not None}
        if args.auto_operations and "operations" not in stores:
            stores["operations"] = checked_path(default_workspace(stores["terminal"], stores["accounts"], stores["monitor"]))
        for index, path in enumerate([backup, *stores.values()]):
            if any(path.is_relative_to(other) or other.is_relative_to(path)
                   for other in [backup, *stores.values()][index + 1:]):
                raise ValueError("The backup and active store paths must be distinct")
        (save if args.action == "backup" else restore)(backup, stores)
        print(f"Dashboard {DASHBOARD_VERSION} {args.action} complete")
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
