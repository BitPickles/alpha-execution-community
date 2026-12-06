"""Monitor-specific routes on the existing Dashboard server."""
from collections import defaultdict
from decimal import Decimal
import logging
from urllib.parse import unquote

from .contracts import HOUR, VENUES, Problem, choice, decimal, fields, identifier, integer
from .http_io import body_json, parameters, required_header
from .market import FRESH_FOR, READABLE, compare, current_rate, wire, with_single_period
from .monitors import get_legs


_LOG = logging.getLogger(__name__)
PREFIX = "/api/monitoring/v1/"
VIEWERS = {"owner", "mobile"}
MUTATIONS = {"edit", "pause", "resume", "copy", "delete"}
PERPETUAL_RANGES = {"period": "period_pct", "annual": "annual_pct", "oi": "oi_usdt"}
PERPETUAL_BOUNDS = tuple(f"{bound}_{unit}" for unit in PERPETUAL_RANGES.values() for bound in ("min", "max"))


def allowed(who, roles):
    if who.role not in roles:
        _LOG.warning("dashboard_monitor_permission_rejected")
        raise Problem("当前身份没有此接口权限", 403)


def query_int(args, key, fallback, minimum, maximum):
    value = args.get(key)
    if value is None:
        return fallback
    if not value.isascii() or not value.isdigit() or len(value) > 16:
        raise Problem("筛选数值无效", 400)
    return integer(int(value), minimum, maximum)


def query_decimal(args, key):
    value = args.get(key)
    result = decimal(value)
    if value not in (None, "") and result is None:
        raise Problem("筛选阈值无效", 400)
    return result


def single_period_requested(args):
    return "funding_view" in args and choice(args["funding_view"], {"single_period"}) == "single_period"


def single_period_quality(row):
    qualities = {leg["rate_quality"] for leg in row["single_period"]["legs"] if leg is not None}
    return next((state for state in ("CLOCK_SKEW", "STALE", "MISSING", "RECEIPT_ONLY", "FRESH")
                 if state in qualities), row["price_state"])


def single_period_order(row, sort):
    if sort == "settlement":
        value = row["single_period"]["next_at"]
    else:
        value = decimal(row["spread_bp"] if sort == "price" else row["single_period"]["funding_bp"])
        if value is not None:
            value = value.copy_negate()
    return value is None, value or 0, row["id"]


def opportunity_legs(legs, degraded):
    if not degraded:
        return legs
    return [dict(leg, prices={name: dict(point, quality="STALE") for name, point in leg["prices"].items()},
                 funding=dict(leg["funding"], quality="STALE", annualized_rate=None) if leg.get("funding") else None)
            for leg in legs]


