"""One-shot M4 account observation using the pinned legacy signing and Keychain code."""

from decimal import Decimal, localcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from types import ModuleType
from urllib.parse import parse_qsl, urlsplit

from .accounts import INSTRUMENTS
from lib.fee_cost import PLATFORM_TOKENS


LEGACY_PATH = Path('Documents/ChatGPT/Pre 市场套利')
LEGACY_HASHES = {
    'core': 'e80e0b02499b123014458634b96faa7bd8aa08bec588b77076a2a08ee32dc43c',
    'exchanges': '3bae8f3a7ce27661f08582c1ae5c67a9bdea71db034bc737a42897dbee6a4734',
    'secrets': '2605b7c9e5e92d99732485eab9e79d7b19c4dfbfb15ebcd548c2ed6b84179384',
}
SEALED_EXCHANGES_SHA256 = 'b3768bdc12937cddccb7366f484e774eae86f89ca7695ddaabf5fdc51752ca37'
PACKAGE = '_alpha_m4_pinned_openai_arb'
HOSTS = {'api.bitget.com': 'bitget', 'api.gateio.ws': 'gate'}
AUTH = {
    'bitget': {'ACCESS-KEY', 'ACCESS-SIGN', 'ACCESS-PASSPHRASE', 'ACCESS-TIMESTAMP', 'Content-Type', 'locale'},
    'gate': {'KEY', 'SIGN', 'Timestamp', 'Content-Type'},
}
BITGET_SCOPE = {'category': 'SPOT', 'symbol': INSTRUMENTS['bitget']}
GATE_SCOPE = {'currency_pair': INSTRUMENTS['gate'], 'page': '1', 'limit': '10'}
BITGET_ALL_OPEN = {'category': 'SPOT', 'limit': '10'}
GATE_ALL_OPEN = {'page': '1', 'limit': '10'}
ASSETS = {'bitget': ('PREOPAI', 'USDT'), 'gate': ('OPENAI', 'USDT', 'GT')}
OPTIONAL_OPENING_ASSETS = {'bitget': (PLATFORM_TOKENS['bitget'],), 'gate': ()}
GATE_FEE_SCOPE = {'currency_pair': INSTRUMENTS['gate']}
GATE_ERROR_LABELS = frozenset({
    'FORBIDDEN', 'IP_FORBIDDEN', 'INVALID_KEY', 'INVALID_SIGNATURE', 'INVALID_CREDENTIALS',
    'READ_ONLY', 'MISSING_REQUIRED_HEADER', 'REQUEST_EXPIRED', 'ACCOUNT_LOCKED',
    'INVALID_PARAM_VALUE', 'INVALID_ARGUMENT', 'INVALID_CURRENCY', 'INVALID_CURRENCY_PAIR',
    'METHOD_NOT_ALLOWED', 'NOT_FOUND', 'FAILED_RETRIEVE_ASSETS', 'TOO_MANY_REQUESTS',
})
BALANCE_FIELDS = ('total', 'available', 'locked')
CHECKPOINT_NAME = 'inventory-ledger-checkpoint.json'
CHECKPOINT_MAX_SKEW_MS = 60_000
ROUTES = {
    'bitget': {
        '/api/v3/account/info': ({},),
        '/api/v3/account/assets': ({},),
        '/api/v3/trade/unfilled-orders': (dict(BITGET_SCOPE, limit='10'), BITGET_ALL_OPEN),
        '/api/v3/trade/history-orders': (dict(BITGET_SCOPE, limit='10'),),
    },
    'gate': {
        '/api/v4/account/detail': ({},),
        '/api/v4/spot/open_orders': (GATE_ALL_OPEN,),
        '/api/v4/spot/accounts': tuple({'currency': asset} for asset in ASSETS['gate']),
        '/api/v4/spot/orders': tuple(dict(GATE_SCOPE, status=state) for state in ('open', 'finished')),
        '/api/v4/spot/my_trades': (GATE_SCOPE,),
        '/api/v4/spot/fee': (GATE_FEE_SCOPE,),
    },
}


class ReadOnlyRefused(RuntimeError):
    """Only stable, non-sensitive codes are carried out of the capture process."""


