"""Bind a single FOK completion to two terminal originals and their verified outstanding quantity."""
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from hashlib import sha256
import json

from nautilus_trader.model.enums import OrderSide, OrderStatus, TimeInForce
from nautilus_trader.model.events import OrderFilled

from .production_policy import MIN_LEG, QUANTITY_GRID, ZERO
from .venue_execution import SYMBOLS


READ_ONLY_REASONS = frozenset(('PRODUCTION_REMAINDER_BELOW_MINIMUM','PRODUCTION_REMAINDER_NO_EXACT_QUANTITY'))


def original_pair(plan, orders):
    if (len(orders) != 2 or plan.get('hedgePolicy') or plan.get('coverBuy')
            or not plan.get('strategyVersion') or not plan.get('hedgeEnvelope')):
        return False
    first, second = orders
    ids = [plan['group']+'-'+venue for venue in (plan['sell'], plan['buy'])]
    if ([str(order.client_order_id) for order in orders] != ids or plan['ids'][:2] != ids
            or first.instrument_id != SYMBOLS[plan['sell']] or second.instrument_id != SYMBOLS[plan['buy']]
            or first.side != OrderSide.SELL or second.side != OrderSide.BUY
            or any(order.time_in_force != TimeInForce.FOK or order.venue_order_id is None for order in orders)):
        return False
    try:
        first_filled, hedge_quantity = Decimal(plan['firstFilled']), Decimal(plan['hedgeQuantity'])
    except (KeyError, TypeError, InvalidOperation):
        return False
    return (first.status in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.EXPIRED)
            and second.status in (OrderStatus.CANCELED, OrderStatus.EXPIRED)
            and first.filled_qty.as_decimal() == first_filled > ZERO
            and ZERO < second.filled_qty.as_decimal() < second.quantity.as_decimal() == hedge_quantity)


def review(plan, orders, exposure, factor, *, revision, installation, base_fees, stopped=None):
    """Quantities and venue fills must still match when the owner's decision reaches the signer."""
    if not original_pair(plan, orders) or exposure is None or exposure >= ZERO or factor <= ZERO:
        return None
    second = orders[1]
    previous = second.filled_qty.as_decimal()
    cap = min(second.quantity.as_decimal(), Decimal(plan['hedgeEnvelope']['quantity']))
    remaining = -exposure
    available = cap - previous
    first = orders[0].filled_qty.as_decimal()
    if (available <= ZERO or factor > 1 or
            Fraction(remaining) != Fraction(first)-Fraction(previous)+sum(map(Fraction,base_fees.values()))):
        return None
    limit = str(min(second.price.as_decimal(), Decimal(plan['hedgeEnvelope']['limit'])))
    terms = dict(limit=limit,firstFilled=str(orders[0].filled_qty),secondFilled=str(second.filled_qty))
    lots = Fraction(remaining) / (Fraction(factor) * Fraction(QUANTITY_GRID))
    if lots.denominator != 1 or Fraction(remaining) > Fraction(available)*Fraction(factor):
        return dict(terms,reason='PRODUCTION_REMAINDER_NO_EXACT_QUANTITY',netRemaining=format(remaining,'f'),
                    originalBuyCap=format(cap,'f'),originalRemainingCap=format(available,'f'),
                    quantityGrid=str(QUANTITY_GRID),netBuyFactor=format(factor,'f'),
                    sellBaseFee=format(base_fees[plan['sell']],'f'),buyBaseFee=format(base_fees[plan['buy']],'f'))
    quantity = str(QUANTITY_GRID * lots.numerator)
    terms['quantity'] = quantity
    notional = Decimal(quantity)*Decimal(limit)
    if notional<MIN_LEG:
        return dict(terms,reason='PRODUCTION_REMAINDER_BELOW_MINIMUM',
                    notionalUsdt=format(notional.normalize(),'f'),minLegUsdt=str(MIN_LEG))
    fills = [[str(order.venue_order_id), str(order.client_order_id), order.status.name,
              sorted((str(e.trade_id), str(e.last_qty), str(e.last_px), str(e.commission))
                     for e in order.events if isinstance(e, OrderFilled))] for order in orders]
    proof = [revision, installation, plan['group'], plan['strategyVersion'], plan['sell'], plan['buy'],
             fills, quantity, limit]
    if stopped is not None:
        # New consent applies to the same reserved bytes and cannot replay the previous decision.
        proof.append([stopped['requestId'], stopped['review'], stopped['wireSha256']])
    digest = sha256(json.dumps(proof, separators=(',', ':')).encode('ascii')).hexdigest()
    return dict(terms, review=digest)
