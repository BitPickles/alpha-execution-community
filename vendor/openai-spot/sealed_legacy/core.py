from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Iterable


ZERO = Decimal("0")
ONE = Decimal("1")
TEN_THOUSAND = Decimal("10000")


def dec(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def bps_rate(value: object) -> Decimal:
    return dec(value) / TEN_THOUSAND


@dataclass(frozen=True)
class Level:
    price: Decimal
    quantity: Decimal

    @classmethod
    def from_pair(cls, pair: Iterable[object]) -> "Level":
        price, quantity = pair
        return cls(dec(price), dec(quantity))


@dataclass(frozen=True)
class Book:
    venue: str
    symbol: str
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    exchange_ts_ms: int
    received_ts_ms: int
    snapshot_id: str

    @property
    def best_bid(self) -> Level:
        if not self.bids:
            raise ValueError(f"{self.venue} has no bids")
        return self.bids[0]

    @property
    def best_ask(self) -> Level:
        if not self.asks:
            raise ValueError(f"{self.venue} has no asks")
        return self.asks[0]


@dataclass(frozen=True)
class Opportunity:
    direction: str
    buy_venue: str
    sell_venue: str
    top_buy_price: Decimal
    top_sell_price: Decimal
    top_gross_bps: Decimal
    top_net_bps: Decimal
    canonical_quantity: Decimal
    buy_quantity: Decimal
    sell_quantity: Decimal
    buy_cost: Decimal
    sell_proceeds: Decimal
    buy_fee: Decimal
    sell_fee: Decimal
    gross_pnl: Decimal
    net_pnl: Decimal
    net_bps: Decimal
    buy_vwap: Decimal
    sell_vwap: Decimal
    buy_limit_price: Decimal
    sell_limit_price: Decimal
    threshold_bps: Decimal
    snapshot_key: str

    @property
    def executable(self) -> bool:
        return self.canonical_quantity > ZERO and self.net_pnl > ZERO

    def as_dict(self) -> dict[str, str | bool]:
        return {
            "direction": self.direction,
            "buy_venue": self.buy_venue,
            "sell_venue": self.sell_venue,
            "top_buy_price": str(self.top_buy_price),
            "top_sell_price": str(self.top_sell_price),
            "top_gross_bps": str(self.top_gross_bps.quantize(Decimal('0.01'))),
            "top_net_bps": str(self.top_net_bps.quantize(Decimal('0.01'))),
            "canonical_quantity": str(self.canonical_quantity),
            "buy_quantity": str(self.buy_quantity),
            "sell_quantity": str(self.sell_quantity),
            "buy_cost": str(self.buy_cost.quantize(Decimal('0.000001'))),
            "sell_proceeds": str(self.sell_proceeds.quantize(Decimal('0.000001'))),
            "buy_fee": str(self.buy_fee.quantize(Decimal('0.000001'))),
            "sell_fee": str(self.sell_fee.quantize(Decimal('0.000001'))),
            "gross_pnl": str(self.gross_pnl.quantize(Decimal('0.000001'))),
            "net_pnl": str(self.net_pnl.quantize(Decimal('0.000001'))),
            "net_bps": str(self.net_bps.quantize(Decimal('0.01'))),
            "buy_vwap": str(self.buy_vwap.quantize(Decimal('0.000001'))),
            "sell_vwap": str(self.sell_vwap.quantize(Decimal('0.000001'))),
            "buy_limit_price": str(self.buy_limit_price),
            "sell_limit_price": str(self.sell_limit_price),
            "threshold_bps": str(self.threshold_bps),
            "executable": self.executable,
        }


def round_down(value: Decimal, decimal_places: int) -> Decimal:
    quantum = Decimal(1).scaleb(-decimal_places)
    return value.quantize(quantum, rounding=ROUND_DOWN)


def round_up(value: Decimal, decimal_places: int) -> Decimal:
    quantum = Decimal(1).scaleb(-decimal_places)
    return value.quantize(quantum, rounding=ROUND_UP)


def _top_edge_bps(
    buy_price: Decimal,
    sell_price: Decimal,
    buy_unit_factor: Decimal,
    sell_unit_factor: Decimal,
    buy_inventory_factor: Decimal,
    sell_inventory_factor: Decimal,
    buy_fee_rate: Decimal,
    sell_fee_rate: Decimal,
) -> tuple[Decimal, Decimal]:
    gross_buy = buy_price / buy_unit_factor
    gross_sell = sell_price / sell_unit_factor
    gross_bps = (gross_sell / gross_buy - ONE) * TEN_THOUSAND
    effective_buy = buy_price / buy_inventory_factor * (ONE + buy_fee_rate)
    effective_sell = sell_price / sell_inventory_factor * (ONE - sell_fee_rate)
    net_bps = (effective_sell / effective_buy - ONE) * TEN_THOUSAND
    return gross_bps, net_bps


def analyze_cross(
    *,
    buy_book: Book,
    sell_book: Book,
    buy_fee_bps: object,
    sell_fee_bps: object,
    min_net_edge_bps: object,
    buy_unit_factor: object = "1",
    sell_unit_factor: object = "1",
    buy_inventory_factor: object | None = None,
    sell_inventory_factor: object | None = None,
    max_canonical_quantity: object | None = None,
    max_buy_quote: object | None = None,
    max_sell_quote: object | None = None,
    max_sell_quantity: object | None = None,
) -> Opportunity:
    """Walk both books and return immediately executable matched depth.

    ``unit_factor`` is the raw canonical OpenAI-share-equivalent units represented
    by one native venue unit. Optional inventory factors can include base-asset
    fee depletion/receipt while preserving an unadjusted gross-spread display.
    """

    if not buy_book.asks or not sell_book.bids:
        raise ValueError("Both books need asks and bids")

    buy_factor = dec(buy_unit_factor)
    sell_factor = dec(sell_unit_factor)
    buy_match_factor = dec(buy_inventory_factor) if buy_inventory_factor is not None else buy_factor
    sell_match_factor = dec(sell_inventory_factor) if sell_inventory_factor is not None else sell_factor
    if buy_factor <= ZERO or sell_factor <= ZERO or buy_match_factor <= ZERO or sell_match_factor <= ZERO:
        raise ValueError("Unit factors must be positive")

    buy_fee_rate = bps_rate(buy_fee_bps)
    sell_fee_rate = bps_rate(sell_fee_bps)
    threshold = dec(min_net_edge_bps)
    max_can = dec(max_canonical_quantity) if max_canonical_quantity is not None else Decimal("Infinity")
    quote_left = dec(max_buy_quote) if max_buy_quote is not None else Decimal("Infinity")
    sell_quote_left = dec(max_sell_quote) if max_sell_quote is not None else Decimal("Infinity")
    sell_native_left = dec(max_sell_quantity) if max_sell_quantity is not None else Decimal("Infinity")

    top_buy = buy_book.best_ask.price
    top_sell = sell_book.best_bid.price
    top_gross_bps, top_net_bps = _top_edge_bps(
        top_buy,
        top_sell,
        buy_factor,
        sell_factor,
        buy_match_factor,
        sell_match_factor,
        buy_fee_rate,
        sell_fee_rate,
    )

    buy_index = sell_index = 0
    buy_level_left = buy_book.asks[0].quantity
    sell_level_left = sell_book.bids[0].quantity
    can_total = ZERO
    buy_qty_total = ZERO
    sell_qty_total = ZERO
    buy_cost = ZERO
    sell_proceeds = ZERO
    buy_limit_price = top_buy
    sell_limit_price = top_sell

    while buy_index < len(buy_book.asks) and sell_index < len(sell_book.bids):
        buy_level = buy_book.asks[buy_index]
        sell_level = sell_book.bids[sell_index]
        marginal_buy = buy_level.price / buy_match_factor * (ONE + buy_fee_rate)
        marginal_sell = sell_level.price / sell_match_factor * (ONE - sell_fee_rate)
        marginal_edge_bps = (marginal_sell / marginal_buy - ONE) * TEN_THOUSAND

        # With sorted books, later levels cannot improve an already-failed edge.
        if marginal_edge_bps <= threshold:
            break

        canonical_available = min(
            buy_level_left * buy_match_factor,
            sell_level_left * sell_match_factor,
            max_can - can_total,
            sell_native_left * sell_match_factor,
        )
        if quote_left.is_finite():
            canonical_available = min(canonical_available, quote_left / marginal_buy)
        if sell_quote_left.is_finite():
            canonical_available = min(
                canonical_available,
                sell_quote_left / sell_level.price * sell_match_factor,
            )
        if canonical_available <= ZERO:
            break

        native_buy = canonical_available / buy_match_factor
        native_sell = canonical_available / sell_match_factor
        level_buy_cost = native_buy * buy_level.price
        level_sell_proceeds = native_sell * sell_level.price

        can_total += canonical_available
        buy_qty_total += native_buy
        sell_qty_total += native_sell
        buy_cost += level_buy_cost
        sell_proceeds += level_sell_proceeds
        buy_limit_price = buy_level.price
        sell_limit_price = sell_level.price
        buy_level_left -= native_buy
        sell_level_left -= native_sell
        sell_native_left -= native_sell
        if quote_left.is_finite():
            quote_left -= level_buy_cost * (ONE + buy_fee_rate)
        if sell_quote_left.is_finite():
            sell_quote_left -= level_sell_proceeds

        if buy_level_left <= ZERO:
            buy_index += 1
            if buy_index < len(buy_book.asks):
                buy_level_left = buy_book.asks[buy_index].quantity
        if sell_level_left <= ZERO:
            sell_index += 1
            if sell_index < len(sell_book.bids):
                sell_level_left = sell_book.bids[sell_index].quantity
        if can_total >= max_can:
            break

    buy_fee = buy_cost * buy_fee_rate
    sell_fee = sell_proceeds * sell_fee_rate
    gross_pnl = sell_proceeds - buy_cost
    net_pnl = gross_pnl - buy_fee - sell_fee
    denominator = buy_cost + buy_fee
    net_bps = net_pnl / denominator * TEN_THOUSAND if denominator > ZERO else ZERO
    buy_vwap = buy_cost / buy_qty_total if buy_qty_total > ZERO else top_buy
    sell_vwap = sell_proceeds / sell_qty_total if sell_qty_total > ZERO else top_sell
    direction = f"buy_{buy_book.venue}_sell_{sell_book.venue}"
    snapshot_key = f"{direction}:{buy_book.snapshot_id}:{sell_book.snapshot_id}"

    return Opportunity(
        direction=direction,
        buy_venue=buy_book.venue,
        sell_venue=sell_book.venue,
        top_buy_price=top_buy,
        top_sell_price=top_sell,
        top_gross_bps=top_gross_bps,
        top_net_bps=top_net_bps,
        canonical_quantity=can_total,
        buy_quantity=buy_qty_total,
        sell_quantity=sell_qty_total,
        buy_cost=buy_cost,
        sell_proceeds=sell_proceeds,
        buy_fee=buy_fee,
        sell_fee=sell_fee,
        gross_pnl=gross_pnl,
        net_pnl=net_pnl,
        net_bps=net_bps,
        buy_vwap=buy_vwap,
        sell_vwap=sell_vwap,
        buy_limit_price=buy_limit_price,
        sell_limit_price=sell_limit_price,
        threshold_bps=threshold,
        snapshot_key=snapshot_key,
    )