def opportunity_rows(runtime, args):
    single_period = single_period_requested(args)
    extra = ("funding_view", "min_period_bp") if single_period else ()
    fields(args, (), ("view", "q", "venue", "combo", "min_bp", "min_funding_bp", "settles_hours",
                      "min_volume", "quality", "mapped", "sort", "offset", "limit") + extra)
    view = choice(args.get("view", "funding"), {"funding", "spot"})
    spot = view == "spot"
    venue = choice(args["venue"], VENUES) if args.get("venue") else None
    combo = choice(args["combo"], {"PERP–PERP", "SPOT–PERP", "SPOT–SPOT"}) if args.get("combo") else None
    sort = None
    if single_period:
        sort = choice(args.get("sort", "price" if spot else "settlement"), {"settlement", "price", "funding"})
    elif "sort" in args:
        choice(args["sort"], {"price", "abs_price", "funding", "both"})
    mapped = choice(args.get("mapped", "any"), {"yes", "no", "any"})
    quality = args.get("quality")
    if quality:
        qualities = {"FRESH", "RECEIPT_ONLY", "STALE", "FX_MISSING", "BASIS_MISMATCH",
                     "UNMAPPED_OR_UNSUPPORTED", "NO_COMMON_FRESH_PRICE", "CLOCK_SKEW"}
        choice(quality, qualities | {"MISSING"} if single_period else qualities)
    now = runtime.clock()
    settle_hours = query_int(args, "settles_hours", None, 1, 168) if not spot else None
    limit = query_int(args, "limit", 50, 1, 100)
    offset = query_int(args, "offset", 0, 0, 1_000_000)
    metric = "spread_bp" if spot else "funding_bp"
    quality_key = "price_state" if spot else "funding_state"
    minimum = query_decimal(args, "min_bp" if spot else "min_period_bp" if single_period else "min_funding_bp")
    spread_minimum = query_decimal(args, "min_bp") if single_period and not spot else None
    volume = query_decimal(args, "min_volume")
    search = args.get("q", "").casefold().strip()
    if single_period:
        ranked, markets, meta = runtime.single_period_ranks(now)
    else:
        ranked, meta = runtime.ranks(now)
        markets, _, coverage = runtime.opportunity_snapshot(now)
        meta = dict(coverage, **meta)
    degraded = bool(meta.get("degraded"))
    matches = []
    for row in ranked:
        if (row["combo"] == "SPOT–SPOT") != spot:
            continue
        if (combo and combo != row["combo"] or venue and not any(row[k].split("/")[0] == venue for k in ("long", "short"))
                or search and not any(search in row[k].casefold() for k in ("base", "long", "short"))
                or mapped != "any" and row["mapped"] != (mapped == "yes")):
            continue
        liquidity = decimal(row["volume_quote_min"])
        if volume is not None and (liquidity is None or liquidity < volume):
            continue
        legs = [markets.get(row[k]) for k in ("long", "short")]
        if not all(legs):
            continue
        if single_period:
            row = with_single_period(row, legs, now, degraded=degraded)
            period = row["single_period"]
            spread = decimal(row["spread_bp"])
            if spread_minimum is not None and (spread is None or spread < spread_minimum):
                continue
            value = spread if spot else decimal(period["funding_bp"])
            state = single_period_quality(row)
            next_times = [period["next_at"]]
            order = single_period_order(row, sort)
        else:
            value = decimal(row[metric])
            state = row[quality_key]
            next_times = [leg["funding"].get("next_at") for leg in legs
                          if settle_hours and leg.get("funding") and leg["funding"]["quality"] in READABLE]
            order = (value is not None, value or 0, state == "FRESH")
        if (quality and state != quality or minimum is not None and (value is None or value < minimum)
                or settle_hours and not any(at and now < at <= now + settle_hours * HOUR for at in next_times)):
            continue
        matches.append((order, row, legs))
    matches.sort(key=lambda item: item[0], reverse=not single_period)
    result = {"rows": [dict(row, legs=opportunity_legs(legs, degraded)) for _, row, legs in matches[offset:offset + limit]],
              "total": len(matches), "offset": offset, "limit": limit, "view": view,
              "meta": meta, "at": now, "source_mode": runtime.mode}
    if single_period:
        result.update(funding_view="single_period", sort=sort)
    else:
        result["horizon_hours"] = 24
    return result

def perpetual_venues(args):
    if "venues" not in args:
        return {choice(args["venue"], VENUES)} if args.get("venue") else set(VENUES)
    if args.get("venue"):
        raise Problem("请使用单个交易所或交易所列表", 400)
    return {choice(venue, VENUES) for venue in args["venues"].split(",")} if args["venues"] else set()


def perpetual_terms(market):
    return (term for field in ("native_base", "base", "symbol", "unified_symbol") if (term := market.get(field)))


def perpetual_suggestions(runtime, args):
    fields(args, (), ("q", "venues", "venue"))
    venues = perpetual_venues(args)
    search = args.get("q", "").strip().casefold()
    ranked = {}
    if search:
        for market in runtime.book.perpetual_catalogue(venues):
            for i, term in enumerate(perpetual_terms(market)):
                key = term.casefold()
                if search not in key:
                    continue
                order = (key != search, not key.startswith(search), i, len(key), key)
                if key not in ranked or order < ranked[key][0]:
                    ranked[key] = (order, term)
    return {"suggestions": [term for _, term in sorted(ranked.values())[:12]]}


