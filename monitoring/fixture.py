"""Deterministic local observations with deliberately different settlement schedules."""
from .contracts import HOUR, MINUTE, VENUES

PRICES = {
    "binance": ("67000", "67200", "0.0002", 8),
    "bitget": ("66820", "67500", "0.0001", 4),
    "gate": ("67100", "67180", "-0.0001", 4),
    "hyperliquid": ("67140", "67300", "0.00005", 1),
    "aster": ("67200", "67000", "0.00024", 8),
}


def quotes(now):
    result = []
    for venue in VENUES:
        spot, perp, rate, interval = PRICES[venue]
        for kind in ("SPOT", "PERP"):
            symbol = "BTCUSDT" if venue != "gate" else "BTC_USDT"
            price = spot if kind == "SPOT" else perp
            source = f"fixture:{venue}"
            point = {"value": price, "source_at": now - 1000, "observed_at": now, "source": source}
            next_at = (now // (interval * HOUR) + 1) * interval * HOUR
            interest = dict(point, value="1700", unit="base") if kind == "PERP" else None
            market = {"venue": venue, "kind": kind, "symbol": symbol, "base": "BTC", "native_base": "BTC",
                      "quote": "USDT", "settle": "USDT" if kind == "PERP" else None, "variant": False,
                      "linear": kind == "PERP", "inverse": False, "contract_size": "1" if kind == "PERP" else None,
                      "min_amount": "0.001", "amount_step": "0.001", "min_cost": "5", "volume_quote": "12345678",
                      "open_interest": interest["value"] if interest else None, "open_interest_unit": "base" if interest else None,
                      "open_interest_point": interest, "prices": {"last": point, "mark": dict(point)} if kind == "PERP" else {"last": point},
                      "book": {"bid": dict(point, value=str(int(price) - 1)),
                               "ask": dict(point, value=str(int(price) + 1))},
                      "funding": dict(point, value=rate, kind="INDICATIVE", next_at=next_at,
                                      interval_ms=interval * HOUR, schedule_source="fixture_native",
                                      cap=None, floor=None, last_settled_rate=None,
                                      sign_convention="positive_long_pays_short") if kind == "PERP" else None}
            result.append({"venue": venue, "kind": kind, "status": "OK", "markets": [market], "note": "模拟行情"})
    return result


def event(kind, payload, now, suffix=None):
    return {"schema_version": 1, "kind": kind, "event_id": f"fixture-{kind}-{now}-{suffix or '1'}",
            "observed_at": now, "payload": payload}


def exposure(now, amount="220", *, phase="OPEN", protection="ACTIVE", incident_id="platform-exposure",
             quality="VERIFIED", change_id=None):
    data = {"incident_id": incident_id, "type": "EXPOSURE", "phase": phase, "protection": protection,
            "quality": quality, "amount_usdt": amount, "scope": "PLATFORM", "strategy_count": 2,
            "evidence": "fixture-risk-book-130-plus-90" if amount == "220" else "fixture-risk-book",
            "intervention": phase != "RECOVERED" and (amount is None or float(amount) > 200)}
    if phase == "RECOVERED":
        data["evidence"] = "fixture-reconciled"
    if change_id:
        data["change_id"] = change_id
    return event("incident", data, now, incident_id)


def platform(now):
    return event("platform", {"mode": "LIVE DISABLED", "execution_verified": False, "write_enabled": False,
                             "reason": "fixture-live-locked", "evidence": "fixture-platform",
                             "strategies": [{"id": "fixture-01", "mode": "READONLY", "reason": "fixture-only"}]},
                 now - MINUTE)
