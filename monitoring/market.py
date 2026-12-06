"""Rank price observations and scenario funding independently."""
from collections import defaultdict
from itertools import combinations, product
from decimal import Decimal, localcontext
from threading import RLock

from .contracts import DAY, HOUR, MINUTE, SECOND, VENUES, decimal

FRESH_FOR = 3 * MINUTE
OI_FRESH_FOR = 15 * MINUTE
CLOCK_SKEW = 15 * SECOND
BASES = frozenset("""
BTC ETH SOL XRP DOGE ADA AVAX BNB DOT LINK LTC BCH UNI AAVE SUI HYPE ARB OP NEAR
TRX TON ATOM INJ TIA SEI WLD JUP PENDLE ONDO ZEC XLM ETC XMR ICP FIL LDO
APT RENDER TAO WIF ENA STRK CRV DYDX IMX PYTH ASTER
""".split())
SUPPORTED_QUOTES = {"USDT", "USDC", "USD"}
ZERO = Decimal(0)
ONE = Decimal(1)
BP = Decimal(10000)
READABLE = {"FRESH", "RECEIPT_ONLY"}
NATIVE_SETTLEMENT_SOURCES = {
    "native", "native_next_and_default_interval", "native_ticker_next_funding",
    "native_funding_next_update", "native_predictedFundings_hourly", "fixture_native",
}


def wire(value):
    return None if value is None else format(value, "f")


def key(row):
    return f'{row["venue"]}/{row["kind"]}/{row["symbol"]}'


def quality(point, now, failed=False, *, fresh_for=FRESH_FOR):
    if not point or decimal(point.get("value")) is None:
        return "MISSING"
    observed = point.get("observed_at")
    source = point.get("source_at")
    if type(observed) is not int or (source is not None and type(source) is not int):
        return "MISSING"
    if observed > now + CLOCK_SKEW or (source is not None and source > observed + CLOCK_SKEW):
        return "CLOCK_SKEW"
    if failed or now - observed > fresh_for or (source is not None and now - source > fresh_for):
        return "STALE"
    return "FRESH" if source is not None else "RECEIPT_ONLY"


def observation_expires_at(point):
    times = [point.get("observed_at"), point.get("source_at")]
    return min(at for at in times if type(at) is int) + FRESH_FOR + 1


def identity(row):
    base, quote, settle = row.get("base"), row.get("quote"), row.get("settle")
    if (base not in BASES or quote not in SUPPORTED_QUOTES or row.get("native_base") != base
            or row.get("variant") is True):
        return None, "UNMAPPED"
    if row["kind"] == "PERP":
        multiplier = decimal(row.get("contract_size"))
        if row.get("inverse") or not row.get("linear") or not multiplier or multiplier <= 0:
            return base, "UNSUPPORTED_CONTRACT"
        if settle not in SUPPORTED_QUOTES or (settle != quote and not row.get("quanto")):
            return base, "SETTLEMENT_MISMATCH"
    minimum = decimal(row.get("min_amount"))
    step = decimal(row.get("amount_step"))
    minimum_cost = decimal(row.get("min_cost"))
    if not any(number is not None and number > 0 for number in (minimum, step, minimum_cost)):
        return base, "MISSING_SIZE_RULES"
    return base, "VERIFIED_MAPPING"


def fx_quotes(rows, now, failed):
    quotes = {"USDT": {"rate": "1", "source": "USDT reference unit", "quality": "REFERENCE",
                       "source_at": None, "observed_at": None}}
    for row in rows:
        if (row["kind"] != "SPOT" or row.get("base") not in {"USDC", "USD"}
                or row.get("base") != row.get("native_base") or row.get("quote") != "USDT"
                or row.get("variant")):
            continue
        point = row["prices"].get("last")
        if quality(point, now, key(row) in failed) != "FRESH":
            continue
        value = decimal(point["value"])
        if value is None or value <= 0:
            continue
        old = quotes.get(row["base"])
        if not old or old["source_at"] < point["source_at"]:
            quotes[row["base"]] = {"rate": point["value"], "source": key(row),
                                  "quality": "EXCHANGE_TICKER", "source_at": point["source_at"],
                                  "observed_at": point["observed_at"]}
    return quotes


def funding_interval(point):
    period = point.get("interval_ms")
    if type(period) is int and MINUTE <= period <= 7 * DAY:
        return period
    return None


