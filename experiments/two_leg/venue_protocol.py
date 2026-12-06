"""Five venue wire shapes for the local execution fixture."""

from collections import deque
from dataclasses import replace
from decimal import Decimal, localcontext
from hashlib import sha256
import json
import re
from threading import Lock
from urllib.parse import urlsplit

from lib.attribution import (
    AttributionBlocked, FinalWire, Scope, assert_same_wire, inspect_final, require_network_permission,
)

from .margin_facts_fixture import margin_health_fixture
from .market import Book, CALC_PRECISION, ONE, ZERO, decimal
from .model import Account, OrderReport
from .public_depth import FxQuote, MarketSelection, PublicDepth
from .venue_facts_fixture import fill_fact_fixture, order_report_fixture
from .venue_order_fixture import (
    _FIXTURE_ORIGIN, _FIXTURE_USER, _ORDER_ID, _request, FixtureAccount, FixtureRequest, client_id,
)


_FIXTURE_IMPLEMENTATION = "phase3-unsigned-fixture"
_OPERATIONS = frozenset({"account", "submit", "cancel", "query", "fills"})
_OLD_CLOCK_EPOCH = Decimal(1_700_000_000)
_ROUTES = {
    "binance": {
        "SPOT": ("/api/v3/account", "/api/v3/order", "/api/v3/myTrades"),
        "PERP": ("/fapi/v3/account", "/fapi/v1/order", "/fapi/v1/userTrades"),
    },
    "bitget": {
        product: ("/api/v3/account/assets", "/api/v3/trade/place-order", "/api/v3/trade/fills")
        for product in ("SPOT", "PERP")
    },
    "gate": {
        "SPOT": ("/api/v4/spot/accounts", "/api/v4/spot/orders", "/api/v4/spot/my_trades"),
        "PERP": ("/api/v4/unified/accounts", "/api/v4/futures/usdt/orders", "/api/v4/futures/usdt/my_trades"),
    },
    "hyperliquid": {product: ("/info", "/exchange", "/info") for product in ("SPOT", "PERP")},
    "aster": {
        "SPOT": ("/api/v3/account", "/api/v3/order", "/api/v3/userTrades"),
        "PERP": ("/fapi/v3/account", "/fapi/v3/order", "/fapi/v3/userTrades"),
    },
}


def _matches_route(scope, operation, method, path):
    venue = scope.exchange
    routes = _ROUTES.get(venue, {}).get(scope.market)
    if routes is None:
        return False
    account, order, fills = routes
    if operation in {"account", "fills"}:
        expected = account if operation == "account" else fills
        return method == ("POST" if venue == "hyperliquid" else "GET") and path == expected
    if operation == "submit":
        return method == "POST" and path == order
    if venue == "hyperliquid":
        return method == "POST" and path == (order if operation == "cancel" else "/info")
    if venue == "bitget":
        expected = ("POST", "/api/v3/trade/cancel-order") if operation == "cancel" else (
            "GET", "/api/v3/trade/order-info",
        )
        return (method, path) == expected
    if method != ("DELETE" if operation == "cancel" else "GET"):
        return False
    if venue != "gate":
        return path == order
    if not path.startswith(order + "/"):
        return False
    identity = path[len(order) + 1:]
    return bool(_ORDER_ID.fullmatch(identity) or (operation == "query" and re.fullmatch(r"t-[a-z2-7]{26}", identity)))


