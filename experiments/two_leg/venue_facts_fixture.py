"""Normalize explicitly sourced private-response fixtures without network access."""

from dataclasses import dataclass
from decimal import Decimal, localcontext
import re

from .market import CALC_PRECISION, ZERO, decimal
from .model import OrderReport
from .public_depth import PublicDepth
from .venue_order_fixture import client_id


_HL_TERMINAL = frozenset({
    "filled", "canceled", "rejected", "marginCanceled", "openInterestCapCanceled", "selfTradeCanceled",
    "reduceOnlyCanceled", "delistedCanceled", "liquidatedCanceled", "scheduledCancel", "tickRejected",
    "minTradeNtlRejected", "perpMarginRejected", "reduceOnlyRejected", "badAloPxRejected",
    "iocCancelRejected", "positionIncreaseAtOpenInterestCapRejected", "positionFlipAtOpenInterestCapRejected",
    "tooAggressiveAtOpenInterestCapRejected", "openInterestIncreaseRejected", "insufficientSpotBalanceRejected",
    "oracleRejected", "perpMaxPositionRejected",
})


def _record(value):
    if type(value) is not dict:
        raise ValueError("invalid_fixture_response")
    return value


def _identity(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(value), flags=re.ASCII):
        raise ValueError("invalid_fixture_venue_order_id")
    return str(value)


def _state(status, working, terminal):
    if type(status) is not str:
        return None
    if status in working:
        return "WORKING"
    if status in terminal:
        return "TERMINAL"
    return None


