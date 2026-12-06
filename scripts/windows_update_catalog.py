"""Local release channel written by the same publisher that accepts the Windows build."""
from dataclasses import asdict, dataclass
import json
import re

from lib.local_paths import atomic_write
from monitoring.process import instance_lock
from scripts.windows_runtime_inputs import encoded, file_hash
from scripts.windows_workspace_release import ENTRY, MANIFEST


CATALOG = 'workbench-update.json'
PINS = {ENTRY, MANIFEST, 'workspace-operator/stage.json', 'workspace-operator/technical.json'}
VERSION = r'(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}'


def package_version(root):
    module = root / 'experiments/dashboard_v2/static/dashboard-version.mjs'
    text = module.read_text(encoding='utf8')
    versions = re.findall(r'^export const dashboardVersion = "(' + VERSION + r')";$', text, re.MULTILINE)
    if len(versions) != 1:
        raise ValueError('发行包缺少有效的产品版本。')
    return versions[0]


def version_tuple(version):
    return tuple(int(part) for part in version.split('.'))


@dataclass(frozen=True)
class Offer:
    revision: str
    version: str
    files: dict

    def __post_init__(self):
        if (not isinstance(self.revision, str) or not re.fullmatch(r'[0-9a-f]{40}', self.revision)
                or not isinstance(self.version, str) or not re.fullmatch(VERSION, self.version)
                or not isinstance(self.files, dict) or self.files.keys() != PINS
                or not all(isinstance(v, str) and re.fullmatch(r'[0-9a-f]{64}', v) for v in self.files.values())):
            raise ValueError('本地更新清单无效。')

    @classmethod
    def from_verified(cls, package):
        files = {name: file_hash(package.root / name) for name in PINS}
        if files['workspace-operator/technical.json'] != package.technical_digest:
            raise ValueError('验收回执已变化。')
        offer = cls(package.revision, package_version(package.root), files)
        package.assert_current()
        return offer


def parse_update_json(data):
    try:
        return json.loads(data)
    except RecursionError as error:
        raise ValueError('本地更新记录的 JSON 嵌套过深。') from error


def read_offer_file(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(4097)
    except FileNotFoundError:
        return None
    if len(data) > 4096:
        raise ValueError('本地更新清单过大。')
    value = parse_update_json(data)
    if not isinstance(value, dict) or value.keys() != {'revision', 'version', 'files'}:
        raise ValueError('本地更新清单格式无效。')
    return Offer(**value)


def read_offer(directory):
    return read_offer_file(directory / CATALOG)


def accepted_offer(directory, revision):
    if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('发布验收记录的版本无效。')
    offer = read_offer_file(directory / 'accepted' / (revision + '.json'))
    if offer is None or offer.revision != revision:
        raise ValueError('未找到对应版本的发布验收记录。')
    return offer


def atomic_json(path, data):
    atomic_write(path, encoded(data))


def publish_offer(directory, offer):
    with instance_lock(directory / 'workbench-publish.lock'):
        current = read_offer(directory)
        if current is not None:
            if current == offer:
                return
            if version_tuple(offer.version) <= version_tuple(current.version):
                raise ValueError('本次发行版本须高于已发布版本。')
        atomic_json(directory / CATALOG, asdict(offer))
