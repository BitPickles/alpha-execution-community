"""Launch readiness for the owner-only M4 trading control."""
from time import time_ns

VENUES = ('bitget', 'gate')


def _fresh(observed, now, lease):
    return type(observed) is int and 0 <= now - observed <= lease


def launch_readiness(status, now=None):
    now = time_ns() // 1_000_000 if now is None else now
    if status is None or not _fresh(status.get('lastSampleAtMs'), now, 15_000):
        return 'STATUS_UNAVAILABLE'
    if status.get('unfinishedPair') is not None:
        return 'PAIR_PENDING'
    if status.get('durableHalt') or status.get('executionState') == 'FROZEN':
        return 'RISK_FROZEN'
    if (status.get('mode') == 'PROTECTED_EXECUTION' and status.get('orderChannel') == 'ARMED'
            and status.get('writeEnabled') is status.get('liveEnabled') is True):
        return 'ALREADY_RUNNING'
    if status.get('mode') != 'PROTECTED_READ_ONLY' or status.get('orderChannel') != 'DISABLED':
        return 'READ_ONLY_REQUIRED'
    if (status.get('state') != 'WAITING' or status.get('executionState') != 'WAITING'
            or status.get('executionExpected') is True or status.get('liveEnabled') is not False
            or status.get('writeEnabled') is not False or 'unfinishedPair' not in status):
        return 'PREFLIGHT_PENDING'
    if (not _fresh(status.get('accountObservedAtMs'), now, 30_000)
            or status.get('accounts') != dict.fromkeys(VENUES, '已核对')
            or type(status.get('orders')) is not int or status['orders'] != 0 or status.get('exposureUsdt') != '0'):
        return 'ACCOUNTS_PENDING'
    markets = status.get('markets')
    if (not isinstance(markets, dict)
            or not all(isinstance(markets.get(venue), dict) and markets[venue].get('state') == 'FRESH' for venue in VENUES)
            or status.get('gateKeyScope') != 'VERIFIED'):
        return 'VENUES_PENDING'
    return 'READY'
