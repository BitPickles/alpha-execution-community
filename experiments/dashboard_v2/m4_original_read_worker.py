"""Read a single native group's attempted orders. Runs inside its installed M4 package."""
from contextlib import closing
import json
import os
import re
import stat
import sys
from time import time_ns


class ReadRefused(RuntimeError):
    pass


def require(ok, reason):
    if not ok:
        raise ReadRefused(reason)


def now_ms():
    return time_ns() // 1_000_000


def bind_group(store, group, accounts):
    from nautilus_trader.model.identifiers import ClientOrderId
    from experiments.openai_arbitrage.opening import _native_currencies
    from experiments.openai_arbitrage.once_run import FEE_COMPONENTS_KEY
    from experiments.openai_arbitrage.production_controls import group_alias
    from experiments.openai_arbitrage.production_dashboard import _alias
    from experiments.openai_arbitrage.production_journal import ACTIVE
    from experiments.openai_arbitrage.venue_execution import SYMBOLS

    require(store.read_only, 'NATIVE_LEDGER_REQUIRED')
    fields = store.load()
    plan = json.loads(fields.get(ACTIVE, b'null'))
    require(plan and group_alias(plan['group']) == group, 'GROUP_CHANGED')
    opening = json.loads(fields['openai:opening'])
    require({v: row['account_id'] for v, row in opening['opening'].items()} == accounts, 'NATIVE_LEDGER_REQUIRED')
    _native_currencies(opening['precision'])
    ids = plan['ids']
    intents = {r['client_order_id']: r for r in store.intentions() if r['group_id'] == plan['group']}
    require(type(ids) is list and 1 <= len(ids) <= 64 and len(set(ids)) == len(ids)
            and set(ids) == set(intents), 'NATIVE_LEDGER_REQUIRED')
    result = {v: [] for v in SYMBOLS}
    for cid in ids:
        order = store.load_order(ClientOrderId(cid))
        require(order is not None and str(order.client_order_id) == cid, 'NATIVE_LEDGER_REQUIRED')
        venue = order.instrument_id.venue.value.lower()
        require(venue in SYMBOLS and order.instrument_id == SYMBOLS[venue]
                and order.side.name in ('BUY', 'SELL') and order.order_type.name == 'LIMIT'
                and (order.account_id is None or str(order.account_id) == venue.upper() + '-' + accounts[venue]),
                'NATIVE_LEDGER_REQUIRED')
        ack = fields.get('openai:ack:' + cid)
        local = str(order.venue_order_id) if order.venue_order_id else None
        attempted = intents[cid]['dispatch_attempted']
        # A conflicting ACK is never a choice between two possible original orders.
        conflict = (ack is not None and (not re.fullmatch(rb'[1-9][0-9]{0,29}', ack)
                    or local is not None and ack != local.encode('ascii'))
                    or local is not None and not re.fullmatch(r'[1-9][0-9]{0,29}', local)
                    or attempted not in (0, 1) or not attempted and (ack is not None or local is not None))
        identifier = None if conflict else local or (ack.decode('ascii') if ack else None)
        fee_parts = json.loads(fields.get(FEE_COMPONENTS_KEY + cid, b'{}'))
        result[venue].append((_alias('ord', 'production', cid), order, bool(attempted), identifier, bool(conflict), fee_parts))
    return result


def failure(error, stamp):
    if str(error) in ('LOCAL_RECEIPT_CONFLICT', 'PERSISTED_FEE_COMMISSION_CONFLICT'):
        return dict(state='LOCAL_RECEIPT_CONFLICT', atMs=stamp())
    proof = getattr(error, 'evidence', None)
    status = proof.get('httpStatus') if type(proof) is dict else None
    result = dict(state='UNCONFIRMED', atMs=stamp())
    if type(status) is int and 400 <= status <= 599:
        result['httpStatus'] = status
    elif type(error).__name__ == 'ExecutionBlocked' and str(error) == 'GATE_ORDER_NOT_FOUND_UNVERIFIED':
        result['httpStatus'] = 404
    return result


def permission_sample(venue, state, at_ms, http=None):
    result = dict(state=state, atMs=at_ms, validUntilMs=at_ms + 30_000,
                  coverage='UTA_TRADING' if venue == 'bitget' else 'SPOT_PAIR_ALLOWLIST')
    if type(http) is int and 400 <= http <= 599:
        result['httpStatus'] = http
    return result