def _regular_bytes(path, *, owner=None):
    if path.absolute() != path.resolve(strict=True):
        raise ReadOnlyRefused('LEGACY_PATH_NOT_EXACT')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != (os.getuid() if owner is None else owner) or info.st_mode & 0o022:
            raise ReadOnlyRefused('LEGACY_SOURCE_PERMISSIONS')
        return stream.read(262_145)


def _load_legacy(root):
    if (root / 'STOP').is_symlink() or not (root / 'STOP').is_file():
        raise ReadOnlyRefused('LEGACY_STOP_REQUIRED')
    cfg = json.loads(_regular_bytes(root / 'config.json'))
    secret_config = cfg.get('secrets', {})
    if (cfg.get('symbols') != INSTRUMENTS or cfg.get('account_mode', {}).get('bitget') != 'uta'
            or secret_config.get('backend') != 'keychain' or secret_config.get('service') != 'openai-arb'
            or secret_config.get('allow_env_fallback') is not False):
        raise ReadOnlyRefused('LEGACY_SCOPE_MISMATCH')
    return _load_pinned_sources(root / 'openai_arb')


def _load_pinned_sources(directory, *, owner=None):
    sources = {}
    for name, expected in LEGACY_HASHES.items():
        if name == 'exchanges' and directory.name == 'sealed_legacy':
            expected = SEALED_EXCHANGES_SHA256
        source = directory / (name + '.py')
        raw = _regular_bytes(source, owner=owner)
        if sha256(raw).hexdigest() != expected:
            raise ReadOnlyRefused('LEGACY_SOURCE_HASH_MISMATCH')
        sources[name] = compile(raw, str(source), 'exec')
    package = ModuleType(PACKAGE)
    package.__path__ = []
    sys.modules[PACKAGE] = package
    modules = {}
    # Load the verified source bytes only, without the old CLI, ledger, or cached bytecode.
    for name, code in sources.items():
        module = ModuleType(f'{PACKAGE}.{name}')
        module.__package__ = PACKAGE
        sys.modules[module.__name__] = module
        exec(code, module.__dict__)
        modules[name] = module
    return modules['exchanges'], modules['secrets']


class FixedReads:
    def __init__(self, send):
        self.send = send
        self.requests = []
        self.bitget_fill_order_id = None

    def __call__(self, method, url, *, headers, body_bytes=None, timeout=8, retries=0):
        parsed = urlsplit(url)
        venue = HOSTS.get(parsed.netloc)
        if method != 'GET' or body_bytes is not None or retries != 0 or parsed.scheme != 'https' or not venue or parsed.fragment:
            raise ReadOnlyRefused('FINAL_METHOD_OR_DESTINATION_REFUSED')
        try:
            items = parse_qsl(parsed.query, strict_parsing=True, max_num_fields=5)
        except ValueError:
            raise ReadOnlyRefused('FINAL_QUERY_REFUSED') from None
        query = dict(items)
        allowed = ROUTES[venue].get(parsed.path, ())
        if venue == 'bitget' and parsed.path == '/api/v3/trade/fills' and self.bitget_fill_order_id:
            allowed = ({'category': 'SPOT', 'orderId': self.bitget_fill_order_id, 'limit': '10'},)
        if query not in allowed or len(query) != len(items):
            raise ReadOnlyRefused('FINAL_ROUTE_OR_QUERY_REFUSED')
        if (set(headers) != AUTH[venue] or headers['Content-Type'] != 'application/json'
                or any(type(value) is not str or not value or not value.isascii()
                       or not value.isprintable() for value in headers.values())):
            raise ReadOnlyRefused('FINAL_HEADER_REFUSED')
        receipt = dict(venue=venue, method='GET', path=parsed.path, status='PENDING')
        if venue == 'gate' and parsed.path == '/api/v4/spot/accounts':
            receipt['asset'] = query['currency']
        if venue == 'gate' and parsed.path == '/api/v4/spot/orders':
            receipt['order_scope'] = query['status']
        self.requests.append(receipt)
        try:
            value = self.send('GET', url, headers={**headers, 'Accept': 'application/json'}, body=None,
                              timeout=min(8, timeout))
        except Exception as error:
            code = getattr(error, 'status', None)
            if type(code) is int and 400 <= code <= 599:
                receipt['http_status'] = code
            if venue == 'gate' and 'http_status' in receipt:
                label = getattr(error, 'label', None)
                gate_code = getattr(error, 'code', None)
                receipt['gate_error_label'] = label if type(label) is str and label in GATE_ERROR_LABELS else 'UNAVAILABLE'
                if type(gate_code) is str and (gate_code in GATE_ERROR_LABELS or re.fullmatch(r'[0-9]{1,16}', gate_code)):
                    receipt['gate_error_code'] = gate_code
            receipt['status'] = 'TRANSPORT_OR_HTTP_FAILURE'
            raise ReadOnlyRefused(receipt['status']) from None
        if venue == 'bitget' and (type(value) is not dict or value.get('code') != '00000'):
            code = value.get('code') if type(value) is dict else None
            if type(code) is str and re.fullmatch(r'[0-9]{5}', code):
                receipt['business_code'] = code
            receipt['status'] = 'BUSINESS_REFUSED'
            raise ReadOnlyRefused(receipt['status'])
        receipt['status'] = 'OK'
        return value


