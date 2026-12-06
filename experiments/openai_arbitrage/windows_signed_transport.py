"""Run the pinned signer's single final request with the installed Windows Schannel curl."""
import ctypes
from ctypes import wintypes
from pathlib import Path
import subprocess

from .curl_diagnostics import CurlDiagnostics
from .production_risk import require


def _system_directory():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    target = ctypes.create_unicode_buffer(32768)
    kernel.GetSystemDirectoryW.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    used = kernel.GetSystemDirectoryW(target, len(target))
    if not 0 < used < len(target):
        raise OSError('WINDOWS_SYSTEM_DIRECTORY_UNAVAILABLE')
    return Path(target.value)


class SignedWindowsCurl:
    """The signer supplies the exact URL, headers, body, and status sentinel over anonymous stdin."""
    def __init__(self, package, *, before_send=None):
        self.package = package
        self.diagnostics = CurlDiagnostics(before_send=before_send)

    @property
    def evidence(self):
        return self.diagnostics.evidence

    def __call__(self, argv, *, input, stdout, stderr, timeout, check, shell, env):
        require(argv == ['/usr/bin/curl','--disable','--config','-'] and type(input) is bytes and 0<len(input)<=24_576
                and stdout == subprocess.PIPE and stderr == subprocess.DEVNULL and check is False and shell is False
                and type(timeout) in (int,float) and 0<timeout<=8, 'WINDOWS_SIGNED_REQUEST_UNVERIFIED')
        self.package.assert_current()
        system = _system_directory()
        # No inherited proxy, home, curl configuration, CA overrides, or diagnostic/key log destinations.
        clean = {'SystemRoot':str(system.parent),'PATH':str(system),'CURL_SSL_BACKEND':'schannel'}
        command = [str(self.package.curl),'--disable','--tlsv1.2','--max-redirs','0','--retry','0',
                   '--max-filesize','1048576','--config','-']
        return self.diagnostics(command,input=input,stdout=stdout,stderr=stderr,timeout=timeout,check=False,
                                shell=False,env=clean,cwd=str(system),creationflags=subprocess.CREATE_NO_WINDOW)