def perpetual_rows(runtime, args):
    fields(args, (), ("q", "match", "venue", "venues", "hedge", "sort", "offset", "limit", *PERPETUAL_BOUNDS))
    venues = perpetual_venues(args)
    hedge = choice(args.get("hedge", "any"), {"any", "present", "absent", "unknown", "unmatched"})
    sort = choice(args.get("sort", "annual_desc"),
                  {"market", "annual_desc", "annual_asc", "period_desc", "period_asc", "oi_desc", "oi_asc"})
    exact = choice(args.get("match", "contains"), {"contains", "exact"}) == "exact"
    sort_metric, _, direction = sort.partition("_")
    ranges = {}
    for metric, unit in PERPETUAL_RANGES.items():
        minimum, maximum = (query_decimal(args, f"{bound}_{unit}") for bound in ("min", "max"))
        if minimum is not None and maximum is not None and minimum > maximum:
            raise Problem("筛选下限不能高于上限", 400)
        if metric == "oi" and any(value is not None and value < 0 for value in (minimum, maximum)):
            raise Problem("OI 筛选金额不能为负数", 400)
        if minimum is not None or maximum is not None:
            ranges[metric] = minimum, maximum
    limit = query_int(args, "limit", 50, 1, 100)
    offset = query_int(args, "offset", 0, 0, 1_000_000)
    search = args.get("q", "").casefold().strip()
    now = runtime.clock()
    markets, fx, meta = runtime.book.snapshot(now)
    spot = defaultdict(list)
    for market in markets.values():
        if market["kind"] == "SPOT":
            spot[market["venue"], market["base"]].append(market)
    catalogues = {row["venue"]: row for row in meta["coverage"] if row["kind"] == "SPOT"}
    matches = []
    for market in markets.values():
        if market["kind"] != "PERP" or market["venue"] not in venues:
            continue
        terms = (term.casefold() for term in perpetual_terms(market))
        if search and not (search in terms if exact else any(search in term for term in terms)):
            continue
        point = market["funding"]
        period = current_rate(point, now)
        annual = decimal((point or {}).get("annualized_rate"))
        interest = market.get("open_interest_point") or {}
        notional = decimal(interest.get("notional"))
        interest_fx = fx.get(interest.get("notional_unit"))
        oi = notional * Decimal(interest_fx["rate"]) if notional is not None and interest_fx else None
        metrics = {"period": period * 100 if period is not None else None,
                   "annual": annual * 100 if annual is not None else None, "oi": oi}
        if any((value := metrics[key]) is None or (low is not None and value < low)
               or (high is not None and value > high) for key, (low, high) in ranges.items()):
            continue
        same_base = spot[market["venue"], market["base"]]
        native_base = market.get("native_base")
        # Within a venue the native base from contract metadata can establish a spot listing
        # even when the asset has no mapping for cross-venue price comparison.
        known_base = bool(native_base) and market.get("variant") is False
        matched = sorted((row for row in same_base if known_base and row.get("variant") is False
                          and row.get("native_base") == native_base), key=lambda row: row["symbol"])
        catalogue = catalogues[market["venue"]]
        complete = (catalogue["status"] == "OK" and catalogue["last_ok"] is not None
                    and now - catalogue["last_ok"] <= FRESH_FOR
                    and all(s["status"] in {"OK", "UNSUPPORTED"} for s in catalogue.get("scopes", [])))
        if not known_base:
            state, reason = "unknown", "asset_unverified"
        elif not complete:
            state, reason = "unknown", "catalogue_unverified"
        elif matched:
            state, reason = "present", None
        elif same_base:
            state, reason = "unknown", "spot_unverified"
        else:
            state, reason = "absent", None
        if hedge in {"any", state} or (hedge == "unmatched" and state != "present"):
            value = metrics.get(sort_metric)
            order = (value is None, -(value or 0) if direction == "desc" else (value or 0),
                     market["base"], market["venue"], market["symbol"])
            row = dict(market, open_interest_usdt=wire(oi),
                       open_interest_fx=interest_fx if oi is not None and interest.get("notional_unit") != "USDT" else None,
                       same_venue_spot={
                           "status": state, "reason": reason, "count": len(matched),
                           "markets": [{"symbol": row["symbol"], "quote": row["quote"]} for row in matched[:5]],
                       })
            matches.append((order, row))
    matches.sort(key=lambda item: item[0])
    return {"rows": [row for _, row in matches[offset:offset + limit]], "total": len(matches),
            "offset": offset, "limit": limit, "meta": meta, "at": now}


