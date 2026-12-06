"""Plan-level P&L from confirmed fills, booked cash flows, and offline depth."""
from collections.abc import Mapping
from decimal import localcontext

from . import market
from .model import LEGS, ZERO, direction, reverse, timestamp


def _text(value):
    return None if value is None else format(value, 'f')


def _amount(value):
    return None if value is None else market.decimal(value)


def _unique_fills(rows):
    seen = {}
    for fill in rows:
        key = fill.get('order_id'), fill.get('trade_id')
        if None not in key:
            facts = (fill['leg'], fill['phase'], fill['side'], market.decimal(fill['qty']),
                     market.decimal(fill['price_usdt']), _amount(fill.get('fee_usdt')), fill.get('liquidity'))
            if key in seen:
                if facts != seen[key]:
                    raise ValueError('conflicting_accounting_fill')
                continue
            seen[key] = facts
        yield fill


def _leg_totals(rows, open_side):
    opening_qty = opening_value = remaining = basis = realized = ZERO
    closing_qty = closing_value = ZERO
    fees = {'MAKER': ZERO, 'TAKER': ZERO, 'UNCLASSIFIED': ZERO}
    complete = dict.fromkeys(fees, True)
    for fill in rows:
        qty, price = market.decimal(fill['qty']), market.decimal(fill['price_usdt'])
        phase, side = fill['phase'], fill['side']
        if qty <= ZERO or price <= ZERO:
            raise ValueError('invalid_accounting_fill')
        if phase == 'OPEN' and side == open_side:
            value = qty * price
            opening_qty += qty
            opening_value += value
            remaining += qty
            basis += value
        elif phase == 'CLOSE' and side == reverse(open_side) and qty <= remaining:
            closing_qty += qty
            closing_value += qty * price
            released = basis if qty == remaining else basis * qty / remaining
            realized += direction(open_side) * (price * qty - released)
            remaining -= qty
            basis -= released
        else:
            raise ValueError('invalid_accounting_fill_direction_or_quantity')
        role = fill.get('liquidity') or 'UNCLASSIFIED'
        if role not in fees:
            raise ValueError('invalid_accounting_liquidity')
        fee = _amount(fill.get('fee_usdt'))
        if fee is None:
            complete[role] = False
        else:
            fees[role] += fee
        if role == 'UNCLASSIFIED':
            # The value can be known while its Maker/Taker attribution is missing.
            complete['MAKER'] = False
            complete['TAKER'] = False

    fees_complete = all(fill.get('fee_usdt') is not None for fill in rows)
    return dict(opening_qty=opening_qty, opening_average=opening_value / opening_qty if opening_qty else None,
                closing_qty=closing_qty, closing_value=closing_value,
                remaining=remaining, basis=basis, realized=realized, fees=fees,
                fee_maker=fees['MAKER'] if complete['MAKER'] else None,
                fee_taker=fees['TAKER'] if complete['TAKER'] else None,
                fee_total=sum(fees.values(), ZERO) if fees_complete else None)


def _cashflows(rows, coverage):
    seen = {}
    known = dict(funding_received=ZERO, funding_paid=ZERO, interest=ZERO, other_cost=ZERO)
    complete = {kind: coverage.get(kind) is True for kind in ('FUNDING', 'BORROW', 'OTHER')}
    rate_totals = {leg: dict(received=ZERO, paid=ZERO) for leg in LEGS}
    funding_by_leg = {leg: dict(received=ZERO, paid=ZERO) for leg in LEGS}
    missing_rates = set()
    for row in rows:
        leg, kind = row['leg'], row['kind']
        if leg not in LEGS or kind not in complete or not row['id']:
            raise ValueError('invalid_accounting_cashflow')
        key = leg, kind, row['id']
        amount = _amount(row.get('amount_usdt'))
        rate = _amount(row.get('rate_bp')) if kind == 'FUNDING' else None
        facts = amount, rate
        if key in seen:
            if facts != seen[key]:
                raise ValueError('conflicting_accounting_cashflow')
            continue
        seen[key] = facts
        if amount is None:
            complete[kind] = False
        elif kind == 'FUNDING':
            flow = 'received' if amount >= ZERO else 'paid'
            known[f'funding_{flow}'] += abs(amount)
            funding_by_leg[leg][flow] += abs(amount)
            if amount and rate is None:
                missing_rates.add((leg, flow))
            elif amount:
                rate_totals[leg][flow] += abs(rate)
        else:
            known['interest' if kind == 'BORROW' else 'other_cost'] -= amount

    categories = {'funding_received': 'FUNDING', 'funding_paid': 'FUNDING',
                  'interest': 'BORROW', 'other_cost': 'OTHER'}
    values = {key: amount if complete[categories[key]] else None for key, amount in known.items()}
    rates = {leg: {flow: _text(total) if complete['FUNDING'] and (leg, flow) not in missing_rates else None
                   for flow, total in flows.items()} for leg, flows in rate_totals.items()}
    by_leg = {leg: {flow: total if complete['FUNDING'] else None for flow, total in flows.items()}
              for leg, flows in funding_by_leg.items()}
    return values, known, rates, by_leg