def _page(value, venue, *, bitget_key='list'):
    rows = value.get(bitget_key) if venue == 'bitget' and type(value) is dict else value
    symbol_field = 'symbol' if venue == 'bitget' else 'currency_pair'
    if type(rows) is not list or len(rows) > 10 or any(
            type(row) is not dict or row.get(symbol_field) != INSTRUMENTS[venue]
            or (venue == 'bitget' and row.get('category') != 'SPOT') for row in rows):
        raise ReadOnlyRefused('PRODUCT_OR_PAGE_UNVERIFIED')
    return rows


def _number(value, *, signed=False):
    if type(value) is not str or not re.fullmatch(r'-?[0-9]{1,32}(?:\.[0-9]{1,32})?', value):
        return None
    if not signed and Decimal(value) < 0:
        return None
    return value


def _uid(value):
    if type(value) in (str, int) and re.fullmatch(r'[1-9][0-9]{0,29}', str(value)):
        return str(value)
    return None


def _asset_facts(value, venue, requested):
    rows = value.get('assets') if venue == 'bitget' and type(value) is dict else value
    if type(rows) is not list or any(type(row) is not dict for row in rows):
        raise ReadOnlyRefused('ASSET_SCHEMA_UNVERIFIED')
    currency = 'coin' if venue == 'bitget' else 'currency'
    found = {}
    for row in rows:
        asset = str(row.get(currency, '')).upper()
        if asset not in requested:
            continue
        if asset in found:
            raise ReadOnlyRefused('DUPLICATE_ASSET_ROW')
        available = _number(row.get('available'))
        locked = _number(row.get('locked'))
        total = _number(row.get('balance'), signed=True) if venue == 'bitget' else None
        if venue == 'gate' and available is not None and locked is not None:
            with localcontext() as ctx:
                ctx.prec = 80
                total = format(Decimal(available) + Decimal(locked), 'f')
        found[asset] = dict(total=total, available=available, locked=locked)
        if venue == 'bitget':
            found[asset]['debt'] = _number(row.get('debt'))
    return found


def _asset_summary(found, requested):
    return {asset: ('PRESENT' if None not in found[asset].values() else 'FIELDS_INCOMPLETE')
            if asset in found else 'NOT_RETURNED' for asset in requested}


def _fee_currency(value):
    return value if type(value) is str and re.fullmatch(r'[A-Z0-9_]{1,24}', value) else None


def _fill_fees(venue, rows):
    if rows is None:
        return None
    if venue == 'gate':
        return [dict(fee=_number(row.get('fee'), signed=True), fee_currency=_fee_currency(row.get('fee_currency')),
                     gt_fee=_number(row.get('gt_fee'), signed=True),
                     point_fee=_number(row.get('point_fee'), signed=True)) for row in rows]
    return [
        [dict(fee=_number(fee.get('fee'), signed=True), fee_currency=_fee_currency(fee.get('feeCoin')))
         for fee in row['feeDetail'] if isinstance(fee, dict)]
        if isinstance(row.get('feeDetail'), list) else None
        for row in rows
    ]


