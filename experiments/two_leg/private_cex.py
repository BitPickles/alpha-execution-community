"""Compile exact Binance, Bitget UTA and Gate private REST wires.

No credential store, network client or connector admission lives here.
"""

from base64 import b64encode
from dataclasses import replace
from decimal import Decimal, localcontext
from hashlib import sha512
import hmac
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from lib.attribution import AttributionBlocked, FinalWire, RequestSchema, Scope, inspect_final

from .market import CALC_PRECISION, ONE, ZERO, decimal
from .model import Account
from .public_depth import PublicDepth
from .venue_facts_fixture import funding_fact_fixture
from .venue_order_fixture import _FIXTURE_ORIGIN, FixtureAccount, FixtureRequest
from .venue_protocol import _matches_route


_BINANCE_SPOT = "https://api.binance.com"
_BINANCE_PERP = "https://fapi.binance.com"
_BITGET = "https://api.bitget.com"
_GATE = "https://api.gateio.ws"
_IMPLEMENTATION = "phase3-private-rest-v1"
_OPERATIONS = frozenset({"submit", "cancel", "query", "fills"})
_KEY = re.compile(r"[!-~]{1,512}", re.ASCII)
_UID = re.compile(r"[1-9][0-9]{0,30}", re.ASCII)
_CLIENT_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
_GATE_CLIENT_ID = re.compile(r"t-[a-z2-7]{26}", re.ASCII)
_SYMBOL = re.compile(r"[A-Z0-9_]{2,40}", re.ASCII)
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]{0,29})(?:\.[0-9]{1,24})?", re.ASCII)
_ACCOUNT_AGE = Decimal(5)
_DAY_MS = 86_400_000
_FUNDING_PAGE_LIMIT = {"binance": 1000, "bitget": 100, "gate": 100}
_BITGET_FUNDING_TYPES = frozenset({"CONTRACT_MAIN_SETTLE_FEE_USER_IN", "CONTRACT_MAIN_SETTLE_FEE_USER_OUT"})


def _need(condition, code):
    if not condition:
        raise AttributionBlocked(code)


def _market(depth):
    _need(type(depth) is PublicDepth and depth.market.venue in {"binance", "bitget", "gate"},
          "unsupported_cex_market")
    return depth.market


def _scope(scope, depth):
    market = _market(depth)
    _need(type(scope) is Scope and (scope.exchange, scope.market, scope.environment, scope.implementation)
          == (market.venue, market.product, "MAINNET", _IMPLEMENTATION), "private_cex_scope_mismatch")
    return market