def _validated_books(plan, books, now):
    valid = {}
    for key, info in plan['legs'].items():
        book = books.get(key)
        if book is None:
            continue
        if info['symbol'].rsplit('/', 1)[-1] != 'USDT' and book.fx_at is None:
            continue
        try:
            book.validate(now)
        except ValueError:
            continue
        valid[key] = book
    return valid


def _close_quote(book, side, qty):
    if book is None or qty <= ZERO or qty < book.min_qty or not market._on_grid(qty, book.step):
        return None
    priced = market.quote(book, side, qty)
    return priced if priced is not None and qty * priced.limit >= book.min_notional else None


def _pnl(leg, open_side, qty, exit_price):
    return direction(open_side) * qty * (exit_price - leg['basis'] / leg['remaining'])


def _exit_estimate(plan, legs, books, realized, booked_net, rates, synced, close_limit):
    result = dict(coverage=None, covered_quantity=None, gross=None, fees=None, net=None,
                  gross_scope=None, covered_open_net_before_booked_costs=None,
                  scenario_gross=None, scenario_fees=None, scenario_net=None, scenario_basis=None)
    quantities = [legs[key]['remaining'] for key in LEGS]
    largest_position = max(quantities)
    if not largest_position or not synced or set(books) != set(LEGS):
        return result

    close_sides = {key: reverse(plan['legs'][key]['side']) for key in LEGS}
    depth = [sum((size for _, size in (books[key].asks if close_sides[key] == 'BUY' else books[key].bids)), ZERO)
             for key in LEGS]
    step = market._common_step(books['A'].step, books['B'].step)
    upper = min(*quantities, *depth)
    if close_limit is not None:
        upper = min(upper, close_limit)
    high = market._lot_count(upper, step)
    sell_book = next(books[key] for key in LEGS if close_sides[key] == 'SELL')
    for count in market._minimum_candidates(high, step, sell_book):
        qty = count * step
        prices = {key: _close_quote(books[key], close_sides[key], qty) for key in LEGS}
        if all(priced is not None for priced in prices.values()):
            break
    else:
        result.update(coverage=ZERO, covered_quantity=ZERO)
        return result

    full = qty == largest_position
    close = {key: priced.average_usdt for key, priced in prices.items()}

    def gross_at(prices_usdt):
        return sum((_pnl(legs[key], plan['legs'][key]['side'], qty, prices_usdt[key]) for key in LEGS), ZERO)

    def fees_at(prices_usdt):
        if any(rates[key] is None for key in LEGS):
            return None
        return sum((qty * prices_usdt[key] * rates[key] / market.BPS for key in LEGS), ZERO)

    def net(gross, fees):
        return gross + booked_net - fees if full and booked_net is not None and fees is not None else None

    covered_open = gross_at(close)
    gross = covered_open + realized if full else covered_open
    fees = fees_at(close)
    result.update(coverage=qty / largest_position, covered_quantity=qty, gross=gross, fees=fees,
                  net=net(gross, fees), gross_scope='WHOLE_PLAN_PRICE' if full else 'COVERED_OPEN_PRICE',
                  covered_open_net_before_booked_costs=covered_open - fees if fees is not None else None)
    rules = plan.get('closing')
    if rules is not None and rules.get('edge_bp') is not None:
        buy, sell = ('A', 'B') if close_sides['A'] == 'BUY' else ('B', 'A')
        ratio = market.ONE + market.decimal(rules['edge_bp']) / market.BPS
        if ratio > ZERO:
            hypothetical = {buy: close[buy], sell: close[buy] * ratio}
            scenario_gross = gross_at(hypothetical) + (realized if full else ZERO)
            scenario_fees = fees_at(hypothetical)
            result.update(scenario_gross=scenario_gross, scenario_fees=scenario_fees,
                          scenario_net=net(scenario_gross, scenario_fees),
                          scenario_basis='CONDITIONAL_CURRENT_BUY_VWAP_AT_CLOSE_EDGE')
    return result


def _funding_prediction(prediction, now, money):
    legs = {}
    raw_amounts = []
    next_times = []
    for key in LEGS:
        data = prediction.get(key)
        next_at = data.get('next_at') if data is not None else None
        if data is None or (next_at is not None and timestamp(next_at) <= now):
            legs[key] = None
            raw_amounts.append(None)
            next_times.append(None)
            continue
        value = _amount(data.get('amount_usdt'))
        raw_amounts.append(value)
        next_times.append(next_at)
        legs[key] = dict(amount=money(value), rate_bp=_text(_amount(data.get('rate_bp'))), next_at=next_at)
    combined_at = next_times[0] if next_times[0] == next_times[1] else None
    total = sum(raw_amounts, ZERO) if combined_at is not None and None not in raw_amounts else None
    return dict(amount=money(total), rate_bp=None, next_at=combined_at, per_leg=legs)


