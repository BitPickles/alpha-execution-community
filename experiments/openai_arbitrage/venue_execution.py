"""Nautilus execution candidate for the two fixed OpenAI spot products."""
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, localcontext
from hashlib import sha256
from hmac import compare_digest
from ipaddress import IPv4Address
import json
import re
from threading import RLock
from urllib.parse import urlencode

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import ExecutionMassStatus, FillReport, OrderStatusReport
from nautilus_trader.live.execution_client import LiveExecutionClient
from nautilus_trader.model.enums import AccountType, LiquiditySide, OmsType, OrderSide, OrderStatus, OrderType, TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientId, InstrumentId, TradeId, VenueOrderId
from nautilus_trader.model.objects import Currency, Money, Price, Quantity

from integrations.nautilus.phase2.recovery import RecoveryCoordinator
from lib.attribution import FinalWire, RequestSchema, Scope, inspect_final, require_network_permission

from lib.fee_cost import PLATFORM_TOKENS, rounded_platform_fee
from .curl_diagnostics import CurlDiagnostics
from .mac_readonly import AUTH, GATE_ERROR_LABELS, HOSTS, INSTRUMENTS, _gate_order, _number, _uid
from .once_authority import OnceAuthority
from .production_authority import is_production_authority
from .production_policy import MAX_LEG, MAX_QUANTITY, MIN_LEG


SYMBOLS = {venue: InstrumentId.from_str(f'{symbol}.{venue.upper()}') for venue, symbol in INSTRUMENTS.items()}
_TIME_IN_FORCE = {'ioc': TimeInForce.IOC, 'fok': TimeInForce.FOK, 'gtc': TimeInForce.GTC}
_SIDES = {'buy': OrderSide.BUY, 'sell': OrderSide.SELL}
_STATUSES = {'OPEN': OrderStatus.ACCEPTED, 'PARTIALLY_FILLED': OrderStatus.PARTIALLY_FILLED,
             'FILLED': OrderStatus.FILLED, 'CANCELED': OrderStatus.CANCELED}
_BITGET_STATUS = {'live': 'OPEN', 'new': 'OPEN', 'partially_filled': 'PARTIALLY_FILLED',
                  'filled': 'FILLED', 'cancelled': 'CANCELED', 'canceled': 'CANCELED'}
_MAX_PAGES = 5
_LEGACY_WIRE_LOCK = RLock()


class ExecutionBlocked(RuntimeError):
    """Only stable error codes leave the private path."""


class VenueRequestUnconfirmed(ExecutionBlocked):
    def __init__(self, venue, method, path, error, transport_error, curl_evidence=None):
        super().__init__('VENUE_REQUEST_UNCONFIRMED')
        # Paths here have already passed the production route allowlist. Order IDs
        # in the sole variable path and all query values stay out of diagnostics.
        if path.startswith('/api/v4/spot/orders/'):
            path = '/api/v4/spot/orders/{order_id}'
        transport = isinstance(error, transport_error)
        self.account_snapshot = False
        status = getattr(error, 'status', None)
        if transport and type(status) is not int:
            temporary = re.fullmatch(r'Temporary HTTP (408|425|429|500|502|503|504) from exchange', str(error))
            status = int(temporary[1]) if temporary else None
        status = status if type(status) is int and 400 <= status <= 599 else None
        self.permission_denied = status in (401,403)
        self.retryable_read = method == 'GET' and not self.permission_denied and (
            status in (408,425,429,500,502,503,504) or transport and error.retryable is True)
        self.evidence = dict(venue=venue, method=method, endpoint=path, httpStatus=status,
                             failure='HTTP' if status is not None else ('TRANSPORT' if transport else 'UNVERIFIED_RESPONSE'),
                             retryableRead=self.retryable_read)
        if curl_evidence is not None:
            self.evidence['curlTransport'] = curl_evidence


class GatePermissionUnavailable(ExecutionBlocked):
    def __init__(self, error, curl_evidence=None, transport_error=()):
        super().__init__('GATE_PERMISSION_API_UNAVAILABLE')
        request = VenueRequestUnconfirmed('gate','GET','/api/v4/account/main_keys',error,transport_error,curl_evidence)
        self.retryable_read = request.retryable_read
        status, label = request.evidence['httpStatus'],getattr(error,'label',None)
        self.evidence = dict(endpoint='GET /api/v4/account/main_keys',
                             httpStatus=status if type(status) is int and 400<=status<=599 else None,
                             label=label if type(label) is str and label in GATE_ERROR_LABELS else None)
        if curl_evidence is not None:
            self.evidence['curlTransport'] = curl_evidence


class GateSubmitError(ExecutionBlocked):
    def __init__(self, reason, reply):
        super().__init__(reason)
        self.reply = reply


@dataclass(frozen=True, repr=False)
class GateSubmitAck:
    identifier: str
    reply: object