class FixtureTransport:
    """Inspect an immutable request before invoking the trusted in-memory fixture."""

    def __init__(self, scope=None):
        if scope is not None:
            if type(scope) is not Scope:
                raise AttributionBlocked("invalid_fixture_scope")
            self._scope(scope, "connect")
        self._bound_scope = scope
        self._counts = {}
        self._trace = deque(maxlen=1024)
        self._lock = Lock()

    @staticmethod
    def _scope(scope, operation):
        if scope.environment != "FIXTURE":
            require_network_permission(scope, operation)
            raise AttributionBlocked("fixture_transport_requires_fixture_scope")
        if scope.implementation != _FIXTURE_IMPLEMENTATION or scope.market not in _ROUTES.get(scope.exchange, {}):
            raise AttributionBlocked("fixture_transport_requires_fixture_scope")

    @property
    def counts(self):
        with self._lock:
            return dict(self._counts)

    @property
    def trace(self):
        with self._lock:
            return [{**row, "scope": dict(row["scope"])} for row in self._trace]

    def exchange(self, request, callback, *, candidate=None):
        if type(request) is not FixtureRequest or type(request.wire) is not FinalWire:
            raise AttributionBlocked("expected_bound_fixture_request")
        self._scope(request.wire.scope, request.operation)
        if request._binding is None or request.operation not in _OPERATIONS:
            raise AttributionBlocked("expected_bound_fixture_request")
        operation, wire, schema = request._binding
        if operation != request.operation or schema != request.schema or schema.origin != _FIXTURE_ORIGIN:
            raise AttributionBlocked("fixture_request_scope_mismatch")
        if self._bound_scope is not None and wire.scope != self._bound_scope:
            raise AttributionBlocked("fixture_request_scope_mismatch")
        actual = candidate if candidate is not None else request.wire
        if type(actual) is not FinalWire:
            raise AttributionBlocked("expected_bound_fixture_request")
        self._scope(actual.scope, operation)
        target = urlsplit(wire.url)
        if (target.scheme + "://" + target.netloc != _FIXTURE_ORIGIN
                or not _matches_route(wire.scope, operation, wire.method, target.path)):
            raise AttributionBlocked("fixture_request_scope_mismatch")
        inspect_final(actual, schema)
        assert_same_wire(wire, request.wire)
        assert_same_wire(wire, actual)
        scope = {"venue": wire.scope.exchange, "product": wire.scope.market,
                 "environment": wire.scope.environment, "implementation": wire.scope.implementation}
        header_and_target = json.dumps([wire.channel, wire.method, wire.url, wire.headers], separators=(",", ":")).encode()
        digest = sha256(header_and_target + b"\x00" + wire.body).hexdigest()
        key = "/".join((scope["venue"], scope["product"], operation))
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1
            self._trace.append({"scope": scope, "operation": operation, "wire_sha256": digest})
        return callback()


def _wire_id(kind, reference):
    digest = sha256(f"{kind}/{reference}".encode("ascii")).digest()
    return str(1 + int.from_bytes(digest[:8], "big") % ((1 << 53) - 1))


def fixture_order_id(persisted_client_id):
    client_id("binance", persisted_client_id)
    return _wire_id("order", persisted_client_id)


def fixture_trade_id(trade_id):
    if not isinstance(trade_id, str) or not 1 <= len(trade_id) <= 100 or not trade_id.isascii():
        raise ValueError("invalid_fixture_trade_identity")
    return _wire_id("trade", trade_id)


def _native_id(identity):
    if not isinstance(identity, str) or not _ORDER_ID.fullmatch(identity):
        raise ValueError("invalid_confirmed_order_id")
    return identity


def depth_for_book(leg, book):
    """Bind a controlled Book to the venue's protocol identity and quantity unit."""
    if not isinstance(book, Book):
        raise ValueError("invalid_fixture_book")
    venue, product = leg["venue"], leg["product"]
    base, quote = leg["symbol"].split("/")
    if isinstance(book.native_depth, PublicDepth):
        depth = book.native_depth
        if (depth.market.venue, depth.market.product, depth.base, depth.quote_currency) != (venue, product, base, quote):
            raise ValueError("public_paper_book_scope_mismatch")
        return replace(depth, min_notional=book.min_notional, min_notional_currency=quote)
    perp = product == "PERP"
    asset = None
    unit = ONE
    if venue == "hyperliquid":
        scope = "swap" if perp else "spot"
        index = 1 + int(_wire_id("asset", leg["symbol"])) % 9999
        symbol = base if perp else leg["symbol"] if leg["symbol"] == "PURR/USDC" else f"@{index}"
        asset = index if perp else 10000 if symbol == "PURR/USDC" else 10000 + index
    elif venue == "gate":
        if perp and quote != "USDT":
            raise ValueError("unsupported_fixture_settlement")
        scope = "usdt" if perp else "spot"
        symbol = f"{base}_{quote}"
        unit = book.step if perp else ONE
    elif venue == "bitget":
        scope = f"{quote}-FUTURES" if perp else "SPOT"
        symbol = base + quote
    else:
        scope = ("linear" if venue == "binance" else "swap") if perp else "spot"
        symbol = base + quote

    market = MarketSelection(venue, product, scope, symbol)
    settle = ("USDC" if venue == "hyperliquid" else quote) if perp else None
    return PublicDepth(
        market, base, quote, settle, book.observed_at, book.observed_at, book.step / unit, unit,
        book.tick, book.min_qty, book.min_notional, quote, book.max_qty, book.max_notional,
        book.min_price, book.max_price, book.bids, book.asks, asset,
    )