def funding_period(point):
    return funding_interval(point) if point.get("schedule_source") else None


def current_rate(point, now):
    if not point or point["quality"] not in READABLE:
        return None
    if point.get("kind") == "FORECAST":
        next_at = point.get("next_at")
        if type(next_at) is not int or next_at <= now:
            return None
    elif point.get("kind") != "INDICATIVE":
        return None
    return decimal(point["value"])


def annualized_funding(point, now):
    """Simple annualized funding rate as a signed decimal ratio."""
    period = funding_period(point)
    rate = current_rate(point, now)
    if not period or rate is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 36
        return wire(rate * (365 * DAY) / period)


def interest_snapshot(row, prices, now, failed):
    point = row.get("open_interest_point")
    if not point:
        return None
    state = quality(point, now, failed, fresh_for=OI_FRESH_FOR)
    mark = prices.get("mark", {})
    size = decimal(row.get("contract_size"))
    value = decimal(point["value"])
    notional = None
    if state in READABLE and row["quote"]:
        if point["unit"] == "contracts" and row["venue"] == "binance" and row["inverse"] and size:
            # COIN-M open interest is in contracts with a fixed quote-currency face value.
            notional = value * size
        elif mark.get("quality") in READABLE:
            mark_price = decimal(mark["value"])
            if point["unit"] == "base":
                notional = value * mark_price
            elif point["unit"] == "contracts" and row["venue"] == "gate" and row["linear"] and size:
                notional = value * size * mark_price
    return dict(point, quality=state, notional=wire(notional), notional_unit=row["quote"] if notional is not None else None)


def funding_window(row, now, fx, end):
    if row["kind"] == "SPOT":
        return {"points": [], "signed_rate": "0", "quality": "NOT_APPLICABLE"}
    point = row.get("funding")
    if not point:
        return {"points": None, "signed_rate": None, "quality": "MISSING"}
    state = point["quality"]
    next_at, period = point.get("next_at"), funding_period(point)
    if (state not in READABLE or point.get("kind") not in {"INDICATIVE", "FORECAST"}
            or type(next_at) is not int or next_at <= now or not period):
        return {"points": None, "signed_rate": None, "quality": "SCHEDULE_UNKNOWN" if state in READABLE else state}
    quote_fx, settle_fx = fx.get(row["quote"]), fx.get(row["settle"])
    if row["quote"] == row["settle"] and quote_fx is None:
        quote_fx = settle_fx = {"rate": "1", "quality": "SAME_QUOTE", "source": row["quote"]}
    if not quote_fx or not settle_fx:
        return {"points": None, "signed_rate": None, "quality": "FX_MISSING"}
    points = list(range(next_at, end + 1, period))
    factor = decimal(settle_fx["rate"]) / decimal(quote_fx["rate"])
    rate = decimal(point["value"]) * factor * len(points)
    return {"points": points, "signed_rate": wire(rate), "quality": state,
            "settlement_fx": settle_fx, "price_quote_fx": quote_fx}


