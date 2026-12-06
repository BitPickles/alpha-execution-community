"""Unsigned venue request evidence bound to the fixture loopback origin."""

from base64 import b32encode
from dataclasses import dataclass
from decimal import Decimal, localcontext
import json
import re
from urllib.parse import urlencode

from lib.attribution import FinalWire, RequestSchema, Scope, inspect_final

from .market import CALC_PRECISION, ONE, ZERO, _on_grid, decimal
from .model import Account
from .public_depth import FxQuote, PublicDepth


_FIXTURE_ORIGIN = "http://127.0.0.1:1"
_FIXTURE_USER = "0x" + "0" * 40
_CID = re.compile(r"[0-9a-f]{32}", re.ASCII)
_ORDER_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)


@dataclass(frozen=True)
class FixtureAccount:
    facts: Account
    mode: str
    cross_margin: bool
    one_way: bool
    borrowing_enabled: bool
    observed_at: Decimal
    pending_reduce_base: Decimal
    plan_position_base: Decimal | None = None
    working_order_ids: frozenset[str] | None = None


@dataclass(frozen=True, repr=False)
class FixtureRequest:
    operation: str
    wire: FinalWire
    schema: RequestSchema
    _binding: tuple | None = None

    def inspect(self):
        return inspect_final(self.wire, self.schema)


def client_id(venue, identity):
    """Map a persisted 128-bit identity without truncation or third-party prefix."""
    if not isinstance(identity, str) or not _CID.fullmatch(identity):
        raise ValueError("invalid_persisted_client_id")
    if venue == "gate":
        # Gate requires its protocol t- prefix and <=28 characters after it.
        return "t-" + b32encode(bytes.fromhex(identity)).decode("ascii").rstrip("=").lower()
    return "0x" + identity if venue == "hyperliquid" else identity


def _request(market, operation, method, path, *, query=None, body=None, query_fields=(), body_paths=(), ids=()):
    scope = Scope(market.venue, market.product, "FIXTURE", "phase3-unsigned-fixture")
    suffix = "?" + urlencode(query) if query else ""
    body_bytes = json.dumps(body, allow_nan=False, separators=(",", ":")).encode() if body is not None else b""
    headers = frozenset({"content-type"}) if body is not None else frozenset()
    wire = FinalWire.snapshot(scope, "REST", method, _FIXTURE_ORIGIN + path + suffix,
                              {"Content-Type": "application/json"} if headers else {}, body_bytes)
    query_names, body_names = frozenset(query_fields), frozenset(body_paths)
    schema = RequestSchema(scope, "REST", method, _FIXTURE_ORIGIN, path,
                           query_fields=query_names, required_query_fields=query_names,
                           header_fields=headers, required_header_fields=headers,
                           body_paths=body_names, required_body_paths=body_names, client_id_paths=frozenset(ids))
    request = FixtureRequest(operation, wire, schema, (operation, wire, schema))
    request.inspect()
    return request


def _text(amount):
    return format(amount.normalize(), "f") if amount else "0"


def _account(fixture, market, now):
    if not isinstance(fixture, FixtureAccount) or not isinstance(fixture.facts, Account):
        raise ValueError("missing_fixture_account_facts")
    if fixture.borrowing_enabled is not False or not ZERO <= now - decimal(fixture.observed_at) <= 5:
        raise ValueError("borrowing_or_stale_fixture_account")
    if market.product == "PERP":
        if (fixture.cross_margin is not True or fixture.one_way is not True
                or fixture.mode != ("UTA" if market.venue == "bitget" else "CROSS")):
            raise ValueError("unsupported_fixture_margin_or_position_mode")
    elif fixture.mode != ("UTA" if market.venue == "bitget" else "CASH"):
        raise ValueError("unsupported_fixture_cash_mode")
    facts = {key: decimal(value) for key, value in fixture.facts.normalized().items()}
    if decimal(fixture.pending_reduce_base) != facts["pending_reduce_base"]:
        raise ValueError("fixture_pending_reduce_mismatch")
    return facts