def fixture_fx(depth, book):
    if depth.quote_currency == "USDT":
        return None
    if book.fx_at is None:
        raise ValueError("missing_fixture_quote_fx")
    return FxQuote(depth.quote_currency, book.fx, book.fx_at, "PUBLIC_BOOK_PAPER" if book.native_depth else "OFFLINE_REPLAY")


def account_request_fixture(depth):
    market = depth.market
    perp = market.product == "PERP"
    venue = market.venue
    if venue == "hyperliquid":
        body = {"type": "clearinghouseState" if perp else "spotClearinghouseState", "user": _FIXTURE_USER}
        return _request(market, "account", "POST", "/info", body=body, body_paths=("type", "user"))
    path = _ROUTES[venue][market.product][0]
    return _request(market, "account", "GET", path)


def _account_response(depth, known):
    market = depth.market
    venue, perp = market.venue, market.product == "PERP"
    cash = known["free_quote_usdt"]
    funds = [(depth.base, known["free_base"]), (depth.quote_currency, cash)]
    if venue == "bitget":
        return {"code": "00000", "data": {
            "accountEquity": known["equity_usdt"], "usdtEquity": known["equity_usdt"],
            "effEquity": cash, "mmr": "0", "mgnRatio": "0",
            "assets": [{"coin": coin, "available": quantity, "locked": "0", "debt": "0"}
                       for coin, quantity in funds],
        }}
    if venue == "gate":
        if perp:
            return {"mode": "single_currency", "locked": False, "unified_account_total_equity": known["equity_usdt"],
                    "balances": {"USDT": {"available_margin": cash, "margin_balance": known["equity_usdt"],
                                          "mm": "0", "freeze": "0"}}}
        return [{"currency": coin, "available": quantity, "locked": "0"} for coin, quantity in funds]
    if venue == "hyperliquid":
        if perp:
            return {"crossMarginSummary": {"accountValue": known["equity_usdt"]},
                    "crossMaintenanceMarginUsed": "0", "withdrawable": cash,
                    "assetPositions": [{"type": "oneWay", "position": {
                        "coin": market.symbol, "szi": known["native_position_base"], "leverage": {"type": "cross"},
                    }}]}
        return {"balances": [{"coin": coin, "total": quantity, "hold": "0"} for coin, quantity in funds]}
    if perp:
        return {"canTrade": True, "totalMarginBalance": known["equity_usdt"], "availableBalance": cash,
                "totalMaintMargin": "0", "totalOpenOrderInitialMargin": "0",
                "positions": [{"symbol": market.symbol, "positionSide": "BOTH",
                               "positionAmt": known["native_position_base"]}]}
    return {"canTrade": True, "balances": [{"asset": coin, "free": quantity, "locked": "0"} for coin, quantity in funds]}