def compare(long, short, now, fx, hours=24, *, basis_choice="auto"):
    pair = (long, short)
    combo = long["kind"] + "–" + short["kind"]
    eligible = all(x["mapping"] == "VERIFIED_MAPPING" for x in pair) and long["asset_id"] == short["asset_id"]
    candidates = ["last"] if combo == "SPOT–SPOT" else ["last", "mark"] if combo == "SPOT–PERP" else ["last", "mark", "index"]
    if basis_choice != "auto":
        candidates = [basis_choice]
    if basis_choice == "book":
        prices = [long.get("book", {}).get("ask"), short.get("book", {}).get("bid")]
        basis = "book" if all(p and p["quality"] in READABLE for p in prices) else None
    else:
        basis = next((name for name in candidates if all(
            x["prices"].get(name, {}).get("quality") in READABLE for x in pair)), None)
        prices = [x["prices"].get(basis) for x in pair]
    quotes = [fx.get(x["quote"]) for x in pair]
    if long["quote"] == short["quote"] and quotes[0] is None:
        quotes = [{"rate": "1", "quality": "SAME_QUOTE", "source": long["quote"]}] * 2
    with localcontext() as ctx:
        ctx.prec = 36
        spread = None
        normalized = [None, None]
        if eligible and basis and all(quotes):
            normalized = [decimal(point["value"]) * decimal(rate["rate"]) for point, rate in zip(prices, quotes)]
            if min(normalized) > 0:
                spread = (normalized[1] / normalized[0] - ONE) * BP
        end = now + hours * HOUR
        funding = [funding_window(row, now, fx, end) for row in pair]
        funding_bp = None
        if combo != "SPOT–SPOT" and eligible and all(row["signed_rate"] is not None for row in funding):
            funding_bp = (decimal(funding[1]["signed_rate"]) - decimal(funding[0]["signed_rate"])) * BP
        available = [row.get("volume_quote") for row in pair]
        volume = min((decimal(value) * decimal(quote["rate"]) for value, quote in zip(available, quotes)),
                     default=None) if all(quotes) and all(decimal(v) is not None for v in available) else None
    price_state = ("UNMAPPED_OR_UNSUPPORTED" if not eligible else "NO_COMMON_FRESH_PRICE" if not basis
                   else "FX_MISSING" if not all(quotes) else "PRICE_MISSING" if spread is None
                   else "RECEIPT_ONLY" if any(row["quality"] == "RECEIPT_ONLY" for row in prices) else "FRESH")
    if eligible and not basis:
        states = ({p["quality"] for p in prices if p} if basis_choice == "book" else
                  {point["quality"] for row in pair for point in row["prices"].values()})
        if "STALE" in states:
            price_state = "STALE"
        elif "CLOCK_SKEW" in states:
            price_state = "CLOCK_SKEW"
        elif basis_choice == "book":
            price_state = "BOOK_MISSING"
        elif all(any(p["quality"] in READABLE for p in row["prices"].values()) for row in pair):
            price_state = "BASIS_MISMATCH"
    funding_state = ("MISSING" if funding_bp is None else
                     "RECEIPT_ONLY" if any(row["quality"] == "RECEIPT_ONLY" for row in funding) else "FRESH")
    return {"id": long["id"] + ":" + short["id"], "asset_id": long["asset_id"], "base": long["base"],
            "combo": combo, "long": long["id"], "short": short["id"], "basis": basis,
            "price_state": price_state, "mapped": eligible, "spread_bp": wire(spread),
            "comparison_quote": "USDT" if all(rate and rate["quality"] != "SAME_QUOTE" for rate in quotes)
            else long["quote"] if spread is not None else None,
            "normalized_prices": [wire(value) for value in normalized], "fx": quotes,
            "funding_bp": wire(funding_bp), "funding_state": funding_state, "funding_from": now, "funding_to": end,
            "funding": funding, "volume_quote_min": wire(volume),
            "outlier": spread is not None and abs(spread) >= 1000}


def _period_leg(row, now, degraded):
    if row["kind"] == "SPOT":
        return None
    point = row.get("funding") or {}
    kind = point.get("kind")
    state = point.get("quality", "MISSING")
    expiry = observation_expires_at(point) if state in READABLE else None
    if point and degraded or expiry is not None and expiry <= now:
        state = "STALE"

    reported = point.get("next_at")
    settlement = "UNKNOWN"
    if type(reported) is int and reported > 0 and point.get("schedule_source") in NATIVE_SETTLEMENT_SOURCES:
        if reported <= now:
            settlement = "EXPIRED"
        elif state == "STALE":
            settlement = "STALE"
        elif state in READABLE and kind in {"FORECAST", "INDICATIVE"}:
            settlement = "KNOWN"
    next_at = reported if settlement == "KNOWN" else None
    rate = None
    if state in READABLE:
        if kind == "INDICATIVE":
            rate = point["value"]
        elif kind == "FORECAST" and next_at is not None:
            rate = point["value"]
            expiry = min(expiry, next_at)
        else:
            state = "STALE" if settlement == "EXPIRED" else "MISSING"
    return {"rate": rate, "kind": kind, "interval_ms": funding_interval(point), "next_at": next_at,
            "rate_quality": state, "settlement_state": settlement, "valid_until": expiry if rate is not None else None}


