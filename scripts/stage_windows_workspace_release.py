"""Build a Windows x64 workspace from an exact Git commit and redistributable pinned inputs."""
from argparse import ArgumentParser
from dataclasses import asdict, dataclass
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from hashlib import sha256
from itertools import islice
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from time import monotonic
import zipfile

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib.local_paths import atomic_write
from scripts.install_openai_observer_m4 import SIGNER_FILES
from scripts.windows_runtime_inputs import (CURL_LICENSE_SHA, CURL_SHA, NODE_ARCHIVE, NODE_ARCHIVE_SHA, NODE_SHA,
                                           RUNTIME_SHA, assemble_runtime, copy_tools, encoded, file_hash, long_io,
                                           relative_name)
from scripts.windows_workspace_release import (CAPTURES, MAC_AUTHORITY_CAPTURES, MIN_CAPTURE_COUNTS, ENTRY, MANIFEST,
                                              ROOT, verify_execution_bundle)


NODE_PROJECTS = ('integrations/operations-mcp', 'monitoring/feed')
CAPTURE_TIMEOUT = 30 * 60
# Start the longest native groups from the existing release timings first.
LONG_CAPTURES = ('test_windows_workspace', 'test_paired_native_sizing.NativeSizingTests',
                 'test_windows_remainder.RemainderRecoveryTests', 'test_windows_upgrade_scope.PreviousReleaseTests')


@dataclass(frozen=True)
class ReusedRelease:
    root: Path
    receipt: Path


def hashes(root, measured=None):
    root = long_io(root)
    measured = measured or {}
    result = {}
    for directory, _, names in os.walk(root):
        parent = Path(directory)
        relative = parent.relative_to(root).as_posix()
        prefix = '' if relative == '.' else relative + '/'
        for name in names:
            key = prefix + name
            result[key] = measured[key] if key in measured else file_hash(parent / name)
    return result


def _release_hashes(dest, modes, sources, runtime, dependencies):
    # The final locked verification reads every actual file, including these measured components.
    measured = dict(dependencies)
    measured.update((name, sources[name]) for name in modes)
    measured.update(('workspace-operator/source/' + name, digest) for name, digest in sources.items())
    measured.update(('workspace-operator/runtime/' + name, digest) for name, digest in runtime.items())
    measured.update({'runtime-tools/bin/node.exe': NODE_SHA, 'runtime-tools/bin/curl.exe': CURL_SHA,
                     'runtime-tools/CURL-LICENSE': CURL_LICENSE_SHA, 'workspace-operator/RUNTIME-MANIFEST.json': RUNTIME_SHA})
    return hashes(dest, measured)


def node_dependencies(inputs, root, *, cache, offline):
    archive = inputs / NODE_ARCHIVE
    if file_hash(archive) != NODE_ARCHIVE_SHA:
        raise ValueError('Node 发行包校验失败。')
    prefix = 'node-v24.14.1-win-x64/'
    with TemporaryDirectory(prefix='alpha-npm-') as temp, zipfile.ZipFile(archive) as store:
        build = Path(temp)
        for item in store.infolist():
            name = item.filename.removeprefix(prefix)
            if item.is_dir() or not (name == 'node.exe' or name.startswith('node_modules/npm/')):
                continue
            target = build / relative_name(name)
            target.parent.mkdir(exist_ok=True, parents=True)
            with store.open(item) as source, target.open('xb') as out:
                shutil.copyfileobj(source, out)
        lock_env = {k: os.environ[k] for k in ('SystemRoot','TEMP','TMP','USERPROFILE','LOCALAPPDATA','APPDATA') if k in os.environ}
        lock_env.update(PATH=str(build), npm_config_userconfig=str(build/'unused.npmrc'),
                        npm_config_globalconfig=str(build/'unused-global.npmrc'), npm_config_cache=str(cache),
                        npm_config_update_notifier='false')
        for project in NODE_PROJECTS:
            lock = json.loads((root/project/'package-lock.json').read_bytes())
            for name, record in lock['packages'].items():
                if name and (not str(record.get('resolved', '')).startswith('https://registry.npmjs.org/')
                             or not re.fullmatch(r'sha512-[A-Za-z0-9+/]+=*', record.get('integrity', ''))):
                    raise ValueError('Node 锁文件含未核对的来源。')
            command = [str(build/'node.exe'), str(build/'node_modules/npm/bin/npm-cli.js'), 'ci',
                       '--ignore-scripts', '--no-bin-links', '--omit=dev', '--no-fund', '--no-audit']
            if offline:
                command.append('--offline')
            subprocess.run(command, cwd=root/project, env=lock_env, check=True, timeout=300, stdout=subprocess.DEVNULL)
    return {p + '/node_modules/' + n: h for p in NODE_PROJECTS for n,h in hashes(root/p/'node_modules').items()}


