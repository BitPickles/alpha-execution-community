"""Order sequence and conservative price bounds for an already matched direction."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext

from nautilus_trader.model.enums import OrderSide

from .production_policy import MAX_LEG, MAX_QUANTITY, MIN_LEG, ONE, PRICE_GRID, QUANTITY_GRID, ZERO
from .production_risk import HEDGE_FLOOR_BP, HEDGE_REPRICE_WAIT_MS


# Compare executable depth relative to each leg's fee-adjusted order quantity.
GATE_TIE_RATIO = Decimal('1.10')


def first_leg_selection(books, buy, sell, terms):
    ask_depth = sum((Decimal(q) for p, q in books[buy].asks if Decimal(p) <= terms.buy_price), ZERO)
    bid_depth = sum((Decimal(q) for p, q in books[sell].bids if Decimal(p) >= terms.sell_price), ZERO)
    buy_cover = ask_depth * terms.sell_quantity
    sell_cover = bid_depth * terms.buy_quantity
    close = max(buy_cover, sell_cover) <= min(buy_cover, sell_cover) * GATE_TIE_RATIO
    thinner = buy if buy_cover < sell_cover else sell
    return dict(
        venue='gate' if close else thinner,
        reason='GATE_TIE' if close else 'THINNER_DEPTH',
        coverage={buy: format(ask_depth / terms.buy_quantity, 'f'),
                  sell: format(bid_depth / terms.sell_quantity, 'f')},
    )


@dataclass(frozen=True)
class HedgePrice:
    quantity: Decimal
    minimum: Decimal
    maximum: Decimal
    limit: Decimal
    minimum_pnl: Decimal
    executable: bool = False


def hedge_price(*, venue, side, quantity, cash_flow, minimum_pnl, fee_rate, inventory, remaining_notional, book,
                working=False, buy_ceiling=None, venue_bound=None, return_rate=ZERO, buy_cost=ZERO, fixed_limit=None):
    """Select a limit that can rest and keeps its worst fill within both bounds."""
    if (not ZERO < quantity <= MAX_QUANTITY or quantity % QUANTITY_GRID or not working and quantity < book.min_qty
            or not ZERO <= fee_rate < ONE or minimum_pnl < ZERO or remaining_notional <= ZERO):
        return None
    step = PRICE_GRID[venue]
    with localcontext() as ctx:
        ctx.prec = 80
        minimum = step if working else (
            max(MIN_LEG, book.min_notional) / quantity).quantize(step, rounding=ROUND_CEILING)
        maximum = (min(MAX_LEG, remaining_notional) / quantity).quantize(step, rounding=ROUND_FLOOR)
        if side == OrderSide.BUY:
            spend = min(inventory.quote, (cash_flow - minimum_pnl - buy_cost * return_rate) / (ONE + return_rate))
            maximum = min(maximum, (spend / (quantity * (ONE + fee_rate))).quantize(step, rounding=ROUND_FLOOR))
            if buy_ceiling is not None:
                maximum = min(maximum,buy_ceiling)
            levels = book.asks
            if venue_bound is not None:
                maximum = min(maximum, venue_bound.quantize(step, rounding=ROUND_FLOOR))
        else:
            if quantity > inventory.base:
                return None
            proceeds = (minimum_pnl + buy_cost * return_rate - cash_flow) / (quantity * (ONE - fee_rate))
            minimum = max(minimum, proceeds.quantize(step, rounding=ROUND_CEILING))
            levels = book.bids
            if venue_bound is not None:
                minimum = max(minimum, venue_bound.quantize(step, rounding=ROUND_CEILING))
            # A sell may execute at a better bid immediately. The existing
            # notional ceiling applies to that bid as well as the limit.
            if not working and book.bids and Decimal(book.bids[0][0]) > maximum:
                return None
        if not ZERO < minimum <= maximum:
            return None
        if fixed_limit is not None:
            return (HedgePrice(quantity,minimum,maximum,fixed_limit,minimum_pnl)
                    if minimum<=fixed_limit<=maximum else None)
        # Use the price of the last level needed to fill the remainder. If
        # available depth runs out, the GTC can rest at the last observed level.
        price = maximum if side == OrderSide.BUY else minimum
        depth = ZERO
        for price_level, size in levels:
            price = min(maximum, max(minimum, Decimal(price_level)))
            if price != Decimal(price_level):
                break
            depth += Decimal(size)
            if depth >= quantity:
                break
        return HedgePrice(quantity, minimum, maximum, price, minimum_pnl, depth>=quantity)