def with_single_period(pair, legs, now, *, degraded=False):
    """Project current observations while preserving the legacy comparison fields."""
    periods = [_period_leg(leg, now, degraded) for leg in legs]
    next_at = min((leg["next_at"] for leg in periods if leg and leg["next_at"] is not None), default=None)
    funding_bp = None
    if pair["mapped"] and all(leg and leg["interval_ms"] == 8 * HOUR and leg["rate"] is not None
                              and leg["next_at"] is not None for leg in periods):
        long_rate, short_rate = (decimal(leg["rate"]) for leg in periods)
        with localcontext() as ctx:
            ctx.prec = 36
            funding_bp = wire((short_rate - long_rate) * BP or ZERO)

    price_expiry = None
    if degraded:
        pair = dict(pair, spread_bp=None, price_state="STALE", funding_bp=None, funding_state="STALE")
    elif pair["spread_bp"] is not None:
        priced = [leg["prices"][pair["basis"]] for leg in legs]
        conversion = [quote for quote in pair["fx"] if quote["quality"] == "EXCHANGE_TICKER"]
        price_expiry = min(observation_expires_at(point) for point in priced + conversion)
        if price_expiry <= now:
            pair = dict(pair, spread_bp=None, price_state="STALE")
            price_expiry = None
    return dict(pair, single_period={"funding_bp": funding_bp, "next_at": next_at,
                                     "price_valid_until": price_expiry, "legs": periods})