def git(repo, *args):
    return subprocess.check_output(['git', '-c', 'core.autocrlf=false', '-c', 'core.eol=lf', *args], cwd=repo)


def checkout(repo, revision, dest, op, parents):
    listing = git(repo, 'ls-tree', '-rz', revision).rstrip(b'\0').split(b'\0')
    modes = {}
    for row in listing:
        head, name = row.split(b'\t', 1)
        mode, typ, _ = head.decode('ascii').split()
        if typ != 'blob' or mode not in ('100644','100755'):
            raise ValueError('提交包含链接或未经核验的嵌套仓库。')
        modes[relative_name(name.decode('utf8'))] = mode
    with TemporaryDirectory(dir=parents) as temp:
        tarpath = Path(temp)/'source.tar'
        subprocess.run(['git','-c','core.autocrlf=false','-c','core.eol=lf','archive','--format=tar',
                        '--output='+str(tarpath), revision], cwd=repo, check=True)
        with tarfile.open(tarpath) as archive:
            for item in archive:
                if item.isdir():
                    continue
                if not item.isfile() or item.name not in modes:
                    raise ValueError('导出的源码与发布提交不一致。')
                path = long_io(dest/item.name)
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(item) as source, path.open('xb') as out:
                    shutil.copyfileobj(source, out)
    (op/'git-commit').write_bytes(git(repo,'cat-file','commit',revision))
    (op/'git-modes.json').write_bytes(encoded(modes))
    return modes


def release_entry(manifest_hash, guard_hash):
    # Only fixed flags, no forwarding to a shell or requesting elevation.
    lines = ['@echo off', 'setlocal DisableDelayedExpansion', 'set "ALPHA_DIR=%~dp0"',
             'set "PSModulePath=%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\Modules"',
             'set "ALPHA_MANIFEST=' + manifest_hash + '"', 'set "ALPHA_GUARD=' + guard_hash + '"',
             'set "ALPHA_CHECK="', 'if "%~1"=="" goto run', 'if not "%~1"=="--check-bundle" exit /b 2',
             'if not "%~2"=="" exit /b 2', 'set "ALPHA_CHECK=1"', ':run',
             '"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "'
             "$ErrorActionPreference='Stop';try{$p=[IO.Path]::Combine($env:ALPHA_DIR,'scripts','windows_verify_release.ps1');"
             "$b=[IO.File]::ReadAllBytes($p);$h=[BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($b)).Replace('-','');"
             "if($h -ne $env:ALPHA_GUARD){throw 'Launcher integrity check failed'};"
             "& ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString($b)));exit $LASTEXITCODE}catch{Write-Host $_.Exception.Message;exit 1}" + '"',
             'set "ALPHA_EXIT=%ERRORLEVEL%"', 'if defined ALPHA_CHECK exit /b %ALPHA_EXIT%',
             'if not "%ALPHA_EXIT%"=="0" pause', 'exit /b %ALPHA_EXIT%']
    return ('\r\n'.join(lines) + '\r\n').encode('ascii')