def bitget_permission(info, account):
    if account['state'] != 'VERIFIED':
        http = account.get('httpStatus')
        state = 'LOOKUP_DENIED' if http in (401, 403) else 'UNVERIFIED' if info is not None else 'UNAVAILABLE'
        return permission_sample('bitget', state, account['atMs'], http)
    mode, scopes = info.get('permType'), info.get('permissions')
    trading = (mode in ('read_and_write', 'read-and-write', 'read-write') and type(scopes) is list
               and all(type(s) is str for s in scopes) and set(scopes) == {'uta_mgt', 'uta_trade'})
    state = 'VERIFIED' if trading else 'READ_ONLY' if mode in ('readonly', 'read-only') else 'UNVERIFIED'
    return permission_sample('bitget', state, account['atMs'])


def gate_permission(bridge, identity, account_conflict, stamp):
    from hmac import compare_digest
    from types import SimpleNamespace
    from experiments.openai_arbitrage.mac_readonly import _uid

    read_only = False
    def get_key_settings(route):
        nonlocal read_only
        require(route.method == 'GET' and route.path == '/account/main_keys' and not route.query and
                route.payload is None, 'WRONG_PERMISSION_ROUTE')
        rows = bridge._call(route)
        # The installed validator's permission refusal covers several different conditions.
        # Describe explicit Spot read-only only for the same active key and expected user.
        if type(rows) is list and 0 < len(rows) <= 100:
            matches = []
            active_key = bridge.client.api_key
            for row in rows:
                key = row.get('key') if type(row) is dict else None
                if type(key) is str and key.isascii() and (compare_digest(key, active_key) or
                        re.fullmatch(r'[A-Za-z0-9_-]{6,64}\*{1,64}', key) and active_key.startswith(key.split('*', 1)[0])):
                    matches.append(row)
            if len(matches) == 1 and _uid(matches[0].get('user_id')) == identity and matches[0].get('state') == 1:
                permissions = matches[0].get('perms')
                if type(permissions) is list:
                    spot = [entry for entry in permissions if type(entry) is dict and entry.get('name') == 'spot']
                    read_only = len(spot) == 1 and spot[0].get('read_only') is True
        return rows

    # Delegate the complete production policy to this installed version. The one read goes
    # through the original bridge's signing and final-wire guards without changing its methods.
    probe = SimpleNamespace(venue=bridge.venue, symbol=bridge.symbol, client=bridge.client, _call=get_key_settings)
    http = None
    try:
        type(bridge).verify_gate_trade_key(probe, identity)
        state = 'VERIFIED'
    except Exception as error:
        failure_info = getattr(error, 'evidence', None)
        http = failure_info.get('httpStatus') if type(failure_info) is dict else None
        if http in (401, 403):
            state = 'LOOKUP_DENIED'
        elif str(error) == 'GATE_KEY_PERMISSIONS_UNVERIFIED' and read_only:
            state = 'READ_ONLY'
        elif type(failure_info) is dict:
            state = 'UNAVAILABLE'
        else:
            state = 'UNVERIFIED'
    if account_conflict and state in ('VERIFIED', 'READ_ONLY'):
        state = 'UNVERIFIED'
    return permission_sample('gate', state, stamp(), http)


