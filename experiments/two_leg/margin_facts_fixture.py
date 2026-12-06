"""Fixture projections of private account facts with explicit unknowns."""

from decimal import Decimal

from .market import ZERO, decimal
from .venue_capabilities import venue_catalog


_VENUES = frozenset(item["venue"] for item in venue_catalog())


def _value(record, field):
    value = record.get(field)
    return decimal(value) if value is not None and value != "" else None


def _count(count):
    if count is not None and (type(count) is not int or count < 0):
        raise ValueError("invalid_fixture_account_count")
    return count


def _locked_assets(rows, currency_field, amount_field):
    if type(rows) is not list:
        return None
    result = {}
    for row in rows:
        if type(row) is not dict or type(row.get(currency_field)) is not str:
            raise ValueError("invalid_fixture_account_asset")
        coin = row[currency_field]
        if coin in result:
            raise ValueError("duplicate_fixture_account_asset")
        amount = _value(row, amount_field)
        if amount is not None and amount < ZERO:
            raise ValueError("invalid_fixture_account_asset")
        result[coin] = amount
    return result


def _margin_ratio(maintenance, balance):
    if maintenance is None or maintenance < ZERO or balance is None or balance <= ZERO:
        return None
    return maintenance / balance


def _binance_aster_cross(raw):
    balance = _value(raw, "totalMarginBalance")
    maintenance = _value(raw, "totalMaintMargin")
    return dict(currency="USDT", equity=balance, available_margin=_value(raw, "availableBalance"),
                reserved_margin=_value(raw, "totalOpenOrderInitialMargin"), maintenance=maintenance,
                unrealized_pnl=_value(raw, "totalUnrealizedProfit"),
                risk_ratio=_margin_ratio(maintenance, balance),
                blocked=not raw["canTrade"] if type(raw.get("canTrade")) is bool else None)


def _bitget_uta(raw):
    if raw.get("code") != "00000" or type(raw.get("data")) is not dict:
        return {}
    data = raw["data"]
    eligible = _value(data, "effEquity")
    maintenance = _value(data, "mmr")
    return dict(currency="USD", equity=_value(data, "accountEquity"), eligible_margin=eligible,
                native_margin_ratio=_value(data, "mgnRatio"), maintenance=maintenance,
                unrealized_pnl=_value(data, "unrealisedPnl"),
                risk_ratio=_margin_ratio(maintenance, eligible),
                locked_assets=_locked_assets(data.get("assets"), "coin", "locked"))


def _gate_unified(raw, mode):
    balances = raw.get("balances")
    if type(balances) is dict and any(type(row) is not dict for row in balances.values()):
        raise ValueError("invalid_fixture_account_asset")
    locked = _locked_assets(
        [{**row, "coin": coin} for coin, row in balances.items()]
        if type(balances) is dict else None, "coin", "freeze",
    )
    equity = _value(raw, "unified_account_total_equity")
    if mode == "single_currency":
        usdt = balances.get("USDT", {}) if type(balances) is dict else {}
        maintenance = _value(usdt, "mm")
        available = _value(usdt, "available_margin")
        ratio = _margin_ratio(maintenance, _value(usdt, "margin_balance"))
        currency = "USDT"
    else:
        maintenance = _value(raw, "total_maintenance_margin")
        available = _value(raw, "total_available_margin")
        ratio = _margin_ratio(maintenance, _value(raw, "total_margin_balance"))
        currency = "USD"
    return dict(currency=currency, equity=equity, equity_currency="USD", available_margin=available,
                maintenance=maintenance, risk_ratio=ratio, locked_assets=locked,
                blocked=raw["locked"] if type(raw.get("locked")) is bool else None)


def _hyperliquid_cross(raw):
    summary = raw.get("crossMarginSummary")
    if type(summary) is not dict:
        return {}
    equity = _value(summary, "accountValue")
    maintenance = _value(raw, "crossMaintenanceMarginUsed")
    return dict(currency="USDC", equity=equity, maintenance=maintenance,
                risk_ratio=_margin_ratio(maintenance, equity), withdrawable=_value(raw, "withdrawable"))


def _projection(venue, mode, raw):
    if venue in {"binance", "aster"} and mode == "cross_usdt":
        return _binance_aster_cross(raw)
    if venue == "bitget" and mode == "uta_cross":
        return _bitget_uta(raw)
    if venue == "gate" and mode in {"single_currency", "multi_currency", "portfolio"} and raw.get("mode") == mode:
        return _gate_unified(raw, mode)
    if venue == "hyperliquid" and mode == "standard_cross":
        return _hyperliquid_cross(raw)
    if venue == "hyperliquid" and mode == "unified":
        return dict(locked_assets=_locked_assets(raw.get("balances"), "coin", "hold"))
    return {}


def _health(facts, fresh, counts):
    if not fresh or facts["currency"] is None:
        return "UNKNOWN"
    ratio = facts["risk_ratio"]
    if facts["blocked"] or (ratio is not None and ratio >= Decimal("1")):
        return "HIGH"
    available = facts["available_margin"]
    if (ratio is not None and ratio >= Decimal("0.5")) or (available is not None and available <= ZERO):
        return "CAUTION"
    required = (facts["equity"], available, facts["reserved_margin"], ratio, facts["blocked"], *counts)
    return "UNKNOWN" if any(value is None for value in required) else "NORMAL"


def margin_health_fixture(venue, mode, raw, *, observed_at, now, connection_ok,
                          position_count=None, open_order_count=None):
    """Project account facts for a fixture. Positions/order counts require separate complete reads."""
    if venue not in _VENUES or type(raw) is not dict:
        raise ValueError("invalid_fixture_account_scope")
    timestamp = decimal(observed_at) if observed_at is not None else None
    fresh = connection_ok is True and timestamp is not None and ZERO <= decimal(now) - timestamp <= 5
    counts = (_count(position_count), _count(open_order_count))
    facts = dict(
        currency=None, equity_currency=None, equity=None, available_margin=None, eligible_margin=None,
        reserved_margin=None, maintenance=None, risk_ratio=None, native_margin_ratio=None,
        withdrawable=None, locked_assets=None, blocked=None, unrealized_pnl=None,
    )
    facts.update(_projection(venue, mode, raw))
    facts["equity_currency"] = facts["equity_currency"] or facts["currency"]
    status = _health(facts, fresh, counts)
    display = {key: format(value, "f") if isinstance(value, Decimal) else value for key, value in facts.items()}
    if facts["locked_assets"] is not None:
        display["locked_assets"] = {coin: None if value is None else format(value, "f")
                                    for coin, value in facts["locked_assets"].items()}
    return {
        **display, "venue": venue, "mode": mode, "source": "FIXTURE", "health": status,
        "connection_ok": connection_ok if type(connection_ok) is bool else None, "fresh": fresh,
        "observed_at": None if timestamp is None else float(timestamp),
        "position_count": counts[0], "open_order_count": counts[1],
    }