def _capture_process(command, directory, env, progress):
    # This timeout covers all 15 groups, including native process startup on Windows.
    options=dict(cwd=directory,env=env,capture_output=True,timeout=CAPTURE_TIMEOUT)
    if progress is None:
        return subprocess.run(command, **options)
    env['ALPHA_CAPTURE_PROGRESS']='1'
    logfile=Path(directory)/'capture-progress.log'
    started=announced=monotonic()
    previous=None
    with ThreadPoolExecutor(max_workers=1) as worker:
        result=worker.submit(subprocess.run,command,**options)
        while not wait((result,),timeout=2).done:
            try:
                lines=logfile.read_bytes().split(b'\n')[:-1]
            except OSError:
                lines=[]
            current=lines[-1].split() if lines else []
            label='正在准备验收环境'
            if len(current)==3 and all(value.isdigit() for value in current):
                index,total,completed=map(int,current)
                label=f'正式验收第 {index}/{total} 组，已测 {completed} 项'
            now=monotonic()
            if label!=previous or now-announced>=30:
                minutes,seconds=divmod(int(now-started),60)
                progress(f'{label}，已用时 {minutes} 分 {seconds:02d} 秒。')
                previous,announced=label,now
        return result.result()


def _capture_env(tmp, selection):
    env = {k: os.environ[k] for k in ('SystemRoot','WINDIR','COMSPEC','PROCESSOR_ARCHITECTURE') if k in os.environ}
    env.update(TMP=tmp, TEMP=tmp, USERPROFILE=tmp, HOME=tmp, LOCALAPPDATA=tmp, APPDATA=tmp,
               PATH=os.path.join(env['SystemRoot'],'System32'), ALPHA_CAPTURE_GROUP=selection)
    return env


def _capture_output(result):
    if result.returncode:
        details = result.stderr.decode('utf8', 'replace')
        if result.returncode & 0x80000000:
            raise ValueError(f'Windows 原生验收进程异常退出 (0x{result.returncode & 0xffffffff:08X})。\n' + details)
        raise ValueError('Windows 原生离线验收未通过：\n' + details[-6000:])
    return json.loads(result.stdout)


def _require_counts(counts, names):
    if (not isinstance(counts, dict) or set(counts) != set(names) or
            not all(type(n) is int and n >= MIN_CAPTURE_COUNTS[k] for k, n in counts.items())):
        raise ValueError('Windows 原生离线验收不完整。')


def _capture_group(command, name, deadline):
    with TemporaryDirectory(prefix='ac-') as tmp:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError('Windows 原生验收已超时。')
        result = subprocess.run(command, cwd=tmp, env=_capture_env(tmp, name), capture_output=True, timeout=remaining)
        counts = _capture_output(result)
        _require_counts(counts, (name,))
        return counts[name]


def _parallel_counts(command, names, started, progress):
    counts = {}
    priority = [name for name in LONG_CAPTURES if name in names]
    order = iter(priority + [name for name in names if name not in priority])
    parallelism = 1 if os.environ.get('ALPHA_CAPTURE_SERIAL') == '1' else 2
    if progress:
        progress(f'正在验收 {len(names)} 组，每次最多同时运行 {parallelism} 组。')
    with ThreadPoolExecutor(max_workers=parallelism) as workers:
        pending = {}
        announced = started
        while True:
            for name in islice(order, parallelism - len(pending)):
                pending[workers.submit(_capture_group, command, name, started + CAPTURE_TIMEOUT)] = name
            if not pending:
                break
            completed, _ = wait(pending, timeout=2, return_when=FIRST_COMPLETED)
            for future in completed:
                name = pending.pop(future)
                try:
                    counts[name] = future.result()
                except (ValueError, OSError, subprocess.TimeoutExpired) as error:
                    raise ValueError(f'验收组 {name} 未完成。\n{error}') from error
            now = monotonic()
            if progress and (completed or now-announced >= 30):
                minutes, seconds = divmod(int(now-started), 60)
                progress(f'正式验收已完成 {len(counts)}/{len(names)} 组，{sum(counts.values())} 项通过，'
                         f'已用时 {minutes} 分 {seconds:02d} 秒。')
                announced = now
    return counts


