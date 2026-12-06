"""Aster V3 and Hyperliquid mainnet protocol bytes for local capture."""

from decimal import Decimal, localcontext
import json
import os
from pathlib import Path
import re
from shutil import which
import subprocess
from threading import Lock
from urllib.parse import parse_qsl, urlencode, urlsplit

from lib.attribution import AttributionBlocked, FinalWire, RequestSchema, Scope

from .private_final import AsterFormSchema, inspect_private_final
from .market import CALC_PRECISION, ONE, ZERO, decimal
from .model import Account
from .public_depth import FxQuote, PublicDepth
from .venue_order_fixture import (
    _CID, _FIXTURE_ORIGIN, _FIXTURE_USER, _ORDER_ID, FixtureAccount, FixtureRequest,
)
from .venue_protocol import _FIXTURE_IMPLEMENTATION, _matches_route


_SIGNER = Path(__file__).resolve().parents[2] / "monitoring" / "feed" / "private-wallet-sign.mjs"
_ASTER_ORIGINS = {"SPOT": "https://sapi.asterdex.com", "PERP": "https://fapi.asterdex.com"}
_HL_ORIGIN = "https://api.hyperliquid.xyz"
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.ASCII)
_SECRET = re.compile(r"(?:0x)?[0-9a-f]{64}", re.ASCII)
_ASTER_SIGNATURE = re.compile(r"0x[0-9a-f]{128}(?:1b|1c)", re.ASCII)
_HL_SIGNATURE = re.compile(r"0x[0-9a-f]{64}", re.ASCII)
_AMOUNT = re.compile(r"[0-9]{1,32}(?:\.[0-9]{1,32})?", re.ASCII)
_MARKET = re.compile(r"[A-Z0-9]{2,36}", re.ASCII)
_AST_READS = {
    "SPOT": {"agent": "/fapi/v3/agent", "account": "/api/v3/account", "open_orders": "/api/v3/openOrders"},
    "PERP": {
        "agent": "/fapi/v3/agent", "account": "/fapi/v3/account", "account_mode": "/fapi/v3/positionSide/dual",
        "margin_mode": "/fapi/v3/multiAssetsMargin", "positions": "/fapi/v3/positionRisk",
        "open_orders": "/fapi/v3/openOrders",
    },
}
_HL_READS = {
    "user_role": "userRole", "signer_role": "userRole", "account_mode": "userAbstraction",
    "open_orders": "frontendOpenOrders",
}
_ASTER_FUNDING_LIMIT = 1000
_HL_FUNDING_LIMIT = 500
_HL_FUNDING_COIN = re.compile(r"(?:[a-zA-Z0-9_-]{1,24}:)?[a-zA-Z0-9_-]{1,48}", re.ASCII)
_OPERATION = frozenset({"submit", "query", "cancel", "fills"})
_NONCE_LOCK = Lock()
_LAST_NONCE = {}


def _require(condition, reason):
    if not condition:
        raise AttributionBlocked(reason)


def _address(value):
    result = value.lower() if type(value) is str else ""
    _require(_ADDRESS.fullmatch(result) and result != _FIXTURE_USER, "invalid_wallet_identity")
    return result


def _credentials(credentials, venue):
    user = _address(getattr(credentials, "user", None))
    signer = _address(getattr(credentials, "signer", None))
    secret = getattr(credentials, "secret", None)
    _require(not getattr(credentials, "api_key", None) and not getattr(credentials, "passphrase", None)
             and type(secret) is str and _SECRET.fullmatch(secret.lower())
             and (venue != "aster" or user != signer), "invalid_wallet_material")
    return user, signer, "0x" + secret.lower().removeprefix("0x")


def _market(depth):
    _require(type(depth) is PublicDepth and depth.market.venue in {"aster", "hyperliquid"},
             "unsupported_wallet_market")
    market = depth.market
    if market.product == "PERP":
        settle = "USDT" if market.venue == "aster" else "USDC"
        quote_currencies = {settle} if market.venue == "aster" else {"USDC", "USDT"}
        _require(depth.settle == settle and depth.quote_currency in quote_currencies,
                 "unsupported_wallet_perp_settlement")
    if market.venue == "hyperliquid":
        asset = depth.asset_index
        _require(type(asset) is int and ((0 <= asset < 10000) if market.product == "PERP" else
                 (asset == (10000 if market.symbol == "PURR/USDC" else 10000 + int(market.symbol[1:]))))
                 and depth.base_per_unit == ONE, "invalid_wallet_asset_index")
    return market