def summarize(plan, books, now, *, exit_fee_bps=None, display_fx=None, close_limit=None):
    """Use current FX only to display the USDT-normalized ledger as of ``now``."""
    if plan is None:
        return {}
    with localcontext() as context:
        context.prec = market.CALC_PRECISION
        return _summarize(plan, books, now, exit_fee_bps, display_fx, close_limit)


def _summarize(plan, books, now, exit_fee_bps, display_fx, close_limit):
    display = plan.get('display_currency', 'USDT')
    fx = market.ONE if display == 'USDT' else _amount(display_fx)
    if fx is not None and fx <= ZERO:
        fx = None

    def money(value):
        return _text(value * fx) if value is not None and fx is not None else None

    rows = list(_unique_fills(plan.get('fills', ())))
    if any(row['leg'] not in LEGS for row in rows):
        raise ValueError('invalid_accounting_leg')
    legs = {key: _leg_totals([row for row in rows if row['leg'] == key], plan['legs'][key]['side'])
            for key in LEGS}
    cash, known_cash, actual_funding_rates, actual_funding_amounts = _cashflows(
        plan.get('cashflows', ()), plan.get('cashflow_coverage') or {})
    valid_books = _validated_books(plan, books, now)
    positions = plan.get('position_base') or {}
    synced = not plan.get('needs_sync') and all(
        key in positions and market.decimal(positions[key]) == legs[key]['remaining'] * direction(plan['legs'][key]['side'])
        for key in LEGS
    )

    per_leg = {}
    pnl = {}
    for key in LEGS:
        leg, side = legs[key], plan['legs'][key]['side']
        priced = _close_quote(valid_books.get(key), reverse(side), leg['remaining']) if synced else None
        pnl[key] = (_pnl(leg, side, leg['remaining'], priced.average_usdt) if priced is not None
                    else ZERO if not leg['remaining'] and synced else None)
        per_leg[key] = dict(open_average=money(leg['opening_average']), realized_pnl=money(leg['realized']),
                            unrealized_pnl=money(pnl[key]), price_pnl=money(pnl[key]),
                            fee_maker=money(leg['fee_maker']), fee_taker=money(leg['fee_taker']),
                            position_base=_text(_amount(positions.get(key))), closed_quantity=_text(leg['closing_qty']),
                            exit_average=money(priced.average_usdt if priced is not None else None))

    def sum_complete(values):
        return None if any(value is None for value in values) else sum(values, ZERO)

    fees = {key: sum_complete([leg[key] for leg in legs.values()]) for key in ('fee_maker', 'fee_taker', 'fee_total')}
    realized = sum((leg['realized'] for leg in legs.values()), ZERO)
    booked_net = (cash['funding_received'] - cash['funding_paid'] - cash['interest'] - cash['other_cost'] - fees['fee_total']
                  if None not in cash.values() and fees['fee_total'] is not None else None)
    rates = {key: _amount(exit_fee_bps.get(key) if isinstance(exit_fee_bps, Mapping) else exit_fee_bps) for key in LEGS}
    exit_value = _exit_estimate(plan, legs, valid_books, realized, booked_net, rates, synced, close_limit)
    for key, value in exit_value.items():
        if key in ('coverage', 'covered_quantity'):
            exit_value[key] = _text(value)
        elif key not in ('gross_scope', 'scenario_basis'):
            exit_value[key] = money(value)

    buy, sell = ('A', 'B') if plan['legs']['A']['side'] == 'BUY' else ('B', 'A')
    opening_bp = closing_bp = None
    if legs[buy]['opening_qty'] == legs[sell]['opening_qty'] and legs[buy]['opening_qty'] > ZERO:
        opening_bp = (legs[sell]['opening_average'] / legs[buy]['opening_average'] - market.ONE) * market.BPS
    if legs[buy]['closing_qty'] == legs[sell]['closing_qty'] and legs[buy]['closing_qty'] > ZERO:
        closing_bp = (legs[buy]['closing_value'] / legs[sell]['closing_value'] - market.ONE) * market.BPS

    return dict(display_currency=display, valuation_at=float(now), valuation_fx=_text(fx),
                position_reconciled=synced, actual_funding_received=money(cash['funding_received']),
                actual_funding_paid=money(cash['funding_paid']), actual_funding_rate_bp=actual_funding_rates,
                actual_funding_by_leg={leg: {flow: money(total) for flow, total in flows.items()}
                                       for leg, flows in actual_funding_amounts.items()},
                interest=money(cash['interest']),
                other_cost=money(cash['other_cost']), predicted_funding=_funding_prediction(
                    plan.get('funding_prediction') or {}, now, money),
                fee_maker=money(fees['fee_maker']), fee_taker=money(fees['fee_taker']),
                actual_fee_total=money(fees['fee_total']), realized_pnl=money(realized),
                unrealized_pnl=money(sum_complete(list(pnl.values()))), per_leg=per_leg,
                opening_spread_bp=_text(opening_bp), closing_spread_bp=_text(closing_bp), exit=exit_value,
                known_booked_subtotals={**{key: money(value) for key, value in known_cash.items()},
                    'fees': money(sum((sum(leg['fees'].values(), ZERO) for leg in legs.values()), ZERO))})