def technical(root, source, revision, *, progress=None):
    command=[str(root/'workspace-operator/runtime/python.exe'), '-I','-B','-X','utf8','-X','faulthandler',
             '-m','scripts.windows_workspace_captures']
    started = monotonic()
    with TemporaryDirectory(prefix='alpha-windows-captures-') as tmp:
        result = _capture_process(command, tmp, _capture_env(tmp, 'preflight'), progress)
        counts = _capture_output(result)
    # Older releases ignore the selection and return their full set of counts here.
    if counts == {'captureProtocol': 2}:
        counts = _parallel_counts(command, CAPTURES, started, progress)
    _require_counts(counts, CAPTURES)
    return encoded(dict(revision=revision,source=source,runtime=RUNTIME_SHA,captures=counts,macOnly=MAC_AUTHORITY_CAPTURES))


def stage(repo, revision, inputs, releases, *, cache, offline=True, publish_update=False):
    root, _ = _stage(repo, revision, inputs, releases, cache=cache, offline=offline, publish_update=publish_update)
    return root


def _stage(repo, revision, inputs, releases, *, cache, offline=True, publish_update=False):
    if os.name != 'nt' or not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError('请选择完整 Windows x64 提交。')
    from monitoring.process import instance_lock
    from scripts.windows_update_catalog import Offer, atomic_json, publish_offer, read_offer, read_offer_file
    releases.mkdir(parents=True, exist_ok=True)
    root = releases / revision
    receipts = releases / 'accepted'
    receipt = receipts / (revision + '.json')
    with instance_lock(releases / ('.build-' + revision + '.lock')):
        expected = read_offer_file(receipt) if publish_update else None
        if expected is not None and expected.revision != revision:
            raise ValueError('验收记录与请求的提交不一致。')
        if root.exists():
            if expected is None:
                raise ValueError('此发行目录已存在，且未选用已验收更新的恢复流程。')
            with verify_execution_bundle(root,expected_revision=revision) as package:
                if Offer.from_verified(package) != expected:
                    raise ValueError('现有发行目录与发布端的验收记录不一致。')
                publish_offer(releases, expected)
            return root, expected.files[MANIFEST]
        with TemporaryDirectory(prefix='.build-',dir=releases) as temp:
            dest = Path(temp) / revision
            offer, manifest_digest = _build(repo, revision, inputs, dest, cache, offline, publish_update)
            if expected is not None and offer != expected:
                raise ValueError('重新生成的发行包与已有验收记录不一致。')
            if offer is not None and expected is None:
                current = read_offer(releases)
                if current is not None and current.revision == revision and current != offer:
                    raise ValueError('重新生成的发行包与已发布版本不一致。')
                receipts.mkdir(exist_ok=True)
                atomic_json(receipt, asdict(offer))
            dest.rename(root)
        if offer is not None:
            publish_offer(releases, offer)
    return root, manifest_digest


def _check_curl_signature(curl):
    system = Path(os.environ['SystemRoot']) / 'System32'
    shell = system / 'WindowsPowerShell/v1.0'
    env = {k: os.environ[k] for k in ('SystemRoot', 'TEMP', 'TMP', 'USERPROFILE') if k in os.environ}
    env.update(PATH=str(system), PSModulePath=str(shell / 'Modules'), ALPHA_CURL_FILE=str(curl))
    def microsoft_signed(path):
        checked = subprocess.run([str(shell / 'powershell.exe'), '-NoProfile', '-NonInteractive', '-Command',
            "$s=Get-AuthenticodeSignature -LiteralPath $env:ALPHA_CURL_FILE;"
            "if($s.Status -ne 'Valid' -or $s.SignerCertificate.Subject -notmatch '^CN=Microsoft Windows,'){exit 1}"],
            timeout=60, env={**env, 'ALPHA_CURL_FILE': str(path)})
        return checked.returncode == 0

    if file_hash(curl) != CURL_SHA:
        raise ValueError('Windows HTTPS 组件与锁定版本不符。')
    if microsoft_signed(curl):
        return
    # Windows ships this binary with a detached Microsoft catalog. A different
    # Windows build may not have the matching catalog in its local trust store.
    catalog = ROOT/'vendor/windows-https/curl.cat'
    if file_hash(catalog) != 'df813fab63163e57a9a796d792c9063309377a77c4a71900712e6f2eabbac9b8' or not microsoft_signed(catalog):
        raise ValueError('无法核实 HTTPS 组件的 Microsoft 签名目录。')
    kits = Path(os.environ['ProgramFiles(x86)'])/'Windows Kits/10/bin'
    candidates = sorted(kits.glob('10.*/x64/signtool.exe'), reverse=True)
    if not candidates:
        raise RuntimeError('本机构建需要 Windows SDK 的 x64 SignTool 来验证签名目录。')
    subprocess.run([str(candidates[0]), 'verify', '/pa', '/c', str(catalog), str(curl)], check=True, timeout=60)


