"""Contract and loopback reader for the BTC/USD settlement quote."""

from decimal import Decimal
from http.client import HTTPConnection, HTTPException
import json
import re
import time


MAX_AGE_MS = 30_000
PAIR = 'BTC-USD'
SOURCES = {'FIXTURE', 'COINBASE_PUBLIC'}


def settlement_ms(query):
    match = re.fullmatch(r'at=([0-9]{13})', query)
    now = time.time_ns() // 1_000_000
    if not match or not now - 30 * 86_400_000 <= int(match[1]) <= now:
        raise ValueError('结算时间超出本机只读报价范围')
    return int(match[1])


def valid_price(value):
    return (isinstance(value, str) and re.fullmatch(r'[0-9]{1,8}(?:\.[0-9]{1,12})?', value) is not None
            and 0 < Decimal(value) <= 10_000_000)


def validate_quote(data, at):
    if (type(data) is not dict or set(data) != {'source', 'pair', 'settledAtMs', 'quotedAtMs', 'priceUsd'}
            or data['source'] not in SOURCES or data['pair'] != PAIR or type(data['settledAtMs']) is not int
            or data['settledAtMs'] != at or type(data['quotedAtMs']) is not int
            or not 0 <= at - data['quotedAtMs'] <= MAX_AGE_MS or not valid_price(data['priceUsd'])):
        raise ValueError('报价无法匹配该结算时点')
    return data


def read_local_quote(port, at):
    if port is None:
        return None
    conn = HTTPConnection('127.0.0.1', port, timeout=4)
    try:
        conn.request('GET', f'/quote?at={at}', headers={'Accept': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            return None
        raw = response.read(2049)
        if len(raw) > 2048:
            return None
        return validate_quote(json.loads(raw), at)
    except (OSError, HTTPException, TypeError, ValueError):
        return None
    finally:
        conn.close()