def inspect_venues(bridges, accounts, bound, stamp=now_ms):
    from decimal import Decimal
    from nautilus_trader.model.events import OrderFilled
    from nautilus_trader.model.identifiers import AccountId
    from experiments.openai_arbitrage.venue_execution import _native_fills, _native_order, Route
    from experiments.openai_arbitrage.production_run import _fill_facts

    result = {}
    for venue in ('bitget', 'gate'):
        bridge = bridges[venue]
        info, account_conflict = None, False
        try:
            if venue == 'bitget':
                info = bridge._call(Route('GET', '/api/v3/account/info'))
                identity = info.get('userId')
            else:
                info = bridge._call(Route('GET', '/spot/fee', {'currency_pair': 'OPENAI_USDT'}))
                require(info.get('currency_pair', 'OPENAI_USDT') == 'OPENAI_USDT', 'WRONG_MARKET')
                identity = info.get('user_id')
            account_conflict = type(identity) in (str, int) and str(identity).isdigit() and str(identity) != accounts[venue]
            require(type(identity) in (str, int) and str(identity) == accounts[venue], 'WRONG_ACCOUNT')
            account = dict(state='VERIFIED', atMs=stamp())
        except Exception as error:
            account = failure(error, stamp)
            if str(error) == 'WRONG_MARKET':
                account_conflict = True
        permission = (bitget_permission(info, account) if venue == 'bitget' else
                      gate_permission(bridge, accounts[venue], account_conflict, stamp))
        legs = []
        result[venue] = dict(account=account, permission=permission, orders=legs)
        for alias, native, attempted, identifier, conflict, fee_parts in bound[venue]:
            leg = dict(id=alias, side=native.side.name, order=dict(state='NOT_CHECKED'), fills=dict(state='NOT_CHECKED'))
            legs.append(leg)
            if conflict:
                leg['order'] = dict(state='LOCAL_ID_CONFLICT')
                continue
            if not attempted:
                leg['order'] = dict(state='NOT_DISPATCHED')
                continue
            if account['state'] != 'VERIFIED':
                continue
            leg['queryBy'] = 'VENUE_ID' if identifier else 'ORIGINAL_CLIENT_ID'
            try:
                raw = bridge.order(native, identifier)
                report = _native_order(venue, raw, native, AccountId(venue.upper() + '-' + accounts[venue]),
                                       stamp() * 1_000_000)
                require(not identifier or str(report.venue_order_id) == identifier, 'WRONG_ORDER')
                require(report.filled_qty >= native.filled_qty and (not native.is_closed or
                        report.order_status == native.status and report.filled_qty == native.filled_qty),
                        'LOCAL_RECEIPT_CONFLICT')
                leg['order'] = dict(state='VERIFIED', atMs=stamp(), status=report.order_status.name,
                                    filledQuantity=str(report.filled_qty))
            except Exception as error:
                leg['order'] = failure(error, stamp)
                continue
            try:
                rows = bridge.fills(str(report.venue_order_id))
                saved = [e for e in native.events if isinstance(e, OrderFilled)]
                prior = {str(e.trade_id): e.commission for e in saved}
                parts = {}
                fills = _native_fills(venue, rows, report, stamp() * 1_000_000, fee_components=parts, prior_commissions=prior)
                checked = {f.trade_id: _fill_facts(f) for f in fills}
                require(len(prior) == len(saved) and all(checked.get(e.trade_id) == _fill_facts(e) for e in saved)
                        and all(tid in parts and sorted((a, Decimal(v)) for a, v in entries) == sorted(parts[tid])
                                for tid, entries in fee_parts.items()), 'LOCAL_RECEIPT_CONFLICT')
                leg['fills'] = dict(state='VERIFIED', atMs=stamp(), count=len(fills))
            except Exception as error:
                leg['fills'] = failure(error, stamp)
    return result


def main():
    package, revision, group = sys.argv[1:]
    sys.path.insert(0, package)
    from experiments.openai_arbitrage.once_authority import _no_acl
    from experiments.openai_arbitrage.production_authority import ProductionAuthority
    from integrations.nautilus.phase2.persistence import DurableNativeStore

    # preflight=True requires the installed STOP and absence of WRITE_ARMED. It validates
    # the running interpreter, the installed source tree, their manifests and native images.
    with closing(ProductionAuthority.open(preflight=True)) as authority:
        require(authority.revision == revision and str(authority.package) == package and authority.preflight
                and not authority.claimed and not authority.managed, 'INSTALLED_BUILD_REQUIRED')
        path = authority.state / 'openai-production-native.sqlite3'
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600, 'NATIVE_LEDGER_REQUIRED')
        _no_acl([path])
        accounts = authority.grant['accounts']
        with closing(DurableNativeStore(path, read_only=True)) as store:
            bound = bind_group(store, group, accounts)
        # Release the SQLite read transaction before waiting on either exchange.
        raw = sys.stdin.buffer.read(8193)
        require(0 < len(raw) <= 8192, 'LOCAL_KEYCHAIN_REQUIRED')
        bridges = authority.connect(handoff=json.loads(raw))
        venues = inspect_venues(bridges, accounts, bound)
    return dict(status='OBSERVED', group=group, sourceRevision=revision, venues=venues)


if __name__ == '__main__':
    try:
        result = main()
    except ReadRefused as error:
        result = dict(status='UNAVAILABLE', reason=str(error))
    except Exception as error:
        # The previous installed worker reports only typed, stable refusal codes. A changed
        # STOP/build or missing handoff is a prerequisite failure, never an exchange response.
        reason = {'PRODUCTION_PREFLIGHT_STOP_REQUIRED':'READ_ONLY_PREFLIGHT_REQUIRED',
                  'PRODUCTION_INSTALLED_BUILD_REQUIRED':'INSTALLED_BUILD_REQUIRED',
                  'PRODUCTION_BUILD_EVIDENCE_MISMATCH':'INSTALLED_BUILD_REQUIRED',
                  'PRODUCTION_CREDENTIAL_SCOPE_UNVERIFIED':'LOCAL_KEYCHAIN_REQUIRED'}.get(
                      str(error), 'PROTECTED_READER_UNAVAILABLE')
        result = dict(status='UNAVAILABLE', reason=reason)
    print(json.dumps(result, allow_nan=False))