def _scope(scope, depth, now_ms):
    market = _market(depth)
    _require(type(scope) is Scope and (scope.exchange, scope.market, scope.environment) ==
             (market.venue, market.product, "MAINNET") and scope.implementation == "phase3-private-rest-v1",
             "wallet_private_scope_mismatch")
    _require(type(now_ms) is int and 10**12 <= now_ms < 10**13, "invalid_wallet_signing_time")
    return market


def _nonce(venue, signer, now_ms):
    scale = 1000 if venue == "aster" else 1
    clock = now_ms * scale
    with _NONCE_LOCK:
        key = (venue, signer)
        value = max(clock, _LAST_NONCE.get(key, 0) + 1)
        _require(value - clock <= 1000 * scale, "wallet_signing_clock_outside_window")
        _LAST_NONCE[key] = value
    return value


def _sign(venue, user, signer, secret, **message):
    node = which("node.exe" if os.name == "nt" else "node")
    _require(node is not None, "wallet_signing_runtime_missing")
    payload = json.dumps({"venue": venue, "user": user, "signer": signer, "secret": secret, **message},
                         allow_nan=False, separators=(",", ":")).encode("ascii")
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}
    environment = {key: value for key, value in os.environ.items() if key.upper() in keep}
    try:
        result = subprocess.run([node, str(_SIGNER)], input=payload, capture_output=True, env=environment,
                                cwd=_SIGNER.parent, timeout=6, check=True,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        _require(len(result.stdout) <= 512 and not result.stderr, "wallet_signature_rejected")
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AttributionBlocked("wallet_signature_rejected") from None


def _final(scope, method, origin, path, *, query="", body=b"", query_fields=(), body_paths=(),
           form_fields=(), content_type=None, client_ids=()):
    headers = {"Content-Type": content_type} if content_type else {}
    query_names, body_names, form_names = map(frozenset, (query_fields, body_paths, form_fields))
    header_names = frozenset({"content-type"}) if headers else frozenset()
    wire = FinalWire.snapshot(scope, "REST", method, origin + path + ("?" + query if query else ""), headers, body)
    fields = form_names or query_names
    schema = RequestSchema(scope, "REST", method, origin, path, query_fields=fields,
                           required_query_fields=fields, header_fields=header_names,
                           required_header_fields=header_names, body_paths=body_names, required_body_paths=body_names,
                           client_id_paths=frozenset(client_ids))
    if form_names:
        schema = AsterFormSchema(schema)
    inspect_private_final(wire, schema)
    return wire, schema


def _aster_wire(scope, method, path, params, credentials, now_ms):
    user, signer, secret = credentials
    nonce = _nonce("aster", signer, now_ms)
    unsigned = {**params, "nonce": str(nonce), "user": user, "signer": signer}
    message = urlencode(unsigned)
    signature = _sign("aster", user, signer, secret, message=message)
    _require(type(signature) is str and _ASTER_SIGNATURE.fullmatch(signature), "invalid_aster_signature")
    encoded = message + "&signature=" + signature
    origin = _ASTER_ORIGINS["PERP" if path.startswith("/fapi/") else "SPOT"]
    fields = (*unsigned, "signature")
    cid_fields = {"newClientOrderId", "origClientOrderId"} & params.keys()
    if method == "GET":
        return _final(scope, method, origin, path, query=encoded, query_fields=fields,
                      client_ids=("query." + field for field in cid_fields))
    return _final(scope, method, origin, path, body=encoded.encode("ascii"), form_fields=fields,
                  content_type="application/x-www-form-urlencoded", client_ids=("query." + field for field in cid_fields))


def _hl_info(scope, body):
    cid = ("body.oid",) if type(body.get("oid")) is str else ()
    return _final(scope, "POST", _HL_ORIGIN, "/info", body=_json(body), body_paths=body,
                  content_type="application/json", client_ids=cid)


def _json(body):
    return json.dumps(body, allow_nan=False, separators=(",", ":")).encode("ascii")


def _hl_exchange(scope, action, fields, client_ids, credentials, now_ms):
    user, signer, secret = credentials
    nonce = _nonce("hyperliquid", signer, now_ms)
    signature = _sign("hyperliquid", user, signer, secret, action=action, nonce=nonce)
    _require(type(signature) is dict and set(signature) == {"r", "s", "v"}
             and all(type(signature[key]) is str and _HL_SIGNATURE.fullmatch(signature[key]) for key in ("r", "s"))
             and type(signature["v"]) is int and signature["v"] in {27, 28}, "invalid_hyperliquid_signature")
    body = _json({"action": action, "nonce": nonce, "signature": signature})
    return _final(scope, "POST", _HL_ORIGIN, "/exchange", body=body,
                  body_paths=(*fields, "nonce", "signature", "signature.r", "signature.s", "signature.v"),
                  content_type="application/json", client_ids=client_ids)


def _checked_template(scope, template):
    _require(type(template) is FixtureRequest and template.operation in _OPERATION
             and template._binding == (template.operation, template.wire, template.schema),
             "unbound_wallet_order_template")
    template.inspect()
    wire = template.wire
    target = urlsplit(wire.url)
    _require(wire.scope == Scope(scope.exchange, scope.market, "FIXTURE", _FIXTURE_IMPLEMENTATION)
             and template.schema.origin == _FIXTURE_ORIGIN
             and _matches_route(wire.scope, template.operation, wire.method, target.path),
             "wallet_order_template_route_mismatch")
    return target


def _positive_amount(value):
    return type(value) is str and _AMOUNT.fullmatch(value) and decimal(value) > ZERO


def _aster_order(market, operation, params):
    _require(params.get("symbol") == market.symbol, "wallet_order_symbol_mismatch")
    if operation == "submit":
        perp = market.product == "PERP"
        fields = {"symbol", "side", "type", "quantity", "price", "timeInForce", "newClientOrderId"}
        _require(params.keys() == fields | ({"positionSide", "reduceOnly"} if perp else set())
                 and params["side"] in {"BUY", "SELL"} and params["type"] == "LIMIT"
                 and params["timeInForce"] in {"GTX", "IOC"} and _CID.fullmatch(params["newClientOrderId"])
                 and all(_positive_amount(params[key]) for key in ("quantity", "price"))
                 and (not perp or (params["positionSide"] == "BOTH" and params["reduceOnly"] in {"true", "false"})),
                 "invalid_aster_order_template")
    elif operation == "query" and params.keys() == {"symbol", "origClientOrderId"}:
        _require(_CID.fullmatch(params["origClientOrderId"]), "invalid_wallet_client_identity")
    else:
        _require(params.keys() == {"symbol", "orderId"} and _ORDER_ID.fullmatch(params["orderId"]),
                 "invalid_wallet_order_identity")


def _hl_order(depth, operation, body):
    if operation in {"query", "fills"}:
        expected = "orderStatus" if operation == "query" else "userFills"
        fields = {"type", "user", "oid"} if operation == "query" else {"type", "user"}
        _require(body.keys() == fields and body["type"] == expected and body["user"] == _FIXTURE_USER,
                 "invalid_hyperliquid_info_template")
        if operation == "query":
            oid = body["oid"]
            _require((type(oid) is int and 0 < oid < 2**53)
                     or (type(oid) is str and oid.startswith("0x") and _CID.fullmatch(oid[2:])),
                     "invalid_wallet_order_identity")
        return
    _require(body.keys() == {"action"} and type(body["action"]) is dict, "invalid_hyperliquid_action")
    action = body["action"]
    if operation == "cancel":
        _require(action.keys() == {"type", "cancels"} and action["type"] == "cancel"
                 and type(action["cancels"]) is list and len(action["cancels"]) == 1, "invalid_hyperliquid_cancel")
        row = action["cancels"][0]
        _require(type(row) is dict and row.keys() == {"a", "o"} and type(row["a"]) is int
                 and row["a"] == depth.asset_index and type(row["o"]) is int and 0 < row["o"] < 2**53,
                 "invalid_hyperliquid_cancel")
        return
    _require(action.keys() == {"type", "orders", "grouping"} and action["type"] == "order"
             and action["grouping"] == "na" and type(action["orders"]) is list and len(action["orders"]) == 1,
             "invalid_hyperliquid_order")
    row = action["orders"][0]
    _require(type(row) is dict and row.keys() == {"a", "b", "p", "s", "r", "t", "c"}
             and type(row["a"]) is int and row["a"] == depth.asset_index and type(row["b"]) is bool
             and type(row["r"]) is bool and (depth.market.product == "PERP" or row["r"] is False)
             and all(_positive_amount(row[key]) for key in ("p", "s"))
             and type(row["c"]) is str and row["c"].startswith("0x") and _CID.fullmatch(row["c"][2:])
             and row["t"] in ({"limit": {"tif": "Alo"}}, {"limit": {"tif": "Ioc"}}), "invalid_hyperliquid_order")


def sign_template(scope, depth, template, credentials, *, now_ms):
    """Serialize and inspect a bounded fixture intent for one wallet protocol."""
    market = _scope(scope, depth, now_ms)
    target = _checked_template(scope, template)
    material = _credentials(credentials, market.venue)
    if market.venue == "aster":
        params = dict(parse_qsl(target.query, strict_parsing=True))
        _aster_order(market, template.operation, params)
        return _aster_wire(scope, template.wire.method, target.path, params, material, now_ms)
    body = json.loads(template.wire.body)
    _require(type(body) is dict, "invalid_hyperliquid_order_template")
    _hl_order(depth, template.operation, body)
    if template.operation in {"query", "fills"}:
        return _hl_info(scope, {**body, "user": material[0]})
    return _hl_exchange(scope, body["action"], template.schema.body_paths, template.schema.client_id_paths,
                        material, now_ms)


def account_reads(depth):
    market = _market(depth)
    if market.venue == "aster":
        return tuple(_AST_READS[market.product])
    return (*_HL_READS, "account", *(("asset_data",) if market.product == "PERP" else ()))


def sign_account_read(scope, depth, operation, credentials, *, now_ms):
    market = _scope(scope, depth, now_ms)
    _require(operation in account_reads(depth), "unsupported_wallet_account_read")
    material = _credentials(credentials, market.venue)
    if market.venue == "aster":
        return _aster_wire(scope, "GET", _AST_READS[market.product][operation], {}, material, now_ms)
    user, signer, _ = material
    if operation == "asset_data":
        return _hl_info(scope, {"type": "activeAssetData", "user": user, "coin": market.symbol})
    if operation == "account":
        kind = "clearinghouseState" if market.product == "PERP" else "spotClearinghouseState"
    else:
        kind = _HL_READS[operation]
    return _hl_info(scope, {"type": kind, "user": signer if operation == "signer_role" else user})


def sign_funding_read(scope, depth, credentials, *, now_ms, start_ms, end_ms):
    """Read one fixed interval of actual settlement entries for a perpetual leg."""
    market = _scope(scope, depth, now_ms)
    _require(market.product == "PERP", "wallet_funding_needs_perpetual")
    _require(type(start_ms) is int and type(end_ms) is int and 10**12 <= start_ms <= end_ms <= now_ms,
             "invalid_wallet_funding_interval")
    material = _credentials(credentials, market.venue)
    if market.venue == "aster":
        params = {"symbol": market.symbol, "incomeType": "FUNDING_FEE", "startTime": start_ms, "endTime": end_ms,
                  "page": 1, "limit": _ASTER_FUNDING_LIMIT}
        return _aster_wire(scope, "GET", "/fapi/v3/incomePage", params, material, now_ms)
    return _hl_info(scope, {"type": "userFunding", "user": material[0], "startTime": start_ms, "endTime": end_ms})


def decode_funding_page(depth, raw):
    """Require one complete page and keep only rows belonging to the scoped market."""
    market = _market(depth)
    _require(market.product == "PERP", "wallet_funding_needs_perpetual")
    if market.venue == "aster":
        page = _record(raw)
        rows = _rows(page.get("rows"))
        _require(type(page.get("page")) is int and page["page"] == 1 and type(page.get("limit")) is int
                 and page["limit"] == _ASTER_FUNDING_LIMIT and page.get("hasMore") is False
                 and type(page.get("total")) is int and page["total"] == len(rows) <= _ASTER_FUNDING_LIMIT,
                 "incomplete_aster_funding_page")
        _require(all(row.get("symbol") == market.symbol and row.get("asset") == depth.settle
                     and row.get("incomeType") == "FUNDING_FEE" for row in rows), "wallet_funding_scope_mismatch")
        return tuple(rows)
    rows = _rows(raw)
    _require(len(rows) < _HL_FUNDING_LIMIT, "incomplete_hyperliquid_funding_page")
    matched = []
    for row in rows:
        delta = _record(row.get("delta"))
        coin = delta.get("coin")
        _require(delta.get("type") == "funding" and type(coin) is str and _HL_FUNDING_COIN.fullmatch(coin),
                 "invalid_hyperliquid_funding_row")
        if coin == market.symbol:
            matched.append(row)
    return tuple(matched)


def _record(value):
    _require(type(value) is dict and "code" not in value, "invalid_wallet_account_response")
    return value


def _rows(value):
    _require(type(value) is list and len(value) <= 2500 and all(type(row) is dict for row in value),
             "incomplete_wallet_account_rows")
    return value


def _number(value, *, signed=False):
    _require(type(value) in {Decimal, str, int}, "invalid_wallet_account_number")
    result = decimal(value)
    _require(signed or result >= ZERO, "invalid_wallet_account_number")
    return result


def _market_token(value):
    _require(type(value) is str and _MARKET.fullmatch(value), "invalid_wallet_account_market")
    return value


def _index(rows, field, normalize):
    result = {}
    for row in _rows(rows):
        key = normalize(row.get(field))
        _require(key not in result, "duplicate_wallet_account_row")
        result[key] = row
    return result


def _spot_facts(depth, account, rate):
    aster = depth.market.venue == "aster"
    if aster:
        _require(account.get("canTrade") is True, "wallet_account_trade_permission_missing")
    balances = _index(account.get("balances"), "asset" if aster else "coin", _market_token)
    _require(depth.base in balances and depth.quote_currency in balances, "wallet_cash_balance_unproven")
    amounts = []
    for row in (balances[depth.quote_currency], balances[depth.base]):
        if aster:
            free, locked = _number(row.get("free")), _number(row.get("locked"))
            amounts.append((free, free + locked))
        else:
            total, hold = _number(row.get("total")), _number(row.get("hold"))
            _require(hold <= total, "wallet_cash_hold_exceeds_total")
            amounts.append((total - hold, total))
    (quote_free, quote_total), (base_free, base_total) = amounts
    return Account(quote_free * rate, base_free, quote_total * rate, ZERO, ONE, base_total, ZERO)


def _aster_agent(replies, market, user, signer, now):
    _require(user != signer, "aster_distinct_agent_required")
    agents = _index(replies["agent"], "agentAddress", _address)
    _require(signer in agents, "wallet_signer_role_unverified")
    agent = agents[signer]
    expiry = agent.get("expired")
    capability = "canPerpTrade" if market.product == "PERP" else "canSpotTrade"
    _require(type(expiry) is int and expiry > now * 1000 and agent.get("canRead") is True
             and agent.get(capability) is True and agent.get("canWithdraw") is False,
             "aster_agent_permission_unverified")
    if "user" in agent:
        _require(_address(agent["user"]) == user, "wallet_signer_role_unverified")


def _aster_perp(depth, replies, account, orders):
    _require(account.get("canTrade") is True
             and _record(replies["account_mode"]).get("dualSidePosition") is False
             and _record(replies["margin_mode"]).get("multiAssetsMargin") is False,
             "aster_cross_mode_unverified")
    positions = _index(replies["positions"], "symbol", _market_token)
    market = depth.market.symbol
    _require(market in positions, "wallet_native_position_unproven")
    quantities = {}
    gross = ZERO
    for symbol, row in positions.items():
        quantity = _number(row.get("positionAmt"), signed=True)
        if quantity == ZERO and symbol != market:
            continue
        _require(row.get("positionSide") == "BOTH" and row.get("marginType") == "cross" and symbol.endswith("USDT"),
                 "aster_cross_position_unverified")
        notional = abs(_number(row.get("notional"), signed=True))
        _require((quantity == ZERO) == (notional == ZERO), "wallet_position_value_mismatch")
        quantities[symbol] = quantity
        gross += notional
    pending, orders_gross = _aster_pending(orders, market, quantities)
    free, equity = _number(account.get("availableBalance")), _number(account.get("totalMarginBalance"))
    leverage = _number(positions[market].get("leverage"))
    _require(leverage >= ONE and free <= equity, "aster_cross_account_values_unverified")
    return Account(free, ZERO, equity, gross + orders_gross, leverage,
                   quantities[market] * depth.base_per_unit, pending * depth.base_per_unit)


def _reduction(quantities, symbol, side, remaining):
    position = quantities.get(symbol, ZERO)
    _require(position != ZERO and (position > ZERO) != (side == "BUY") and ZERO < remaining <= abs(position),
             "wallet_pending_reduce_unverified")
    return remaining


def _aster_pending(rows, market, quantities):
    pending = ZERO
    open_notional = ZERO
    for row in rows:
        symbol = row["symbol"]
        side, reduce = row.get("side"), row.get("reduceOnly")
        _require(type(reduce) is bool and row.get("positionSide") == "BOTH" and symbol.endswith("USDT")
                 and row.get("closePosition", False) is False, "wallet_pending_order_unverified")
        remaining = _number(row.get("origQty")) - _number(row.get("executedQty"))
        _require(remaining > ZERO, "wallet_pending_order_unverified")
        if reduce:
            qty = _reduction(quantities, symbol, side, remaining)
            if symbol == market:
                pending += qty
        else:
            price = _number(row.get("price"))
            _require(row.get("type") == "LIMIT" and price > ZERO, "wallet_pending_order_unverified")
            open_notional += price * remaining
    _require(pending <= abs(quantities[market]), "wallet_pending_reduce_unverified")
    return pending, open_notional


def _order_identity(value):
    result = str(value) if type(value) in {str, int} else ""
    _require(_ORDER_ID.fullmatch(result), "wallet_pending_order_identity_unverified")
    return result


def _scoped_orders(depth, response):
    market = depth.market
    result = {}
    seen = set()
    for row in _rows(response):
        if market.venue == "aster":
            _market_token(row.get("symbol"))
            _require(row.get("status") in ("NEW", "PARTIALLY_FILLED") and row.get("side") in ("BUY", "SELL"),
                     "wallet_pending_order_unverified")
            oid = _order_identity(row.get("orderId"))
            matches_product = True
        else:
            coin = row.get("coin")
            spot = type(coin) is str and (coin == "PURR/USDC" or re.fullmatch(r"@[0-9]{1,9}", coin, re.ASCII))
            if not spot:
                _market_token(coin)
            oid = _order_identity(row.get("oid"))
            _require(type(row["oid"]) is int and int(oid) < 2**53 and row.get("side") in ("A", "B"),
                     "wallet_pending_order_unverified")
            matches_product = bool(spot) == (market.product == "SPOT")
        _require(oid not in seen, "wallet_pending_order_identity_unverified")
        seen.add(oid)
        if matches_product:
            result[oid] = row
    return result


def _hl_user(replies, user, signer):
    _require(_record(replies["user_role"]).get("role") == "user", "wallet_user_role_unverified")
    role = _record(replies["signer_role"])
    if user == signer:
        _require(role.get("role") == "user", "wallet_signer_role_unverified")
    else:
        _require(role.get("role") == "agent" and _address(_record(role.get("data")).get("user")) == user,
                 "wallet_signer_role_unverified")
    _require(replies["account_mode"] in ("default", "disabled"), "hyperliquid_account_mode_unverified")


def _hl_perp(depth, replies, account, user, rate, now, orders):
    stamp = account.get("time")
    _require(type(stamp) is int and ZERO <= now - Decimal(stamp) / 1000 <= 5, "wallet_account_snapshot_stale")
    cross = _record(account.get("crossMarginSummary"))
    whole = _record(account.get("marginSummary"))
    equity, used = _number(cross.get("accountValue")), _number(cross.get("totalMarginUsed"))
    maintenance = _number(account.get("crossMaintenanceMarginUsed"))
    gross = _number(cross.get("totalNtlPos"))
    _require(maintenance <= used and gross == _number(whole.get("totalNtlPos")), "wallet_cross_account_unverified")
    quantities = {}
    sum_notional = ZERO
    for row in _rows(account.get("assetPositions")):
        position = _record(row.get("position"))
        symbol = _market_token(position.get("coin"))
        _require(row.get("type") == "oneWay" and _record(position.get("leverage")).get("type") == "cross"
                 and symbol not in quantities, "hyperliquid_cross_position_unverified")
        qty = _number(position.get("szi"), signed=True)
        notional = _number(position.get("positionValue"))
        _require((qty == ZERO) == (notional == ZERO), "wallet_position_value_mismatch")
        quantities[symbol] = qty
        sum_notional += notional
    _require((gross == ZERO) == (sum_notional == ZERO), "wallet_position_value_mismatch")
    market = depth.market.symbol
    active = _record(replies["asset_data"])
    leverage = _record(active.get("leverage"))
    available = active.get("availableToTrade")
    _require(_address(active.get("user")) == user and active.get("coin") == market and leverage.get("type") == "cross"
             and type(available) is list and len(available) == 2, "hyperliquid_active_asset_unverified")
    leverage = _number(leverage.get("value"))
    _require(leverage >= ONE, "hyperliquid_active_asset_unverified")
    pending, orders_gross = _hl_pending(orders, market, quantities)
    free = min(max(ZERO, equity - used), *(_number(value) for value in available))
    return Account(free * rate, ZERO, equity * rate, (max(gross, sum_notional) + orders_gross) * rate,
                   leverage, quantities.get(market, ZERO), pending)


def _hl_pending(rows, market, quantities):
    pending = ZERO
    open_notional = ZERO
    for row in rows:
        symbol = row["coin"]
        side, reduce = row.get("side"), row.get("reduceOnly")
        _require(type(reduce) is bool, "wallet_pending_order_unverified")
        remaining = _number(row.get("sz"))
        _require(ZERO < remaining <= _number(row.get("origSz")), "wallet_pending_order_unverified")
        if reduce:
            qty = _reduction(quantities, symbol, "BUY" if side == "B" else "SELL", remaining)
            if symbol == market:
                pending += qty
        else:
            price = _number(row.get("limitPx"))
            _require(row.get("orderType") == "Limit" and row.get("isTrigger") is False and price > ZERO,
                     "wallet_pending_order_unverified")
            open_notional += price * remaining
    _require(pending <= abs(quantities.get(market, ZERO)), "wallet_pending_reduce_unverified")
    return pending, open_notional


def decode_account(depth, replies, *, expected_uid, expected_mode, observed_at, now, expected_signer=None,
                   fx_to_usdt=None):
    """Bind current native account facts to the same wallet and requested market."""
    market = _market(depth)
    perp = market.product == "PERP"
    user, signer = _address(expected_uid), _address(expected_signer)
    stamp, now = decimal(observed_at), decimal(now)
    _require(ZERO <= now - stamp <= 5, "wallet_account_snapshot_stale")
    _require(type(replies) is dict and set(replies) == set(account_reads(depth)), "incomplete_wallet_account_reads")
    _require(expected_mode == ("CROSS" if perp else "CASH"), "wallet_account_mode_mismatch")
    balance_currency = depth.settle if perp else depth.quote_currency
    if balance_currency == "USDT":
        rate = ONE
    else:
        _require(type(fx_to_usdt) is FxQuote, "wallet_account_conversion_missing")
        rate = fx_to_usdt.checked_rate(balance_currency, now)
    account = _record(replies["account"])
    if "user" in account:
        _require(_address(account["user"]) == user, "wallet_account_identity_mismatch")
    orders = _scoped_orders(depth, replies["open_orders"])
    with localcontext() as context:
        context.prec = CALC_PRECISION
        if market.venue == "aster":
            _aster_agent(replies, market, user, signer, now)
            facts = _aster_perp(depth, replies, account, orders.values()) if perp else _spot_facts(depth, account, rate)
        else:
            _hl_user(replies, user, signer)
            facts = _hl_perp(depth, replies, account, user, rate, now, orders.values()) if perp else _spot_facts(depth, account, rate)
    return FixtureAccount(facts, expected_mode, perp, perp, False, stamp, facts.pending_reduce_base,
                          working_order_ids=frozenset(orders))
