"""Move the existing owner's registered entry to a verified installed release, without launching it."""
import argparse
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

from experiments.dashboard_v2 import windows_owner
from experiments.dashboard_v2.windows_launch_identity import listener_pid, ordinary_user, process_creation
from experiments.dashboard_v2.windows_manual import StartMenu, _bytes, _known_folder, _local, _probe, _record, _release
from experiments.dashboard_v2.windows_startup import (NATIVE_COMMAND, NATIVE_SCRIPT, _system_powershell,
                                                     registered_workspace, require_existing_stores)
from experiments.openai_arbitrage.windows_upgrade_scope import PREVIOUS_BUILDS, accepts_previous_build
from scripts.launch_workspace_windows import _configuration, _opening, workspace_identity
from scripts.windows_workspace_release import ROOT, WindowsExecutionPackage, process_image, verify_execution_bundle


def _at_revision(saved, root):
    args = list(saved.arguments)
    index = args.index('--revision') + 1
    if args[index:index + 1] != [saved.cwd.name]:
        raise ValueError('已登记的启动参数与原工作台版本不匹配。')
    args[index] = root.name
    return replace(saved, cwd=root, program=root / 'workspace-operator/runtime/pythonw.exe', arguments=tuple(args))


def running_revision(profile, allowed_revisions):
    """Read the revision actually serving this registered workspace; never start or stop a listener."""
    allowed = frozenset(allowed_revisions)
    base = _known_folder(28) / 'AlphaExecutionCommunity/wb'
    if (not ordinary_user() or not allowed or any(not re.fullmatch('[0-9a-f]{40}', rev) for rev in allowed)
            or profile.cwd.parent != base or not re.fullmatch('[0-9a-f]{40}', profile.cwd.name)
            or profile.program != profile.cwd / 'workspace-operator/runtime/pythonw.exe'
            or profile.arguments[:4] != NATIVE_COMMAND or profile.arguments.count('--revision') != 1):
        raise ValueError('无法确认原工作台的本机用户及安装位置。')
    port = profile.port
    args = _configuration(profile.arguments[4:])
    require_existing_stores(args)
    if (args.port != port or args.revision != profile.cwd.name or not args.windows_background
            or registered_workspace(args) != profile.workspace):
        raise ValueError('原策略、账本或数据工作区与登记记录不符。')
    pid = listener_pid(port)
    if pid is None:
        # A restricted process can see an empty PID table for a port it cannot actually use.
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(('127.0.0.1', port))
        return None
    born = process_creation(pid)
    image = process_image(pid)
    revision = image.parent.parent.parent.name.lower()
    if revision not in allowed or image != base / revision / 'workspace-operator/runtime/pythonw.exe':
        raise ValueError('当前监听端口不属于登记的工作台。')
    listening = _at_revision(profile, base / revision)
    if _probe(listening, release=_release(listening.cwd / 'experiments/dashboard_v2')) != 'READY':
        raise ValueError('当前监听端口不属于登记的工作台。')
    directory, fingerprint = workspace_identity(args)
    windows_owner.verify_listener(directory, port, pid, revision, fingerprint)
    if listener_pid(port) != pid or process_creation(pid) != born or process_image(pid) != image:
        raise ValueError('核对期间工作台进程发生变化，请重试。')
    return revision


def _attested_predecessor(previous, expected):
    op = previous / 'workspace-operator'
    stage = json.loads(_bytes(op / 'stage.json'))
    if stage != dict(mode='PROTECTED_PREFLIGHT_ONLY', revision=expected['revision'],
                     source=expected['source'], runtime=expected['runtime']):
        raise ValueError('原工作台的构建与核准的升级起点不符。')
    receipts = (('source/SOURCE-MANIFEST.json', expected['source']),
                ('RUNTIME-MANIFEST.json', expected['runtime']),
                ('technical.json', expected['technical']))
    for name, digest in receipts:
        if sha256(_bytes(op / name, 8_000_000)).hexdigest() != digest:
            raise ValueError('原工作台的版本回执发生变化。')