def _reuse_components(inputs, dest):
    from experiments.openai_arbitrage.windows_upgrade_scope import PREVIOUS_BUILDS
    from scripts.windows_update_catalog import Offer, parse_update_json

    donor = inputs.root
    approved = next((item for item in PREVIOUS_BUILDS if item['revision'] == donor.name), None)
    if approved is None or donor.name == dest.name:
        raise ValueError('只能从本版本认可的前版发行包复用依赖。')
    with inputs.receipt.open('rb') as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError('前版验收回执过大。')
    record = parse_update_json(raw)
    node_prefixes = tuple(project + '/node_modules/' for project in NODE_PROJECTS)
    tools = {'runtime-tools/bin/curl.exe', 'runtime-tools/bin/node.exe',
             'runtime-tools/CURL-LICENSE', 'runtime-tools/NODE-LICENSE'}
    signers = {'workspace-operator/source/sealed_legacy/' + name for name in SIGNER_FILES}
    locks = ['integrations/nautilus/phase3/requirements.win.lock.txt',
             *(project + '/' + filename for project in NODE_PROJECTS for filename in ('package.json', 'package-lock.json'))]
    print('正在核验前版发行包 ' + donor.name[:8] + '。', flush=True)
    with verify_execution_bundle(donor, expected_revision=donor.name) as package:
        actual = Offer.from_verified(package)
        # The 1.3.18 publisher stored just the four hashes. Read the version only inside the verified package lock.
        offer = (Offer(**record) if isinstance(record, dict) and record.keys() == {'files', 'version', 'revision'}
                 else Offer(donor.name, actual.version, record))
        if actual != offer:
            raise ValueError('前版验收回执与发行目录不一致。')
        if (approved != dict(revision=package.revision, source=package.source_digest,
                             runtime=package.runtime_digest, technical=package.technical_digest)
                or any(file_hash(dest / name) != file_hash(donor / name) for name in locks)):
            raise ValueError('前版身份或依赖锁与候选版本不一致，请使用原始构建材料。')
        _check_curl_signature(package.curl)
        print('前版回执、依赖锁和签名已核对，正在复制候选运行时。', flush=True)
        files = json.loads((donor / MANIFEST).read_bytes())
        deps = {name: digest for name, digest in files.items() if name.startswith(node_prefixes)}
        for name, digest in files.items():
            if not (name.startswith('workspace-operator/runtime/') or name in deps or name in tools or name in signers):
                continue
            output = long_io(dest / name)
            output.parent.mkdir(parents=True, exist_ok=True)
            with long_io(donor / name).open('rb') as source, output.open('xb') as target:
                shutil.copyfileobj(source, target, 1 << 20)
            if file_hash(output) != digest:
                raise ValueError('复用依赖复制后校验失败：' + name)
        runtime = (donor / 'workspace-operator/RUNTIME-MANIFEST.json').read_bytes()
        package.assert_current()
    return runtime, deps


def _archive_components(inputs, dest, cache, offline):
    op = dest / 'workspace-operator'
    for name, digest in SIGNER_FILES.items():
        path = inputs / 'sealed_legacy' / name
        if file_hash(path) != digest:
            raise ValueError('原始签名源码与受保护执行程序不匹配。')
        shutil.copyfile(path, op / 'source/sealed_legacy' / name)
    runtime = assemble_runtime(inputs, dest / 'integrations/nautilus/phase3/requirements.win.lock.txt', op / 'runtime')
    curl = inputs / 'curl.exe'
    _check_curl_signature(curl)
    copy_tools(inputs, dest / 'runtime-tools', curl)
    return runtime, node_dependencies(inputs, dest, cache=cache, offline=offline)


