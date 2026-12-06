"""Capture only numeric curl diagnostics at the existing signed transport boundary."""

from decimal import Decimal
import re
from secrets import token_hex
import subprocess


_DNS_ERRORS = {5, 6}
_TLS_ERRORS = {35, 51, 53, 54, 58, 59, 60, 66, 77, 80, 82, 83, 90, 91, 98}
_TIMINGS = b',%{time_namelookup},%{time_connect},%{time_appconnect},%{time_total}'
_NUMBER = rb'[0-9]{1,6}\.[0-9]{6}'


def _failure(code, timings):
    if code in _DNS_ERRORS:
        return 'DNS_FAILED'
    if code in _TLS_ERRORS:
        return 'TLS_FAILED'
    if code == 7:
        return 'CONNECT_FAILED'
    if code == 28:
        if timings is None or timings[0] == timings[1] == timings[2] == 0:
            return 'TIMEOUT_PHASE_UNVERIFIED'
        if timings[1] == 0:
            return 'CONNECT_TIMEOUT'
        if timings[2] == 0:
            return 'TLS_TIMEOUT'
        return 'TIMEOUT_AFTER_TLS'
    return 'TRANSPORT_FAILED' if code else None


class CurlDiagnostics:
    """Extend curl's local write-out and strip the extension before response parsing."""

    def __init__(self, *, before_send=None):
        self.evidence = None
        self.before_send = before_send

    def __call__(self, argv, *, input, **options):
        marker = b'__ALPHA_CURL_' + token_hex(16).encode('ascii') + b'__'
        _, separator, last = input.rpartition(b'\nwrite-out = "')
        instrumented = bool(separator and re.fullmatch(
            rb'__OPENAI_ARB_HTTP_[a-f0-9]{32}__%\{http_code\}(?::%header\{x-gate-trace-id\})?"\n', last))
        if instrumented:
            input = input[:-2] + marker + _TIMINGS + b'"\n'
        if self.before_send is not None:
            self.before_send()
        try:
            completed = subprocess.run(argv, input=input, **options)
        except subprocess.TimeoutExpired:
            self.evidence = dict(curlExit=None, category='PROCESS_TIMEOUT')
            raise
        except OSError:
            self.evidence = dict(curlExit=None, category='PROCESS_START_FAILED')
            raise
        timings = None
        if instrumented and type(completed.stdout) is bytes:
            original, found, tail = completed.stdout.rpartition(marker)
            if found:
                completed.stdout = original
                if re.fullmatch((b',' + _NUMBER) * 4, tail):
                    timings = tuple(Decimal(field.decode('ascii')) for field in tail[1:].split(b','))
        code = completed.returncode
        self.evidence = dict(curlExit=code, category=_failure(code, timings))
        if timings is not None:
            self.evidence['elapsedMs'] = int(timings[3] * 1000)
        return completed
