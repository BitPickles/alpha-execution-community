"""Release-time Windows capture gate. It has an empty user profile and permits only loopback test peers."""
from contextlib import closing, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from scripts.windows_runtime_inputs import CURL_SHA, NODE_SHA, RUNTIME_SHA, file_hash
from scripts.windows_workspace_release import CAPTURES, MAC_AUTHORITY_CAPTURES, MIN_CAPTURE_COUNTS, ROOT, _load_signed_sources


def internal_only(event, args):
    if event in ('socket.connect','socket.bind','socket.getaddrinfo','socket.gethostbyname'):
        addr = args[0] if event in ('socket.getaddrinfo','socket.gethostbyname') else args[1]
        host = addr[0] if isinstance(addr,tuple) else addr
        if host not in ('localhost','127.0.0.1','::1'):
            raise RuntimeError('发布验收只能使用本机测试通信。')


def check_runtime(op):
    # The HTTP scenarios require a real Windows loopback connection.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            with socket.create_connection(listener.getsockname(), timeout=5):
                pass
    except OSError as error:
        raise RuntimeError(f'正式验收无法建立本机测试所需的 127.0.0.1 连接。{error}') from error
    if (sha256((op/'RUNTIME-MANIFEST.json').read_bytes()).hexdigest() != RUNTIME_SHA or
            file_hash(ROOT/'runtime-tools/bin/curl.exe') != CURL_SHA or file_hash(ROOT/'runtime-tools/bin/node.exe') != NODE_SHA):
        raise RuntimeError('实际验收运行时或 HTTPS 组件与公开锁定版本不符。')
    from importlib.metadata import version
    from integrations.nautilus.phase2.persistence import DurableNativeStore
    if version('nautilus_trader') != '1.231.0+alpha.phase2.1':
        raise ValueError('Windows Nautilus SDK 版本不符。')
    with TemporaryDirectory() as temp:
        ledger = Path(temp)/'empty.sqlite3'
        with closing(DurableNativeStore(ledger,initialize=True)) as store:
            store.load()
        with closing(DurableNativeStore(ledger)) as reopened:
            reopened.load()
    node = ROOT/'runtime-tools/bin/node.exe'
    result = subprocess.check_output([str(node),'--version'], timeout=5).strip()
    curl = subprocess.check_output([str(ROOT/'runtime-tools/bin/curl.exe'),'--version'], timeout=5)
    if result != b'v24.14.1' or b'Schannel' not in curl:
        raise RuntimeError('Windows Node/Schannel 未通过实际运行核验。')
    for project, module in (('monitoring/feed','ccxt'),('integrations/operations-mcp','@modelcontextprotocol/sdk/client/index.js')):
        subprocess.run([str(node),'--input-type=module','-e','await import('+json.dumps(module)+')'],
                       cwd=ROOT/project,check=True,timeout=20)


def prepare_signers(source):
    os.environ['OPENAI_CAPTURE_PINNED_SOURCE'] = str(source)
    os.environ['ALPHA_WINDOWS_TEST_SIGNER'] = str(source)
    tests = ROOT/'tests/openai_arbitrage'
    sys.path.insert(0,str(tests))
    import test_production_service

    def captured_signers(selected, *, owner=None):
        if Path(selected).resolve() != source:
            raise ValueError('捕获程序选择了另一个签名来源。')
        mod = _load_signed_sources(source,'_alpha_win_capture')
        return mod.exchanges, mod.secrets

    # Existing capture tests pass owner=st_uid to the POSIX loader. At that same seam the
    # Windows tests load the identical public signer bytes with the Windows file and digest checks.
    test_production_service._load_pinned_sources = captured_signers


def run_groups(names):
    counts = {}
    failed_groups = []
    for index, name in enumerate(names, 1):
        if os.environ.get('ALPHA_CAPTURE_PROGRESS') == '1':
            with Path('capture-progress.log').open('a',encoding='ascii') as log:
                log.write(f'{index} {len(names)} {sum(counts.values())}\n')
        suite = unittest.defaultTestLoader.loadTestsFromName(name)
        if name == 'test_production_service':
            cases = [case for group in suite for case in group]
            excluded = {case._testMethodName for case in cases} & set(MAC_AUTHORITY_CAPTURES)
            if excluded != set(MAC_AUTHORITY_CAPTURES):
                raise RuntimeError('已记录的平台专属验收发生变动。')
            suite = unittest.TestSuite(case for case in cases if case._testMethodName not in excluded)
        stream = StringIO()
        with redirect_stdout(StringIO()):
            out = unittest.TextTestRunner(stream=stream).run(suite)
        if not out.wasSuccessful() or out.skipped or out.testsRun < MIN_CAPTURE_COUNTS[name]:
            sys.stderr.write(stream.getvalue())
            failed_groups.append(name)
        counts[name] = out.testsRun
    if failed_groups:
        raise RuntimeError(f'Windows 离线验收已运行 {sum(counts.values())} 项，未通过的测试组：'
                           + ', '.join(failed_groups))
    return counts


def main():
    op = ROOT/'workspace-operator'
    if (not sys.flags.isolated or not sys.dont_write_bytecode or sys.platform != 'win32' or
            Path(sys.executable).resolve() != op/'runtime/python.exe'):
        raise RuntimeError('离线验收需要发行包的独立 Windows 解释器。')
    sys.addaudithook(internal_only)
    selection = os.environ.get('ALPHA_CAPTURE_GROUP')
    if selection in (None, 'preflight'):
        check_runtime(op)
    if selection == 'preflight':
        print(json.dumps({'captureProtocol': 2}))
        return
    if selection is not None and selection not in CAPTURES:
        raise ValueError('未知的 Windows 验收组。')
    prepare_signers(op/'source/sealed_legacy')
    print(json.dumps(run_groups((selection,) if selection else CAPTURES)))


if __name__ == '__main__':
    main()