class MarketBook:
    def __init__(self):
        self.lock = RLock()
        self.by_partition = {}
        self.coverage = {}
        self.last_full = None
        self.last_scan = None
        self.degraded = None

    def apply(self, batch, now, *, complete=True):
        with self.lock:
            self.last_scan = now
            for part in batch:
                venue, kind, state = part["venue"], part["kind"], part["status"]
                if venue not in VENUES or kind not in {"SPOT", "PERP"}:
                    raise ValueError("未知行情来源")
                partition = (venue, kind)
                old = self.coverage.get(partition, {})
                count = old.get("count")
                last_ok = old.get("last_ok")
                if state in {"OK", "INSUFFICIENT"}:
                    markets = {key(row): dict(row, id=key(row)) for row in part["markets"]
                               if row["venue"] == venue and row["kind"] == kind}
                    unhealthy = {s["scope"] for s in part.get("scopes", []) if s["status"] == "UNAVAILABLE"}
                    for market_id, old_row in self.by_partition.get(partition, {}).items():
                        if old_row.get("scope") in unhealthy and market_id not in markets:
                            markets[market_id] = dict(old_row, source_unavailable=True)
                    if markets or not count:
                        self.by_partition[partition] = markets
                        last_ok, count = now, len(markets)
                    else:
                        state = "UNAVAILABLE"
                self.coverage[partition] = {"venue": venue, "kind": kind, "status": state,
                                            "last_ok": last_ok, "count": count, "note": part.get("note"),
                                            "scopes": part.get("scopes", [])}
            if (complete and len(batch) == 2 * len(VENUES) and all(part["status"] in {"OK", "UNSUPPORTED"} and
                    all(s["status"] != "UNAVAILABLE" for s in part.get("scopes", [])) and
                    self.coverage[(part["venue"], part["kind"])]["status"] in {"OK", "UNSUPPORTED"} for part in batch)):
                self.last_full = now

    def set_degraded(self, reason):
        with self.lock:
            self.degraded = reason

    def perpetual_catalogue(self, venues):
        with self.lock:
            return [row for (venue, kind), markets in self.by_partition.items()
                    if kind == "PERP" and venue in venues for row in markets.values()]

    def watch_targets(self, market_ids):
        targets = {}
        with self.lock:
            for market_id in sorted(market_ids):
                partition = tuple(market_id.split("/", 2)[:2])
                row = self.by_partition.get(partition, {}).get(market_id)
                if row and row.get("scope"):
                    scope = "/".join((*partition, row["scope"]))
                    targets.setdefault(scope, []).append(row["symbol"])
        return targets

    def reference_markets(self, now, *, ids=(), contracts=()):
        """Look up exact instruments for a plan without recomputing the broad scan."""
        with self.lock:
            selected = {}
            for market_id in ids:
                partition = tuple(market_id.split("/", 2)[:2])
                row = self.by_partition.get(partition, {}).get(market_id)
                if row is not None:
                    selected[market_id] = (partition, row)
            for venue, kind, base, quote in contracts:
                partition = (venue, kind)
                for row in self.by_partition.get(partition, {}).values():
                    if (row["base"], row["quote"]) == (base, quote):
                        selected[row["id"]] = (partition, row)
            selected = [(row, self.coverage[partition]["status"] != "OK" or row.get("source_unavailable"))
                        for partition, row in selected.values()]
        result = {}
        for row, failed in selected:
            asset_id, mapping = identity(row)
            funding = row.get("funding")
            if funding:
                funding = dict(funding, quality=quality(funding, now, failed))
            result[row["id"]] = dict(row, asset_id=asset_id, mapping=mapping, funding=funding)
        return result

    def exchange_rates(self, now):
        with self.lock:
            references = [(part, row) for part, markets in self.by_partition.items() if part[1] == "SPOT"
                          for row in markets.values() if row["base"] in {"USDC", "USD"}]
            failed = {row["id"] for part, row in references
                      if self.coverage[part]["status"] != "OK" or row.get("source_unavailable")}
        return fx_quotes([row for _, row in references], now, failed)

    def snapshot(self, now):
        with self.lock:
            raw = [row for partition in self.by_partition.values() for row in partition.values()]
            failed = {market_id for part, markets in self.by_partition.items()
                      if self.coverage[part]["status"] != "OK" for market_id in markets}
            coverage = [dict(self.coverage.get((v, k), {"venue": v, "kind": k, "status": "UNKNOWN",
                                                        "last_ok": None, "count": None, "note": None}))
                        for v, k in product(VENUES, ("SPOT", "PERP"))]
            info = {"coverage": coverage, "last_full": self.last_full, "last_scan": self.last_scan,
                    "degraded": self.degraded, "market_count": len(raw)}
        failed.update(row["id"] for row in raw if row.get("source_unavailable"))
        fx = fx_quotes(raw, now, failed)
        markets = {}
        for original in raw:
            market_id = original["id"]
            asset_id, mapping = identity(original)
            stale = market_id in failed
            prices = {name: dict(point, quality=quality(point, now, stale))
                      for name, point in original["prices"].items()}
            funding = original.get("funding")
            if funding:
                funding = dict(funding, quality=quality(funding, now, stale))
                funding["annualized_rate"] = annualized_funding(funding, now)
            interest = interest_snapshot(original, prices, now, stale)
            book = {side: dict(point, quality=quality(point, now, stale))
                    for side, point in (original.get("book") or {}).items() if side in {"bid", "ask"} and point}
            bid, ask = (decimal(book.get(side, {}).get("value")) for side in ("bid", "ask"))
            if bid is None or ask is None or not 0 < bid <= ask:
                book = {}
            markets[market_id] = dict(original, asset_id=asset_id, mapping=mapping, prices=prices, book=book, funding=funding,
                                      open_interest_point=interest)
        for coverage_row in coverage:
            rows = self_group(markets, coverage_row["venue"], coverage_row["kind"])
            coverage_row["mapped"] = sum(r["mapping"] == "VERIFIED_MAPPING" for r in rows)
            coverage_row["funding_available"] = sum(r.get("funding") is not None for r in rows)
            coverage_row["open_interest_available"] = sum(
                (r.get("open_interest_point") or {}).get("quality") in READABLE for r in rows)
        return markets, fx, info


def self_group(markets, venue, kind):
    return [m for m in markets.values() if m["venue"] == venue and m["kind"] == kind]


def scan(markets, fx, now, hours=24):
    groups = defaultdict(lambda: ([], []))
    for row in markets.values():
        spot, perp = groups[row["asset_id"] or row["base"]]
        (spot if row["kind"] == "SPOT" else perp).append(row)
    for spots, perps in groups.values():
        for left, right in combinations(perps, 2):
            if left["venue"] != right["venue"]:
                yield compare(left, right, now, fx, hours)
                yield compare(right, left, now, fx, hours)
        for left, right in product(spots, perps):
            yield compare(left, right, now, fx, hours)


def spot_spreads(markets, fx, now):
    groups = defaultdict(list)
    for row in markets.values():
        if row["kind"] == "SPOT" and row["mapping"] == "VERIFIED_MAPPING":
            groups[row["asset_id"]].append(row)
    for spots in groups.values():
        for left, right in combinations(spots, 2):
            if left["venue"] == right["venue"]:
                continue
            pair = compare(left, right, now, fx)
            spread = decimal(pair["spread_bp"])
            if spread:
                yield pair if spread > ZERO else compare(right, left, now, fx)
