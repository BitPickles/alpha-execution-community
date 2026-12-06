"""Install the accepted local channel release and select it for the next normal service start."""
from argparse import ArgumentParser
from contextlib import contextmanager
from pathlib import Path
import re
import subprocess
import sys

if __package__ in ('', None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from experiments.dashboard_v2.windows_launch_identity import ordinary_user
from experiments.dashboard_v2.windows_manual import StartMenu, _bytes, _known_folder, _record, shortcut_hash
from experiments.dashboard_v2.windows_startup import NATIVE_COMMAND
from experiments.openai_arbitrage.windows_upgrade_scope import PREVIOUS_BUILDS
from monitoring.process import instance_lock
from scripts.install_windows_workspace_release import install_release
from scripts.register_windows_workspace_update import register_verified_update, running_revision
from scripts.windows_runtime_inputs import file_hash
from scripts.windows_update_catalog import Offer, accepted_offer, atomic_json, package_version, parse_update_json, read_offer, version_tuple
from scripts.windows_workspace_release import verify_execution_bundle


@contextmanager
def pinned_installation(root, offer):
    with verify_execution_bundle(root, expected_revision=offer.revision) as package:
        if Offer.from_verified(package) != offer:
            raise ValueError('安装目录与本次发布的验收记录不符。')
        yield package


def _pending(path):
    try:
        receipt = parse_update_json(_bytes(path))
    except FileNotFoundError:
        return None
    if (not isinstance(receipt, dict) or receipt.keys() != {'from', 'to'} or receipt['from'] == receipt['to']
            or not all(isinstance(v, str) and re.fullmatch('[a-f0-9]{40}', v) for v in receipt.values())):
        raise ValueError('前一次登记的更新记录无效。')
    return receipt


def update(catalog, path, *, status=False):
    record, profile = _record(path)
    home = _known_folder(28) / 'AlphaExecutionCommunity'
    menu = StartMenu(profile)
    if (menu.manifest != path or profile.cwd.parent != home / 'wb' or profile.arguments[:4] != NATIVE_COMMAND
            or profile.program != profile.cwd / 'workspace-operator/runtime/pythonw.exe'):
        raise ValueError('请从原工作台所属的 Windows 用户会话运行更新。')
    current = profile.cwd.name
    previous_builds = {build['revision'] for build in PREVIOUS_BUILDS}
    pending = path.with_name('pending-update.json')
    receipt = _pending(pending)
    if receipt and current not in receipt.values():
        raise ValueError('上次更新记录与当前登记的版本不符。')
    # A started registration owns its version even if the publication channel changes.
    recovery = accepted_offer(catalog, receipt['to']) if receipt else None
    channel_error = None
    try:
        latest = read_offer(catalog)
        if latest and latest != recovery and accepted_offer(catalog, latest.revision) != latest:
            raise ValueError('更新清单与发布端的验收记录不一致。')
    except (OSError, ValueError) as error:
        if recovery is None:
            raise
        latest, channel_error = None, str(error)
    offer = recovery or latest
    state = dict(availableVersion=latest.version if latest else None, pendingRegistration=bool(receipt))
    if channel_error:
        state['channelError'] = channel_error
    link = shortcut_hash(menu.link)
    shortcut_revision = current
    if link != record['linkHash']:
        if not receipt or current != receipt['to'] or link != record.get('previousLinkHash'):
            raise ValueError('原快捷方式和工作区登记不一致。')
        shortcut_revision = receipt['from']
    if status or not offer or (offer.revision == current and not receipt):
        if offer and current == offer.revision and any(file_hash(profile.cwd / name) != digest
                                                       for name, digest in offer.files.items()):
            raise ValueError('已登记版本的发布回执发生变化。')
        allowed = previous_builds | {current, shortcut_revision}
        running = running_revision(profile, allowed)
        if status and (_record(path) != (record, profile) or _pending(pending) != receipt or shortcut_hash(menu.link) != link):
            raise ValueError('查询期间工作台登记发生变化，请重新查询。')
        return dict(state, registeredRevision=shortcut_revision, runningRevision=running,
                    latestRunning=latest is not None and latest.revision == running == shortcut_revision)

    previous = receipt['from'] if receipt else current
    if previous not in previous_builds:
        raise ValueError('此更新未验证当前工作台的旧版本。')
    old_root = profile.cwd.parent / previous
    if not receipt:
        running = running_revision(profile, previous_builds | {current})
        if running and running != current:
            return dict(state, registeredRevision=current, runningRevision=running, deferred=True)
    if version_tuple(offer.version) <= version_tuple(package_version(old_root)):
        raise ValueError('更新版本须高于当前安装。')
    print('正在准备已验收的工作台更新 ' + offer.version + '。', flush=True)
    root = profile.cwd.parent / offer.revision
    if not root.exists():
        install_release(catalog / offer.revision, old_root, revision=offer.revision, accepted_files=offer.files)
    with pinned_installation(root, offer) as package:
        if not receipt:
            atomic_json(pending, {'from': previous, 'to': offer.revision})
        result = register_verified_update(package, previous, path)
    if (result.get('registeredRevision') != offer.revision or result.get('workspace') != profile.workspace
            or result.get('port') != profile.port or result.get('runningRevision') not in (None, previous, offer.revision)):
        raise ValueError('无法确认新版登记结果。')
    pending.unlink()
    return result | state | {'pendingRegistration': False}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--releases', type=Path, required=True)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--status', action='store_true')
    args = parser.parse_args()
    if not ordinary_user():
        parser.exit(1, '请在当前 Windows 普通用户会话中运行。\n')
    try:
        path = args.profile.resolve(strict=True)
        if args.status:
            state = update(args.releases.resolve(), path, status=True)
        else:
            with instance_lock(path.with_name('workbench-update.lock')):
                state = update(args.releases.resolve(), path)
        base = _known_folder(28) / 'AlphaExecutionCommunity/wb'
        registered, running = state['registeredRevision'], state['runningRevision']
        def label(revision):
            return package_version(base / revision) + ' (' + revision[:8] + ')'
        print('快捷方式已登记 ' + label(registered))
        print('当前后台 ' + (label(running) if running else '未启动'))
        if state['pendingRegistration']:
            print('上次更新在登记途中中断，可重新运行同一更新入口。')
        elif state.get('deferred'):
            print('已有一版等待下次启动生效，之后可以继续更新到 ' + state['availableVersion'] + '。')
        elif running and running != registered:
            print('下次正常启动服务时将使用已登记的版本。')
        elif state.get('latestRunning'):
            print('后台已经运行最新发布版。')
        if state.get('channelError'):
            print('最新发布清单暂时无法核对。' + state['channelError'])
        elif not state['availableVersion']:
            print('发布目录中暂无已验收的新版本。')
        elif args.status:
            print('已发布版本 ' + state['availableVersion'])
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f'工作台更新检查未完成。{error}\n')


if __name__ == '__main__':
    main()