def _compare_balances(facts, checkpoint):
    statuses, deltas = {}, {}
    for venue, captured in facts.items():
        status = statuses[venue] = {}
        expected = checkpoint.get('venues', {}).get(venue) if checkpoint else None
        optional = set(OPTIONAL_OPENING_ASSETS[venue])
        expected_assets = expected.get('balances', {}) if isinstance(expected, dict) else {}
        assets = set(captured['balances']) | (set(expected_assets) if isinstance(expected_assets, dict) else set())
        for asset in (*ASSETS[venue], *sorted(optional & assets)):
            current = captured['balances'].get(asset)
            if checkpoint is None:
                status[asset] = 'MISSING_INVENTORY_LEDGER'
            elif not checkpoint:
                status[asset] = 'LEDGER_CHECKPOINT_UNVERIFIED'
            elif not isinstance(expected, dict) or expected.get('instrument') != INSTRUMENTS[venue]:
                status[asset] = 'LEDGER_SCOPE_UNVERIFIED'
            elif not captured['account_id'] or not _uid(expected.get('account_id')):
                status[asset] = 'ACCOUNT_ID_UNVERIFIED'
            elif captured['account_id'] != _uid(expected['account_id']):
                status[asset] = 'ACCOUNT_ID_MISMATCH'
            elif (type(expected.get('observed_at_ms')) is not int or type(captured.get('observed_at_ms')) is not int
                  or abs(expected['observed_at_ms'] - captured['observed_at_ms']) > CHECKPOINT_MAX_SKEW_MS):
                status[asset] = 'LEDGER_TIME_MISMATCH'
            else:
                balances = expected.get('balances')
                reference = balances.get(asset) if isinstance(balances, dict) else None
                if (not isinstance(reference, dict) or not current
                        or any(current[field] is None or _number(reference.get(field), signed=(venue == 'bitget' and field == 'total')) is None
                               for field in BALANCE_FIELDS)):
                    status[asset] = 'INCOMPLETE_BALANCES'
                    continue
                with localcontext() as ctx:
                    ctx.prec = 80
                    difference = {field: Decimal(current[field]) - Decimal(reference[field]) for field in BALANCE_FIELDS}
                status[asset] = 'DIFFERENCE' if any(difference.values()) else 'MATCH'
                deltas.setdefault(venue, {})[asset] = {key: format(value, 'f') for key, value in difference.items()}
    return statuses, deltas


def _save_private(root, facts):
    if root.absolute() != root.resolve(strict=True):
        raise ReadOnlyRefused('PRIVATE_OUTPUT_PATH_UNSAFE')
    private = root / 'private-readonly'
    private.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(private, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ReadOnlyRefused('PRIVATE_OUTPUT_PATH_UNSAFE')
        checkpoint = _read_checkpoint(fd)
        statuses, deltas = _compare_balances(facts, checkpoint)
        name = f'account-facts-{time.time_ns()}.json'
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(name, flags, 0o600, dir_fd=fd), 'w', encoding='utf-8') as stream:
            json.dump(dict(venues=facts, reconciliation=statuses, exchange_minus_ledger=deltas), stream)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(fd)
    return dict(private_facts_written=True, reconciliation=statuses)


def _read_checkpoint(directory_fd):
    try:
        fd = os.open(CHECKPOINT_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 65_536):
            return {}
        raw = stream.read(65_537)
        if len(raw) > 65_536:
            return {}
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
    if (type(value) is dict and type(value.get('version')) is int and value['version'] == 1
            and value.get('source') == 'NEW_SYSTEM_INVENTORY_LEDGER'
            and type(value.get('venues')) is dict):
        return value
    return {}



GATE_CANCELED = frozenset({
    'cancelled', 'liquidate_cancelled', 'depth_not_enough', 'trader_not_enough', 'small',
    'ioc', 'poc', 'fok', 'stp', 'price_protect_cancelled',
})