def _limit_order(depth, intent, fixture, now, fx, minimum_fx):
    if type(intent) is not dict or intent.get("action") != "PLACE":
        raise ValueError("expected_persisted_place_intent")
    market = depth.market
    side, policy, phase = intent.get("side"), intent.get("policy"), intent.get("phase")
    if side not in {"BUY", "SELL"} or policy not in {"MAKER", "IOC"} or phase not in {"OPEN", "CLOSE"}:
        raise ValueError("unsupported_fixture_order")
    reduce = phase == "CLOSE" and market.product == "PERP"
    if intent.get("reduce_only") is not reduce:
        raise ValueError("invalid_fixture_reduce_only")
    cid = client_id(market.venue, intent.get("id"))
    if (depth.min_notional is not None and depth.min_notional_currency not in {"USDT", depth.quote_currency}
            and not isinstance(minimum_fx, FxQuote)):
        raise ValueError("missing_fixture_minimum_currency_quote")
    book = depth.preview_book(now=now, fx=fx, minimum_fx=minimum_fx)
    facts = _account(fixture, market, now)
    qty, price = decimal(intent.get("quantity")), decimal(intent.get("limit_price"))
    if (qty < book.min_qty or price <= ZERO or not _on_grid(qty, book.step) or not _on_grid(price, book.tick)
            or qty * price < book.min_notional or (book.max_notional is not None and qty * price > book.max_notional)
            or (book.max_qty is not None and qty > book.max_qty)
            or (book.min_price is not None and price < book.min_price)
            or (book.max_price is not None and price > book.max_price)):
        raise ValueError("fixture_order_outside_native_limits")
    if market.venue == "hyperliquid" and price != price.to_integral_value() and len(price.normalize().as_tuple().digits) > 5:
        raise ValueError("invalid_significant_figures")
    if phase == "CLOSE":
        if market.product == "PERP":
            position = facts["native_position_base"]
        else:
            if fixture.plan_position_base is None:
                raise ValueError("missing_fixture_plan_position")
            position = decimal(fixture.plan_position_base)
        if position == ZERO or (position > ZERO) == (side == "BUY") or qty > abs(position):
            raise ValueError("fixture_close_would_increase_position")
        if market.product == "PERP":
            pending = decimal(fixture.pending_reduce_base)
            if pending < ZERO or qty + pending > abs(position):
                raise ValueError("fixture_close_recovery_required")
    if market.product == "SPOT" and side == "SELL":
        if qty > facts["free_base"]:
            raise ValueError("insufficient_fixture_spot_inventory")
    elif market.product == "SPOT" or phase == "OPEN":
        if qty * price * book.fx > facts["free_quote_usdt"]:
            raise ValueError("insufficient_fixture_available_funds")
    if market.product == "PERP" and phase == "OPEN" and (
        facts["leverage"] > ONE or qty * price * book.fx + facts["gross_usdt"] > facts["equity_usdt"]
    ):
        raise ValueError("fixture_exceeds_account_exposure")
    return cid, side, policy, reduce, qty / depth.base_per_unit, price


def _order_path(market):
    if market.venue == "binance":
        return "/api/v3/order" if market.product == "SPOT" else "/fapi/v1/order"
    if market.venue == "aster":
        return "/api/v3/order" if market.product == "SPOT" else "/fapi/v3/order"
    if market.venue == "gate":
        return "/api/v4/spot/orders" if market.product == "SPOT" else "/api/v4/futures/usdt/orders"
    if market.venue == "hyperliquid":
        return "/exchange"
    return "/api/v3/trade/place-order"