def _build(repo, revision, inputs, dest, cache, offline, publish_update):
    with TemporaryDirectory(prefix='aw-inputs-') as temp:
        op = dest/'workspace-operator'
        op.mkdir(parents=True)
        modes = checkout(repo, revision, dest, op, Path(temp))
        source = op/'source'
        for name in modes:
            dst=long_io(source/name)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(long_io(dest/name), dst)
        (source/'sealed_legacy').mkdir()
        if isinstance(inputs, ReusedRelease):
            runtime_raw, deps = _reuse_components(inputs, dest)
        else:
            runtime_raw, deps = _archive_components(inputs, dest, cache, offline)
        sources = hashes(source)
        source_raw = encoded(sources)
        source_digest = sha256(source_raw).hexdigest()
        (source/'SOURCE-MANIFEST.json').write_bytes(source_raw)
        (op/'RUNTIME-MANIFEST.json').write_bytes(runtime_raw)
        (op/'stage.json').write_bytes(encoded(dict(source=source_digest,runtime=RUNTIME_SHA,revision=revision,mode='PROTECTED_PREFLIGHT_ONLY')))
        from experiments.dashboard_v2.m4_runtime import frontend_bundle, RELEASE_FILE
        static = frontend_bundle(dest/'experiments/dashboard_v2/static')
        (dest/RELEASE_FILE).write_bytes(encoded(dict(revision=revision,workspaceSource=source_digest,
                                          files={k:sha256(v).hexdigest() for k,v in static.items()})))
        report = technical(dest,source_digest,revision)
        (op/'technical.json').write_bytes(report)
        all_files = _release_hashes(dest, modes, sources, json.loads(runtime_raw), deps)
        raw = encoded(all_files)
        (dest/MANIFEST).write_bytes(raw)
        manifest_digest = sha256(raw).hexdigest()
        (dest/ENTRY).write_bytes(release_entry(manifest_digest,all_files['scripts/windows_verify_release.ps1']))
        from scripts.windows_update_catalog import Offer
        with verify_execution_bundle(dest,expected_revision=revision) as package:
            offer = Offer.from_verified(package) if publish_update else None
            return offer, offer.files[MANIFEST] if offer else manifest_digest


def archive(root, target, *, expected_manifest=None):
    if target.resolve().is_relative_to(root.resolve()):
        raise ValueError('请将下载包写入发行目录以外的位置。')
    checksum = target.with_suffix(target.suffix+'.sha256')
    if target.exists() and checksum.exists():
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='aw-zip-',dir=target.parent) as tmp:
        payload = Path(tmp)/'workbench.zip'
        with verify_execution_bundle(root, expected_revision=root.name) as package:
            base = long_io(package.root)
            raw = (base / MANIFEST).read_bytes()
            if expected_manifest is not None and sha256(raw).hexdigest() != expected_manifest:
                raise ValueError('归档清单与本次验收的发行清单不一致。')
            with zipfile.ZipFile(payload,'x',zipfile.ZIP_DEFLATED,compresslevel=5,allowZip64=True) as zipped:
                for name in sorted((*json.loads(raw), ENTRY, MANIFEST)):
                    zipped.write(base / name, root.name + '/' + name)
            unpack = (base / 'scripts/windows_unpack_release.ps1').read_bytes()
            inner_digest = file_hash(base / ENTRY)
            package.assert_current()
        guard = release_entry(file_hash(payload),sha256(unpack).hexdigest())
        guard = guard.replace(b"'scripts','windows_verify_release.ps1'",b"'unpack.ps1'")
        guard = guard.replace(b'set "ALPHA_MANIFEST=', (
            'set "ALPHA_REVISION='+root.name+'"\r\nset "ALPHA_INNER='+inner_digest+'"\r\nset "ALPHA_PAYLOAD=').encode('ascii'))
        ready = Path(tmp)/'download.zip'
        with zipfile.ZipFile(ready,'x',zipfile.ZIP_STORED,allowZip64=True) as outer:
            # Stable outer headers allow an interrupted checksum write to be retried.
            outer.writestr(zipfile.ZipInfo(ENTRY),guard)
            outer.writestr(zipfile.ZipInfo('unpack.ps1'),unpack)
            member = zipfile.ZipInfo('workbench.zip')
            member.file_size = payload.stat().st_size
            with payload.open('rb') as source, outer.open(member,'w') as dest:
                shutil.copyfileobj(source, dest, 1 << 20)
        digest = file_hash(ready)
        try:
            if os.name == 'nt':
                ready.rename(target)  # Does not overwrite a file on Windows.
            else:
                os.link(ready, target)
        except FileExistsError:
            if checksum.exists() or file_hash(target) != digest:
                raise
    atomic_write(checksum, (digest+'  '+target.name+'\n').encode('utf8'))