def _gate_order(row, *, opened):
    account, status, finish = (row.get(key) for key in ('account', 'status', 'finish_as'))
    if account not in ('spot', 'unified'):
        raise ReadOnlyRefused('GATE_ORDER_ACCOUNT_UNVERIFIED')
    if row.get('trade_quote') not in (None, '', 'USDT'):
        raise ReadOnlyRefused('GATE_ORDER_QUOTE_UNVERIFIED')
    identifier = _uid(row.get('id'))
    side, kind = row.get('side'), row.get('type')
    if not identifier or side not in ('buy', 'sell') or kind not in ('market', 'limit'):
        raise ReadOnlyRefused('GATE_ORDER_SHAPE_UNVERIFIED')
    amount, left, filled = (_number(row.get(key)) for key in ('amount', 'left', 'filled_amount'))
    if amount is None or left is None or filled is None:
        raise ReadOnlyRefused('GATE_ORDER_QUANTITIES_UNVERIFIED')
    amount, left, filled = map(Decimal, (amount, left, filled))
    market_buy = kind == 'market' and side == 'buy'
    with localcontext() as ctx:
        ctx.prec = 80
        if amount <= 0 or left > amount or (not market_buy and left + filled != amount):
            raise ReadOnlyRefused('GATE_ORDER_QUANTITIES_CONFLICT')
    if opened and status == 'open' and finish in (None, '', 'open') and left > 0:
        normalized = 'PARTIALLY_FILLED' if filled else 'OPEN'
    elif not opened and status in ('closed', 'finished') and finish == 'filled' and not left and filled > 0:
        normalized = 'FILLED'
    elif not opened and status in ('closed', 'finished', 'cancelled') and (
            finish in GATE_CANCELED or status == 'cancelled' and finish in (None, '')):
        normalized = 'CANCELED'
    else:
        raise ReadOnlyRefused('GATE_ORDER_TERMINAL_UNVERIFIED')
    return dict(id=identifier, account=account, status=normalized, exchange_status=status,
                finish_as=finish, side=side, type=kind, amount_unit='USDT' if market_buy else 'OPENAI',
                amount=str(amount), left=str(left), filled_base=str(filled))


def _gate_trade_check(orders, fills):
    # The two first pages may not cover the same time range.
    if orders is None or fills is None:
        return 'GATE_TRADE_SAMPLE_UNAVAILABLE', []
    by_id = {row['id']: row for row in orders}
    if len(by_id) != len(orders):
        return 'GATE_ORDER_ID_DUPLICATE', []
    trade_facts, totals = {}, {}
    with localcontext() as ctx:
        ctx.prec = 80
        for row in fills:
            trade_id, order_id = _uid(row.get('id')), _uid(row.get('order_id'))
            qty = _number(row.get('amount'))
            side = row.get('side')
            if (not trade_id or not order_id or qty is None or Decimal(qty) <= 0 or side not in ('buy', 'sell')
                    or row.get('trade_quote') not in (None, '', 'USDT')):
                return 'GATE_TRADE_SAMPLE_UNVERIFIED', []
            fact = dict(id=trade_id, order_id=order_id, filled_base=qty, side=side)
            if trade_id in trade_facts:
                if trade_facts[trade_id] != fact:
                    return 'GATE_TRADE_ID_CONFLICT', []
                continue
            trade_facts[trade_id] = fact
            if order_id in by_id:
                if by_id[order_id]['side'] != side:
                    return 'GATE_TRADE_SIDE_CONFLICT', list(trade_facts.values())
                totals[order_id] = totals.get(order_id, Decimal(0)) + Decimal(qty)
        if any(qty > Decimal(by_id[order_id]['filled_base']) for order_id, qty in totals.items()):
            return 'GATE_TRADE_QUANTITY_CONFLICT', list(trade_facts.values())
        if not totals:
            return 'GATE_TRADE_NO_OVERLAP', list(trade_facts.values())
        if any(qty != Decimal(by_id[order_id]['filled_base']) for order_id, qty in totals.items()):
            return 'GATE_TRADE_SAMPLE_PARTIAL', list(trade_facts.values())
    return 'GATE_TRADE_OVERLAP_MATCH', list(trade_facts.values())


def _all_open_zero(value, venue):
    if venue == 'bitget':
        if type(value) is not dict or type(value.get('list')) is not list:
            raise ReadOnlyRefused('ALL_OPEN_RESPONSE_UNVERIFIED')
        return not value['list'] and value.get('cursor') in (None, '')
    if type(value) is not list or any(type(row) is not dict or type(row.get('total')) is not int
                                     or type(row.get('orders')) is not list for row in value):
        raise ReadOnlyRefused('ALL_OPEN_RESPONSE_UNVERIFIED')
    return all(row['total'] == 0 and not row['orders'] for row in value)