def _funds(rows, coin_key, available_key, base, quote, hold_key=None):
    if type(rows) is not list:
        raise ValueError("missing_fixture_account_balance")
    selected = {}
    for row in rows:
        if type(row) is not dict:
            raise ValueError("invalid_fixture_account_balance")
        coin = row.get(coin_key)
        if coin not in {base, quote}:
            continue
        if coin in selected:
            raise ValueError("duplicate_fixture_account_balance")
        value = decimal(row.get(available_key))
        if hold_key is not None:
            hold = decimal(row.get(hold_key))
            if hold < ZERO:
                raise ValueError("invalid_fixture_account_hold")
            value -= hold
        if value < ZERO:
            raise ValueError("invalid_fixture_account_balance")
        selected[coin] = value
    if selected.keys() != {base, quote}:
        raise ValueError("missing_fixture_account_balance")
    return selected[quote], selected[base]


def _decode_account(depth, raw, facts, now, observed_at):
    venue, perp = depth.market.venue, depth.market.product == "PERP"
    if venue == "bitget":
        mode = "uta_cross"
        assets = raw.get("data", {}).get("assets")
        available, free_base = _funds(assets, "coin", "available", depth.base, depth.quote_currency)
        if any(decimal(row.get("debt")) != ZERO for row in assets):
            raise ValueError("unsupported_fixture_borrowing")
    elif perp:
        mode = {"gate": "single_currency", "hyperliquid": "standard_cross"}.get(venue, "cross_usdt")
        available, free_base = None, ZERO
    elif venue == "gate":
        mode = "cash"
        available, free_base = _funds(raw, "currency", "available", depth.base, depth.quote_currency)
    elif venue == "hyperliquid":
        mode = "cash"
        available, free_base = _funds(raw.get("balances"), "coin", "total", depth.base, depth.quote_currency, "hold")
    else:
        mode = "cash"
        if raw.get("canTrade") is not True:
            raise ValueError("fixture_account_blocked")
        available, free_base = _funds(raw.get("balances"), "asset", "free", depth.base, depth.quote_currency)

    if perp or venue == "bitget":
        projection = margin_health_fixture(venue, mode, raw, observed_at=observed_at, now=now, connection_ok=True)
        if not projection["fresh"] or projection["blocked"] is True or projection["equity"] is None:
            raise ValueError("missing_fixture_margin_observation")
        equity = decimal(projection["equity"])
        if equity != facts.equity_usdt:
            raise ValueError("fixture_account_equity_mismatch")
        # Keep wallet/withdrawable values distinct from available collateral. The
        # controlled risk ledger provides availability when the native view omits it.
        available = (decimal(projection["available_margin"]) if projection["available_margin"] is not None
                     else facts.free_quote_usdt if perp else available)
    if available != facts.free_quote_usdt or free_base != facts.free_base:
        raise ValueError("fixture_account_capacity_mismatch")
    if perp and venue in {"binance", "aster", "hyperliquid"}:
        if venue == "hyperliquid":
            row = raw["assetPositions"][0]
            pos = row["position"]
            if row.get("type") != "oneWay" or pos.get("leverage", {}).get("type") != "cross":
                raise ValueError("unsupported_fixture_margin_or_position_mode")
            symbol, quantity = pos.get("coin"), pos.get("szi")
        else:
            pos = raw["positions"][0]
            if pos.get("positionSide") != "BOTH":
                raise ValueError("unsupported_fixture_margin_or_position_mode")
            symbol, quantity = pos.get("symbol"), pos.get("positionAmt")
        if symbol != depth.market.symbol or decimal(quantity) != facts.native_position_base:
            raise ValueError("fixture_account_position_mismatch")
    return replace(facts, free_quote_usdt=available, free_base=free_base)


def read_fixture_account(transport, depth, account, *, observed_at, now, pending_reduce_base=None,
                         account_id=None, plan_position_base=None):
    if not isinstance(account, Account):
        raise ValueError("missing_fixture_account_facts")
    venue = depth.market.venue
    if account_id is not None and account_id != f"sim-{venue}":
        raise ValueError("fixture_account_scope_mismatch")
    ledger_pending = decimal(account.pending_reduce_base)
    pending = ledger_pending if pending_reduce_base is None else decimal(pending_reduce_base)
    if pending < ZERO or pending != ledger_pending:
        raise ValueError("fixture_pending_reduce_mismatch")
    observed = decimal(observed_at)
    if not ZERO <= decimal(now) - observed <= 5:
        raise ValueError("stale_fixture_account")
    request = account_request_fixture(depth)
    raw = transport.exchange(request, lambda: _account_response(depth, account.normalized()))
    facts = _decode_account(depth, raw, account, now, observed)
    perp = depth.market.product == "PERP"
    mode = "UTA" if venue == "bitget" else "CROSS" if perp else "CASH"
    position = decimal(plan_position_base) if plan_position_base is not None else None
    return FixtureAccount(facts, mode, perp, True, False, observed, pending, position)


