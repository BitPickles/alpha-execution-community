"""Offline depth and limit calculations in common base quantity and USDT."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from math import lcm


ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal(10_000)
HARD_CAP = Decimal(200)
AGGRESSIVE_HEADROOM_BP = Decimal(100)
MAX_RESCUE_FRACTION = Decimal('0.01')
CALC_PRECISION = 96
PUBLIC_PAPER = 'PUBLIC_BOOK_PAPER'
OFFLINE_DEMO = 'OFFLINE_DEMO'
SELL_BOUND_SOURCES = frozenset({'OFFLINE_REPLAY', 'OFFLINE_CONTROLLED', 'OFFLINE_NAUTILUS_FIXTURE', PUBLIC_PAPER})


def decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError('decimal_required')
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError('decimal_required') from exc
    if not result.is_finite():
        raise ValueError('finite_decimal_required')
    if not result:
        return ZERO
    if result.copy_abs() > Decimal('1e30') or result.adjusted() < -80 or len(result.as_tuple().digits) > 128:
        raise ValueError('decimal_outside_supported_range')
    return result


def _nonnegative(value):
    value = decimal(value)
    if value < ZERO:
        raise ValueError('nonnegative_decimal_required')
    return value


def _fresh(timestamp, now, age):
    return ZERO <= now - timestamp <= age


def _lot_count(quantity, step):
    # Decimal division can round before the floor near a lot boundary.
    units, divisor = quantity.as_integer_ratio()
    step_units, step_divisor = step.as_integer_ratio()
    return (units * step_divisor) // (divisor * step_units)


def _on_grid(value, increment):
    units, divisor = value.as_integer_ratio()
    step_units, step_divisor = increment.as_integer_ratio()
    return (units * step_divisor) % (divisor * step_units) == 0


@dataclass(frozen=True)
class SellExecutionBound:
    """Native quote price upper bound enforced for the whole order lifetime by an offline adapter."""
    price: Decimal
    source: str
    venue: str
    account: str
    product: str
    symbol: str

    def __post_init__(self):
        price = decimal(self.price)
        if (price <= ZERO or type(self.source) is not str or self.source not in SELL_BOUND_SOURCES or
                any(type(getattr(self, field)) is not str or not getattr(self, field)
                    for field in ('venue', 'account', 'product', 'symbol'))):
            raise ValueError('invalid_sell_execution_bound')
        object.__setattr__(self, 'price', price)

    def matches(self, leg):
        return all(getattr(self, field) == leg[field] for field in ('venue', 'account', 'product', 'symbol'))

    def record(self):
        return dict(price=str(self.price), source=self.source, venue=self.venue, account=self.account,
                    product=self.product, symbol=self.symbol)


@dataclass(frozen=True)
class Book:
    bids: tuple[tuple[Decimal, Decimal], ...]
    asks: tuple[tuple[Decimal, Decimal], ...]
    observed_at: Decimal
    step: Decimal
    tick: Decimal
    min_qty: Decimal
    min_notional: Decimal
    fx: Decimal = ONE
    fx_at: Decimal | None = None
    complete: bool = True
    max_qty: Decimal | None = None
    max_notional: Decimal | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None
    sell_execution_bound: SellExecutionBound | None = None
    native_depth: object = None

    def __post_init__(self):
        if self.sell_execution_bound is not None and type(self.sell_execution_bound) is not SellExecutionBound:
            raise ValueError('invalid_sell_execution_bound')
        for side in ('bids', 'asks'):
            try:
                levels = tuple((decimal(price), decimal(size)) for price, size in getattr(self, side))
            except (TypeError, ValueError) as exc:
                raise ValueError('invalid_book_level') from exc
            object.__setattr__(self, side, levels)
        for field in ('observed_at', 'step', 'tick', 'min_qty', 'min_notional', 'fx'):
            object.__setattr__(self, field, decimal(getattr(self, field)))
        for field in ('fx_at', 'max_qty', 'max_notional', 'min_price', 'max_price'):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, decimal(value))

    def validate(self, now, max_age=5):
        now, age = _nonnegative(now), _nonnegative(max_age)
        if self.complete is not True or not self.bids or not self.asks:
            raise ValueError('incomplete_book')
        if self.observed_at < ZERO or not _fresh(self.observed_at, now, age):
            raise ValueError('stale_or_future_book')
        if self.fx <= ZERO or (self.fx_at is None and self.fx != ONE):
            raise ValueError('missing_or_invalid_fx')
        if self.fx_at is not None and (self.fx_at < ZERO or not _fresh(self.fx_at, now, age)):
            raise ValueError('stale_or_future_fx')
        if min(self.step, self.tick) <= ZERO or min(self.min_qty, self.min_notional) < ZERO:
            raise ValueError('invalid_instrument_limits')
        for maximum, minimum in ((self.max_qty, self.min_qty), (self.max_notional, self.min_notional),
                                 (self.max_price, self.min_price or ZERO)):
            if maximum is not None and (maximum <= ZERO or maximum < minimum):
                raise ValueError('invalid_instrument_limits')
        if self.min_price is not None and self.min_price <= ZERO:
            raise ValueError('invalid_instrument_limits')
        if self.bids[0][0] >= self.asks[0][0]:
            raise ValueError('crossed_or_locked_book')
        with localcontext() as context:
            context.prec = CALC_PRECISION
            for side, levels in (('BUY', self.asks), ('SELL', self.bids)):
                previous = None
                for price, size in levels:
                    if min(price, size) <= ZERO or not _on_grid(price, self.tick) or not _on_grid(size, self.step):
                        raise ValueError('invalid_book_level_precision')
                    if self.min_price is not None and price < self.min_price:
                        raise ValueError('book_price_outside_instrument_limits')
                    if self.max_price is not None and price > self.max_price:
                        raise ValueError('book_price_outside_instrument_limits')
                    if previous is not None and ((side == 'BUY' and price <= previous)
                                                 or (side == 'SELL' and price >= previous)):
                        raise ValueError('unsorted_or_duplicate_book_level')
                    previous = price


@dataclass(frozen=True)
class Quote:
    quantity: Decimal
    average: Decimal
    limit: Decimal
    average_usdt: Decimal
    limit_usdt: Decimal


@dataclass(frozen=True)
class Entry:
    quantity: Decimal
    quotes: dict[str, Quote]
    spread_bp: Decimal
    first: str
    policy: str
    reserved_usdt: dict[str, Decimal] | None = None
    hedge_buy_ceiling_usdt: Decimal | None = None


@dataclass(frozen=True)
class Hedge:
    quote: Quote
    reference_usdt: Decimal
    reservation_usdt: Decimal


def _levels(book, side):
    if side == 'BUY':
        return book.asks
    if side == 'SELL':
        return book.bids
    raise ValueError('invalid_side')


def _sweep(book, side, quantity):
    remaining = quantity
    value = ZERO
    for price, available in _levels(book, side):
        filled = min(remaining, available)
        remaining -= filled
        value += filled * price
        if not remaining:
            average = value / quantity
            return Quote(quantity, average, price, average * book.fx, price * book.fx), value * book.fx
    return None


def quote(book, side, qty):
    """Quote exact depth without rounding size. Dispatch rules are checked by entry/hedge."""
    quantity = decimal(qty)
    if quantity <= ZERO or book.complete is not True:
        return None
    with localcontext() as context:
        context.prec = CALC_PRECISION
        result = _sweep(book, side, quantity)
        return result[0] if result else None


def _common_step(left, right):
    left_units, left_divisor = left.as_integer_ratio()
    right_units, right_divisor = right.as_integer_ratio()
    divisor = lcm(left_divisor, right_divisor)
    units = lcm(left_units * (divisor // left_divisor), right_units * (divisor // right_divisor))
    return Decimal(units) / Decimal(divisor)


def _max_qty(book, side, allowed_qty):
    result = sum((quantity for _, quantity in _levels(book, side)), ZERO)
    for limit in (book.max_qty, allowed_qty):
        if limit is not None:
            result = min(result, _nonnegative(limit))
    return result


def _cash_cap(cap, available):
    return cap if available is None else min(cap, _nonnegative(available))


def _sell_ceiling(book):
    proof = book.sell_execution_bound
    if proof is None or proof.price < book.bids[0][0]:
        raise ValueError('missing_or_inconsistent_sell_execution_bound')
    return proof.price


def notional_bound(book, side, priced, *, maker=False, require_sell_bound=False):
    if side == 'SELL' and require_sell_bound:
        price = _sell_ceiling(book)
    else:
        # Legacy lab and public preview estimate notional at observed prices.
        price = priced.limit if maker or side == 'BUY' else book.bids[0][0]
    return priced.quantity * price * book.fx


def _fits_max(book, side, priced, cash_cap, *, maker=False, require_sell_bound=False):
    if side == 'SELL' and require_sell_bound and priced.limit > _sell_ceiling(book):
        return False
    value = notional_bound(book, side, priced, maker=maker, require_sell_bound=require_sell_bound)
    return value <= cash_cap and (book.max_notional is None or value <= book.max_notional * book.fx)


def minimum_check(book, quantity, limit_price):
    # Native quantity and native limit-price notional share the venue's units.
    below_qty = quantity < book.min_qty
    below_notional = None if limit_price is None else quantity * limit_price < book.min_notional
    return below_qty, below_notional


def _fits_min(book, priced):
    return not any(minimum_check(book, priced.quantity, priced.limit))


def _largest_count(high, qualifies):
    low = 0
    while low < high:
        probe = (low + high + 1) // 2
        if qualifies(probe):
            low = probe
        else:
            high = probe - 1
    return low


def _minimum_candidates(high, step, sell_book=None):
    # A marketable SELL's limit drops at bid boundaries. The largest size
    # can miss the native minimum while a smaller, higher-price order fits.
    if high <= 0:
        return []
    counts = [high]
    if sell_book is not None:
        cumulative = ZERO
        for _, size in sell_book.bids:
            cumulative += size
            count = _lot_count(cumulative, step)
            if count >= high:
                break
            if count and count != counts[-1]:
                counts.append(count)
    return sorted(counts, reverse=True)


def _ratio(bp):
    ratio = ONE + decimal(bp) / BPS
    if ratio <= ZERO:
        raise ValueError('spread_below_negative_100_percent')
    return ratio


def buy_hedge_ceiling_usdt(sell_book, buy_book, floor_bp):
    """Largest legal buy tick at the floor for a sell at its proven execution ceiling."""
    sell = Fraction(_sell_ceiling(sell_book)) * Fraction(sell_book.fx)
    buy_tick = Fraction(buy_book.tick) * Fraction(buy_book.fx)
    ratio = (Fraction(BPS) + Fraction(decimal(floor_bp))) / Fraction(BPS)
    if ratio <= 0 or buy_tick <= 0:
        raise ValueError('invalid_buy_hedge_ceiling')
    # Do not round the division before selecting the last price tick within F.
    ticks = sell // (ratio * buy_tick)
    with localcontext() as context:
        context.prec = CALC_PRECISION
        return ticks * buy_book.tick * buy_book.fx


def _passive_quote(book, side, quantity):
    price = book.bids[0][0] if side == 'BUY' else book.asks[0][0]
    converted = price * book.fx
    return Quote(quantity, price, price, converted, converted)


def _harder_leg(books, sides, buy, sell, ratio):
    buy_price = books[buy].asks[0][0] * books[buy].fx
    sell_price = books[sell].bids[0][0] * books[sell].fx
    feasible_depth = {
        buy: sum((size for price, size in books[buy].asks if price * books[buy].fx * ratio <= sell_price), ZERO),
        sell: sum((size for price, size in books[sell].bids if price * books[sell].fx >= buy_price * ratio), ZERO),
    }
    return min(sides, key=lambda leg: (feasible_depth[leg], leg))


def entry(books, sides, cash_caps, qty_caps, cap, edge_bp, now, *, max_cap=HARD_CAP, total_cash=None,
          require_sell_bound=False, hedge_floor_bp=None, first_leg=None, buy_ceiling_usdt=None):
    if set(books) != {'A', 'B'} or set(sides) != {'A', 'B'} or set(sides.values()) != {'BUY', 'SELL'}:
        raise ValueError('opposite_A_B_sides_required')
    if first_leg is not None and first_leg not in sides:
        raise ValueError('invalid_required_first_leg')
    if (hedge_floor_bp is not None and not require_sell_bound or
            buy_ceiling_usdt is not None and hedge_floor_bp is None):
        raise ValueError('hedge_buy_ceiling_requires_execution_proof')
    for book in books.values():
        book.validate(now)
    with localcontext() as context:
        context.prec = CALC_PRECISION
        cap = _nonnegative(cap)
        if max_cap is not None:
            cap = min(max_cap, cap)
        total = None if total_cash is None else _nonnegative(total_cash)
        ratio = _ratio(edge_bp)
        step = _common_step(books['A'].step, books['B'].step)
        buy = next(leg for leg in sides if sides[leg] == 'BUY')
        sell = 'B' if buy == 'A' else 'A'
        if require_sell_bound:
            _sell_ceiling(books[sell])
        hedge_ceiling = None
        if hedge_floor_bp is not None:
            hedge_ceiling = buy_hedge_ceiling_usdt(books[sell], books[buy], hedge_floor_bp)
            if buy_ceiling_usdt is not None:
                hedge_ceiling = min(hedge_ceiling, _nonnegative(buy_ceiling_usdt))
        cash = {leg: _cash_cap(cap, cash_caps.get(leg)) for leg in sides}
        upper = min(_max_qty(books[leg], sides[leg], qty_caps.get(leg)) for leg in sides)
        if upper <= ZERO:
            return None

        def sweep(count):
            return {leg: _sweep(books[leg], sides[leg], step * count) for leg in sides}

        def reservations(priced, first, maker_leg=None):
            reserved = {leg: notional_bound(books[leg], sides[leg], priced[leg], maker=leg == maker_leg,
                                            require_sell_bound=require_sell_bound) for leg in sides}
            if first == sell and hedge_ceiling is not None:
                reserved[buy] = hedge_ceiling * priced[buy].quantity
            return reserved

        def fits(priced, first=None, maker_leg=None):
            if not all(_fits_max(books[leg], sides[leg], priced[leg], cash[leg], maker=leg == maker_leg,
                                 require_sell_bound=require_sell_bound) for leg in sides):
                return False
            if total is None and (first != sell or hedge_ceiling is None):
                return True
            reserved = reservations(priced, first, maker_leg)
            if first == sell and hedge_ceiling is not None:
                maximum = books[buy].max_notional
                if (priced[buy].limit_usdt > hedge_ceiling or reserved[buy] > cash[buy] or
                        maximum is not None and reserved[buy] > maximum * books[buy].fx):
                    return False
            return total is None or sum(reserved.values()) <= total

        def executable(count):
            result = sweep(count)
            return result[sell][1] >= result[buy][1] * ratio and fits({leg: result[leg][0] for leg in sides})

        def candidate(result, priced, first, policy):
            spread = (result[sell][1] / result[buy][1] - ONE) * BPS
            reserved = reservations(priced, first, first if policy == 'MAKER' else None) if require_sell_bound else None
            return Entry(priced[first].quantity, priced, spread, first, policy, reserved,
                         hedge_ceiling if first == sell else None)

        high = _largest_count(_lot_count(upper, step), executable)
        if not high:
            return None
        first = first_leg or _harder_leg(books, sides, buy, sell, ratio)
        ioc_high = high
        if first == sell and hedge_ceiling is not None:
            ioc_high = _largest_count(high, lambda count: fits(
                {leg: quoted[0] for leg, quoted in sweep(count).items()}, first))
        for count in _minimum_candidates(ioc_high, step, books[sell]):
            result = sweep(count)
            priced = {leg: result[leg][0] for leg in sides}
            if not all(_fits_min(books[leg], priced[leg]) for leg in sides):
                continue
            if result[sell][1] >= result[buy][1] * (ratio + AGGRESSIVE_HEADROOM_BP / BPS):
                return candidate(result, priced, first, 'IOC')
            break

        other = 'B' if first == 'A' else 'A'
        for maker_leg in (first, other) if first_leg is None else (first,):
            def maker_quotes(result):
                priced = {leg: result[leg][0] for leg in sides}
                priced[maker_leg] = _passive_quote(books[maker_leg], sides[maker_leg], priced[maker_leg].quantity)
                return priced

            maker_high = _largest_count(high, lambda count: fits(maker_quotes(sweep(count)), maker_leg, maker_leg))
            sell_book = books[sell] if maker_leg != sell else None
            for count in _minimum_candidates(maker_high, step, sell_book):
                result = sweep(count)
                priced = maker_quotes(result)
                if all(_fits_min(books[leg], priced[leg]) for leg in sides):
                    return candidate(result, priced, maker_leg, 'MAKER')
        return None


def hedge(book, side, residual_qty, first_price_usdt, floor_bp, floor_enabled, budget_remaining,
          cap, cash_cap, qty_cap, now, *, max_cap=HARD_CAP, require_sell_bound=False, buy_ceiling_usdt=None):
    book.validate(now)
    with localcontext() as context:
        context.prec = CALC_PRECISION
        residual = _nonnegative(residual_qty)
        first_price = decimal(first_price_usdt)
        ratio = _ratio(floor_bp)
        budget = _nonnegative(budget_remaining)
        cap = _nonnegative(cap)
        cash = _cash_cap(cap if max_cap is None else min(max_cap, cap), cash_cap)
        buy_ceiling = None if buy_ceiling_usdt is None else _nonnegative(buy_ceiling_usdt)
        if first_price <= ZERO or type(floor_enabled) is not bool or (buy_ceiling is not None and side != 'BUY'):
            raise ValueError('invalid_hedge_authority')
        if not floor_enabled and not budget:
            return None
        _levels(book, side)
        reference = first_price * ratio if side == 'SELL' else first_price / ratio
        allowed_cost = min(budget, residual * first_price * MAX_RESCUE_FRACTION)
        upper = min(residual, _max_qty(book, side, qty_cap))

        def cost(priced):
            adverse = reference - priced.limit_usdt if side == 'SELL' else priced.limit_usdt - reference
            return max(ZERO, adverse) * priced.quantity

        def permitted(count):
            priced, _ = _sweep(book, side, count * book.step)
            return ((buy_ceiling is None or priced.limit_usdt <= buy_ceiling) and
                    _fits_max(book, side, priced, cash, require_sell_bound=require_sell_bound) and
                    cost(priced) <= allowed_cost)

        high = _largest_count(_lot_count(upper, book.step), permitted)
        for count in _minimum_candidates(high, book.step, book if side == 'SELL' else None):
            priced, _ = _sweep(book, side, count * book.step)
            if _fits_min(book, priced):
                return Hedge(priced, reference, cost(priced))
        return None