class CaptureWire:
    """A deterministic endpoint fixture. Contains no network or credential loader."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def exchange(self, wire):
        self.requests.append((wire.method, wire.url, wire.body))
        if not self.replies:
            raise ExecutionBlocked('FIXTURE_REPLY_MISSING')
        value = self.replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


@dataclass(frozen=True, repr=False)
class Route:
    method: str
    path: str
    query: dict | None = None
    payload: dict | None = None


def client_text(venue, order):
    # This mapping is deterministic over the persisted original native ID.
    digest = sha256(f'{order.instrument_id}:{order.client_order_id}'.encode()).hexdigest()
    return digest[:32] if venue == 'bitget' else 't-' + digest[:28]


def _amount(value, *, signed=False):
    if _number(value, signed=signed) is None:
        raise ExecutionBlocked('VENUE_DECIMAL_UNVERIFIED')
    return Decimal(value)


def _text(value):
    return format(value, 'f')


def _exact(maker, value):
    value = _amount(value)
    native = maker.from_str(_text(value))
    if native.as_decimal() != value:
        raise ExecutionBlocked('NATIVE_PRECISION_MISMATCH')
    return native


def _millis(value):
    ms = _amount(str(value))
    ns = ms * 1_000_000
    if not 1_000_000_000_000 <= ms <= 9_000_000_000_000 or ns != ns.to_integral_value():
        raise ExecutionBlocked('VENUE_TIMESTAMP_UNVERIFIED')
    return int(ns)


def _strict_order(venue, order, *, production=False, hedge=False, entry=False):
    time_in_force = (TimeInForce.FOK, TimeInForce.IOC)
    if production:
        time_in_force = (TimeInForce.FOK,)
        if hedge:
            time_in_force = (TimeInForce.FOK, TimeInForce.GTC)
        elif entry:
            time_in_force = (TimeInForce.IOC,)
    if (order.instrument_id != SYMBOLS[venue] or order.order_type != OrderType.LIMIT
            or order.time_in_force not in time_in_force or order.side not in _SIDES.values()
            or order.is_reduce_only or order.is_post_only or order.is_quote_quantity):
        raise ExecutionBlocked('ORDER_OUTSIDE_FIXED_SPOT_LIMIT_SCOPE')
    quantity, price = order.quantity.as_decimal(), order.price.as_decimal()
    with localcontext() as ctx:
        ctx.prec = 48
        minimum, maximum = (MIN_LEG,MAX_LEG) if production else (1 if venue=='bitget' else 3,20)
        if (quantity <= 0 or (production and quantity > MAX_QUANTITY) or price <= 0 or quantity % Decimal('0.0001')
                or price % Decimal('0.01' if venue == 'bitget' else '0.1')
                or not minimum <= quantity * price <= maximum):
            raise ExecutionBlocked('ORDER_SIZE_OR_PRECISION_REFUSED')


def _bitget_spot_window(query, products):
    return (set(query)=={'category','startTime','endTime','limit'}|products
            and query['category']=='SPOT' and query['limit']=='100'
            and all(re.fullmatch('[0-9]{13}',query[key]) for key in ('startTime','endTime'))
            and 0<int(query['endTime'])-int(query['startTime'])<=30*86_400_000)


def _live_route_allowed(venue, route, action):
    path, method, query = route.path, route.method, route.query or {}
    if action == 'submit':
        return not query and method == 'POST' and path == (
            '/api/v3/trade/place-order' if venue == 'bitget' else '/spot/orders')
    if action == 'cancel':
        if venue == 'bitget':
            return method == 'POST' and path == '/api/v3/trade/cancel-order' and not query
        return (method == 'DELETE' and re.fullmatch(r'/spot/orders/[1-9][0-9]{0,29}', path)
                and query == {'currency_pair': INSTRUMENTS[venue], 'account': 'unified'})
    if method != 'GET' or route.payload is not None:
        return False
    if venue == 'bitget':
        if path in ('/api/v3/account/info', '/api/v3/account/assets', '/api/v3/account/deduct-info'):
            return not query
        if path == '/api/v3/account/financial-records':
            return (set(query)=={'category','coin','startTime','endTime','limit'}
                    and query['category']=='SPOT' and query['coin'] in ('BGB','USDT','PREOPAI') and query['limit']=='100'
                    and all(re.fullmatch('[0-9]{13}',query[k]) for k in ('startTime','endTime'))
                    and 0<int(query['endTime'])-int(query['startTime'])<=30*86_400_000)
        if path == '/api/v3/account/fee-rate':
            return query == {'category': 'SPOT', 'symbol': INSTRUMENTS[venue]}
        if path == '/api/v3/trade/unfilled-orders':
            return query == {'category': 'SPOT', 'limit': '10'}
        if path == '/api/v3/trade/order-info':
            return ((set(query) == {'orderId'} and bool(_uid(query['orderId'])))
                    or (set(query) == {'clientOid'} and bool(re.fullmatch(r'[0-9a-f]{32}', query['clientOid']))))
        if path == '/api/v3/trade/history-orders':
            return (_bitget_spot_window(query, {'symbol'}) and query['symbol']==INSTRUMENTS[venue])
        if path == '/api/v3/trade/fills':
            if _bitget_spot_window(query, set()):
                return True
            return (set(query) in ({'category', 'orderId', 'limit'}, {'category', 'orderId', 'limit', 'cursor'})
                    and query['category'] == 'SPOT' and query['limit'] == '100' and bool(_uid(query['orderId']))
                    and ('cursor' not in query or bool(_uid(query['cursor']))))
        return False
    if path == '/account/main_keys':
        return not query
    pair = {'currency_pair': INSTRUMENTS['gate']}
    account = dict(pair, account='unified')
    if path == '/spot/fee':
        return query == pair
    if path == '/spot/accounts':
        return query in ({'currency': asset} for asset in ('OPENAI', 'USDT', 'GT'))
    if path == '/spot/open_orders':
        return query == {'page': '1', 'limit': '10'}
    if re.fullmatch(r'/spot/orders/(?:[1-9][0-9]{0,29}|t-[0-9a-f]{28})', path):
        return query == account
    pages = {str(n) for n in range(1, _MAX_PAGES + 1)}
    if path == '/spot/orders':
        return query in (dict(account, status='finished', page=p, limit='100') for p in pages)
    if path == '/spot/my_trades':
        return (set(query) == {'currency_pair', 'order_id', 'page', 'limit'}
                and query['currency_pair'] == pair['currency_pair'] and query['page'] in pages
                and query['limit'] == '100' and bool(_uid(query['order_id'])))
    return False


class SignedSpotBridge:
    """Reuse the pinned legacy signer. The installed permission registry denies live use."""

    def __init__(self, venue, exchange, credentials, *, capture=None, authority=None, production=False):
        if venue not in SYMBOLS:
            raise ExecutionBlocked('UNSUPPORTED_VENUE')
        if capture is not None and type(capture) is not CaptureWire:
            raise ExecutionBlocked('EXACT_FIXTURE_WIRE_REQUIRED')
        self.venue = venue
        self.symbol = INSTRUMENTS[venue]
        if type(production) is not bool:
            raise ExecutionBlocked('EXECUTION_MODE_UNVERIFIED')
        self.production = production
        implementation = 'openai_nautilus_production' if production else 'openai_nautilus'
        self.scope = Scope(venue, 'spot', 'FIXTURE' if capture is not None else 'LIVE', implementation)
        if capture is None:
            if not (is_production_authority(authority) if production else type(authority) is OnceAuthority):
                require_network_permission(self.scope, 'connect')
                raise ExecutionBlocked('EXACT_SPOT_AUTHORITY_REQUIRED')
            authority.require('read')
        elif authority is not None:
            raise ExecutionBlocked('FIXTURE_AUTHORITY_MISMATCH')
        self.authority = authority
        self.capture = capture
        self.exchange = exchange
        self.origin = 'https://' + next(host for host, owner in HOSTS.items() if owner == venue)
        args = dict(symbol=self.symbol, timeout=4, **credentials)
        if venue == 'bitget':
            self.client = exchange.BitgetClient(account_mode='uta', **args)
        else:
            self.client = exchange.GateClient(**args)
        if production:
            from .workspace_binding import NativeSigner
            self.workspace_signer = NativeSigner(venue, credentials)

    def _call(self, route, *, action='read', commit=None, before_send=None):
        if (self.capture is None or self.production) and not _live_route_allowed(self.venue, route, action):
            raise ExecutionBlocked('LIVE_ROUTE_NOT_ALLOWLISTED')
        if self.production and action == 'cancel' and commit is None:
            raise ExecutionBlocked('PRODUCTION_CANCEL_DISABLED')
        gate_submit = self.venue == 'gate' and action == 'submit'
        # Serialize replacement of the pinned legacy transport callback.
        path = route.path if self.venue == 'bitget' else '/api/v4' + route.path
        expected_url = self.origin + path
        if route.query:
            items = sorted(route.query.items()) if self.venue == 'bitget' else route.query
            expected_url += '?' + urlencode(items)
        fields = frozenset(route.query or {})
        headers = frozenset(name.lower() for name in AUTH[self.venue])
        payload = frozenset(route.payload or {})
        expected_body = (json.dumps(route.payload, separators=(',', ':'), ensure_ascii=False).encode()
                         if route.payload is not None else b'')
        client_id_paths = frozenset(prefix + '.clientOid' for prefix, keys in
                                    (('query', fields), ('body', payload)) if 'clientOid' in keys)
        schema = RequestSchema(self.scope, 'REST', route.method, self.origin, path,
                               fields, fields, headers, headers, payload, payload, client_id_paths)

        pre_transport_error = None
        diagnostics = None
        if self.production and self.capture is None:
            factory = getattr(self.authority, 'transport_diagnostics', CurlDiagnostics)
            if action=='submit' and (getattr(self.authority,'recovery_buy',None) or {}).get('review'):
                factory = self.authority.remainder_transport_diagnostics
            diagnostics = factory()
        transport_options = {} if diagnostics is None else {'runner':diagnostics}

        def check_before_send():
            nonlocal pre_transport_error
            if before_send is not None:
                try:
                    before_send()
                except Exception as error:
                    pre_transport_error = error
                    raise

        def final_send(method, url, *, headers, body_bytes=None, timeout=4, retries=0):
            nonlocal pre_transport_error
            wire = FinalWire.snapshot(self.scope, 'REST', method, url, headers, body_bytes)
            inspect_final(wire, schema)
            if (url != expected_url or wire.body != expected_body or retries != 0
                    or headers['Content-Type'] != 'application/json'):
                raise ExecutionBlocked('FINAL_REQUEST_DIFFERS_FROM_BOUND_INTENT')
            if self.capture is not None and not self.production:
                check_before_send()
                return self.capture.exchange(wire)
            if (method == 'GET') != (action == 'read'):
                raise ExecutionBlocked('LIVE_METHOD_AUTHORITY_MISMATCH')
            if self.authority is not None:
                if self.production:
                    self.authority.require_current_credentials()
                self.authority.require(action)
            if action != 'read':
                if self.authority is not None and self.authority.close_only:
                    self.authority.verify_close_wire(wire)
                if self.production and getattr(self.authority, 'recovery_buy', None) is not None:
                    self.authority.verify_recovery_buy_wire(wire)
                from .once_run import FinalCommit
                if (type(commit) is not FinalCommit or commit.authority is not self.authority
                        or commit.action != action or commit.venue != self.venue):
                    raise ExecutionBlocked('NATIVE_FINAL_COMMIT_REQUIRED')
                try:
                    if self.production:
                        commit.recheck()
                        if self.authority is not None:
                            self.authority.require(action)
                        commit.apply(wire)
                    else:
                        commit.apply(wire)
                        if self.authority is not None:
                            self.authority.require(action)
                        commit.recheck()
                except Exception as error:
                    if self.production:
                        pre_transport_error = error
                    if commit.record_failure is not None:
                        commit.record_failure('before_transport', error)
                    raise
            check_before_send()
            try:
                if gate_submit:
                    reply = (self.capture.exchange(wire) if self.capture is not None else
                             self.exchange._curl_json_once(method,url,headers=headers,body=body_bytes,
                                                           timeout=min(timeout,4),gate_order=True,
                                                           **transport_options))
                    if type(reply) is not self.exchange.GateOrderReply:
                        raise ExecutionBlocked('GATE_ORDER_REPLY_UNVERIFIED')
                    if reply.outcome == 'success':
                        return reply
                    if reply.outcome == 'rejected':
                        if self.production and self.authority is not None and reply.curl_exit==0:
                            from .trade_denials import record
                            record(self.authority,'gate',reply.label)
                        if (reply.curl_exit == 0 and reply.http_status == 400 and reply.label == 'FOK_NOT_FILL'
                                and route.payload['time_in_force'] == 'fok'):
                            raise GateSubmitError('GATE_FOK_NOT_FILL', reply)
                        raise GateSubmitError('GATE_ORDER_REJECTED', reply)
                    reasons = {'invalid_json': 'GATE_ORDER_JSON_INVALID', 'http_error': 'GATE_ORDER_HTTP_ERROR',
                               'missing_status': 'GATE_ORDER_HTTP_STATUS_UNVERIFIED'}
                    raise GateSubmitError(reasons.get(reply.outcome, 'GATE_ORDER_NETWORK_ERROR'), reply)
                reply = (self.capture.exchange(wire) if self.capture is not None else
                         self.exchange._curl_json_once(method, url, headers=headers, body=body_bytes,
                                                       timeout=min(timeout, 4), **transport_options))
                if self.production and self.venue=='bitget' and action=='submit' and isinstance(reply,dict):
                    from .trade_denials import record
                    record(self.authority,'bitget',reply.get('code'))
                return reply
            except Exception as error:
                if self.production and self.venue=='bitget' and action=='submit' and getattr(error,'code',None):
                    from .trade_denials import record
                    record(self.authority,'bitget',error.code)
                if isinstance(error, GateSubmitError) and diagnostics is not None:
                    error.curl_evidence = diagnostics.evidence
                if action != 'read' and commit.record_failure is not None:
                    commit.record_failure('transport', error)
                raise

        with _LEGACY_WIRE_LOCK:
            if self.production and self.authority is not None:
                self.authority.require_current_credentials()
            prior = self.exchange.http_json
            self.exchange.http_json = final_send
            try:
                return self.client._private(route.method, route.path, query=route.query, payload=route.payload)
            except GateSubmitError:
                raise
            except Exception as error:
                if error is pre_transport_error:
                    raise
                from .production_risk import ProductionBlocked
                if type(error) is ProductionBlocked and str(error) in (
                        'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED','PRODUCTION_REMAINDER_DISPATCH_STOPPED'):
                    raise
                if self.production and isinstance(error,ExecutionBlocked):
                    raise
                curl_evidence = diagnostics.evidence if diagnostics is not None else None
                transport_error = getattr(self.exchange, 'ExchangeTransportError', ())
                if route.method == 'GET' and self.venue == 'gate' and route.path == '/account/main_keys':
                    raise GatePermissionUnavailable(error, curl_evidence, transport_error) from None
                if route.method == 'GET' and self.venue == 'gate' and route.path.startswith('/spot/orders/') and getattr(error, 'status', None) == 404:
                    raise ExecutionBlocked('GATE_ORDER_NOT_FOUND_UNVERIFIED') from None
                if self.production:
                    raise VenueRequestUnconfirmed(self.venue, route.method, path, error, transport_error,
                                                  curl_evidence) from None
                raise ExecutionBlocked('VENUE_REQUEST_UNCONFIRMED') from None
            finally:
                self.exchange.http_json = prior

    def verify_gate_trade_key(self, account):
        if self.venue != 'gate':
            raise ExecutionBlocked('GATE_PERMISSION_SCOPE_WRONG_VENUE')
        records = self._call(Route('GET', '/account/main_keys'))
        if type(records) is not list or not 0 < len(records) <= 100:
            raise ExecutionBlocked('GATE_PERMISSION_RESPONSE_UNVERIFIED')
        active_key = self.client.api_key
        matched = []
        for row in records:
            key = row.get('key') if type(row) is dict else None
            if type(key) is not str or not key.isascii():
                continue
            if compare_digest(key, active_key) or (
                    re.fullmatch(r'[A-Za-z0-9_-]{6,64}\*{1,64}', key)
                    and active_key.startswith(key.split('*', 1)[0])):
                matched.append(row)
        if len(matched) != 1 or _uid(matched[0].get('user_id')) != account or matched[0].get('state') != 1:
            raise ExecutionBlocked('GATE_ACTIVE_KEY_IDENTITY_UNVERIFIED')
        row = matched[0]
        permissions = row.get('perms')
        if type(permissions) is not list or not permissions or len(permissions) > 3:
            raise ExecutionBlocked('GATE_KEY_PERMISSIONS_UNVERIFIED')
        verified = {}
        for permission in permissions:
            if (type(permission) is not dict or permission.get('name') not in ('spot', 'account', 'unified')
                    or type(permission.get('read_only')) is not bool or permission['name'] in verified):
                raise ExecutionBlocked('GATE_KEY_PERMISSIONS_UNVERIFIED')
            verified[permission['name']] = permission['read_only']
        if verified.get('spot') is not False or any(not read_only for name,read_only in verified.items()
                                                    if name != 'spot'):
            raise ExecutionBlocked('GATE_KEY_PERMISSIONS_UNVERIFIED')
        if row.get('currency_pairs') != [self.symbol]:
            raise ExecutionBlocked('GATE_KEY_PAIR_ALLOWLIST_UNVERIFIED')
        ips = row.get('ip_whitelist')
        try:
            if type(ips) is not list or not 0 < len(ips) <= 20 or not all(
                    type(ip) is str and IPv4Address(ip).is_global for ip in ips):
                raise ValueError()
        except ValueError:
            raise ExecutionBlocked('GATE_KEY_IP_ALLOWLIST_UNVERIFIED') from None

    def submit(self, order, *, commit=None, entry=False):
        gtc = order.time_in_force == TimeInForce.GTC
        _strict_order(self.venue, order, production=self.production, hedge=gtc and commit is not None,
                      entry=entry and commit is not None)
        if (gtc or entry) and self.authority is not None:
            self.authority.require_bounded_hedge()
        side, force = order.side.name.lower(), order.time_in_force.name.lower()
        qty, price = str(order.quantity), str(order.price)
        token = client_text(self.venue, order)
        if self.venue == 'bitget':
            row = self._call(Route('POST', '/api/v3/trade/place-order', payload=dict(
                category='SPOT', symbol=self.symbol, side=side, orderType='limit', qty=qty, price=price,
                timeInForce=force, clientOid=token)), action='submit', commit=commit)
            identifier = row.get('orderId') if isinstance(row, dict) and row.get('clientOid') == token else None
        else:
            row = self._call(Route('POST', '/spot/orders', payload=dict(
                currency_pair=self.symbol, account='unified', side=side, type='limit', amount=qty,
                price=price, time_in_force=force, text=token, auto_borrow=False)), action='submit', commit=commit)
            if self.capture is None or self.production:
                payload = row.payload
                identifier = _uid(payload.get('id')) if isinstance(payload, dict) and payload.get('text') == token else None
                if (not identifier or row.http_status not in (200, 201)
                        or 'label' in payload
                        or payload.get('currency_pair', self.symbol) != self.symbol
                        or payload.get('account', 'unified') != 'unified'):
                    raise GateSubmitError('ORDER_ACK_ID_UNCONFIRMED', row)
                return GateSubmitAck(identifier, row)
            identifier = row.get('id') if isinstance(row, dict) and row.get('text') == token else None
        if not _uid(identifier):
            raise ExecutionBlocked('ORDER_ACK_ID_UNCONFIRMED')
        return str(identifier)

    def cancel(self, identifier, *, commit=None):
        if not _uid(identifier):
            raise ExecutionBlocked('CANCEL_VENUE_ID_REQUIRED')
        if self.venue == 'bitget':
            return self._call(Route('POST', '/api/v3/trade/cancel-order', payload=dict(
                category='SPOT', symbol=self.symbol, orderId=identifier)), action='cancel', commit=commit)
        return self._call(Route('DELETE', '/spot/orders/' + identifier,
                                dict(currency_pair=self.symbol, account='unified')), action='cancel', commit=commit)

    def order(self, order, identifier):
        token = client_text(self.venue, order)
        if identifier is not None and not _uid(identifier):
            raise ExecutionBlocked('QUERY_VENUE_ID_INVALID')
        if self.venue == 'bitget':
            return self._call(Route('GET', '/api/v3/trade/order-info',
                                    {'orderId': identifier} if identifier else {'clientOid': token}))
        query = dict(currency_pair=self.symbol, account='unified')
        try:
            return self._call(Route('GET', '/spot/orders/' + (identifier or token), query))
        except ExecutionBlocked as error:
            if identifier is not None or str(error) != 'GATE_ORDER_NOT_FOUND_UNVERIFIED':
                raise
        found = []
        for page in range(1, _MAX_PAGES + 1):
            rows = self._call(Route('GET', '/spot/orders', dict(query, status='finished', page=str(page), limit='100')))
            if type(rows) is not list or len(rows) > 100:
                raise ExecutionBlocked('GATE_FINISHED_HISTORY_UNVERIFIED')
            found.extend(row for row in rows if isinstance(row, dict) and row.get('text') == token)
            if found or len(rows) < 100:
                break
        if len(found) != 1 or not (identifier := _uid(found[0].get('id'))):
            raise ExecutionBlocked('ORIGINAL_ORDER_UNVERIFIED')
        detail = self._call(Route('GET', '/spot/orders/' + identifier, query))
        if not isinstance(detail, dict) or _uid(detail.get('id')) != identifier:
            raise ExecutionBlocked('QUERY_VENUE_ID_MISMATCH')
        return detail

    def fills(self, identifier):
        result, seen, cursor = [], set(), None
        for page in range(1, _MAX_PAGES + 1):
            if self.venue == 'bitget':
                query = dict(category='SPOT', orderId=identifier, limit='100')
                if cursor:
                    query['cursor'] = cursor
                reply = self._call(Route('GET', '/api/v3/trade/fills', query))
                rows = reply.get('list') if isinstance(reply, dict) else None
                cursor = reply.get('cursor') if isinstance(reply, dict) else None
                if cursor and (not _uid(cursor) or cursor in seen):
                    raise ExecutionBlocked('FILL_CURSOR_UNVERIFIED')
                seen.add(cursor)
                done = cursor in (None, '')
                if done and isinstance(reply, dict) and 'list' in reply and rows is None:
                    rows = []
            else:
                rows = self._call(Route('GET', '/spot/my_trades', dict(
                    currency_pair=self.symbol, order_id=identifier, page=str(page), limit='100')))
                done = isinstance(rows, list) and len(rows) < 100
            if type(rows) is not list or len(rows) > 100 or any(not isinstance(row, dict) for row in rows):
                raise ExecutionBlocked('FILL_PAGE_UNVERIFIED')
            result.extend(rows)
            if done:
                return result
        raise ExecutionBlocked('FILL_PAGINATION_INCOMPLETE')


def _fee_amounts(venue, row):
    if venue == 'bitget':
        details = row.get('feeDetail')
        if not isinstance(details, list) or not details or not all(isinstance(part, dict) for part in details):
            raise ExecutionBlocked('FEE_COMPONENTS_UNVERIFIED')
        components = [(part.get('feeCoin'), _amount(part.get('fee'), signed=True)) for part in details]
    else:
        if _amount(row.get('point_fee', '0'), signed=True):
            raise ExecutionBlocked('FEE_COMPONENTS_UNVERIFIED')
        currency, amount = row.get('fee_currency'), _amount(row.get('fee'), signed=True)
        gt = _amount(row.get('gt_fee', '0'), signed=True)
        if currency == 'GT' and amount and gt and amount != gt:
            raise ExecutionBlocked('FEE_COMPONENTS_UNVERIFIED')
        components = [(currency, amount)] if amount or not gt else []
        if gt and (currency != 'GT' or not amount):
            components.append(('GT', gt))

    base = {'bitget': 'PREOPAI', 'gate': 'OPENAI'}[venue]
    if any(currency not in ('USDT', base, PLATFORM_TOKENS[venue]) for currency, _ in components):
        raise ExecutionBlocked('FEE_CURRENCY_UNVERIFIED')
    return tuple(sorted(components))


def _native_commission(currency, value):
    commission = Money(_text(value), Currency.from_str(currency))
    if commission.as_decimal() != value:
        raise ExecutionBlocked('FEE_PRECISION_UNVERIFIED')
    return commission


def _native_order(venue, row, original, account, now):
    if not isinstance(row, dict):
        raise ExecutionBlocked('VENUE_ORDER_UNVERIFIED')
    token = client_text(venue, original)
    if venue == 'bitget':
        if row.get('symbol') != INSTRUMENTS[venue] or row.get('category') != 'SPOT' or row.get('clientOid') != token:
            raise ExecutionBlocked('VENUE_ORDER_IDENTITY_MISMATCH')
        identifier, status = _uid(row.get('orderId')), _BITGET_STATUS.get(row.get('orderStatus'))
        qty, filled, price, force, kind = (row.get(k) for k in ('qty', 'cumExecQty', 'price', 'timeInForce', 'orderType'))
        created, updated = row.get('createdTime'), row.get('updatedTime')
    else:
        if row.get('currency_pair') != INSTRUMENTS[venue] or row.get('account') != 'unified' or row.get('text') != token:
            raise ExecutionBlocked('VENUE_ORDER_IDENTITY_MISMATCH')
        normalized = _gate_order(row, opened=row.get('status') == 'open')
        identifier, status = normalized['id'], normalized['status']
        qty, filled = normalized['amount'], normalized['filled_base']
        price, force, kind = (row.get(k) for k in ('price', 'time_in_force', 'type'))
        created, updated = row.get('create_time_ms'), row.get('update_time_ms')
    quantity, cumulative = _exact(Quantity, qty), _exact(Quantity, filled)
    side, tif, limit = _SIDES.get(row.get('side')), _TIME_IN_FORCE.get(force), _exact(Price, price)
    if (not identifier or not status or kind != 'limit' or side != original.side or tif != original.time_in_force
            or limit != original.price or quantity != original.quantity or cumulative > quantity
            or (status == 'FILLED' and cumulative != quantity) or (status == 'OPEN' and cumulative > 0)
            or (status == 'PARTIALLY_FILLED' and not 0 < cumulative.as_decimal() < quantity.as_decimal())):
        raise ExecutionBlocked('VENUE_ORDER_FACTS_MISMATCH')
    accepted, last = _millis(created), _millis(updated)
    if not accepted <= last:
        raise ExecutionBlocked('VENUE_ORDER_TIMESTAMP_MISMATCH')
    return OrderStatusReport(account, original.instrument_id, VenueOrderId(identifier), side, OrderType.LIMIT,
                             tif, _STATUSES[status], quantity, cumulative, UUID4(), accepted, last, now,
                             client_order_id=original.client_order_id, price=limit)


def _trade_observation(venue, row, report):
    if venue == 'bitget':
        if row.get('category') != 'SPOT' or row.get('symbol') != INSTRUMENTS[venue]:
            raise ExecutionBlocked('FILL_PRODUCT_MISMATCH')
        tid, qty, px, stamp, role = (row.get(k) for k in ('execId','execQty','execPrice','createdTime','tradeScope'))
    else:
        if row.get('currency_pair') != INSTRUMENTS[venue] or row.get('trade_quote') not in (None, '', 'USDT'):
            raise ExecutionBlocked('FILL_PRODUCT_MISMATCH')
        tid, qty, px, stamp, role = (row.get(k) for k in ('id','amount','price','create_time_ms','role'))
    venue_order = row.get('orderId' if venue == 'bitget' else 'order_id')
    side = _SIDES.get(row.get('side'))
    if not _uid(tid) or _uid(venue_order) != str(report.venue_order_id) or side != report.order_side:
        raise ExecutionBlocked('FILL_IDENTITY_MISMATCH')
    quantity, price = _exact(Quantity, qty), _exact(Price, px)
    liquidity = {'maker': LiquiditySide.MAKER, 'taker': LiquiditySide.TAKER}.get(role)
    if (quantity.as_decimal() <= 0 or price.as_decimal() <= 0 or liquidity is None
            or (side == OrderSide.BUY and price > report.price)
            or (side == OrderSide.SELL and price < report.price)):
        raise ExecutionBlocked('FILL_LIMIT_OR_TERMS_MISMATCH')
    return str(tid), quantity, price, liquidity, _millis(stamp)


def _native_fills(venue, rows, report, now, *, fee_components=None, prior_commissions=None):
    facts = {}
    for row in rows:
        key, quantity, price, liquidity, ts = _trade_observation(venue,row,report)
        if ((venue=='bitget' and row.get('feeDetail') in (None,[]))
                or (venue=='gate' and row.get('fee') in (None,''))):
            raise ExecutionBlocked('FEE_DETAILS_PENDING')
        fees = _fee_amounts(venue, row)
        if fee_components is None and len(fees) != 1:
            raise ExecutionBlocked('FEE_COMPONENTS_UNVERIFIED')
        commissions = tuple(_native_commission(currency, rounded_platform_fee(value)
                                               if fee_components is not None and currency == PLATFORM_TOKENS[venue]
                                               else value) for currency, value in fees)
        native = commissions[0]
        previous = prior_commissions.get(key) if prior_commissions is not None else None
        if previous is not None:
            currency, amount = fees[0]
            if (str(previous.currency) != currency
                    or previous.as_decimal() not in (amount, native.as_decimal())):
                raise ExecutionBlocked('PERSISTED_FEE_COMMISSION_CONFLICT')
            native = previous
        facts_value = (quantity, price, fees, native, liquidity, ts)
        if key in facts and facts[key] != facts_value:
            raise ExecutionBlocked('DUPLICATE_FILL_CONFLICT')
        facts[key] = facts_value
    if sum((fact[0].as_decimal() for fact in facts.values()), Decimal(0)) != report.filled_qty.as_decimal():
        raise ExecutionBlocked('FILL_HISTORY_INCOMPLETE')
    if fee_components is not None:
        fee_components.update({key: fact[2] for key, fact in facts.items()})
    # Nautilus has one native commission field. The once ledger reconciles all components.
    return [FillReport(report.account_id, report.instrument_id, report.venue_order_id, TradeId(key),
                       report.order_side, qty, px, native, liquidity, UUID4(), ts, now,
                       client_order_id=report.client_order_id)
            for key, (qty, px, _, native, liquidity, ts) in facts.items()]


class OpenAIExecutionClient(LiveExecutionClient):
    """Scoped native commands and reports, with the existing MOCK recovery gate."""

    def __init__(self, bridge, coordinator, account_id, *, loop, instrument_provider, msgbus, clock):
        if type(bridge) is not SignedSpotBridge:
            raise ExecutionBlocked('SCOPED_BRIDGE_AND_RECOVERY_REQUIRED')
        if bridge.production:
            from .production_run import ProductionExecution
            if type(coordinator) is not ProductionExecution or coordinator.authority is not bridge.authority:
                raise ExecutionBlocked('PRODUCTION_RECOVERY_AUTHORITY_REQUIRED')
        elif bridge.capture is None:
            from .once_run import OnceRecovery
            if type(coordinator) is not OnceRecovery or coordinator.authority is not bridge.authority:
                raise ExecutionBlocked('LIVE_RECOVERY_AUTHORITY_REQUIRED')
        elif type(coordinator) is not RecoveryCoordinator:
            raise ExecutionBlocked('MOCK_RECOVERY_REQUIRED')
        venue = SYMBOLS[bridge.venue].venue
        if account_id.get_issuer() != venue.value or coordinator.cache is None:
            raise ExecutionBlocked('ACCOUNT_AND_RESTORED_CACHE_REQUIRED')
        super().__init__(loop, ClientId(venue.value), venue, OmsType.NETTING, AccountType.CASH, None,
                         instrument_provider, msgbus, coordinator.cache, clock)
        self._set_account_id(account_id)
        self.bridge = bridge
        self.coordinator = coordinator

    async def _connect(self):
        if self._cache.account(self.account_id) is None:
            raise ExecutionBlocked('NATIVE_ACCOUNT_NOT_RESTORED')

    async def _disconnect(self):
        self.coordinator.gate.freeze('openai_candidate_disconnected')

    def _store(self):
        return self.coordinator.store

    def _bound_order(self, cid):
        order = self._store().load_order(cid)
        if order is None or (order.account_id is not None and order.account_id != self.account_id):
            raise ExecutionBlocked('PERSISTED_ORDER_SCOPE_UNVERIFIED')
        entry = self.bridge.production and self.coordinator.journal.is_planned_entry(order)
        _strict_order(self.bridge.venue, order, production=self.bridge.production, hedge=self.bridge.production and not entry, entry=entry)
        return order

    def _venue_id(self, order):
        persisted = self._store().load_field('openai:ack:' + str(order.client_order_id))
        ack = persisted.decode('ascii') if persisted else None
        local = str(order.venue_order_id) if order.venue_order_id else None
        if (ack and not _uid(ack)) or (ack and local and ack != local):
            raise ExecutionBlocked('PERSISTED_VENUE_ORDER_ID_CONFLICT')
        return local or ack

    def _order_observation(self, order, expected_id=None):
        venue = self.bridge.venue
        identifier = self._venue_id(order)
        if expected_id is not None and identifier != str(expected_id):
            raise ExecutionBlocked('QUERY_NOT_BOUND_TO_ORIGINAL_VENUE_ID')
        row = self.bridge.order(order, identifier)
        report = _native_order(venue, row, order, self.account_id, self._clock.timestamp_ns())
        if identifier and str(report.venue_order_id) != identifier:
            raise ExecutionBlocked('QUERY_VENUE_ID_MISMATCH')
        return report, row

    def confirmed_quantity(self, order, *, need_value=False):
        """A private order observation. No provisional fill or fee enters the native ledger."""
        from time import monotonic_ns
        report, row = self._order_observation(order)
        received_ns = monotonic_ns()
        value = None
        if need_value and report.filled_qty.as_decimal():
            venue = self.bridge.venue
            raw = row.get('cumExecValue' if venue == 'bitget' else 'filled_total')
            if raw not in (None, ''):
                value = _amount(raw)
            else:
                trades = {}
                for item in self.bridge.fills(str(report.venue_order_id)):
                    trade, qty, price, role, stamp = _trade_observation(venue,item,report)
                    fact = (qty.as_decimal(), price.as_decimal(), role, stamp)
                    if trades.setdefault(trade, fact) != fact:
                        raise ExecutionBlocked('DUPLICATE_FILL_CONFLICT')
                if sum((t[0] for t in trades.values()), Decimal(0)) != report.filled_qty.as_decimal():
                    raise ExecutionBlocked('FILL_HISTORY_INCOMPLETE')
                value = sum(t[0]*t[1] for t in trades.values())
            limit_value = report.price.as_decimal()*report.filled_qty.as_decimal()
            if (value <= 0 or (report.order_side == OrderSide.BUY and value > limit_value)
                    or (report.order_side == OrderSide.SELL and value < limit_value)):
                raise ExecutionBlocked('FILL_LIMIT_OR_TERMS_MISMATCH')
        return report, value, received_ns

    @contextmanager
    def _original_read(self):
        try:
            yield
        except Exception:
            if self.bridge.production:
                # Production classifies the original failure after inspecting the
                # durable dispatch boundary. The one-shot coordinator keeps its latch.
                raise
            self.coordinator.gate.freeze('openai_order_or_fill_reconciliation_unknown')
            raise ExecutionBlocked('ORIGINAL_ORDER_OR_FILLS_UNVERIFIED') from None

    def _bundle(self, order, expected_id=None, *, fee_components=None):
        with self._original_read():
            report, _ = self._order_observation(order, expected_id)
            prior = {str(event.trade_id): event.commission for event in order.events if isinstance(event, OrderFilled)}
            fills = _native_fills(self.bridge.venue, self.bridge.fills(str(report.venue_order_id)), report,
                                  self._clock.timestamp_ns(), fee_components=fee_components, prior_commissions=prior)
            return report, fills

    async def _submit_order(self, command):
        order = command.order
        group = (command.params or {}).get('group_id')
        if not isinstance(group, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', group):
            raise ExecutionBlocked('DURABLE_GROUP_ID_REQUIRED')
        _strict_order(self.bridge.venue, order, production=self.bridge.production,
                      hedge=self.bridge.production and self.coordinator.journal.is_bounded_hedge(order),
                      entry=self.bridge.production and self.coordinator.journal.is_planned_entry(order))

        self.coordinator.guarded_submit(order, self._send_bound_order, group_id=group)

    def _send_bound_order(self, original, commit=None):
        if commit is None:
            self.generate_order_submitted(original.strategy_id, original.instrument_id, original.client_order_id,
                                          self._clock.timestamp_ns())
        # The once runner durably records the wire attempt and lets native
        # reconciliation apply the venue-confirmed order events.
        entry = self.bridge.production and self.coordinator.journal.is_planned_entry(original)
        options = {'entry': True} if entry else {}
        identifier = self.bridge.submit(original, commit=commit, **options)
        key = 'openai:ack:' + str(original.client_order_id)
        if isinstance(identifier, GateSubmitAck):
            store = self._store()
            try:
                with store.transaction():
                    store.add(key, identifier.identifier.encode('ascii'))
                    if self.bridge.production:
                        self.coordinator.journal.record_hedge_accepted(original,self.coordinator.clock())
                    store.audit('openai_production_gate_submit_ack' if self.bridge.production
                                else 'openai_once_gate_submit_ack', identifier.reply.evidence())
            except Exception:
                raise GateSubmitError('GATE_ORDER_ACK_PERSISTENCE_FAILED', identifier.reply) from None
        else:
            store = self._store()
            with store.transaction():
                store.add(key, identifier.encode('ascii'))
                if self.bridge.production:
                    self.coordinator.journal.record_hedge_accepted(original,self.coordinator.clock())

    async def _cancel_order(self, command):
        if command.instrument_id != SYMBOLS[self.bridge.venue]:
            raise ExecutionBlocked('CANCEL_INSTRUMENT_SCOPE_MISMATCH')
        original = self._bound_order(command.client_order_id)
        if command.trader_id != original.trader_id or command.strategy_id != original.strategy_id:
            raise ExecutionBlocked('CANCEL_ORIGINAL_IDENTITY_MISMATCH')
        if self.bridge.production and not (self.coordinator.journal.is_bounded_hedge(original) or self.coordinator.journal.lifecycle_cancel(original)):
            raise ExecutionBlocked('PRODUCTION_CANCEL_DISABLED')
        # Stop the known remaining order even while its fee details are pending. Settlement still needs the full bundle.
        with self._original_read():
            report, _ = self._order_observation(original, command.venue_order_id)
        if report.order_status not in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED):
            return False
        if self.bridge.production or self.bridge.capture is None:
            self.coordinator.cancel_known(original, report, self.bridge)
        else:
            self.coordinator.guarded_cancel(original.client_order_id, lambda _: self.bridge.cancel(str(report.venue_order_id)))
        return True

    def _check_instrument(self, instrument_id):
        if instrument_id is not None and instrument_id != SYMBOLS[self.bridge.venue]:
            raise ExecutionBlocked('QUERY_INSTRUMENT_SCOPE_MISMATCH')

    def _bundles(self):
        for order in self._store().load_orders().values():
            if order.instrument_id == SYMBOLS[self.bridge.venue]:
                yield self._bundle(self._bound_order(order.client_order_id))

    def _mass(self, bundles):
        mass = ExecutionMassStatus(self.id, self.account_id, self.venue, UUID4(), self._clock.timestamp_ns())
        for report, fills in bundles:
            mass.add_order_reports([report])
            mass.add_fill_reports(fills)
        return mass

    async def _query_order(self, command):
        self._check_instrument(command.instrument_id)
        original = self._bound_order(command.client_order_id)
        self._send_mass_status_report(self._mass([self._bundle(original, command.venue_order_id)]))

    async def generate_order_status_report(self, command):
        self._check_instrument(command.instrument_id)
        return self._bundle(self._bound_order(command.client_order_id), command.venue_order_id)[0]

    async def generate_order_status_reports(self, command):
        self._check_instrument(command.instrument_id)
        active = (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED)
        return [report for report, _ in self._bundles() if not command.open_only or report.order_status in active]

    async def generate_fill_reports(self, command):
        self._check_instrument(command.instrument_id)
        return [fill for report, fills in self._bundles()
                if command.venue_order_id is None or report.venue_order_id == command.venue_order_id
                for fill in fills]

    async def generate_position_status_reports(self, command):
        self._check_instrument(command.instrument_id)
        # This cash-only fixture gets positions from native fill reconciliation.
        return []

    async def generate_mass_status(self, lookback_mins=None):
        # Query the entire persisted scope even when the caller's lookback is shorter.
        # This mass status contains no claim about unrecognized exchange orders.
        return self._mass(self._bundles())