def _native_quantity(depth, value):
    with localcontext() as context:
        context.prec = CALC_PRECISION
        return decimal(value) / depth.base_per_unit


def _decimal_text(value):
    return format(decimal(value), "f")


def order_response(depth, intent, *, venue_order_id, state, cumulative_qty):
    """Render a venue query response from a persisted fixture order observation."""
    market = depth.market
    venue, perp = market.venue, market.product == "PERP"
    symbol, order = market.symbol, _native_id(venue_order_id)
    cid = client_id(venue, intent["id"])
    total = _native_quantity(depth, intent["quantity"])
    filled = _native_quantity(depth, cumulative_qty)
    if state not in ("WORKING", "TERMINAL") or total <= ZERO or not ZERO <= filled <= total:
        raise ValueError("invalid_fixture_order_state")
    closed = state == "TERMINAL"
    if not closed and filled == total:
        raise ValueError("fixture_filled_order_cannot_be_working")
    complete = filled == total
    original, executed = _decimal_text(total), _decimal_text(filled)
    with localcontext() as context:
        context.prec = CALC_PRECISION
        remaining = _decimal_text(total - filled)
    side, limit, reduce = intent["side"], intent["limit_price"], intent["reduce_only"]

    if venue in {"binance", "aster"}:
        status = "FILLED" if complete else "CANCELED" if closed else "PARTIALLY_FILLED" if filled else "NEW"
        return {"symbol": symbol, "orderId": int(order), "clientOrderId": cid, "status": status, "origQty": original,
                "executedQty": executed, "price": limit, "side": side, **({"reduceOnly": reduce} if perp else {})}
    if venue == "bitget":
        status = "filled" if complete else "cancelled" if closed else "partially_filled" if filled else "live"
        return {"code": "00000", "data": {
            "category": market.scope, "symbol": symbol, "orderId": order, "clientOid": cid,
            "orderStatus": status, "qty": original, "cumExecQty": executed,
            "price": limit, "side": side.lower(), **({"reduceOnly": "YES" if reduce else "NO"} if perp else {}),
        }}
    if venue == "gate":
        if perp:
            size = original if side == "BUY" else "-" + original
            return {"contract": symbol, "id": int(order), "text": cid, "status": "finished" if closed else "open",
                    "size": size, "left": remaining, "price": limit, "is_reduce_only": reduce}
        status = "closed" if complete else "cancelled" if closed else "open"
        return {"currency_pair": symbol, "id": order, "text": cid, "status": status,
                "amount": original, "left": remaining, "price": limit, "side": side.lower()}
    status = "filled" if complete else "canceled" if closed else "open"
    return {"status": "order", "order": {"status": status, "order": {
        "coin": symbol, "oid": int(order), "cloid": cid, "origSz": original, "sz": remaining,
        "limitPx": limit, "side": "B" if side == "BUY" else "A", "reduceOnly": reduce,
    }}}


def unknown_order_response(depth):
    return {
        "binance": {"code": -2013}, "aster": {"code": -2013}, "bitget": {"code": "40010", "data": None},
        "gate": {"label": "ORDER_NOT_FOUND"}, "hyperliquid": {"status": "unknownOid"},
    }[depth.market.venue]