def _retarget_task(old, new):
    payload = dict(operation='retarget', previous=old.native_input(), **new.native_input())
    proc = subprocess.run([str(_system_powershell()), '-NoProfile', '-NonInteractive', '-Command',
                           NATIVE_SCRIPT.read_text(encoding='utf8')], input=json.dumps(payload).encode('ascii'),
                          capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode or len(proc.stdout) > 8192:
        raise ValueError('无法读取原登录任务。')
    result = json.loads(proc.stdout.decode('utf-8-sig'))
    state = result.get('state') if isinstance(result, dict) else None
    if (state not in ('ABSENT', 'ENABLED', 'DISABLED') or result.get('error')
            or result.get('enabled') is not (state == 'ENABLED')):
        raise ValueError('无法确认原登录任务的归属、设置或更新结果。')
    return state


def _register(package, previous, path, port):
    root = package.root
    record, saved = _record(path)
    if (saved.port != port or saved.cwd not in (root, previous) or saved.arguments[:4] != NATIVE_COMMAND
            or saved.program != saved.cwd / 'workspace-operator/runtime/pythonw.exe'
            or saved.arguments.count('--revision') != 1 or record['release'] != _release(saved.cwd / 'experiments/dashboard_v2')):
        raise ValueError('登记的工作台与本次更新版本不符。')
    old, new = _at_revision(saved, previous), _at_revision(saved, root)
    target_release = _release(root / 'experiments/dashboard_v2')
    menu = StartMenu(new, release=target_release)
    if menu.manifest != path or menu.read()['state'] not in ('UPDATE', 'INSTALLED'):
        raise ValueError('原开始菜单快捷方式已缺失或发生更改。')
    allowed = {previous.name, root.name}
    running_revision(saved, allowed)
    package.assert_current()
    startup = _retarget_task(old, new)
    package.assert_current()
    if menu.install()['state'] != 'INSTALLED':
        raise ValueError('快捷方式登记尚未完成，请重试同一更新。')
    registered, registered_profile = _record(path)
    if registered_profile != new or registered['release'] != target_release:
        raise ValueError('快捷方式刚写入的登记记录与目标版本不符，请重试同一更新。')
    running = running_revision(new, allowed)
    package.assert_current()
    return dict(registeredRevision=root.name, runningRevision=running, port=port,
                workspace=new.workspace, startupState=startup)


def register_verified_update(package, previous_revision, profile_path):
    """Register while the caller holds the verified target package open in this process."""
    if sys.platform != 'win32' or not ordinary_user() or type(package) is not WindowsExecutionPackage:
        raise ValueError('更新登记需要已核验的本机安装包和当前 Windows 普通用户。')
    package.assert_current()
    root, path = _local(package.root), _local(Path(profile_path))
    home = _known_folder(28) / 'AlphaExecutionCommunity'
    name = re.fullmatch(r'([1-9][0-9]{0,4})-[a-f0-9]{24}', path.parent.name)
    expected = next((build for build in PREVIOUS_BUILDS if build['revision'] == previous_revision), None)
    if (not name or int(name[1]) > 65535 or path.name != 'profile.json' or path.parent.parent != home / 'StartMenu'
            or root.parent != home / 'wb' or package.revision != root.name or expected is None
            or not accepts_previous_build(expected, package)):
        raise ValueError('更新入口、工作区或原版本不在本次已核验的范围内。')
    previous = root.parent / previous_revision
    port = int(name[1])
    with _opening(port):
        package.assert_current()
        _attested_predecessor(previous, expected)
        return _register(package, previous, path, port)


def register_update(root, previous_revision, profile_path):
    if sys.platform != 'win32' or not ordinary_user() or not sys.flags.isolated or not sys.dont_write_bytecode:
        raise ValueError('请从新安装包中以当前 Windows 普通用户运行更新。')
    root = _local(Path(root))
    image = root / 'workspace-operator/runtime/python.exe'
    entry = root / 'scripts/register_windows_workspace_update.py'
    spec = getattr(sys.modules.get('__main__'), '__spec__', None)
    if (root != ROOT or Path(sys.executable).resolve() != image or process_image(os.getpid()) != image
            or Path(__file__).resolve() != entry or getattr(spec, 'name', None) != 'scripts.register_windows_workspace_update'
            or not getattr(spec, 'origin', None) or Path(spec.origin).resolve() != entry
            or any(not item or not Path(item).resolve().is_relative_to(root) for item in sys.path)):
        raise ValueError('更新入口需要使用新安装包自带的受保护解释器。')
    with verify_execution_bundle(root, expected_revision=root.name) as package:
        return register_verified_update(package, previous_revision, profile_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--previous', required=True)
    parser.add_argument('--profile', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = register_update(ROOT, args.previous, args.profile)
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(json.dumps(dict(error=str(error)), ensure_ascii=True), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
