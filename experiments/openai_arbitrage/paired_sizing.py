"""Ordered native lots for the two supported, same-underlying USDT spot instruments."""
from decimal import Decimal, localcontext
from fractions import Fraction
import json

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderFilled

from .once_run import BASE, FEE_COMPONENTS_KEY
from .production_risk import require


ZERO = Decimal(0)
ONE = Decimal(1)
STEP = Decimal('0.0001')


def _floor_lot(amount):
    return (Fraction(amount) // Fraction(STEP)) * STEP


def gross_hedge_target(plan, filled, value=None):
    """Total authorized B units for this cumulative gross A fill, rounded once."""
    rule=plan.get('pairedSizing')
    if rule is None:
        target=Fraction(filled)
    elif rule['mode']=='EQUAL_NOTIONAL':
        require(value is not None and value>=0, 'PAIRED_FILL_VALUE_REQUIRED')
        target=Fraction(value)/Fraction(Decimal(rule['secondPrice']))
    else:
        target=Fraction(filled)*Fraction(int(rule['ratioNumerator']),int(rule['ratioDenominator']))
    return _floor_lot(target)


def check_fill_progress(order, observation, filled, value):
    """Only newly filled units at prices allowed by this limit can add trade value."""
    earlier = Decimal(observation['filled'])
    require(filled >= earlier, 'PRODUCTION_FIRST_LEG_RECONCILIATION_CHANGED')
    recorded = observation.get('value')
    if recorded is not None:
        require(value is not None, 'PAIRED_FILL_VALUE_CONFLICT')
        added_value = value - Decimal(recorded)
        if filled == earlier:
            require(added_value == ZERO, 'PAIRED_FILL_VALUE_CONFLICT')
        else:
            limit = (filled - earlier) * order.price.as_decimal()
            within_limit = added_value <= limit if order.side == OrderSide.BUY else added_value >= limit
            require(added_value > ZERO and within_limit, 'PAIRED_FILL_VALUE_CONFLICT')


def _depth_price(levels, quantity):
    for level in levels:
        quantity -= level.quantity
        if quantity <= 0:
            return level.price
    return None


def _notional_order(levels, budget, *, sell=False):
    # Every possible fill of this limit order must remain within the fixed principal.
    depth = ZERO
    best = ZERO
    for level in levels:
        depth += level.quantity
        ceiling=levels[0].price if sell else level.price
        quantity = min(_floor_lot(depth),_floor_lot(Fraction(budget)/Fraction(ceiling)))
        if quantity > best:
            best = quantity
    return best


def candidates(rule, books, factors, *, fixed=None):
    first = rule['first']
    other = rule['sell'] if first==rule['buy'] else rule['buy']
    levels = {v:(books[v].asks if v==rule['buy'] else books[v].bids) for v in (first,other)}
    sizing = rule['sizeRule']
    close = rule['action']=='CLOSE'
    if fixed is not None:
        original=fixed.sizing
        if original is None:
            return None
        quantities={v:Decimal(original[k]) for v,k in ((first,'firstGross'),(other,'secondGross'))}
    elif close:
        owned=rule['qtyByVenue']
        if not all(owned.get(v,0)>0 for v in (first,other)):
            return None
        first_net=min(owned[first],rule['quantity'])
        first_qty=_floor_lot(Fraction(first_net)/Fraction(factors[first]))
        second_net=Fraction(first_qty)*Fraction(factors[first])*Fraction(owned[other])/Fraction(owned[first])
        quantities={first:first_qty,other:_floor_lot(second_net/Fraction(factors[other]))}
    elif sizing['mode']=='QUANTITY_RATIO':
        first_qty=Decimal(sizing['firstQuantity'])
        other_gross=Fraction(first_qty)*Fraction(Decimal(sizing['secondPerFirst']))
        quantities={first:first_qty,other:_floor_lot(other_gross)}
    else:
        budget=Decimal(sizing['firstNotionalUsdt'])
        first_qty=_notional_order(levels[first],budget,sell=first==rule['sell'])
        first_price=_depth_price(levels[first],first_qty)
        if first_price is None:
            return None
        second_qty=_notional_order(levels[other],first_qty*first_price,sell=other==rule['sell'])
        quantities={first:first_qty,other:second_qty}
    if min(quantities.values())<=0:
        return None
    p1=_depth_price(levels[first],quantities[first])
    p2=_depth_price(levels[other],quantities[other])
    if p1 is None or p2 is None:
        return None
    if fixed:
        p1,p2=(fixed.buy_price,fixed.sell_price) if first==rule['buy'] else (fixed.sell_price,fixed.buy_price)
    qty1,qty2=quantities[first],quantities[other]
    if close:
        owned=rule['qtyByVenue']
        ratio=Fraction(owned[other])/Fraction(owned[first])
    elif sizing['mode']=='QUANTITY_RATIO':
        ratio=Fraction(Decimal(sizing['secondPerFirst']))
    else:
        ratio=None
    plan=dict(mode='EXACT_HOLDINGS' if close else sizing['mode'],firstVenue=first,secondVenue=other,
              firstGross=str(qty1),secondGross=str(qty2),firstPrice=str(p1),secondPrice=str(p2),
              firstFactor=str(factors[first]),secondFactor=str(factors[other]))
    for venue,key in ((first,'firstCap'),(other,'secondCap')):
        value=rule.get('legCaps',{}).get(venue)
        plan[key]=None if value is None else str(value)
    if ratio is not None:
        plan.update(ratioNumerator=str(ratio.numerator),ratioDenominator=str(ratio.denominator))
    return quantities,plan


def authorized_first(rule,plan,venue,quantity,price):
    if not isinstance(plan,dict) or venue!=rule['first'] or plan.get('firstVenue')!=venue:
        return False
    if quantity!=Decimal(plan['firstGross']) or price!=Decimal(plan['firstPrice']):
        return False
    cap=rule.get('legCaps',{}).get(venue)
    if cap is not None and quantity*price>cap:
        return False
    if rule['action']=='CLOSE':
        return (plan['mode']=='EXACT_HOLDINGS' and
                quantity*Decimal(plan['firstFactor'])<=rule['qtyByVenue'][venue])
    sizing=rule['sizeRule']
    if plan['mode']!=sizing['mode']:
        return False
    if sizing['mode']=='QUANTITY_RATIO':
        return (quantity==Decimal(sizing['firstQuantity']) and
                Fraction(int(plan['ratioNumerator']),int(plan['ratioDenominator']))==Fraction(Decimal(sizing['secondPerFirst'])))
    return quantity*price<=Decimal(sizing['firstNotionalUsdt'])


def movements(orders,fees):
    total={venue:ZERO for venue in BASE}
    for venue,order in orders:
        sign=ONE if order.side==OrderSide.BUY else -ONE
        total[venue]+=sign*order.filled_qty.as_decimal()
        for fill in order.events:
            if isinstance(fill,OrderFilled):
                total[venue]-=sum((a for asset,a in fees[venue][str(fill.trade_id)] if asset==BASE[venue]),ZERO)
    return total


def lot_balance(plan,orders,fees):
    """Track each venue independently. Only the unfilled part of the authorized ratio is actionable."""
    with localcontext() as context:
        context.prec=80
        rule=plan['pairedSizing']
        first,other=rule['firstVenue'],rule['secondVenue']
        sign=ONE if plan['firstSide']=='BUY' else -ONE
        position=movements(orders,fees)
        original=orders[0][1]
        filled=original.filled_qty.as_decimal()
        raw=movements([orders[0]],fees)[first]*sign
        first_left=position[first]*sign
        second_done=-position[other]*sign
        net_first=raw
        gross_policy=plan.get('hedgeSizingBasis')=='GROSS_FILL'
        if gross_policy:
            # A same-venue exit consumes this group's actual inventory. Convert its
            # remaining share to gross A units only when computing the target for B.
            require(net_first>0 or filled==first_left==0,'PAIRED_OWNERSHIP_UNVERIFIED')
            first_left=Fraction(first_left)*Fraction(filled)/Fraction(net_first) if net_first else Fraction(0)
            second_done=sum((o.filled_qty.as_decimal() for v,o in orders if v==other),ZERO)
            raw=filled
        require(first_left>=0 and second_done>=0 and raw>=first_left,'PAIRED_OWNERSHIP_UNVERIFIED')
        if raw==0:
            require(filled==first_left==second_done==0,'PAIRED_OWNERSHIP_UNVERIFIED')
            return dict(group=plan['group'],exposure=ZERO,firstRemaining=ZERO,secondRemaining=ZERO,
                        movements=position,rounding=ZERO,firstNet=ZERO)
        # The reference is the second-leg limit frozen with this order. A price
        # improvement on the first fill changes the actual equal-notional target.
        ratio=(Fraction(sum((f.last_qty.as_decimal()*f.last_px.as_decimal() for f in original.events
                             if isinstance(f,OrderFilled)),ZERO))/Fraction(raw)/Fraction(Decimal(rule['secondPrice']))
               if rule['mode']=='EQUAL_NOTIONAL' else Fraction(int(rule['ratioNumerator']),int(rule['ratioDenominator'])))
        require(ratio>0,'PAIRED_SIZING_UNVERIFIED')
        second_factor=ONE if gross_policy else Decimal(rule['secondFactor'])
        gross_target=_floor_lot(Fraction(first_left)*ratio/Fraction(second_factor))
        target=gross_target*second_factor
        delta=target-second_done
        require(delta>=ZERO,'PAIRED_HEDGE_OVERFILLED')
        exact_target=Fraction(first_left)*ratio
        rounding=Decimal(exact_target.numerator)/Decimal(exact_target.denominator)-target
        first_remaining=Fraction(0) if not delta and target>0 else Fraction(first_left)
        if delta and second_done:
            first_remaining=max(Fraction(0),first_remaining-Fraction(second_done)/ratio)
        if gross_policy:
            first_remaining*=Fraction(net_first)/Fraction(filled)
        first_remaining=Decimal(first_remaining.numerator)/Decimal(first_remaining.denominator)
        # If the entire first fill cannot make one hedge lot, preserve the unclosed original leg.
        exposure=delta/second_factor if delta else ZERO
        if first_left and not target and not second_done:
            exposure=rounding/second_factor
        return dict(group=plan['group'],exposure=sign*exposure,firstRemaining=first_remaining,secondRemaining=exposure,
                    movements=position,rounding=rounding,firstNet=net_first)


def first_unit_cash(plan,balance,cash,buy_cost):
    first_cash=buy_cost if plan['firstSide']=='BUY' else cash+buy_cost
    require(first_cash>0 or not balance['firstNet'],'PAIRED_FIRST_CASH_UNVERIFIED')
    with localcontext() as context:
        context.prec=80
        return first_cash/balance['firstNet'] if balance['firstNet'] else ZERO


def verify_closed_lots(plan,orders,fields,expected,rounding):
    from .venue_execution import SYMBOLS
    tagged=[]
    fees={venue:{} for venue in BASE}
    for order in orders:
        venue=next((venue for venue,symbol in SYMBOLS.items() if symbol==order.instrument_id),None)
        require(venue is not None,'PAIRED_OWNERSHIP_UNVERIFIED')
        raw=fields.get(FEE_COMPONENTS_KEY+str(order.client_order_id))
        if order.filled_qty.as_decimal():
            require(raw is not None,'PAIRED_FEE_UNVERIFIED')
        for trade,items in json.loads(raw or '{}').items():
            require(trade not in fees[venue],'PAIRED_OWNERSHIP_UNVERIFIED')
            fees[venue][trade]=[(asset,Decimal(cost)) for asset,cost in items]
        tagged.append((venue,order))
    balance=lot_balance(plan,tagged,fees)
    require(balance['exposure']==0 and balance['movements']==expected and
            balance['rounding']==rounding,'PAIRED_OWNERSHIP_UNVERIFIED')


def settled_pnl(plan,positions,cash_by_venue,cash,previous,first_unit_cash):
    """Recognize matched spot quantity and carry the actual cost of directional inventory until reversed."""
    with localcontext() as context:
        context.prec=80
        buy,sell=plan['buy'],plan['sell']
        bought,sold=positions[buy],-positions[sell]
        # A same-venue break-even exit and a cross quote may share one group. Net base
        # movements still identify the excess inventory. Charge all recorded cash/fees.
        net=bought-sold
        if not net:
            return cash,previous
        first_buy=plan['firstVenue']==buy
        if (net>0)==first_buy:
            unit=first_unit_cash
        else:
            principal=abs(cash_by_venue[buy if net>0 else sell])
            actual=bought if net>0 else sold
            require(actual>0 and principal>0,'PAIRED_INVENTORY_BASIS_UNVERIFIED')
            unit=principal/actual
        prior_qty=Decimal(previous.get('quantity','0'))
        prior_basis=Decimal(previous.get('cashBasis','0'))
        carrying=net*unit
        pnl=cash+carrying
        if prior_qty*net<0:
            offset=min(abs(prior_qty),abs(net))
            prior_unit=prior_basis/prior_qty
            pnl+=offset*(unit-prior_unit)*(ONE if prior_qty>0 else -ONE)
            leftover=prior_qty+net
            carrying=leftover*(unit if leftover*net>0 else prior_unit)
        else:
            carrying+=prior_basis
        return pnl,dict(quantity=str(prior_qty+net),cashBasis=str(carrying))