def order_report_fixture(depth, response, *, intent, venue_order_id=None):
    """Return a reconciled quantity/status for one exact order, or unknown.

    Order lookup, even with a positive match, does not prove the underlying
    trade IDs and economics. Those still come from the fill reconciliation.
    """
    if not isinstance(depth, PublicDepth):
        raise ValueError("invalid_fixture_instrument")
    if type(intent) is not dict or intent.get("action") != "PLACE" or type(intent.get("reduce_only")) is not bool:
        raise ValueError("expected_persisted_place_intent")
    persisted_client_id = intent.get("id")
    market, raw = depth.market, _record(response)
    venue = market.venue
    reduce_only = False
    observed_filled = False
    with localcontext() as context:
        context.prec = CALC_PRECISION
        if venue in {"binance", "aster"}:
            if raw.get("code") in (-2011, -2013, "-2011", "-2013"):
                return None
            status = _state(raw.get("status"), {"NEW", "PARTIALLY_FILLED"},
                            {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"})
            if status is None:
                return None
            symbol, identity, cid = raw.get("symbol"), raw.get("orderId"), raw.get("clientOrderId")
            total, filled = decimal(raw.get("origQty")), decimal(raw.get("executedQty"))
            side, limit = raw.get("side"), decimal(raw.get("price"))
            if market.product == "PERP":
                reduce_only = raw.get("reduceOnly")
                if venue == "aster" and "positionSide" in raw and raw["positionSide"] != "BOTH":
                    raise ValueError("fixture_order_position_side_mismatch")
            observed_filled = venue == "aster" and raw["status"] == "FILLED"
        elif venue == "bitget":
            if raw.get("code") != "00000" or raw.get("data") is None:
                return None
            data = _record(raw["data"])
            status = _state(data.get("orderStatus"), {"live", "new", "partially_filled"}, {"filled", "cancelled"})
            if status is None:
                return None
            if data.get("category") != market.scope:
                raise ValueError("fixture_order_scope_mismatch")
            symbol, identity, cid = data.get("symbol"), data.get("orderId"), data.get("clientOid")
            total, filled = decimal(data.get("qty")), decimal(data.get("cumExecQty"))
            side, limit = {"buy": "BUY", "sell": "SELL"}.get(data.get("side")), decimal(data.get("price"))
            if market.product == "PERP":
                reduce = data.get("reduceOnly")
                reduce_only = True if reduce in ("yes", "YES") else False if reduce in ("no", "NO") else None
        elif venue == "gate":
            perp = market.product == "PERP"
            status = _state(raw.get("status"), {"open"}, {"finished"} if perp else {"closed", "cancelled"})
            if status is None:
                return None
            symbol = raw.get("contract" if perp else "currency_pair")
            identity, cid = raw.get("id"), raw.get("text")
            native_quantity = decimal(raw.get("size" if perp else "amount"))
            total = abs(native_quantity)
            filled = total - abs(decimal(raw.get("left")))
            side = ("BUY" if native_quantity > ZERO else "SELL") if perp else {
                "buy": "BUY", "sell": "SELL",
            }.get(raw.get("side"))
            limit = decimal(raw.get("price"))
            if perp:
                reduce_only = raw.get("is_reduce_only")
        else:
            if raw.get("status") != "order":
                return None
            report = _record(raw.get("order"))
            status = _state(report.get("status"), {"open"}, _HL_TERMINAL)
            if status is None:
                return None
            order = _record(report.get("order"))
            symbol, identity, cid = order.get("coin"), order.get("oid"), order.get("cloid")
            total = decimal(order.get("origSz"))
            filled = total - decimal(order.get("sz"))
            side, limit = {"A": "SELL", "B": "BUY"}.get(order.get("side")), decimal(order.get("limitPx"))
            reduce_only = order.get("reduceOnly")
            observed_filled = report["status"] == "filled"

        confirmed_id = _identity(identity)
        if (symbol != market.symbol or cid != client_id(venue, persisted_client_id)
                or (venue_order_id is not None and confirmed_id != _identity(venue_order_id))):
            raise ValueError("fixture_order_scope_mismatch")
        if total <= ZERO or not ZERO <= filled <= total:
            raise ValueError("invalid_fixture_fill_quantity")
        if venue in {"aster", "hyperliquid"} and ((observed_filled and filled != total)
                                                  or (status == "WORKING" and filled == total)):
            raise ValueError("fixture_order_status_quantity_mismatch")
        if (total * depth.base_per_unit != decimal(intent.get("quantity")) or side != intent.get("side")
                or limit != decimal(intent.get("limit_price")) or reduce_only is not intent["reduce_only"]):
            raise ValueError("fixture_order_intent_mismatch")
        return OrderReport(persisted_client_id, status, filled * depth.base_per_unit, confirmed_id)


@dataclass(frozen=True)
class FundingFact:
    """Signed native currency ledger amount. No inferred FX or plan allocation."""

    reference: str
    amount: Decimal
    currency: str
    occurred_at: Decimal
    reported_rate: Decimal | None
    position_base: Decimal | None = None  # Signed quantity carried by a native settlement record.


def funding_fact_fixture(depth, response):
    if not isinstance(depth, PublicDepth) or depth.market.product != "PERP":
        raise ValueError("funding_needs_perpetual_scope")
    market, raw = depth.market, _record(response)
    venue, rate, position_base = market.venue, None, None
    if venue in {"binance", "aster"}:
        if raw.get("incomeType") != "FUNDING_FEE":
            return None
        symbol, reference, currency = raw.get("symbol"), raw.get("tranId"), raw.get("asset")
        amount, timestamp = decimal(raw.get("income")), decimal(raw.get("time")) / 1000
    elif venue == "bitget":
        kind = raw.get("type")
        if kind not in ("CONTRACT_MAIN_SETTLE_FEE_USER_IN", "CONTRACT_MAIN_SETTLE_FEE_USER_OUT"):
            return None
        if raw.get("category") != market.scope or raw.get("positionType") != "crossed":
            raise ValueError("fixture_funding_scope_mismatch")
        symbol, reference, currency = raw.get("symbol"), raw.get("id"), raw.get("coin")
        amount, timestamp = decimal(raw.get("amount")), decimal(raw.get("ts")) / 1000
        if amount and (amount > ZERO) != kind.endswith("_IN"):
            raise ValueError("fixture_funding_sign_mismatch")
    elif venue == "gate":
        if raw.get("type") != "fund":
            return None
        symbol, reference, currency = raw.get("contract"), raw.get("id"), "USDT"
        amount, timestamp = decimal(raw.get("change")), decimal(raw.get("time"))
    else:
        delta = _record(raw.get("delta"))
        if delta.get("type") != "funding":
            return None
        symbol, reference, currency = delta.get("coin"), raw.get("hash"), "USDC"
        amount, timestamp = decimal(delta.get("usdc")), decimal(raw.get("time")) / 1000
        rate = decimal(delta["fundingRate"]) if delta.get("fundingRate") is not None else None
        if delta.get("szi") is not None:
            with localcontext() as context:
                context.prec = CALC_PRECISION
                position_base = decimal(delta["szi"]) * depth.base_per_unit
    if symbol != market.symbol or currency != depth.settle:
        raise ValueError("fixture_funding_scope_mismatch")
    if (type(reference) not in (str, int) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(reference), flags=re.ASCII)
            or not Decimal("1000000000") <= timestamp < Decimal("100000000000")):
        raise ValueError("invalid_fixture_funding_identity")
    event_id = f"{market.venue}/{market.scope}/{market.symbol}/{timestamp.normalize():f}/{reference}"
    return FundingFact(event_id, amount, currency, timestamp, rate, position_base)


def _timestamp(value, scale):
    timestamp = decimal(value) / scale
    if not Decimal("1000000000") <= timestamp < Decimal("100000000000"):
        raise ValueError("invalid_fixture_fact_time")
    return timestamp


def _liquidity(value):
    return "MAKER" if value is True else "TAKER" if value is False else None


def _fee(amount, currency):
    if amount is None or not isinstance(currency, str) or not re.fullmatch(r"[A-Z0-9_]{1,20}", currency):
        return None, None
    return decimal(amount), currency


def _bitget_fee(rows):
    if not isinstance(rows, list) or not rows:
        return None, None
    fees = [_fee(row.get("fee"), row.get("feeCoin")) for row in map(_record, rows)]
    currencies = {currency for amount, currency in fees if amount is not None}
    if len(currencies) != 1 or any(amount is None for amount, _ in fees):
        return None, None
    return sum((amount for amount, _ in fees), ZERO), next(iter(currencies))


def fill_fact_fixture(depth, response, *, intent, report):
    """Convert a single reconciled fill into the existing engine fact contract."""
    if (not isinstance(depth, PublicDepth) or type(intent) is not dict or not isinstance(report, OrderReport)
            or report.venue_order_id is None or intent.get("id") != report.order_id or report.absence_confirmed):
        raise ValueError("fill_needs_confirmed_fixture_order")
    market, raw = depth.market, _record(response)
    venue, perp = market.venue, market.product == "PERP"
    with localcontext() as context:
        context.prec = CALC_PRECISION
        if venue in {"binance", "aster"}:
            symbol, order, trade = raw.get("symbol"), raw.get("orderId"), raw.get("id")
            quantity, price = decimal(raw.get("qty")), decimal(raw.get("price"))
            timestamp = _timestamp(raw.get("time"), 1000)
            if perp or venue == "aster":
                side, liquidity = raw.get("side"), _liquidity(raw.get("maker"))
            else:
                side = {True: "BUY", False: "SELL"}.get(raw.get("isBuyer"))
                liquidity = _liquidity(raw.get("isMaker"))
            # Aster PERP's execution report commission sign needs ledger reconciliation.
            fee, currency = _fee(raw.get("commission"), raw.get("commissionAsset")) if venue != "aster" or not perp \
                else (None, None)
        elif venue == "bitget":
            if raw.get("category") != market.scope or raw.get("clientOid") != client_id(venue, report.order_id):
                raise ValueError("fixture_fill_scope_mismatch")
            symbol, order, trade = raw.get("symbol"), raw.get("orderId"), raw.get("execId")
            quantity, price = decimal(raw.get("execQty")), decimal(raw.get("execPrice"))
            timestamp = _timestamp(raw.get("createdTime"), 1000)
            side = {"buy": "BUY", "sell": "SELL"}.get(raw.get("side"))
            liquidity = {"maker": "MAKER", "taker": "TAKER"}.get(raw.get("tradeScope"))
            fee, currency = _bitget_fee(raw.get("feeDetail"))
        elif venue == "gate":
            if raw.get("text") != client_id(venue, report.order_id):
                raise ValueError("fixture_fill_scope_mismatch")
            symbol, order, trade = raw.get("contract" if perp else "currency_pair"), raw.get("order_id"), raw.get("id")
            native = decimal(raw.get("size" if perp else "amount"))
            quantity, price = abs(native), decimal(raw.get("price"))
            if perp:
                side = "BUY" if native > ZERO else "SELL"
            else:
                side = {"buy": "BUY", "sell": "SELL"}.get(raw.get("side"))
            timestamp = _timestamp(raw["create_time_ms"], 1000) if raw.get("create_time_ms") is not None \
                else _timestamp(raw.get("create_time"), 1)
            liquidity = {"maker": "MAKER", "taker": "TAKER"}.get(raw.get("role"))
            fee, currency = _fee(raw.get("fee"), "USDT" if perp else raw.get("fee_currency"))
            if any(decimal(raw[key]) != ZERO for key in ("point_fee", "gt_fee", "rebated_fee") if raw.get(key) is not None):
                fee, currency = None, None  # Engine fill contract carries one fee currency.
        else:
            symbol, order, trade = raw.get("coin"), raw.get("oid"), raw.get("tid")
            quantity, price = decimal(raw.get("sz")), decimal(raw.get("px"))
            timestamp = _timestamp(raw.get("time"), 1000)
            side = {"B": "BUY", "A": "SELL"}.get(raw.get("side"))
            crossed = raw.get("crossed")
            liquidity = _liquidity(not crossed) if type(crossed) is bool else None
            fee, currency = _fee(raw.get("fee"), raw.get("feeToken"))
        quantity *= depth.base_per_unit
        if symbol != market.symbol or _identity(order) != report.venue_order_id or side != intent.get("side"):
            raise ValueError("fixture_fill_scope_mismatch")
        if not ZERO < quantity <= report.cumulative_qty or price <= ZERO:
            raise ValueError("invalid_fixture_fill_quantity")
        limit = decimal(intent.get("limit_price"))
        if (side == "BUY" and price > limit) or (side == "SELL" and price < limit):
            raise ValueError("fixture_fill_outside_limit")
        if type(trade) not in (str, int) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(trade), flags=re.ASCII):
            raise ValueError("invalid_fixture_trade_identity")
        result = dict(order_id=report.order_id, trade_id=str(trade), qty=format(quantity, "f"),
                      price=format(price, "f"), fee=None if fee is None else format(fee, "f"),
                      fee_currency=currency, liquidity=liquidity, time=float(timestamp))
        if venue == "hyperliquid" and raw.get("builderFee") is not None:
            result["reported_builder_fee"] = format(decimal(raw["builderFee"]), "f")
        return result



