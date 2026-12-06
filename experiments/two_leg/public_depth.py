"""Selected public books for preview, isolated from order and account transports."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
import json
import os
from pathlib import Path
import re
from shutil import which
import subprocess
from time import time

from .market import Book, CALC_PRECISION, ONE, ZERO, decimal
from .venue_capabilities import validate_market


_DEPTH_READER = Path(__file__).resolve().parents[2] / "monitoring" / "feed" / "market-depth.mjs"
_MAX_AGE = Decimal(5)


def _text(value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value, flags=re.ASCII):
        raise ValueError("invalid_public_market_identity")
    return value


def _positive(value):
    result = decimal(value)
    if result <= ZERO:
        raise ValueError("invalid_public_instrument_limits")
    return result


def _optional(value):
    return _positive(value) if value is not None else None


def _timestamp_ms(value):
    if type(value) is not int or not 10**12 <= value < 10**14:
        raise ValueError("invalid_public_depth_time")
    return Decimal(value) / 1000


@dataclass(frozen=True)
class MarketSelection:
    venue: str
    product: str
    scope: str
    symbol: str

    def __post_init__(self):
        validate_market(self.venue, self.product, self.scope)
        pattern = {
            "gate": r"[A-Z0-9]{1,20}_[A-Z0-9]{1,12}",
            "hyperliquid": r"@[0-9]{1,9}|PURR/USDC" if self.product == "SPOT" else r"[A-Z0-9]{2,36}",
        }.get(self.venue, r"[A-Z0-9]{2,36}")
        _text(self.symbol, pattern)

    def public(self):
        return {"venue": self.venue, "product": self.product, "scope": self.scope, "symbol": self.symbol}


def selection_from_market(row):
    """Bind a stage-two catalogue row to an exact supported public depth endpoint."""
    if type(row) is not dict or row.get("variant") is True or row.get("source_unavailable") is True:
        raise ValueError("unsupported_market_scope")
    venue, product, scope = row.get("venue"), row.get("kind"), row.get("scope")
    if product == "PERP" and (row.get("linear") is not True or row.get("inverse") is True):
        raise ValueError("unsupported_market_scope")
    symbol = row.get("native_base") if venue == "hyperliquid" and product == "PERP" else row.get("symbol")
    return MarketSelection(venue, product, scope, symbol)


@dataclass(frozen=True)
class FxQuote:
    """One explicitly sourced quote-to-USDT rate at the same decision time."""

    currency: str
    rate: Decimal
    observed_at: Decimal
    source: str
    source_at: Decimal | None = None

    def checked_rate(self, currency, now):
        if (self.currency != currency or not isinstance(self.source, str) or not self.source.strip()
                or not ZERO <= now - decimal(self.observed_at) <= _MAX_AGE
                or (self.source_at is not None and not ZERO <= now - decimal(self.source_at) <= _MAX_AGE)):
            raise ValueError("missing_or_stale_fx")
        return _positive(self.rate)


@dataclass(frozen=True)
class PublicDepth:
    market: MarketSelection
    base: str
    quote_currency: str
    settle: str | None
    received_at: Decimal
    source_at: Decimal | None
    native_step: Decimal
    base_per_unit: Decimal
    tick: Decimal
    min_qty: Decimal
    min_notional: Decimal | None
    min_notional_currency: str
    max_qty: Decimal | None
    max_notional: Decimal | None
    min_price: Decimal | None
    max_price: Decimal | None
    bids: tuple
    asks: tuple
    asset_index: int | None

    def _book(self, now, rate, fx_at, minimum):
        book = Book(
            bids=self.bids, asks=self.asks, observed_at=self.source_at or self.received_at,
            step=self.native_step * self.base_per_unit, tick=self.tick, min_qty=self.min_qty,
            min_notional=minimum, fx=rate, fx_at=fx_at, max_qty=self.max_qty,
            max_notional=self.max_notional, min_price=self.min_price, max_price=self.max_price,
        )
        if not ZERO <= now - self.received_at <= _MAX_AGE:
            raise ValueError("stale_or_future_public_depth")
        book.validate(now)
        return book

    def preview_book(self, *, now, fx=None, minimum_fx=None, strict_minimum=False):
        """Price/depth comparison only. Public depth conveys no dispatch authority."""
        now = decimal(now)
        if self.quote_currency == "USDT":
            rate, fx_at = ONE, None
        elif isinstance(fx, FxQuote):
            rate = fx.checked_rate(self.quote_currency, now)
            fx_at = min(fx.source_at, fx.observed_at) if fx.source_at is not None else fx.observed_at
        else:
            raise ValueError("missing_or_stale_fx")

        with localcontext() as context:
            context.prec = CALC_PRECISION
            if self.min_notional is None:
                # A missing venue minimum does not prevent showing visible depth.
                minimum = ZERO
            elif self.min_notional_currency == self.quote_currency or (
                    self.market.venue == "hyperliquid" and self.market.product == "PERP"
                    and self.min_notional_currency == "USD"):
                # Hyperliquid defines native notional as Px * Sz. Its $10
                # perpetual filter applies to that number before FX valuation.
                minimum = self.min_notional
            elif self.min_notional_currency == "USDT":
                minimum = self.min_notional / rate
            elif isinstance(minimum_fx, FxQuote):
                minimum = self.min_notional * minimum_fx.checked_rate(self.min_notional_currency, now) / rate
                checked_at = min(minimum_fx.source_at, minimum_fx.observed_at) if minimum_fx.source_at is not None else minimum_fx.observed_at
                fx_at = checked_at if fx_at is None else min(fx_at, checked_at)
            elif strict_minimum:
                raise ValueError("missing_or_stale_fx")
            else:
                minimum = ZERO  # Published minimum remains in its own currency.
            return replace(self._book(now, rate, fx_at, minimum), native_depth=self)

    def order_spec(self):
        """Keep the native units used by a simulated order for later reconciliation."""
        return dict(market=self.market.public(), base=self.base, quote_currency=self.quote_currency,
                    settle=self.settle, native_step=str(self.native_step), base_per_unit=str(self.base_per_unit),
                    tick=str(self.tick), asset_index=self.asset_index)

    @classmethod
    def for_order(cls, spec):
        return cls(MarketSelection(**spec["market"]), spec["base"], spec["quote_currency"], spec["settle"],
                   ZERO, None, _positive(spec["native_step"]), _positive(spec["base_per_unit"]),
                   _positive(spec["tick"]), ZERO, None, spec["quote_currency"], None, None, None, None,
                   (), (), spec["asset_index"])


def _levels(rows, multiplier):
    if not isinstance(rows, list) or not 0 < len(rows) <= 20:
        raise ValueError("invalid_public_depth_levels")
    result = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError("invalid_public_depth_levels")
        result.append((_positive(row[0]), _positive(row[1]) * multiplier))
    return tuple(result)


def normalize_public_depth(raw, market, *, now=None):
    if (type(raw) is not dict or any(raw.get(k) != v for k, v in market.public().items())
            or raw.get("source") != "PUBLIC_DEPTH" or raw.get("live_enabled") is not False):
        raise ValueError("public_depth_scope_mismatch")
    spec = raw.get("spec")
    if type(spec) is not dict or type(raw.get("request_ms")) is not int or not 0 <= raw["request_ms"] <= 5000:
        raise ValueError("invalid_public_depth_metadata")
    received = _timestamp_ms(raw.get("observed_at_ms"))
    source = _timestamp_ms(raw["source_at_ms"]) if raw.get("source_at_ms") is not None else None
    if market.product == "PERP" and source is None:
        raise ValueError("missing_public_depth_source_time")
    currency = r"[A-Z0-9]{1,20}"
    base = _text(spec.get("base"), currency)
    quote_currency = _text(spec.get("quote"), currency)
    settle = spec.get("settle")
    if market.product == "PERP":
        settle = _text(settle, currency)
    elif settle is not None:
        raise ValueError("public_depth_scope_mismatch")
    if base == quote_currency:
        raise ValueError("invalid_public_market_identity")
    minimum_currency = _text(spec.get("min_notional_currency"), currency)
    minimum = decimal(spec["min_notional"]) if spec.get("min_notional") is not None else None
    if minimum is not None and minimum < ZERO:
        raise ValueError("invalid_public_instrument_limits")
    asset_index = spec.get("asset_index")
    if market.venue == "hyperliquid":
        low, high = (10000, 19999) if market.product == "SPOT" else (0, 9999)
        if type(asset_index) is not int or not low <= asset_index <= high:
            raise ValueError("invalid_public_market_identity")
    elif asset_index is not None:
        raise ValueError("invalid_public_market_identity")

    with localcontext() as context:
        context.prec = CALC_PRECISION
        multiplier = _positive(spec.get("base_per_unit"))
        native_step = _positive(spec.get("native_step"))
        minimum_qty = _positive(spec.get("min_qty")) * multiplier
        maximum_qty = _optional(spec.get("max_qty"))
        result = PublicDepth(
            market, base, quote_currency, settle, received, source, native_step, multiplier,
            _positive(spec.get("tick")), minimum_qty, minimum, minimum_currency,
            None if maximum_qty is None else maximum_qty * multiplier, _optional(spec.get("max_notional")),
            _optional(spec.get("min_price")), _optional(spec.get("max_price")),
            _levels(raw.get("bids"), multiplier), _levels(raw.get("asks"), multiplier), asset_index,
        )
        # Validate the book's native structure even if there is no comparable FX quote.
        result._book(decimal(time() if now is None else now), ONE, None,
                     minimum if minimum is not None and minimum_currency == quote_currency else ZERO)
        return result


def read_public_depth(market):
    """Make one bounded read of an explicit market selection via the fixed public transport."""
    node = which("node")
    if node is None:
        raise ValueError("public_depth_node_unavailable")
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP"}}
    try:
        result = subprocess.run([node, str(_DEPTH_READER)], input=json.dumps(market.public()) + "\n",
                                capture_output=True, encoding="utf-8", env=env, timeout=9, check=True)
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError("public_depth_process_unavailable") from None
    if type(payload) is not dict:
        raise ValueError("public_depth_process_unavailable")
    if payload.get("status") != "PASS":
        code = payload.get("reason")
        raise ValueError(code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code)
                         else "public_depth_unavailable")
    return normalize_public_depth(payload.get("depth"), market)


def depth_error_message(code):
    if code in {"http_418", "http_429"}:
        return "交易所限制了公开盘口查询，请稍后再试。"
    if code in {"timeout", "public_depth_process_unavailable", "slow_or_invalid_public_depth"}:
        return "盘口查询超时或数据源暂不可用。"
    if code in {"stale_or_future_book", "stale_or_future_public_depth", "missing_public_depth_source_time"}:
        return "盘口已过期，或交易所时间无法核对。"
    if code in {"missing_or_stale_fx", "unsupported_public_fx_currency"}:
        return "缺少有效的报价币换算，暂不能比较两腿价差。"
    if code in {"unsupported_market_scope", "unsupported_instrument", "market_not_listed",
                "market_not_tradable", "unsupported_margin_mode", "invalid_public_market_identity"}:
        return "当前市场不在可核对的公开盘口范围，或交易所已暂停该合约。"
    if code == "public_depth_node_unavailable":
        return "本机未找到公开盘口读取环境。"
    return "公开盘口未通过校验。"


def read_public_fx(currency):
    """Use one explicit USDC/USDT spot book as a midpoint reference."""
    if currency != "USDC":
        raise ValueError("unsupported_public_fx_currency")
    depth = read_public_depth(MarketSelection("binance", "SPOT", "spot", "USDCUSDT"))
    if (depth.base, depth.quote_currency) != ("USDC", "USDT"):
        raise ValueError("public_depth_scope_mismatch")
    with localcontext() as context:
        context.prec = CALC_PRECISION
        rate = (depth.bids[0][0] + depth.asks[0][0]) / 2
    return FxQuote(currency, rate, depth.received_at, "binance/SPOT/USDCUSDT:depth-mid", depth.source_at)


def _results(jobs, field):
    result = {}
    for key, job in jobs.items():
        try:
            result[key] = {field: job.result(), "error": None, "message": None}
        except ValueError as error:
            reason = str(error)
            if not re.fullmatch(r"[a-z0-9_]{1,64}", reason):
                reason = "public_depth_unavailable"
            result[key] = {field: None, "error": reason, "message": depth_error_message(reason)}
    return result


def load_depth_with_fx(selections, currencies):
    """Read two books and at most one guarded public FX reference concurrently."""
    if type(selections) is not dict or set(selections) != {"A", "B"} or not all(
        isinstance(item, MarketSelection) for item in selections.values()
    ):
        raise ValueError("two_market_selections_required")
    currencies = set(currencies)
    if len(currencies) > 2 or not all(isinstance(currency, str) and re.fullmatch(r"[A-Z0-9]{1,20}", currency)
                                     for currency in currencies):
        raise ValueError("invalid_public_fx_currencies")
    with ThreadPoolExecutor(max_workers=3 if "USDC" in currencies else 2) as executor:
        books = {leg: executor.submit(read_public_depth, market) for leg, market in selections.items()}
        fx = {currency: executor.submit(read_public_fx, currency) for currency in currencies}
        return _results(books, "depth"), _results(fx, "quote")


def load_depth(selections):
    """Read two selected books, preserving independent failures."""
    return load_depth_with_fx(selections, ())[0]


def plan_markets(monitor, legs, now):
    contracts = {leg: (info["venue"], info["product"], *info["symbol"].split("/", 1))
                 for leg, info in legs.items()}
    candidates = monitor.book.reference_markets(now, contracts=contracts.values())
    rows = {}
    for leg, contract in contracts.items():
        matching = [row for row in candidates.values() if row["mapping"] == "VERIFIED_MAPPING" and
                    (row["venue"], row["kind"], row["base"], row["quote"]) == contract]
        if len(matching) != 1:
            raise ValueError(f"{leg} 腿没有唯一、规格匹配的公开市场")
        rows[leg] = matching[0]
    if len({row["asset_id"] for row in rows.values()}) != 1:
        raise ValueError("两腿公开市场标的不一致")
    return rows


def selected_books(rows, received, fx_quotes, now, *, strict=False):
    books = {}
    for leg, row in rows.items():
        result = received[leg]
        depth = result["depth"]
        if depth is None:
            raise ValueError(f"{leg} 腿：{result['message']}")
        multiplier = decimal(row["contract_size"]) if row["kind"] == "PERP" else ONE
        if ((depth.base, depth.quote_currency, depth.settle) != (row["base"], row["quote"], row.get("settle"))
                or depth.base_per_unit != multiplier or depth.market != selection_from_market(row)):
            raise ValueError(f"{leg} 腿公开合约规格与市场目录不符")
        try:
            book = depth.preview_book(now=now, fx=fx_quotes.get(depth.quote_currency),
                                      minimum_fx=fx_quotes.get(depth.min_notional_currency),
                                      strict_minimum=strict)
            if strict and depth.min_notional is None and row.get("min_cost") is not None:
                book = replace(book, min_notional=_positive(row["min_cost"]))
            books[leg] = book
        except ValueError as error:
            raise ValueError(f"{leg} 腿：{depth_error_message(str(error))}") from None
    return books