def _capture(root, *, opening=False):
    exchange, secrets = _load_legacy(root)
    if not exchange._macos_securetransport_curl_available():
        raise ReadOnlyRefused('VERIFIED_TLS_TRANSPORT_UNAVAILABLE')
    transport = FixedReads(exchange._curl_json_once)
    exchange.http_json = transport
    store = secrets.MacOSKeychain(allow_env_fallback=False)
    results, facts = {}, {}

    def record(target, name, operation):
        try:
            value = operation()
        except Exception as error:
            target[name] = str(error) if type(error) is ReadOnlyRefused else 'UNVERIFIED'
            return None
        target[name] = 'PASS'
        return value

    capture_start_ms = time.time_ns() // 1_000_000
    for venue in INSTRUMENTS:
        result = results[venue] = {'symbol': INSTRUMENTS[venue], 'history_complete': False}
        private = facts[venue] = dict(account_id=None, balances={}, observed_at_ms=None, fill_fees=None)
        try:
            prefix = venue.upper()
            credentials = dict(api_key=store.get(prefix + '_API_KEY'), api_secret=store.get(prefix + '_API_SECRET'))
            if venue == 'bitget':
                credentials.update(passphrase=store.get('BITGET_API_PASSPHRASE'), account_mode='uta')
            client_type = exchange.BitgetClient if venue == 'bitget' else exchange.GateClient
            client = client_type(symbol=INSTRUMENTS[venue], timeout=8, **credentials)
        except Exception:
            result['keychain'] = 'UNAVAILABLE'
            continue
        result['keychain'] = 'PASS'
        identity = record(result, 'authenticated_query', client.account_info if venue == 'bitget' else client.account_detail)
        identity_field = 'userId' if venue == 'bitget' else 'user_id'
        account_id = _uid(identity.get(identity_field)) if isinstance(identity, dict) else None
        private['account_id'] = account_id
        if venue == 'bitget' and not account_id:
            result['account_id_present'] = False
            continue
        if opening:
            path, params = (('/api/v3/trade/unfilled-orders', BITGET_ALL_OPEN) if venue == 'bitget'
                            else ('/spot/open_orders', GATE_ALL_OPEN))
            result['all_spot_open_zero'] = record(result, 'all_spot_open_query',
                lambda: _all_open_zero(client._private('GET', path, query=params), venue)) is True
        if venue == 'bitget':
            def asset_query():
                assets = ASSETS[venue] + (OPTIONAL_OPENING_ASSETS[venue] if opening else ())
                return _asset_facts(client._private('GET', '/api/v3/account/assets'), venue, assets)

            def order_query(path):
                return _page(client._private('GET', path, query=dict(BITGET_SCOPE, limit='10')), venue)

            assets = record(result, 'balance_query', asset_query)
            if assets is not None:
                private['balances'] = assets
                private['observed_at_ms'] = time.time_ns() // 1_000_000
            result['fill_query'] = 'NO_SAMPLE_ORDER'
            opened = record(result, 'open_order_query', lambda: order_query('/api/v3/trade/unfilled-orders'))
            history = record(result, 'order_history_query', lambda: order_query('/api/v3/trade/history-orders'))
            if history is not None:
                latest_filled = next((row for row in history if row.get('orderStatus') in ('filled', 'partially_filled')
                                      and re.fullmatch(r'[0-9]{1,30}', str(row.get('orderId')))), None)
                if latest_filled is not None:
                    transport.bitget_fill_order_id = str(latest_filled['orderId'])
                    fills = record(result, 'fill_query', lambda: _page(client._private('GET', '/api/v3/trade/fills',
                                   query={'category': 'SPOT', 'orderId': transport.bitget_fill_order_id, 'limit': '10'}), venue))
                    result['fill_count_for_sample_order'] = None if fills is None else len(fills)
                    private['fill_fees'] = _fill_fees(venue, fills)
        else:
            def order_query(state):
                rows = _page(client._private('GET', '/spot/orders', query=dict(GATE_SCOPE, status=state)), venue)
                return [_gate_order(row, opened=state == 'open') for row in rows]

            asset_queries = result['asset_queries'] = {}
            for asset in ASSETS[venue]:
                assets = record(asset_queries, asset, lambda: _asset_facts(
                    client._private('GET', '/spot/accounts', query={'currency': asset}), venue, (asset,)))
                if assets is not None:
                    private['balances'].update(assets)
            private['observed_at_ms'] = time.time_ns() // 1_000_000
            result['balance_query'] = 'PASS' if set(asset_queries.values()) == {'PASS'} else 'PARTIAL'
            opened = record(result, 'open_order_query', lambda: order_query('open'))
            history = record(result, 'order_history_query', lambda: order_query('finished'))
            fills = record(result, 'fill_query', lambda: _page(client._private('GET', '/spot/my_trades', query=GATE_SCOPE), venue))
            result['recent_fill_count'] = None if fills is None else len(fills)
            private['fill_fees'] = _fill_fees(venue, fills)
            private['recent_orders'] = history
            result['trade_crosscheck'], private['recent_trades'] = _gate_trade_check(history, fills)
            if history is not None:
                result['history_account_types'] = sorted({row['account'] for row in history})
            fee = record(result, 'fee_query', client.fee_rate)
            if fee is not None:
                if fee.get('currency_pair', INSTRUMENTS[venue]) != INSTRUMENTS[venue]:
                    result['fee_query'] = 'FEE_PRODUCT_UNVERIFIED'
                else:
                    fee_uid = _uid(fee.get('user_id'))
                    if account_id and fee_uid and fee_uid != account_id:
                        private['account_id'] = None
                        result['account_identity'] = 'IDENTITY_CONFLICT'
                    else:
                        private['account_id'] = account_id or fee_uid
                    private['spot_fee_rates'] = {field: _number(fee.get(field), signed=True)
                                                 for field in ('maker_fee', 'taker_fee', 'gt_maker_fee', 'gt_taker_fee')}
                    if any(private['spot_fee_rates'][field] is None for field in ('maker_fee', 'taker_fee')):
                        result['fee_query'] = 'FEE_FIELDS_INCOMPLETE'
        fees = private['fill_fees'] or []
        rows = fees if venue == 'gate' else [fee for group in fees if group for fee in group]
        result['fill_fee_observed'] = any(row['fee'] is not None and row['fee_currency'] is not None for row in rows)
        result['account_id_present'] = private['account_id'] is not None
        result['asset_rows'] = _asset_summary(private['balances'], ASSETS[venue])
        result['open_order_count_first_page'] = None if opened is None else len(opened)
        result['order_history_count_first_page'] = None if history is None else len(history)
    return dict(venues=results, requests=transport.requests, capture_start_ms=capture_start_ms), facts