def dispatch(handler, runtime, target, *, access=None, principal=None):
    path = target.path[len(PREFIX):]
    method = handler.command
    # Consume a bounded POST before returning a permission error. Closing a Windows
    # socket with unread bytes can abort the connection before its 401/403 arrives.
    posted = body_json(handler) if method == "POST" else None
    if method == "GET" and path == "info" and not target.query:
        return {"enabled": runtime is not None, "schema_version": 1, "mode": runtime.mode if runtime else None}
    if not runtime:
        raise Problem("监控服务当前未启动", 503)
    if method == "GET" and path in {"health/monitoring", "health/notifications"} and not target.query:
        return runtime.local_health(path.split("/")[-1])
    who = principal
    if who is None:
        who = (access.authorize(handler, runtime.auth).principal if access is not None
               else runtime.auth.authenticate(handler.headers))
    args = parameters(target)
    parts = path.split("/")
    now = runtime.clock()
    if method == "GET":
        if path == "session" and not args:
            return {"id": who.id, "role": who.role, "mode": runtime.mode}
        if path == "markets":
            allowed(who, VIEWERS | {"agent"})
            fields(args, (), ("q", "venue", "kind", "limit"))
            markets, _, meta = runtime.book.snapshot(now)
            venue = choice(args["venue"], VENUES) if args.get("venue") else None
            kind = choice(args["kind"], {"SPOT", "PERP"}) if args.get("kind") else None
            q = args.get("q", "").casefold()
            matches = [m for m in markets.values() if (not venue or m["venue"] == venue)
                       and (not kind or m["kind"] == kind) and (not q or q in m["id"].casefold() or q in m["base"].casefold())]
            matches.sort(key=lambda m: (m["mapping"] != "VERIFIED_MAPPING", m["base"], m["venue"], m["kind"]))
            return {"rows": matches[:query_int(args, "limit", 50, 1, 200)], "total": len(matches), "meta": meta}
        if path == "opportunities":
            allowed(who, VIEWERS)
            return opportunity_rows(runtime, args)
        if path == "perpetuals":
            allowed(who, VIEWERS)
            return perpetual_rows(runtime, args)
        if path == "perpetuals/suggestions":
            allowed(who, VIEWERS)
            return perpetual_suggestions(runtime, args)
        if path == "opportunity":
            allowed(who, VIEWERS)
            fields(args, ("long", "short"), ("history", "funding_view"))
            markets, fx, meta = runtime.opportunity_snapshot(now)
            long_id, short_id = identifier(args["long"]), identifier(args["short"])
            right = markets.get(short_id)
            if right and right["kind"] == "SPOT":
                left = markets.get(long_id)
                if not left or left["kind"] != "SPOT" or left["venue"] == right["venue"]:
                    raise Problem("现货价差需要两家交易所的现货", 409)
            else:
                left, right = get_legs(markets, long_id, short_id)
            legs = opportunity_legs([left, right], bool(meta["degraded"]))
            view = compare(*legs, now, fx)
            period = choice(args.get("history", "fast"), {"fast", "hour", "week"})
            history = runtime.history.read([left["id"], right["id"]], slow=period != "fast",
                                           limit=168 if period == "week" else 24, now=now)
            result = {"pair": view, "legs": legs, "history": history, "meta": meta}
            if single_period_requested(args):
                result.update(pair=with_single_period(view, legs, now, degraded=bool(meta["degraded"])),
                              at=now, funding_view="single_period")
            return result
        if path == "monitors" and not args:
            allowed(who, VIEWERS | {"agent"})
            return {"rows": runtime.monitors.list(who), "at": now}
        if parts[0] == "monitors" and len(parts) == 2:
            allowed(who, VIEWERS | {"agent"})
            fields(args, (), ("history",))
            period = choice(args.get("history", "fast"), {"fast", "hour"})
            return runtime.monitors.detail(who, identifier(unquote(parts[1])), slow=period == "hour")
        if path == "summary" and not args:
            allowed(who, VIEWERS)
            market, health = runtime.snapshot_info()
            return runtime.reports.summary(market, health, now)
        if path == "incidents" and not args:
            allowed(who, VIEWERS)
            return {"rows": runtime.incidents.list(), "at": now,
                    "opportunity_notifications": runtime.monitors.notifications()}
        if parts[0] == "incidents" and len(parts) == 2 and (not args or args == {"view":"owner"}):
            allowed(who, VIEWERS)
            if args:
                return runtime.incidents.owner_view(identifier(unquote(parts[1])))
            return runtime.incidents.detail(identifier(unquote(parts[1])))
        if path == "quant/candidates":
            allowed(who, {"quant"})
            fields(args, (), ("after_at", "after_id", "limit"))
            after = (query_int(args, "after_at", 0, 0, 9_007_199_254_740_991),
                     identifier(args["after_id"]) if args.get("after_id") else "")
            with runtime.database.connect(read=True) as db:
                return {"schema_version": 1, "rows": runtime.monitors.candidates(
                    db, after=after, limit=query_int(args, "limit", 50, 1, 100))}
    elif method == "POST" and not args:
        if path == "quant/events":
            allowed(who, {"quant"})
            if not runtime.authority:
                raise Problem("量化事件输入尚未配置", 503)
            return runtime.incidents.ingest(posted, who.id)
        if path == "monitors":
            allowed(who, {"owner", "agent"})
            return runtime.monitors.change(who, "create", None, posted, required_header(handler, "Idempotency-Key"))
        if path == "monitors/watch-pair":
            allowed(who, {"owner", "agent"})
            return runtime.monitors.change(who, "watch-pair", None, posted, required_header(handler, "Idempotency-Key"))
        if len(parts) == 3 and parts[0] == "monitors" and parts[2] in MUTATIONS:
            allowed(who, {"owner", "agent"})
            return runtime.monitors.change(who, parts[2], identifier(unquote(parts[1])), posted,
                                           required_header(handler, "Idempotency-Key"))
        if path == "candidates":
            allowed(who, {"owner"})
            return runtime.monitors.submit(who, posted, required_header(handler, "Idempotency-Key"))
        if len(parts) == 3 and parts[0] == "incidents" and parts[2] == "ack":
            allowed(who, VIEWERS)
            data = fields(posted, ("revision",))
            return runtime.incidents.ack(who, identifier(unquote(parts[1])), integer(data["revision"], 1),
                                         required_header(handler, "Idempotency-Key"))
    raise Problem("此路径不提供该操作", 404)
