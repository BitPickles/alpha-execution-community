"""Install an accepted Windows release alongside the previous build, without activating it."""
from argparse import ArgumentParser
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import TemporaryDirectory
from time import sleep

from scripts.windows_runtime_inputs import file_hash, long_io
from scripts.windows_workspace_release import (ENTRY, MANIFEST, ReleaseChanged, ReleaseFileMismatch,
                                              _mapping, _ordinary, _release_directory, verify_execution_bundle)


STAGE = 'workspace-operator/stage.json'
TECHNICAL = 'workspace-operator/technical.json'


@dataclass(frozen=True)
class Installation:
    root: Path
    verification: dict
    reused_files: int
    source_files: int
    already_installed: bool


def _checked_file(root, name, directories):
    path = root / name
    if path == root or not path.is_relative_to(root):
        raise ValueError('发行清单含有无效文件路径。')
    parent = path.parent
    unchecked = []
    while parent not in directories:
        unchecked.append(parent)
        parent = parent.parent
    for directory in reversed(unchecked):
        _ordinary(directory, True)
        directories.add(directory)
    _ordinary(path, False)
    return path


def _accepted_manifest(root, accepted):
    raw = _checked_file(root, MANIFEST, {root}).read_bytes()
    if sha256(raw).hexdigest() != accepted[MANIFEST] or file_hash(_checked_file(root, ENTRY, {root})) != accepted[ENTRY]:
        raise ValueError('发行清单或启动入口与验收版本不符。')
    files = _mapping(raw)
    if (files.get(STAGE) != accepted[STAGE] or files.get(TECHNICAL) != accepted[TECHNICAL]
            or {name.casefold() for name in (MANIFEST, ENTRY)}.intersection(name.casefold() for name in files)):
        raise ValueError('发行清单与验收回执不符。')
    return files


def _verify(root, revision, accepted):
    for attempt in range(2):
        try:
            with verify_execution_bundle(root, expected_revision=revision) as package:
                if (package.technical_digest != accepted[TECHNICAL]
                        or any(file_hash(root / name) != digest for name, digest in accepted.items())):
                    raise ValueError('安装内容与验收回执不符。')
                package.assert_current()
                return dict(revision=package.revision, source=package.source_digest,
                            runtime=package.runtime_digest, technical=package.technical_digest)
        except ReleaseChanged:
            if attempt:
                raise
            sleep(2)


def _previous_manifest(previous):
    try:
        _release_directory(previous)
        io_root = long_io(previous)
        return _mapping(_checked_file(io_root, MANIFEST, {io_root}).read_bytes())
    except (OSError, ValueError, TypeError):
        # Previous bytes are optional. The accepted package is the complete fallback.
        return {}


def _copy_function():
    try:
        from _winapi import CopyFile2
    except ImportError:
        return shutil.copyfile

    native = CopyFile2

    def copy(source, destination):
        nonlocal native
        if native:
            try:
                # COPY_FILE_SKIP_ALTERNATE_STREAMS. Windows can clone eligible data on ReFS.
                native(str(source), str(destination), 0x00008000)
                return
            except OSError as error:
                if error.winerror in (1, 50, 87, 120):  # Unsupported API, filesystem or flag.
                    native = None
        shutil.copyfile(source, destination)

    return copy


def _copy(source, previous, stage, files, previous_files):
    source, previous, stage = map(long_io, (source, previous, stage))
    stage.mkdir()
    source_dirs, previous_dirs, output_dirs = {source}, {previous}, {stage}
    copy = _copy_function()
    reused = set()
    for name, digest in files.items():
        output = stage / name
        if output.parent not in output_dirs:
            output.parent.mkdir(parents=True, exist_ok=True)
            output_dirs.add(output.parent)
        if name not in (MANIFEST, ENTRY) and previous_files.get(name) == digest:
            try:
                copy(_checked_file(previous, name, previous_dirs), output)
                reused.add(name)
                continue
            except (OSError, ValueError):
                pass
        copy(_checked_file(source, name, source_dirs), output)
    return reused


def _verify_copy(source, stage, revision, accepted, reused):
    source, output = long_io(source), long_io(stage)
    source_dirs, output_dirs = {source}, {output}
    copy = _copy_function()
    repaired = False
    while True:
        try:
            return _verify(stage, revision, accepted)
        except ReleaseFileMismatch as error:
            if error.name not in reused:
                raise
            # A second damaged local file switches all remaining local copies to the full release.
            names = tuple(reused) if repaired else (error.name,)
            for name in names:
                destination = _checked_file(output, name, output_dirs)
                try:
                    destination.unlink()
                except PermissionError as error:  # Native copying preserves the source read-only attribute.
                    if error.winerror != 5 or not destination.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                        raise
                    destination.chmod(stat.S_IWRITE)
                    destination.unlink()
                copy(_checked_file(source, name, source_dirs), destination)
                reused.remove(name)
            repaired = True


def install_release(source, previous, *, revision, accepted_files):
    """Use pins from the trusted release publisher, separate from the incoming files.

    The verified copy is published by a same-volume directory rename. Registration,
    running services and account data belong to the caller's activation phase.
    """
    if os.name != 'nt':
        raise OSError('此安装器仅适用于 Windows。')
    source, previous = Path(source).absolute(), Path(previous).absolute()
    if (not re.fullmatch('[0-9a-f]{40}', revision) or not re.fullmatch('[0-9a-f]{40}', previous.name)
            or set(accepted_files) != {MANIFEST, ENTRY, STAGE, TECHNICAL}
            or not all(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) for value in accepted_files.values())):
        raise ValueError('需要已验收的修订号、清单、入口和回执摘要。')
    base = previous.parent
    _release_directory(base)
    target = base / revision
    if target.exists():
        return Installation(target, _verify(target, revision, accepted_files), 0, 0, True)

    _release_directory(source)
    files = _accepted_manifest(long_io(source), accepted_files)
    files.update({MANIFEST: accepted_files[MANIFEST], ENTRY: accepted_files[ENTRY]})
    with TemporaryDirectory(prefix='install-', dir=long_io(base)) as temporary:
        stage = base / Path(temporary).name / revision
        reused = _copy(source, previous, stage, files, _previous_manifest(previous))
        verification = _verify_copy(source, stage, revision, accepted_files, reused)
        try:
            stage.rename(target)
        except OSError:
            if not target.exists():
                raise
            return Installation(target, _verify(target, revision, accepted_files), 0, 0, True)
        return Installation(target, verification, len(reused), len(files) - len(reused), False)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--previous', type=Path, required=True)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--accepted-files', type=Path, required=True, help='Trusted publisher JSON mapping of four SHA-256 pins')
    args = parser.parse_args()
    result = install_release(args.source, args.previous, revision=args.revision,
                             accepted_files=json.loads(args.accepted_files.read_bytes()))
    print(json.dumps(asdict(result), default=str))


if __name__ == '__main__':
    main()
