"""Build and test a Windows x64 release from the checked-out commit."""
from argparse import ArgumentParser
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import urlopen

from scripts import build_phase2_engine_wheel as wheel
from scripts.stage_windows_workspace_release import archive, stage
from scripts.windows_runtime_inputs import NODE_ARCHIVE, NODE_ARCHIVE_SHA, PYTHON_ARCHIVE, PYTHON_SHA

ROOT = Path(__file__).resolve().parents[1]


def download(url, target, digest):
    with urlopen(url, timeout=120) as response, target.open('xb') as output:
        shutil.copyfileobj(response, output)
    with target.open('rb') as stream:
        if file_digest(stream, 'sha256').hexdigest() != digest:
            raise ValueError(f'校验失败：{target.name}')


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if os.name != 'nt' or sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32:
        parser.error('需要 Windows x64 和 Python 3.12 x64。')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    with TemporaryDirectory(prefix='alpha-build-') as temp:
        directory = Path(temp)
        inputs = directory/'inputs'
        wheels = inputs/'wheels'
        wheels.mkdir(parents=True)
        pybase = 'https://github.com/astral-sh/python-build-standalone/releases/download/20261026/'
        download(pybase+quote(PYTHON_ARCHIVE), inputs/PYTHON_ARCHIVE, PYTHON_SHA)
        download('https://nodejs.org/dist/v24.14.1/'+NODE_ARCHIVE, inputs/NODE_ARCHIVE, NODE_ARCHIVE_SHA)
        for name in ('curl.exe','CURL-LICENSE'):
            shutil.copyfile(ROOT/'vendor/windows-https'/name, inputs/name)
        shutil.copytree(ROOT/'vendor/openai-spot/sealed_legacy', inputs/'sealed_legacy')
        lock = ROOT/'integrations/nautilus/phase3/requirements.win.lock.txt'
        pip = [sys.executable, '-m', 'pip', '--isolated', 'download', '--index-url',
               'https://pypi.org/simple', '--only-binary=:all:', '--no-deps']
        subprocess.run([*pip, '--dest', str(inputs), 'nautilus_trader==1.231.0'], check=True)
        original, = inputs.glob('nautilus_trader-*.whl')
        wheel.build(original, wheels)
        subprocess.run([*pip, '--require-hashes', '--find-links', str(wheels), '--dest', str(wheels),
                        '-r', str(lock)], check=True)
        package = stage(ROOT, revision, inputs, directory/'releases', cache=directory/'npm', offline=False)
        captures = json.loads((package/'workspace-operator/technical.json').read_bytes())['captures']
        print(f'Windows release checks passed: {len(captures)} groups, {sum(captures.values())} tests.', flush=True)
        archive(package, output/'alpha-execution-community-1.3.19-win-x64.zip')


if __name__ == '__main__':
    main()