def _sign(scope, origin, schema, query, headers, body, credentials, now_ms):
    _need(type(now_ms) is int and 0 < now_ms < 10**14, "invalid_private_cex_timestamp")
    fields = (getattr(credentials, "api_key", ""), getattr(credentials, "secret", ""))
    if scope.exchange == "bitget":
        fields += (getattr(credentials, "passphrase", ""),)
    _need(all(type(value) is str and _KEY.fullmatch(value) for value in fields), "invalid_private_cex_credentials")
    secret = fields[1].encode("ascii")
    method, path = schema.method, schema.path
    stamp = str(now_ms)
    auth_query = frozenset()
    if scope.exchange == "binance":
        query += ("&" if query else "") + "recvWindow=5000&timestamp=" + stamp
        signature = hmac.digest(secret, query.encode("ascii"), "sha256").hex()
        query += "&signature=" + signature
        auth_query = frozenset({"recvWindow", "timestamp", "signature"})
        auth = {"X-MBX-APIKEY": credentials.api_key}
    elif scope.exchange == "bitget":
        target = path + ("?" + query if query else "")
        payload = (stamp + method + target).encode("ascii") + body
        signature = b64encode(hmac.digest(secret, payload, "sha256")).decode("ascii")
        auth = {"ACCESS-KEY": credentials.api_key, "ACCESS-SIGN": signature,
                "ACCESS-TIMESTAMP": stamp, "ACCESS-PASSPHRASE": credentials.passphrase}
    else:
        # The exact Gate contracts use only unescaped ASCII parameter values.
        _need("%" not in query and "+" not in query, "noncanonical_gate_query")
        stamp = str(now_ms // 1000)
        payload = "\n".join((method, path, query, sha512(body).hexdigest(), stamp)).encode("ascii")
        auth = {"KEY": credentials.api_key, "Timestamp": stamp,
                "SIGN": hmac.digest(secret, payload, "sha512").hex()}
    auth_fields = frozenset(name.lower() for name in auth)
    schema = replace(schema, scope=scope, origin=origin, query_fields=schema.query_fields | auth_query,
                     required_query_fields=schema.required_query_fields | auth_query,
                     header_fields=schema.header_fields | auth_fields,
                     required_header_fields=schema.required_header_fields | auth_fields)
    wire = FinalWire.snapshot(scope, "REST", method, origin + path + ("?" + query if query else ""),
                              (*headers, *auth.items()), body)
    inspect_final(wire, schema)
    return wire, schema


def _native_id(value):
    if type(value) is int:
        value = str(value)
    _need(type(value) is str and _UID.fullmatch(value), "invalid_private_cex_remote_id")
    return value


def _order_reference(fields, numeric, client=None):
    if numeric in fields:
        _native_id(fields[numeric])
        return numeric
    _need(client is not None and type(fields.get(client)) is str and _CLIENT_ID.fullmatch(fields[client]),
          "unbound_private_cex_order_reference")
    return client


def _shape(fields, names, values=()):
    _need(set(fields) == set(names) and all(fields.get(name) == value for name, value in values),
          "private_cex_command_mismatch")


def _binance_command(market, operation, query, body):
    _need(not body, "private_cex_command_mismatch")
    identity = (("symbol", market.symbol),)
    if operation != "submit":
        key = _order_reference(query, "orderId", "origClientOrderId" if operation == "query" else None)
        _shape(query, ("symbol", key), identity)
        return
    fields = ("symbol", "side", "type", "quantity", "price", "newClientOrderId")
    perp = market.product == "PERP"
    if perp or query.get("type") != "LIMIT_MAKER":
        fields += ("timeInForce",)
        _need(query.get("type") == "LIMIT" and query.get("timeInForce") in
              ({"GTX", "IOC"} if perp else {"IOC"}), "private_cex_unbounded_order")
    if perp:
        fields += ("positionSide", "reduceOnly")
        identity += (("positionSide", "BOTH"),)
        _need(query.get("reduceOnly") in {"true", "false"}, "private_cex_command_mismatch")
    _shape(query, fields, identity)
    _need(query.get("side") in {"BUY", "SELL"} and _CLIENT_ID.fullmatch(query["newClientOrderId"]),
          "private_cex_command_mismatch")
    _num(query, "quantity", positive=True)
    _num(query, "price", positive=True)


def _bitget_command(market, operation, query, body):
    if operation == "query":
        _need(not body, "private_cex_command_mismatch")
        key = _order_reference(query, "orderId", "clientOid")
        _shape(query, (key,))
        return
    if operation in {"cancel", "fills"}:
        fields, empty = (body, query) if operation == "cancel" else (query, body)
        _need(not empty, "private_cex_command_mismatch")
        _shape(fields, ("category", "orderId"), (("category", market.scope),))
        _native_id(fields["orderId"])
        return
    fields = ("category", "symbol", "side", "orderType", "qty", "price", "timeInForce", "clientOid")
    if market.product == "PERP":
        fields += ("reduceOnly",)
        _need(body.get("reduceOnly") in {"yes", "no"}, "private_cex_command_mismatch")
    _shape(body, fields, (("category", market.scope), ("symbol", market.symbol), ("orderType", "limit")))
    _need(not query and body.get("side") in {"buy", "sell"} and body.get("timeInForce") in {"post_only", "ioc"}
          and type(body.get("clientOid")) is str and _CLIENT_ID.fullmatch(body["clientOid"]),
          "private_cex_command_mismatch")
    _num(body, "qty", positive=True)
    _num(body, "price", positive=True)


def _gate_command(market, operation, query, body):
    perp = market.product == "PERP"
    if operation == "fills":
        symbol_key, order_key = ("contract", "order") if perp else ("currency_pair", "order_id")
        _shape(query, (symbol_key, order_key), ((symbol_key, market.symbol),))
        _native_id(query[order_key])
    elif operation != "submit":
        fields = () if perp else ("currency_pair", "account")
        _shape(query, fields, () if perp else (("currency_pair", market.symbol), ("account", "spot")))
    if operation != "submit":
        _need(not body, "private_cex_command_mismatch")
        return
    if perp:
        _shape(body, ("contract", "size", "price", "tif", "text", "reduce_only"), (("contract", market.symbol),))
        _need(_num(body, "size", signed=True) != ZERO and type(body.get("reduce_only")) is bool,
              "private_cex_command_mismatch")
        tif = body.get("tif")
    else:
        _shape(body, ("currency_pair", "side", "type", "account", "amount", "price", "time_in_force",
                      "text", "auto_borrow"), (("currency_pair", market.symbol), ("type", "limit"), ("account", "spot")))
        _need(body.get("side") in {"buy", "sell"} and body.get("auto_borrow") is False,
              "private_cex_command_mismatch")
        _num(body, "amount", positive=True)
        tif = body.get("time_in_force")
    _need(not query and tif in {"poc", "ioc"} and type(body.get("text")) is str
          and _GATE_CLIENT_ID.fullmatch(body["text"]), "private_cex_command_mismatch")
    _num(body, "price", positive=True)


def sign_template(scope, depth, template, credentials, *, now_ms):
    """Sign only the connector's bound order template and fixed native origin."""
    market = _scope(scope, depth)
    _need(type(template) is FixtureRequest and type(template.wire) is FinalWire
          and type(template.schema) is RequestSchema and template.operation in _OPERATIONS
          and template._binding == (template.operation, template.wire, template.schema),
          "expected_bound_private_cex_order")
    wire, schema = template.wire, template.schema
    target = urlsplit(wire.url)
    _need(wire.scope == Scope(market.venue, market.product, "FIXTURE", "phase3-unsigned-fixture")
          and schema.origin == _FIXTURE_ORIGIN and _matches_route(wire.scope, template.operation, wire.method, target.path),
          "private_cex_template_scope_mismatch")
    inspect_final(wire, schema)
    query = dict(parse_qsl(target.query, strict_parsing=True))
    body = json.loads(wire.body) if wire.body else {}
    _need(type(body) is dict and (wire.headers == (("Content-Type", "application/json"),)
          if wire.body else not wire.headers), "private_cex_command_mismatch")
    if market.venue == "binance":
        origin = _BINANCE_SPOT if market.product == "SPOT" else _BINANCE_PERP
        _binance_command(market, template.operation, query, body)
    elif market.venue == "bitget":
        origin = _BITGET
        _bitget_command(market, template.operation, query, body)
    else:
        origin = _GATE
        _gate_command(market, template.operation, query, body)
    return _sign(scope, origin, schema, target.query, wire.headers, wire.body, credentials, now_ms)


def _account_routes(depth):
    market = _market(depth)
    perp = market.product == "PERP"
    if market.venue == "binance":
        routes = {"identity": (_BINANCE_SPOT, "/api/v3/account", {}),
                  "permissions": (_BINANCE_SPOT, "/sapi/v1/account/apiRestrictions", {})}
        if perp:
            routes.update(account=(_BINANCE_PERP, "/fapi/v3/account", {}),
                          account_config=(_BINANCE_PERP, "/fapi/v1/accountConfig", {}),
                          symbol_config=(_BINANCE_PERP, "/fapi/v1/symbolConfig", {"symbol": market.symbol}),
                          orders=(_BINANCE_PERP, "/fapi/v1/openOrders", {}),
                          conditional_orders=(_BINANCE_PERP, "/fapi/v1/openAlgoOrders", {}))
        else:
            routes["orders"] = (_BINANCE_SPOT, "/api/v3/openOrders", {})
        return routes
    if market.venue == "bitget":
        routes = {"identity": (_BITGET, "/api/v3/account/info", {}),
                  "settings": (_BITGET, "/api/v3/account/settings", {}),
                  "assets": (_BITGET, "/api/v3/account/assets", {}),
                  "orders": (_BITGET, "/api/v3/trade/unfilled-orders", {"limit": "100"}),
                  "conditional_orders": (_BITGET, "/api/v3/trade/unfilled-strategy-orders",
                                         {"category": market.scope}),
                  "conditional_margin_orders": (_BITGET, "/api/v3/trade/unfilled-strategy-orders",
                                                {"category": "MARGIN"})}
        if perp:
            path = "/api/v3/position/current-position"
            routes.update(positions=(_BITGET, path, {"category": "USDT-FUTURES"}),
                          coin_positions=(_BITGET, path, {"category": "COIN-FUTURES"}),
                          usdc_positions=(_BITGET, path, {"category": "USDC-FUTURES"}))
        return routes
    routes = {"identity": (_GATE, "/api/v4/unified/accounts", {}),
              "permissions": (_GATE, "/api/v4/account/detail", {})}
    if perp:
        routes.update(account=(_GATE, "/api/v4/futures/usdt/accounts", {}),
                      positions=(_GATE, "/api/v4/futures/usdt/positions", {"holding": "true", "limit": "100"}),
                      symbol_config=(_GATE, "/api/v4/futures/usdt/positions/" + market.symbol, {}),
                      orders=(_GATE, "/api/v4/futures/usdt/orders", {"status": "open", "limit": "100"}),
                      conditional_orders=(_GATE, "/api/v4/futures/usdt/price_orders", {"status": "open", "limit": "100"}),
                      trail_orders=(_GATE, "/api/v4/futures/usdt/autoorder/v1/trail/list", {"is_finished": "false"}),
                      chase_orders=(_GATE, "/api/v4/futures/usdt/autoorder/v1/chase/list",
                                    {"is_finished": "false", "sort_by": "1"}))
    else:
        routes.update(account=(_GATE, "/api/v4/spot/accounts", {}),
                      orders=(_GATE, "/api/v4/spot/open_orders", {"page": "1", "limit": "100", "account": "spot"}),
                      conditional_orders=(_GATE, "/api/v4/spot/price_orders", {"status": "open", "account": "normal"}))
    return routes


def account_reads(depth):
    """Enumerate each signed read needed for a complete account decision."""
    return tuple(_account_routes(depth))


def sign_account_read(scope, depth, operation, credentials, *, now_ms):
    """Sign one declared read with a fixed endpoint and parameter set."""
    _scope(scope, depth)
    route = _account_routes(depth).get(operation)
    _need(route is not None, "unsupported_private_cex_account_read")
    return _signed_read(scope, route, credentials, now_ms)


def _signed_read(scope, route, credentials, now_ms):
    origin, path, query = route
    names = frozenset(query)
    schema = RequestSchema(scope, "REST", "GET", origin, path, query_fields=names, required_query_fields=names)
    return _sign(scope, origin, schema, urlencode(query), (), b"", credentials, now_ms)


def _funding_market(depth):
    market = _market(depth)
    _need(market.product == "PERP" and depth.settle == "USDT" and depth.quote_currency == "USDT"
          and (market.venue != "bitget" or market.scope == "USDT-FUTURES"),
          "unsupported_private_cex_funding_scope")
    return market


def sign_funding_read(scope, depth, credentials, *, now_ms, start_ms, end_ms):
    """Compile a bounded perpetual funding ledger read for the admitted settlement."""
    _scope(scope, depth)
    market = _funding_market(depth)
    _need(type(now_ms) is int and type(start_ms) is int and type(end_ms) is int
          and 0 < start_ms <= end_ms <= now_ms,
          "invalid_private_cex_funding_window")
    limit = str(_FUNDING_PAGE_LIMIT[market.venue])
    if market.venue == "binance":
        _need(now_ms - start_ms <= 90 * _DAY_MS, "private_cex_funding_outside_retention")
        query = {"symbol": market.symbol, "incomeType": "FUNDING_FEE", "startTime": str(start_ms),
                 "endTime": str(end_ms), "limit": limit}
        route = (_BINANCE_PERP, "/fapi/v1/income", query)
    elif market.venue == "bitget":
        _need(now_ms - start_ms <= 90 * _DAY_MS, "private_cex_funding_outside_retention")
        _need(end_ms - start_ms <= 30 * _DAY_MS, "invalid_private_cex_funding_window")
        # UTA accepts one financial event type and has no symbol parameter.
        # Capture both cash-flow directions in one scoped settlement-currency page.
        query = {"category": market.scope, "coin": depth.settle, "endTime": str(end_ms),
                 "limit": limit, "startTime": str(start_ms)}
        route = (_BITGET, "/api/v3/account/financial-records", query)
    else:
        _need(start_ms >= 1_698_624_000_000, "private_cex_funding_outside_retention")
        # Gate uses whole seconds for filters and can return fractional seconds.
        query = {"contract": market.symbol, "type": "fund", "from": str(start_ms // 1000),
                 "to": str((end_ms + 999) // 1000), "limit": limit}
        route = (_GATE, "/api/v4/futures/usdt/account_book", query)
    return _signed_read(scope, route, credentials, now_ms)


def decode_funding_page(depth, raw):
    """Return venue ledger rows for this exact instrument after completeness checks."""
    market = _funding_market(depth)
    limit = _FUNDING_PAGE_LIMIT[market.venue]
    if market.venue == "bitget":
        data = _bitget_data(raw)
        _need("cursor" in data and data["cursor"] in ("", None), "incomplete_private_cex_funding_page")
        raw = data.get("list")
    rows = _rows(raw, limit=limit)
    result, seen = [], set()
    for row in rows:
        if market.venue == "bitget":
            kind = row.get("type")
            _need(type(kind) is str and kind and row.get("category") == market.scope
                  and row.get("coin") == depth.settle, "private_cex_funding_scope_mismatch")
            if kind not in _BITGET_FUNDING_TYPES or _label(row, "symbol") != market.symbol:
                continue
        native_id = _native_id(row.get("tranId" if market.venue == "binance" else "id"))
        _need(native_id not in seen, "duplicate_private_cex_funding_record")
        seen.add(native_id)
        try:
            fact = funding_fact_fixture(depth, row)
        except ValueError:
            raise AttributionBlocked("invalid_private_cex_funding_record") from None
        _need(fact is not None, "private_cex_funding_scope_mismatch")
        result.append(row)
    return tuple(result)


def _record(value):
    _need(type(value) is dict and not {"code", "label", "error"}.intersection(value), "invalid_private_cex_response")
    return value


def _rows(value, *, limit=None):
    _need(type(value) is list and (limit is None or len(value) < limit), "incomplete_private_cex_snapshot")
    return [_record(row) for row in value]


def _num(record, name, *, signed=False, positive=False):
    value = record.get(name)
    if type(value) is int:
        value = str(value)
    _need(type(value) is str and _NUMBER.fullmatch(value), "missing_private_cex_economics")
    amount = Decimal(value)
    _need((signed or amount >= ZERO) and (not positive or amount > ZERO), "invalid_private_cex_economics")
    return amount


def _label(record, name):
    value = record.get(name)
    _need(type(value) is str and _SYMBOL.fullmatch(value), "invalid_private_cex_instrument")
    return value


def _identity(record, key, expected_uid):
    _need(_native_id(record.get(key)) == _native_id(expected_uid), "private_cex_remote_uid_mismatch")


def _distinct(records, key):
    by_key = {}
    for row in records:
        value = _label(row, key)
        _need(value not in by_key, "duplicate_private_cex_instrument")
        by_key[value] = row
    return by_key


def _cash_balances(rows, key, free, depth):
    by_currency = _distinct(rows, key)
    base = by_currency.get(depth.base)
    quote = by_currency.get("USDT")
    _need(quote is not None, "missing_private_cex_settlement_balance")
    return _num(quote, free), _num(base, free) if base is not None else ZERO, quote


def _spot_orders(rows, *, key, filled, total, id_key):
    ids = set()
    for row in rows:
        order = _native_id(row.get(id_key))
        _need(order not in ids, "duplicate_private_cex_order")
        ids.add(order)
        _label(row, key)
        _need(_num(row, total) >= _num(row, filled), "invalid_private_cex_active_order")
    return ids


def _position_and_gross(rows, *, symbol, symbol_key, quantity_key, notional_key):
    positions = _distinct(rows, symbol_key)
    gross = ZERO
    for row in positions.values():
        quantity = _num(row, quantity_key, signed=True)
        value = abs(_num(row, notional_key, signed=True))
        _need((quantity == ZERO) == (value == ZERO), "missing_private_cex_position_value")
        gross += value
    selected = positions.get(symbol)
    return (_num(selected, quantity_key, signed=True) if selected is not None else ZERO), gross


def _future_orders(rows, *, symbol, position, id_key, quantity_fields):
    pending_reduce, open_notional = ZERO, ZERO
    ids = set()
    for row in rows:
        order = _native_id(row.get(id_key))
        _need(order not in ids, "duplicate_private_cex_order")
        ids.add(order)
        instrument, side, remaining, reduce_only = quantity_fields(row)
        _need(instrument == symbol and side in {"BUY", "SELL"} and remaining > ZERO
              and type(reduce_only) is bool, "unverified_private_cex_active_order")
        if reduce_only:
            _need(position != ZERO and (side == "SELL") == (position > ZERO), "private_cex_reduce_side_mismatch")
            pending_reduce += remaining
        else:
            open_notional += remaining * _num(row, "price", positive=True)
    _need(pending_reduce <= abs(position), "private_cex_pending_reduce_exceeds_position")
    return pending_reduce, open_notional, ids


def _facts(mode, observed_at, *, quote, base=ZERO, equity, gross=ZERO, leverage=ONE, position=ZERO, pending=ZERO,
           ids, cross=False):
    _need(ZERO <= quote <= equity and leverage >= ONE, "invalid_private_cex_account_capacity")
    return FixtureAccount(Account(quote, base, equity, gross, leverage, position, pending), mode,
                          cross, True, False, observed_at, pending, working_order_ids=frozenset(ids))


def _binance_order(row):
    _need(row.get("positionSide") == "BOTH" and row.get("status") in {"NEW", "PARTIALLY_FILLED"}
          and row.get("type") == "LIMIT", "unverified_private_cex_active_order")
    remaining = _num(row, "origQty") - _num(row, "executedQty")
    return _label(row, "symbol"), row.get("side"), remaining, row.get("reduceOnly")


def _binance_account(depth, replies, expected_uid, observed_at):
    market = depth.market
    spot = _record(replies["identity"])
    _identity(spot, "uid", expected_uid)
    permissions = _record(replies["permissions"])
    _need(permissions.get("enableReading") is True and permissions.get("enableWithdrawals") is False
          and permissions.get("enableInternalTransfer") is False and permissions.get("permitsUniversalTransfer") is False,
          "unsafe_private_cex_key_permissions")
    if market.product == "SPOT":
        _need(spot.get("accountType") == "SPOT" and spot.get("canTrade") is True
              and permissions.get("enableSpotAndMarginTrading") is True, "unsupported_private_cex_cash_mode")
        quote, base, settlement = _cash_balances(_rows(spot.get("balances")), "asset", "free", depth)
        orders = _rows(replies["orders"])
        _need(all(row.get("status") in {"NEW", "PARTIALLY_FILLED", "PENDING_NEW"}
                  and row.get("type") in {"LIMIT", "LIMIT_MAKER"} for row in orders),
              "unverified_private_cex_active_order")
        ids = _spot_orders(orders, key="symbol", filled="executedQty", total="origQty", id_key="orderId")
        return _facts("CASH", observed_at, quote=quote, base=base, equity=quote + _num(settlement, "locked"), ids=ids)
    account = _record(replies["account"])
    config = _record(replies["account_config"])
    symbol = _rows(replies["symbol_config"])
    _need(permissions.get("enableFutures") is True and config.get("canTrade") is True
          and config.get("dualSidePosition") is False and config.get("multiAssetsMargin") is False
          and len(symbol) == 1 and symbol[0].get("symbol") == market.symbol
          and symbol[0].get("marginType") == "CROSSED", "unsupported_private_cex_perp_mode")
    _need(not _rows(replies["conditional_orders"]), "private_cex_conditional_orders_present")
    positions = _rows(account.get("positions"))
    _need(all(row.get("positionSide") == "BOTH" and _label(row, "symbol").endswith("USDT") for row in positions),
          "unverified_private_cex_position_mode")
    position, gross = _position_and_gross(positions, symbol=market.symbol, symbol_key="symbol",
                                          quantity_key="positionAmt", notional_key="notional")
    pending, opening, ids = _future_orders(_rows(replies["orders"]), symbol=market.symbol, position=position,
                                           id_key="orderId", quantity_fields=_binance_order)
    return _facts("CROSS", observed_at, quote=_num(account, "availableBalance"),
                  equity=_num(account, "totalMarginBalance"), gross=gross + opening,
                  leverage=_num(symbol[0], "leverage", positive=True), position=position, pending=pending,
                  ids=ids, cross=True)


def _bitget_data(reply):
    _need(type(reply) is dict and reply.get("code") == "00000", "invalid_private_cex_response")
    return _record(reply.get("data"))


def _bitget_no_strategy_orders(replies):
    for operation in ("conditional_orders", "conditional_margin_orders"):
        reply = replies[operation]
        _need(type(reply) is dict and reply.get("code") == "00000", "invalid_private_cex_response")
        _need(not _rows(reply.get("data")), "private_cex_conditional_orders_present")


def _bitget_order(row):
    _need(row.get("category") == "USDT-FUTURES" and row.get("holdMode") == "one_way_mode"
          and row.get("marginMode") == "crossed" and row.get("orderStatus") in {"live", "new", "partially_filled"}
          and row.get("delegateType") == "normal" and row.get("orderType") == "limit",
          "unverified_private_cex_active_order")
    flag, side = row.get("reduceOnly"), row.get("side")
    _need(type(flag) is str and flag.lower() in {"yes", "no"} and side in {"buy", "sell"},
          "unverified_private_cex_active_order")
    remaining = _num(row, "qty") - _num(row, "cumExecQty")
    return _label(row, "symbol"), side.upper(), remaining, flag.lower() == "yes"


def _bitget_account(depth, replies, expected_uid, observed_at):
    market = depth.market
    identity = _bitget_data(replies["identity"])
    settings = _bitget_data(replies["settings"])
    assets = _bitget_data(replies["assets"])
    _identity(identity, "userId", expected_uid)
    _identity(settings, "uid", expected_uid)
    permissions = identity.get("permissions")
    _need(type(permissions) is list and all(type(permission) is str for permission in permissions)
          and set(permissions) == {"uta_trade", "uta_mgt"}
          and identity.get("permType") in {"read-and-write", "read_and_write"}, "unsafe_private_cex_key_permissions")
    _need(settings.get("accountMode") in {"hybrid", "unified"}
          and settings.get("accountLevel") in {"basic", "advanced"}
          and settings.get("holdMode") == "one_way_mode", "unsupported_private_cex_uta_mode")
    balances = _rows(assets.get("assets"))
    _need(all(_num(row, "debt") == ZERO and _num(row, "interestBase") == ZERO for row in balances),
          "private_cex_borrowing_detected")
    quote, base, _ = _cash_balances(balances, "coin", "available", depth)
    equity = _num(assets, "usdtEquity")
    _bitget_no_strategy_orders(replies)
    data = _bitget_data(replies["orders"])
    orders = _rows(data.get("list"), limit=100)
    _need("cursor" in data and data["cursor"] in ("", None), "incomplete_private_cex_snapshot")
    spot = [row for row in orders if row.get("category") == "SPOT"]
    _need(all(row.get("delegateType") == "normal" and row.get("orderType") == "limit"
              and row.get("orderStatus") in {"live", "new", "partially_filled"} for row in spot),
          "private_cex_conditional_orders_present")
    spot_ids = _spot_orders(spot, key="symbol", filled="cumExecQty", total="qty", id_key="orderId")
    future = [row for row in orders if row.get("category") == "USDT-FUTURES"]
    _need(len(spot) + len(future) == len(orders), "unverified_private_cex_active_order")
    if market.product == "SPOT":
        return _facts("UTA", observed_at, quote=quote, base=base, equity=equity, ids=spot_ids)
    for other in ("coin_positions", "usdc_positions"):
        _need(not _rows(_bitget_data(replies[other]).get("list")), "unsupported_private_cex_position_currency")
    config = [row for row in _rows(settings.get("symbolConfigList"))
              if row.get("symbol") == market.symbol and row.get("category") == market.scope]
    _need(market.scope == "USDT-FUTURES" and len(config) == 1 and config[0].get("marginMode") == "crossed",
          "unsupported_private_cex_perp_mode")
    positions = _distinct(_rows(_bitget_data(replies["positions"]).get("list")), "symbol")
    position, gross = ZERO, ZERO
    for name, row in positions.items():
        _need(row.get("category") == market.scope and row.get("marginCoin") == "USDT"
              and row.get("holdMode") == "one_way_mode" and row.get("marginMode") == "crossed"
              and row.get("posSide") in {"long", "short"}, "unverified_private_cex_position_mode")
        quantity = _num(row, "total", positive=True)
        gross += quantity * _num(row, "markPrice", positive=True)
        if name == market.symbol:
            position = quantity if row["posSide"] == "long" else -quantity
    pending, opening, ids = _future_orders(future, symbol=market.symbol, position=position, id_key="orderId",
                                           quantity_fields=_bitget_order)
    return _facts("UTA", observed_at, quote=quote, base=base, equity=equity, gross=gross + opening,
                  leverage=_num(config[0], "leverage", positive=True), position=position, pending=pending,
                  ids=ids, cross=True)


def _gate_order(depth, row):
    _need(row.get("status") == "open" and row.get("is_close") is False, "unverified_private_cex_active_order")
    size = _num(row, "size", signed=True)
    left = _num(row, "left", signed=True)
    _need(ZERO < abs(left) <= abs(size), "invalid_private_cex_active_order")
    return (_label(row, "contract"), "BUY" if size > ZERO else "SELL",
            abs(left) * depth.base_per_unit, row.get("is_reduce_only"))


def _gate_cross(row):
    return (row.get("mode") == "single" and _num(row, "leverage") == ZERO
            and row.get("pos_margin_mode", "cross") == "cross")


def _gate_account(depth, replies, expected_uid, observed_at):
    market = depth.market
    identity = _record(replies["identity"])
    _identity(identity, "user_id", expected_uid)
    _need(identity.get("mode") == "classic" and identity.get("locked") is False, "unsupported_private_cex_gate_mode")
    permissions = _record(replies["permissions"])
    _identity(permissions, "user_id", expected_uid)
    key = _record(permissions.get("key"))
    entries = _rows(permissions.get("perms", key.get("perms")))
    _need(all(type(row.get("name")) is str and row["name"] for row in entries),
          "unsafe_private_cex_key_permissions")
    rights = {row["name"]: row for row in entries}
    required = "spot" if market.product == "SPOT" else "futures"
    _need(len(rights) == len(entries) and type(key.get("mode")) is int and key["mode"] == 1 and required in rights
          and rights[required].get("read_only") is False
          and all(type(right.get("read_only")) is bool
                  and (right["read_only"] or name == required) for name, right in rights.items()),
          "unsafe_private_cex_key_permissions")
    _need(all(_num(_record(balance), "borrowed") == ZERO and _num(balance, "negative_liab") == ZERO
              for balance in _record(identity.get("balances")).values()), "private_cex_borrowing_detected")
    _need(not _rows(replies["conditional_orders"]), "private_cex_conditional_orders_present")
    if market.product == "SPOT":
        quote, base, settlement = _cash_balances(_rows(replies["account"]), "currency", "available", depth)
        groups = _distinct(_rows(replies["orders"]), "currency_pair")
        ids = set()
        for pair, group in groups.items():
            orders = _rows(group.get("orders"), limit=100)
            _need(type(group.get("total")) is int and group["total"] == len(orders)
                  and all(row.get("account") == "spot" and row.get("currency_pair") == pair
                          and row.get("status") == "open" and row.get("type") == "limit" for row in orders),
                  "incomplete_private_cex_snapshot")
            group_ids = _spot_orders(orders, key="currency_pair", filled="left", total="amount", id_key="id")
            _need(not ids.intersection(group_ids), "duplicate_private_cex_order")
            ids.update(group_ids)
        return _facts("CASH", observed_at, quote=quote, base=base, equity=quote + _num(settlement, "locked"), ids=ids)
    account = _record(replies["account"])
    config = _record(replies["symbol_config"])
    _identity(config, "user", expected_uid)
    _need(account.get("currency") == "USDT" and account.get("position_mode") == "single"
          and account.get("in_dual_mode") is False and type(account.get("margin_mode")) is int
          and account["margin_mode"] == 0 and config.get("contract") == market.symbol and _gate_cross(config),
          "unsupported_private_cex_perp_mode")
    trail = replies["trail_orders"]
    _need(type(trail) is dict and type(trail.get("code")) is int and trail["code"] == 0,
          "invalid_private_cex_response")
    _need(not _rows(_record(trail.get("data")).get("orders"))
          and not _rows(_record(replies["chase_orders"]).get("orders")), "private_cex_conditional_orders_present")
    positions = _rows(replies["positions"], limit=100)
    for row in positions:
        _identity(row, "user", expected_uid)
        _need(_gate_cross(row) and _label(row, "contract").endswith("_USDT"), "unverified_private_cex_position_mode")
    contracts, gross = _position_and_gross(positions, symbol=market.symbol, symbol_key="contract",
                                           quantity_key="size", notional_key="value")
    _need(contracts == _num(config, "size", signed=True), "inconsistent_private_cex_position_snapshot")
    position = contracts * depth.base_per_unit
    pending, opening, ids = _future_orders(_rows(replies["orders"], limit=100), symbol=market.symbol, position=position,
                                           id_key="id", quantity_fields=lambda row: _gate_order(depth, row))
    free = min(_num(account, "available"), _num(account, "cross_available"))
    equity = min(_num(account, "total") + _num(account, "unrealised_pnl", signed=True),
                 _num(account, "cross_margin_balance"))
    return _facts("CROSS", observed_at, quote=free, equity=equity, gross=gross + opening,
                  leverage=_num(config, "cross_leverage_limit", positive=True), position=position, pending=pending,
                  ids=ids, cross=True)


def decode_account(depth, replies, *, expected_uid, expected_mode, observed_at, now):
    """Bind a complete fresh remote account observation to one native market."""
    market = _market(depth)
    observed_at, now = decimal(observed_at), decimal(now)
    _need(ZERO <= now - observed_at <= _ACCOUNT_AGE, "stale_private_cex_account_snapshot")
    _need(type(replies) is dict and set(replies) == set(account_reads(depth)), "incomplete_private_cex_snapshot")
    _need(depth.quote_currency == "USDT" and (market.product == "SPOT" or depth.settle == "USDT"),
          "unsupported_private_cex_settlement")
    mode = "UTA" if market.venue == "bitget" else "CASH" if market.product == "SPOT" else "CROSS"
    _need(expected_mode == mode, "private_cex_account_mode_mismatch")
    decoder = {"binance": _binance_account, "bitget": _bitget_account, "gate": _gate_account}[market.venue]
    with localcontext() as context:
        context.prec = CALC_PRECISION
        try:
            return decoder(depth, replies, expected_uid, observed_at)
        except (TypeError, KeyError):
            raise AttributionBlocked("invalid_private_cex_response") from None