def decode_order_response(depth, intent, response, *, venue_order_id=None, fenced_absence=False):
    report = order_report_fixture(depth, response, intent=intent, venue_order_id=venue_order_id)
    if fenced_absence is True:
        # Only the independent tape fence can mark an unknown order definitively absent.
        if report is not None or venue_order_id is not None or response != unknown_order_response(depth):
            raise ValueError("fixture_absence_conflicts_with_order")
        return OrderReport(intent["id"], "NOT_SENT", ZERO, absence_confirmed=True)
    return report


def _ack(depth, intent, venue_order_id, operation):
    market = depth.market
    cid, order = client_id(market.venue, intent["id"]), _native_id(venue_order_id)
    cancel = operation == "cancel"
    if market.venue == "hyperliquid":
        statuses = ["success"] if cancel else [{"resting": {"oid": int(order)}}]
        return {"status": "ok", "response": {"type": "cancel" if cancel else "order", "data": {"statuses": statuses}}}
    if market.venue == "bitget":
        return {"code": "00000", "data": {"orderId": order, "clientOid": cid}}
    if market.venue == "gate":
        key = "contract" if market.product == "PERP" else "currency_pair"
        return {key: market.symbol, "id": int(order) if market.product == "PERP" else order, "text": cid}
    return {"symbol": market.symbol, "orderId": int(order), "clientOrderId": cid}


def submit_response(depth, intent, venue_order_id):
    return _ack(depth, intent, venue_order_id, "submit")


def check_submit_response(depth, intent, venue_order_id, response):
    if response != submit_response(depth, intent, venue_order_id):
        raise ValueError("fixture_submit_ack_mismatch")


def cancel_response(depth, intent, venue_order_id):
    return _ack(depth, intent, venue_order_id, "cancel")


def check_cancel_response(depth, intent, venue_order_id, response):
    if response != cancel_response(depth, intent, venue_order_id):
        raise ValueError("fixture_cancel_ack_mismatch")


def fill_history_fixture(depth, *, venue_order_id, persisted_client_id):
    """Read fills for a bound order. Hyperliquid filters account results on decode."""
    market = depth.market
    order = _native_id(venue_order_id)
    client_id(market.venue, persisted_client_id)
    venue, perp, symbol = market.venue, market.product == "PERP", market.symbol
    if venue == "hyperliquid":
        body = {"type": "userFills", "user": _FIXTURE_USER}
        return _request(market, "fills", "POST", "/info", body=body, body_paths=("type", "user"))
    path = _ROUTES[venue][market.product][2]
    query = {"symbol": symbol, "orderId": order}
    if venue == "bitget":
        query = {"category": market.scope, "orderId": order}
    elif venue == "gate":
        query = {"contract": symbol, "order": order} if perp else {"currency_pair": symbol, "order_id": order}
    return _request(market, "fills", "GET", path, query=query, query_fields=tuple(query))


def _venue_epoch(value):
    seconds = decimal(value)
    if seconds < ZERO:
        raise ValueError("invalid_fixture_fact_time")
    # Relative clocks used in historical offline fixtures still round-trip unchanged.
    return int((seconds + (_OLD_CLOCK_EPOCH if seconds < 1_000_000_000 else ZERO)) * 1000)