def decode_private_fills(depth, intent, response, report):
    """Prove cumulative volume with unique trade facts from the authorized order."""
    venue = depth.market.venue
    if venue == "bitget":
        envelope = _record(response)
        if envelope.get("code") != "00000":
            raise ValueError("private_fill_query_failed")
        response = _record(envelope.get("data")).get("list")
    if type(response) is not list:
        raise ValueError("private_fill_history_unavailable")
    facts = {}
    with localcontext() as context:
        context.prec = CALC_PRECISION
        for raw in map(_record, response):
            # Hyperliquid returns account-wide trades. Every other request is order-specific.
            if venue == "hyperliquid" and _identity(raw.get("oid")) != report.venue_order_id:
                continue
            fact = fill_fact_fixture(depth, raw, intent=intent, report=report)
            if venue == "hyperliquid" and decimal(fact.get("reported_builder_fee", ZERO)) != ZERO:
                raise ValueError("private_unexpected_builder_fee")
            if fact["trade_id"] in facts:
                raise ValueError("private_duplicate_trade_identity")
            facts[fact["trade_id"]] = fact
        if sum((decimal(fact["qty"]) for fact in facts.values()), ZERO) != report.cumulative_qty:
            raise ValueError("private_incomplete_fill_history")
    return tuple(sorted(facts.values(), key=lambda fact: (fact["time"], fact["trade_id"])))
