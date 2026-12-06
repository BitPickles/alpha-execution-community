"""Capture the Windows process boundary. No exchange traffic, persistent settings, or live credentials."""
from base64 import b64encode
from hashlib import sha512
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from experiments.openai_arbitrage.windows_signed_transport import SignedWindowsCurl, _system_directory


def pinned_exchange():
    from scripts.windows_workspace_release import _load_signed_sources
    root = Path(__file__).resolve().parents[2]
    directory = root/'sealed_legacy'
    if not directory.is_dir():
        directory = Path(os.environ.get('ALPHA_WINDOWS_TEST_SIGNER',root/'vendor/openai-spot/sealed_legacy'))
    if directory.name!='sealed_legacy' or not directory.is_dir():
        raise AssertionError('Windows capture requires the three pinned release signer sources')
    return _load_signed_sources(directory,'_alpha_windows_native_capture').exchanges


class PackageFixture:
    def __init__(self):
        self.source_digest,self.runtime_digest,self.technical_digest = '5'*64,'7'*64,'9'*64
        self.revision = 'e'*40
        self.curl = _system_directory() / 'curl.exe'
        self.current = True
        self.module = pinned_exchange()

    def assert_current(self):
        if not self.current:
            raise ValueError('WINDOWS_RELEASE_CHANGED')

    def assert_execution_process(self):
        self.assert_current()

    def exchange(self):
        self.assert_current()
        return self.module


class WindowsCapture:
    def __init__(self, package, keys, respond):
        self.package,self.keys,self.respond = package,keys,respond
        self.paths = []

    def __call__(self, command, *, input, **options):
        assert command == [str(self.package.curl),'--disable','--tlsv1.2','--max-redirs','0','--retry','0',
                           '--max-filesize','1048576','--config','-']
        assert set(options['env']) == {'SystemRoot','PATH','CURL_SSL_BACKEND'}
        assert options['env']['CURL_SSL_BACKEND']=='schannel' and options['shell'] is False
        assert options['creationflags']==subprocess.CREATE_NO_WINDOW and options['stderr']==subprocess.DEVNULL
        fields,headers={},{}
        for line in input.decode('utf-8').splitlines():
            if ' = ' not in line:
                continue
            name,value=line.split(' = ',1)
            value=json.loads(value)
            if name=='header':
                key,val=value.split(': ',1)
                headers[key.lower()]=val
            else:
                assert name not in fields
                fields[name]=value
        assert fields['noproxy']=='*' and fields['proto']=='=https' and fields['proto-redir']=='=https'
        parsed=urlsplit(fields['url'])
        venue={'api.bitget.com':'bitget','api.gateio.ws':'gate'}[parsed.netloc]
        method=fields['request']
        raw=fields.get('data-raw','')
        creds=self.keys[venue]
        if venue=='bitget':
            assert headers['access-key']==creds['apiKey'] and headers['access-passphrase']==creds['passphrase']
            text=headers['access-timestamp']+method+parsed.path+('?' + parsed.query if parsed.query else '')+raw
            expected=b64encode(hmac.digest(creds['secret'].encode(),text.encode(),'sha256')).decode()
            assert hmac.compare_digest(headers['access-sign'],expected)
        else:
            assert headers['key']==creds['apiKey']
            text='\n'.join([method,parsed.path,parsed.query,sha512(raw.encode()).hexdigest(),headers['timestamp']])
            assert hmac.compare_digest(headers['sign'],hmac.digest(creds['secret'].encode(),text.encode(),'sha512').hex())
        wire=SimpleNamespace(method=method,url=fields['url'],body=raw.encode())
        self.paths.append((venue,method,parsed.path))
        status,data=self.respond(venue,wire)
        tag=fields['write-out'].replace('%{http_code}',str(status)).replace('%header{x-gate-trace-id}','fixture-trace-13')
        tag=re.sub(r'%\{time_[a-z]+\}','0.001000',tag)
        return subprocess.CompletedProcess(command,0,json.dumps(data,separators=(',',':')).encode()+tag.encode())


@unittest.skipUnless(os.name=='nt','Windows Schannel process boundary')
class WindowsSignedTransportTests(unittest.TestCase):
    def test_pinned_signers_reach_only_windows_curl_and_preserve_nonretryable_gate_reject(self):
        from experiments.openai_arbitrage.venue_execution import SignedSpotBridge, Route, ExecutionBlocked
        from experiments.openai_arbitrage.windows_authority import WindowsProductionAuthority
        keys={'gate':{'apiKey':'test-gate','secret':'gate-fixture'},'bitget':{'apiKey':'test-bitget','secret':'bitget-fixture','passphrase':'scope-fixture'}}
        package=PackageFixture()
        with patch.object(WindowsProductionAuthority,'require'),patch.object(WindowsProductionAuthority,'_account_lease'),patch.object(
                WindowsProductionAuthority,'_signer_at_dispatch'),patch.object(subprocess,'run',
                side_effect=WindowsCapture(package,keys,lambda v,w:(200,{'code':'00000','data':{'ok':True}} if v=='bitget' else {'ok':True}))) as send:
            authority=object.__new__(WindowsProductionAuthority)
            authority.package=package
            for venue, signing in keys.items():
                credentials=dict(api_key=signing['apiKey'],api_secret=signing['secret'])
                if venue=='bitget':
                    credentials['passphrase']=signing['passphrase']
                bridge=SignedSpotBridge(venue,package.module,credentials,authority=authority,production=True)
                result=bridge._call(Route('GET','/api/v3/account/info' if venue=='bitget' else '/spot/fee',
                                             None if venue=='bitget' else {'currency_pair':'OPENAI_USDT'}))
                self.assertEqual(result,{'ok':True})
                with self.assertRaises(ExecutionBlocked):
                    bridge._call(Route('GET','/different-route'))
            self.assertEqual(send.call_count,2)
        status=400
        response={'label':'FOK_NOT_FILL','message':'temporary synthetic evidence'}
        url='https://api.gateio.ws/api/v4/spot/orders'
        def completed(_cmd,*,input,**_):
            marker=json.loads(next(line.split(' = ',1)[1] for line in input.decode().splitlines() if line.startswith('write-out')))
            suffix=re.sub(r'%\{time_[a-z]+\}','0.001000',marker.replace('%{http_code}',str(status)).replace('%header{x-gate-trace-id}','fixture-trace-14'))
            return subprocess.CompletedProcess(_cmd,0,json.dumps(response).encode()+suffix.encode())
        with patch.object(subprocess,'run',side_effect=completed) as send:
            def once():
                return package.module._curl_json_once('POST',url,headers={'KEY':'only-fixture','SIGN':'fixture-sig'},
                    body=b'{}',timeout=4,gate_order=True,runner=SignedWindowsCurl(package))
            self.assertEqual((once().outcome,once().curl_exit),('rejected',0))
            response['id']='22134'
            self.assertEqual(once().outcome,'http_error')
            status=302
            self.assertEqual(once().outcome,'http_error')
            self.assertEqual(send.call_count,4)
            package.current=False
            with self.assertRaisesRegex(ValueError,'WINDOWS_RELEASE_CHANGED'):
                once()
            self.assertEqual(send.call_count,4)
