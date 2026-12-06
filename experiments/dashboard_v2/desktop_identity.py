"""Prove which local workspace will receive a launch credential before opening the browser."""
from http.client import HTTPConnection
import hmac
import json
import re
from secrets import token_hex


def identity(secret, pid, port, revision, workspace, challenge):
    if not re.fullmatch('[0-9a-f]{64}', challenge):
        raise ValueError('启动身份查询无效。')
    row = dict(kind='alpha-native-workspace', schema=1, pid=pid, port=port, revision=revision,
               workspace=workspace, challenge=challenge)
    payload = json.dumps(row, ensure_ascii=True, separators=(',', ':'), sort_keys=True).encode('ascii')
    return dict(row, proof=hmac.digest(bytes.fromhex(secret), payload, 'sha256').hex())


def check_identity(secret, pid, port, revision, workspace):
    challenge = token_hex(32)
    client = HTTPConnection('127.0.0.1', port, timeout=4)
    try:
        client.request('GET', '/api/operations/v1/launcher-identity?challenge=' + challenge)
        response = client.getresponse()
        raw = response.read(1601)
        if response.status != 200 or len(raw) > 1600:
            raise ValueError('当前端口尚未确认属于这个工作台。')
        received = json.loads(raw)
    finally:
        client.close()
    expected = identity(secret, pid, port, revision, workspace, challenge)
    proof = received.pop('proof', None) if type(received) is dict else None
    signed = expected.pop('proof')
    if (received != expected or not isinstance(proof, str) or not re.fullmatch('[0-9a-f]{64}', proof)
            or not hmac.compare_digest(proof, signed)):
        raise ValueError('当前端口属于其他工作台或工作区。')