def submit_fixture(depth, intent, account, *, now, fx=None, minimum_fx=None):
    """Compile one bounded native-style limit order without signing or sending."""
    if not isinstance(depth, PublicDepth):
        raise ValueError("missing_fixture_instrument")
    market = depth.market
    perp = market.product == "PERP"
    with localcontext() as context:
        context.prec = CALC_PRECISION
        cid, side, policy, reduce, qty, price = _limit_order(depth, intent, account, decimal(now), fx, minimum_fx)
        quantity, limit = _text(qty), _text(price)
    path = _order_path(market)
    if market.venue in {"binance", "aster"}:
        maker_spot = market.venue == "binance" and not perp and policy == "MAKER"
        query = dict(symbol=market.symbol, side=side, type="LIMIT_MAKER" if maker_spot else "LIMIT",
                     quantity=quantity, price=limit, newClientOrderId=cid)
        fields = ["symbol", "side", "type", "quantity", "price", "newClientOrderId"]
        if not maker_spot:
            query["timeInForce"] = "GTX" if policy == "MAKER" else "IOC"
            fields.append("timeInForce")
        if perp:
            query.update(positionSide="BOTH", reduceOnly="true" if reduce else "false")
            fields.extend(["positionSide", "reduceOnly"])
        return _request(market, "submit", "POST", path, query=query, query_fields=fields,
                        ids=("query.newClientOrderId",))

    if market.venue == "bitget":
        payload = dict(category=market.scope, symbol=market.symbol, side=side.lower(), orderType="limit",
                       qty=quantity, price=limit, timeInForce="post_only" if policy == "MAKER" else "ioc", clientOid=cid)
        fields = ["category", "symbol", "side", "orderType", "qty", "price", "timeInForce", "clientOid"]
        if perp:
            payload["reduceOnly"] = "yes" if reduce else "no"
            fields.append("reduceOnly")
        return _request(market, "submit", "POST", path, body=payload, body_paths=fields, ids=("body.clientOid",))

    if market.venue == "gate":
        tif = "poc" if policy == "MAKER" else "ioc"
        if perp:
            signed = quantity if side == "BUY" else "-" + quantity
            payload = dict(contract=market.symbol, size=signed, price=limit, tif=tif, text=cid, reduce_only=reduce)
            fields = ("contract", "size", "price", "tif", "text", "reduce_only")
        else:
            payload = dict(currency_pair=market.symbol, side=side.lower(), type="limit", account="spot",
                           amount=quantity, price=limit, time_in_force=tif, text=cid, auto_borrow=False)
            fields = ("currency_pair", "side", "type", "account", "amount", "price", "time_in_force", "text", "auto_borrow")
        return _request(market, "submit", "POST", path, body=payload, body_paths=fields)

    order = dict(a=depth.asset_index, b=side == "BUY", p=limit, s=quantity, r=reduce,
                 t={"limit": {"tif": "Alo" if policy == "MAKER" else "Ioc"}}, c=cid)
    payload = {"action": {"type": "order", "orders": [order], "grouping": "na"}}
    fields = ("action", "action.type", "action.orders", "action.orders[]", "action.grouping",
              *("action.orders[]." + key for key in ("a", "b", "p", "s", "r", "t", "t.limit", "t.limit.tif", "c")))
    return _request(market, "submit", "POST", path, body=payload, body_paths=fields, ids=("body.action.orders[].c",))


def order_reference_fixture(depth, operation, *, venue_order_id=None, persisted_client_id=None):
    """Reference an original order. Cancel needs the venue-confirmed identifier."""
    if not isinstance(depth, PublicDepth) or operation not in {"query", "cancel"}:
        raise ValueError("invalid_fixture_order_reference")
    market, path = depth.market, _order_path(depth.market)
    if venue_order_id is not None:
        if not isinstance(venue_order_id, str) or not _ORDER_ID.fullmatch(venue_order_id):
            raise ValueError("invalid_confirmed_order_id")
        identity = venue_order_id
    elif operation == "query":
        identity = client_id(market.venue, persisted_client_id)
    else:
        raise ValueError("cancel_needs_confirmed_order_id")
    cancel = operation == "cancel"
    method = "DELETE" if cancel else "GET"
    if market.venue in {"binance", "aster"}:
        key = "orderId" if venue_order_id else "origClientOrderId"
        return _request(market, operation, method, path, query={"symbol": market.symbol, key: identity},
                        query_fields=("symbol", key), ids=("query.origClientOrderId",) if not venue_order_id else ())
    if market.venue == "bitget":
        key = "orderId" if venue_order_id else "clientOid"
        if cancel:
            payload = {"category": market.scope, key: identity}
            return _request(market, operation, "POST", "/api/v3/trade/cancel-order",
                            body=payload, body_paths=("category", key))
        return _request(market, operation, "GET", "/api/v3/trade/order-info", query={key: identity},
                        query_fields=(key,), ids=("query.clientOid",) if not venue_order_id else ())
    if market.venue == "gate":
        query = {"currency_pair": market.symbol, "account": "spot"} if market.product == "SPOT" else None
        fields = ("currency_pair", "account") if query else ()
        return _request(market, operation, method, path + "/" + identity, query=query, query_fields=fields)
    if cancel:
        payload = {"action": {"type": "cancel", "cancels": [{"a": depth.asset_index, "o": int(identity)}]}}
        fields = ("action", "action.type", "action.cancels", "action.cancels[]",
                  "action.cancels[].a", "action.cancels[].o")
        return _request(market, operation, "POST", path, body=payload, body_paths=fields)
    payload = {"type": "orderStatus", "user": _FIXTURE_USER, "oid": int(identity) if venue_order_id else identity}
    return _request(market, operation, "POST", "/info", body=payload, body_paths=("type", "user", "oid"))