def observe(root, *, private_root):
    report, facts = _capture(root)
    try:
        evidence = _save_private(private_root, facts)
    except (OSError, ReadOnlyRefused):
        evidence = dict(private_facts_written=False, reconciliation_status='PRIVATE_EVIDENCE_UNAVAILABLE')
    return {**report, **evidence}


def _queries_pass(results):
    required = ('balance_query', 'open_order_query', 'order_history_query', 'fill_query')
    return (set(results) == set(INSTRUMENTS)
            and all(row.get('keychain') == 'PASS' and all(row.get(key) == 'PASS' for key in required)
                    for row in results.values())
            and results['gate'].get('fee_query') == 'PASS')


def main():
    result = dict(mode='M4_KEYCHAIN_READ_ONLY', live_enabled=False, orders_submitted=0, orders_cancelled=0)
    try:
        if sys.platform != 'darwin' or os.getuid() != 501 or len(sys.argv) != 1:
            raise ReadOnlyRefused('EXPECTED_M4_EXECUTION_SCOPE_REQUIRED')
        os.umask(0o077)
        root = Path.cwd()
        if (root.parent != Path.home() or not root.name.startswith('alpha-execution-openai-m4-')
                or any((root / marker).is_symlink() or not (root / marker).is_file()
                       for marker in ('STOP', 'LIVE_DISABLED'))):
            raise ReadOnlyRefused('M4_STOP_AND_LIVE_DISABLED_REQUIRED')
        from .opening import accept_opening
        result.update(accept_opening(Path.home() / LEGACY_PATH, root))
    except Exception as error:
        result['status'] = str(error) if type(error) is ReadOnlyRefused else 'READ_ONLY_STOPPED'
    else:
        result['status'] = ('ACCOUNT_READ_ONLY_PASS' if (result['private_facts_written'] and _queries_pass(result['venues'])
                            and result['venues']['gate'].get('trade_crosscheck') == 'GATE_TRADE_OVERLAP_MATCH'
                            and all(row.get('fill_fee_observed') for row in result['venues'].values())
                            and result['opening_status'] == 'OPENING_RECONCILED') else 'ACCOUNT_READ_ONLY_PARTIAL')
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['status'] == 'ACCOUNT_READ_ONLY_PASS' else 2


if __name__ == '__main__':
    raise SystemExit(main())