def _already_published(releases, revision):
    """Read the publication record only. It cannot authorize bundling, recovery or activation."""
    from scripts.windows_update_catalog import accepted_offer, read_offer
    from scripts.windows_workspace_release import _ordinary, _release_directory
    if os.name != 'nt' or not re.fullmatch('[0-9a-f]{40}', revision):
        return None
    current = read_offer(releases)
    if current is None or current.revision != revision:
        return None
    root = releases / revision
    if not root.is_dir():
        return None
    if accepted_offer(releases, revision) != current:
        raise ValueError('更新索引与已有验收记录不一致。')
    _release_directory(root)
    _ordinary(root / 'workspace-operator', True)
    for name, digest in current.files.items():
        path = root / name
        _ordinary(path, False)
        if file_hash(path) != digest:
            raise ValueError(f'已发布版本的 {name} 已变化。')
    return current if read_offer(releases) == current else None


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('revision')
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument('--inputs', type=Path)
    sources.add_argument('--reuse-release', type=Path, help='经批准的前版工作台目录')
    parser.add_argument('--reuse-receipt', type=Path, help='发布方独立保存的前版验收回执')
    outputs = parser.add_mutually_exclusive_group(required=True)
    outputs.add_argument('--releases', type=Path)
    outputs.add_argument('--candidate-dir', type=Path, help='在独立的 unpublished 子目录保留诊断候选')
    parser.add_argument('--npm-cache',type=Path,default=Path(os.environ['LOCALAPPDATA'])/'npm-cache')
    parser.add_argument('--allow-npm-download',action='store_true')
    parser.add_argument('--archive',type=Path)
    parser.add_argument('--publish-update',action='store_true', help='验收通过后发布到本地工作台更新目录')
    args=parser.parse_args()
    if bool(args.reuse_release) != bool(args.reuse_receipt) or (args.reuse_release and args.allow_npm_download):
        parser.error('复用前版需要同时提供发行目录和独立验收回执，且仅支持离线构建。')
    inputs = (ReusedRelease(args.reuse_release.resolve(), args.reuse_receipt.resolve()) if args.reuse_release
              else args.inputs.resolve())
    if args.candidate_dir:
        if args.publish_update or args.archive or os.name != 'nt' or not re.fullmatch('[0-9a-f]{40}', args.revision):
            parser.error('诊断候选必须是 Windows 提交，不能同时发布或归档。')
        root = args.candidate_dir.resolve() / 'unpublished' / args.revision
        root.mkdir(parents=True, exist_ok=False)
        print('诊断候选 ' + str(root), flush=True)
        _, digest = _build(ROOT, args.revision, inputs, root, args.npm_cache.resolve(), not args.allow_npm_download, False)
        print(json.dumps({'revision': args.revision, 'root': str(root), 'manifest': digest, 'published': False}))
        return
    releases = args.releases.resolve()
    if args.publish_update and not args.archive and _already_published(releases, args.revision):
        print(json.dumps({'revision': args.revision, 'root': str(releases / args.revision), 'archive': None,
                          'status': 'already-published', 'verification': 'publication-record-and-pins'}))
        return
    root, manifest_digest = _stage(ROOT,args.revision,inputs,releases,cache=args.npm_cache.resolve(),
                                   offline=not args.allow_npm_download,publish_update=args.publish_update)
    if args.archive:
        archive(root,args.archive.resolve(),expected_manifest=manifest_digest)
    print(json.dumps({'revision':args.revision,'root':str(root),'archive':str(args.archive) if args.archive else None}))


if __name__ == '__main__':
    main()