def fill_response(depth, intent, fact, *, venue_order_id):
    market = depth.market
    venue, perp, symbol = market.venue, market.product == "PERP", market.symbol
    if fact["order_id"] != intent["id"]:
        raise ValueError("fixture_fill_scope_mismatch")
    order, trade = _native_id(venue_order_id), fixture_trade_id(fact["trade_id"])
    side, cid = intent["side"], client_id(venue, intent["id"])
    quantity, price = _decimal_text(_native_quantity(depth, fact["qty"])), _decimal_text(fact["price"])
    liquidity = fact.get("liquidity")
    maker = {"MAKER": True, "TAKER": False}.get(liquidity)
    role = liquidity.lower() if liquidity else None
    fee, currency = fact.get("fee"), fact.get("fee_currency")
    time = _venue_epoch(fact["time"])
    if venue in {"binance", "aster"}:
        if venue == "aster" and perp and fee is not None:
            fee = _decimal_text(-decimal(fee))
        return {"symbol": symbol, "orderId": int(order), "id": int(trade), "qty": quantity, "price": price,
                "commission": fee, "commissionAsset": currency, "time": time, "side": side,
                "maker": maker, "isMaker": maker, "isBuyer": side == "BUY"}
    if venue == "bitget":
        fees = [{"fee": fee, "feeCoin": currency}] if fee is not None else []
        return {"category": market.scope, "symbol": symbol, "orderId": order, "clientOid": cid, "execId": trade,
                "execQty": quantity, "execPrice": price, "side": side.lower(), "createdTime": str(time),
                "tradeScope": role, "feeDetail": fees}
    if venue == "gate":
        identity = {"contract": symbol, "size": quantity if side == "BUY" else "-" + quantity} if perp \
            else {"currency_pair": symbol, "amount": quantity}
        return {**identity, "order_id": order, "id": int(trade) if perp else trade, "text": cid,
                "side": side.lower(), "price": price, "create_time_ms": time, "role": role,
                "fee": fee, "fee_currency": currency}
    return {"coin": symbol, "oid": int(order), "tid": int(trade), "sz": quantity, "px": price,
            "time": time, "side": "B" if side == "BUY" else "A", "crossed": not maker if maker is not None else None,
            "fee": fee, "feeToken": currency}


def fill_history_response(depth, intent, facts, *, venue_order_id):
    rows = [fill_response(depth, intent, fact, venue_order_id=venue_order_id) for fact in facts]
    return {"code": "00000", "data": {"list": rows, "cursor": ""}} if depth.market.venue == "bitget" else rows


def _compare_fill(raw, fact, original, market):
    if market.venue == "aster" and market.product == "PERP" and original.get("fee") is not None:
        fee, currency = original["fee"], original["fee_currency"]
        if decimal(raw["commission"]) != -decimal(fee) or raw["commissionAsset"] != currency:
            raise ValueError("fixture_fill_fee_mismatch")
        fact["fee"], fact["fee_currency"] = fee, currency
    if any(decimal(fact[key]) != decimal(original[key]) for key in ("qty", "price")):
        raise ValueError("fixture_fill_economics_mismatch")
    fee, prior_fee = fact.get("fee"), original.get("fee")
    if ((fee is None) != (prior_fee is None) or (fee is not None and decimal(fee) != decimal(prior_fee))
            or fact.get("fee_currency") != original.get("fee_currency") or fact.get("liquidity") != original.get("liquidity")
            or decimal(fact["time"]) != Decimal(_venue_epoch(original["time"])) / 1000):
        raise ValueError("fixture_fill_economics_mismatch")
    # Keep the original replay ID and clock after verifying the native mapping.
    fact.update(trade_id=original["trade_id"], time=original["time"])
    if original.get("fee_usdt") is not None:
        fact["fee_usdt"] = original["fee_usdt"]
    if original.get("price_source") is not None:
        fact.update(price_source=original["price_source"], book_at=original["book_at"])


def decode_fill_history(depth, intent, response, report, *, original_facts):
    market = depth.market
    if market.venue == "bitget":
        if type(response) is not dict or response.get("code") != "00000":
            raise ValueError("incomplete_fixture_fill_history")
        data = response.get("data")
        if type(data) is not dict or data.get("cursor") != "":
            raise ValueError("incomplete_fixture_fill_history")
        response = data.get("list")
    originals = {fixture_trade_id(fact["trade_id"]): fact for fact in original_facts}
    if len(originals) != len(original_facts) or type(response) is not list or len(response) != len(originals):
        raise ValueError("incomplete_fixture_fill_history")
    results = []
    for raw in response:
        fact = fill_fact_fixture(depth, raw, intent=intent, report=report)
        original = originals.pop(fact["trade_id"], None)
        if original is None:
            raise ValueError("fixture_fill_id_mismatch")
        _compare_fill(raw, fact, original, market)
        results.append(fact)
    if sum((decimal(fact["qty"]) for fact in results), ZERO) != report.cumulative_qty:
        raise ValueError("fixture_fill_cumulative_mismatch")
    return tuple(results)
