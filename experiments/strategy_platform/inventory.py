"""Inventory-spread decisions using two distinct, synthetic markets."""
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, localcontext

from experiments.two_leg.market import BPS, CALC_PRECISION, Book, decimal as D, quote

from .ledger import INVENTORY, ONE, ZERO, available, exposure, owned, scope

FEE_RATE = Decimal('.0005')
LOT = Decimal('.1')


@dataclass(frozen=True)
class InventoryBPProjection:
    before: Decimal
    after: Decimal
    threshold_bp: Decimal


@dataclass(frozen=True)
class InventoryBPPolicy:
    min_bp: Decimal = Decimal('30')
    max_bp: Decimal = Decimal('1000')
    reserve_ratio: Decimal = Decimal('0.05')
    curve_power: Decimal = Decimal('2')

    def __post_init__(self):
        for field in ('min_bp', 'max_bp', 'reserve_ratio', 'curve_power'):
            object.__setattr__(self, field, D(getattr(self, field)))
        if (not ZERO <= self.min_bp <= self.max_bp or not ZERO <= self.reserve_ratio < Decimal('.5')
                or self.curve_power <= ZERO):
            raise ValueError('无效的动态库存 BP 参数')

    def project(self, bitget, gate, quantity, *, buy_venue):
        """Project the same amount moving in opposite directions under the 1:1 model."""
        with localcontext() as context:
            context.prec = CALC_PRECISION
            bitget, gate, quantity = map(D, (bitget, gate, quantity))
            if (buy_venue not in ('bitget', 'gate') or min(bitget, gate) < ZERO or quantity <= ZERO
                    or quantity > (gate if buy_venue == 'bitget' else bitget)):
                raise ValueError('拟成交量超出可配平的两地库存')
            total = bitget + gate
            after = bitget + (quantity if buy_venue == 'bitget' else -quantity)
            # Compare imbalance in units before division, including trades that cross 50:50.
            before_gap, after_gap = abs(bitget - gate), abs(2 * after - total)
            threshold = self.min_bp
            if after_gap > before_gap:
                scale = total * (ONE - 2 * self.reserve_ratio)
                # A repeating ratio must not round the gate below an exactly equal edge.
                context.rounding = ROUND_CEILING
                z = min(ONE, after_gap / scale)
                threshold += (self.max_bp - self.min_bp) * z ** self.curve_power
            return InventoryBPProjection(bitget / total, after / total, threshold)


DEFAULT_BP_POLICY = InventoryBPPolicy()


def bp_policy(instance):
    settings = instance.get('inventory_bp_policy')
    return DEFAULT_BP_POLICY if settings is None else InventoryBPPolicy(**settings)


def exceeds_bp(proceeds, cost, threshold):
    """Strict comparison without first rounding a computed BP ratio."""
    with localcontext() as context:
        context.prec = 2 * CALC_PRECISION
        return (proceeds - cost) * BPS > cost * threshold


def fixture_book(market, now, scenario='normal'):
    venue = market['venue']
    if market['account'] == 'sim-directional':
        bid, ask, depth, step, minimum = '99', '101', '6', '.01', '5'
    else:
        bid, ask = ('89', '90') if venue == 'bitget' else ('105', '106')
        depth, step, minimum = '6', '.1', '20'
    if scenario == 'thin':
        depth = '.1' if venue != 'synthetic' else '.01'
    if scenario == 'reverse' and venue != 'synthetic':
        bid, ask = ('110', '111') if venue == 'bitget' else ('93', '94')
    if scenario == 'converging' and venue == 'bitget':
        bid, ask = '99', '100'
    stamp = now - 60 if scenario == 'stale' else now
    return Book(((bid, depth),), ((ask, depth),), stamp, step, '.01', step, minimum,
                complete=scenario != 'disconnect', fx='1' if scenario != 'incomparable' else '2',
                fx_at=now if scenario == 'incomparable' else None)


def _bounded(side, qty, price, book):
    sweep = quote(book, side, qty)
    if sweep is None or sweep.quantity < book.min_qty or sweep.quantity * sweep.limit < book.min_notional:
        return None
    if side == 'BUY' and sweep.limit > price:
        return None
    if side == 'SELL' and sweep.limit < price:
        return None
    return sweep


def _net_bp(sell, buy):
    return (sell * (ONE - FEE_RATE) / (buy * (ONE + FEE_RATE)) - ONE) * BPS


def _amount(value):
    return format(value.normalize(), 'f')


def _command(side, sweep, book):
    return dict(side=side, quantity=str(sweep.quantity), limit_price=str(sweep.limit), policy='IOC',
                reduce_only=False, notional_guard_price=str(book.bids[0][0] if side == 'SELL' else sweep.limit))


def hedge_limit(group, target):
    average = D(group['first_notional']) / D(group['first_qty'])
    return average * (ONE - FEE_RATE) / ((ONE + FEE_RATE) * (ONE + D(target['min_net_bp']) / BPS))


def hedge_conditions(state, instance, intent, group, now):
    """Explain the original inventory group's remaining buy using its own executed sell and market rules."""
    if not group or group['kind'] != 'INVENTORY' or not intent:
        return None
    first, paired = D(group['first_qty']), D(group['hedged_qty'])
    remaining = first - paired
    market = INVENTORY[1 if intent.get('unwind') else 0]
    info = dict(group=group['id'], venue=market['venue'], instrument=market['instrument'], firstFilled=str(first),
                paired=str(paired), mode='OFFLINE_REPLAY', observedAtMs=int(now*1000))
    originals = (state['orders'].get(oid, {}) for oid in group['order_ids'])
    pending_sides = {order.get('side') for order in originals
                     if order.get('status') in (None,'PENDING','WORKING','CANCEL_PENDING')}
    active_recovery = state['active_instance'] == instance['id'] and state['recovery_required']
    if pending_sides or (active_recovery and (remaining > 0 or group['status'] == 'DISPATCH_PENDING')):
        if not pending_sides or None in pending_sides or 'SELL' in pending_sides:
            info['firstFilled'] = None
        if not pending_sides or None in pending_sides or 'BUY' in pending_sides or info['firstFilled'] is None:
            info['paired'] = None
        return dict(info, state='CHECK_ORIGINAL', remaining=None,
                    nextStep='后台正在查本组原单。当前成交和余量待核对，收到回执后自动继续。')
    if remaining <= 0:
        return None
    info['remaining'] = str(remaining)
    scenario = state['market_scenario']
    if not instance['params'].get('fixture_comparable') or scenario in ('disconnect','mismatch','incomparable','stale'):
        return dict(info, state='MARKET_UNAVAILABLE', nextStep='等待两地盘口与账户重新核对后，继续处理本组余量。')
    book = fixture_book(market, now, scenario)
    book.validate(now)
    ceiling = (hedge_limit(group,intent['target']) // book.tick) * book.tick
    floor = (book.min_notional / remaining / book.tick).to_integral_value(rounding=ROUND_CEILING) * book.tick
    ask = book.asks[0][0]
    info.update(bestAsk=str(ask), minimumOrderUsdt=str(book.min_notional), minimumPriceForRemainder=format(floor,'f'),
                maxBuyPrice=format(ceiling,'f'), remainingAtAskUsdt=str(remaining * ask))
    if remaining < book.min_qty or remaining < book.step or floor > ceiling:
        return dict(info, state='NO_ELIGIBLE_ORDER', nextStep='按现有余量、最小单量和原限价无法配平。保留原组敞口，停止开新组。')
    if ask > ceiling:
        return dict(info, state='ABOVE_LIMIT', nextStep='当前卖一高于本组补腿上限。价格回到允许范围后，后台继续核对余量。')
    full = quote(book,'BUY',remaining)
    if full is not None and remaining * full.limit < book.min_notional:
        return dict(info, state='BELOW_MINIMUM', nextStep='当前余量金额低于市场最小单额。盘口满足金额和原限价后，后台自动续配。')
    return dict(info, state='CHECKING', nextStep='后台正在按原组核对可成交深度、可用资金和剩余数量。')


def plan(state, instance, target, now, *, group=None, unwind=False):
    """Return a protected first/hedge command, or a stable waiting reason."""
    scenario = state['market_scenario']
    if scenario == 'incomparable' or instance['params'].get('fixture_comparable') is not True:
        return None, '两个独立模拟标的的配比尚未核对', None
    if (scope(INVENTORY[0]), scope(INVENTORY[1])) != tuple(instance['market_ids']):
        return None, '库存示例仅允许其两个独立模拟市场', None
    buy_market, sell_market = tuple(reversed(INVENTORY)) if unwind else INVENTORY
    buy_key, sell_key = scope(buy_market), scope(sell_market)
    buy, sell = (fixture_book(market, now, scenario) for market in (buy_market, sell_market))
    try:
        buy.validate(now)
        sell.validate(now)
    except ValueError:
        return None, '库存盘口过期、缺失或不可用', None
    buy_cash, _ = available(state, buy_key)
    _, sell_base = available(state, sell_key)
    cap = D(instance['max_order_usdt'])
    threshold = D(target['min_net_bp'])
    best_bid, best_ask = sell.bids[0][0], buy.asks[0][0]
    if group is None:
        policy = bp_policy(instance)
        bitget, gate = (state['accounts'][scope(market)]['inventory'] for market in INVENTORY)
        room = D(instance['budget_usdt']) - exposure(state, instance)
        if unwind:
            quantities = (owned(state, instance, state['accounts'][sell_key]),
                          -owned(state, instance, state['accounts'][buy_key]))
            room_qty = min(quantities)
        else:
            room_qty = room / (best_bid + best_ask)
        target_qty = D(target['max_qty'])
        buy_unit_cost = best_ask * Decimal('1.001')
        depth = min(sum((s for _, s in sell.bids), ZERO), sum((s for _, s in buy.asks), ZERO))
        qty = min(target_qty, sell_base, buy_cash / buy_unit_cost, room_qty, cap / max(best_bid, best_ask), depth)
        qty = max(ZERO, qty // LOT * LOT)
        minimum = max(buy.min_qty, sell.min_qty, buy.min_notional / best_ask, sell.min_notional / best_bid)
        minimum = (minimum / LOT).to_integral_value(rounding=ROUND_CEILING) * LOT
        if qty < minimum:
            if room_qty < minimum and not unwind:
                needed = minimum * (best_bid + best_ask)
                reason = f'策略剩余额度 {_amount(max(room, ZERO))} USDT，当前两腿最小一组合计需要 {_amount(needed)} USDT。'
            elif room_qty < minimum:
                reason = f'可成对退出的归属库存为 {_amount(max(room_qty, ZERO))}，当前最小配平量为 {_amount(minimum)}。'
            elif sell_base < minimum:
                reason = f'{sell_market["venue"].title()} 可卖库存为 {_amount(sell_base)}，当前最小配平量为 {_amount(minimum)}。'
            elif buy_cash < minimum * buy_unit_cost:
                reason = f'{buy_market["venue"].title()} 可用资金为 {_amount(buy_cash)} USDT，买腿含费用预留至少需要 {_amount(minimum * buy_unit_cost)} USDT。'
            elif cap < minimum * max(best_ask, best_bid):
                reason = f'每腿上限为 {_amount(cap)} USDT，当前最小配平量较贵的一腿需要 {_amount(minimum * max(best_ask, best_bid))} USDT。'
            elif target_qty < minimum:
                reason = f'每组数量上限为 {_amount(target_qty)}，当前最小配平量为 {_amount(minimum)}。'
            else:
                reason = f'两腿可共同成交的盘口深度为 {_amount(depth)}，当前最小配平量为 {_amount(minimum)}。'
            return None, reason, None
        largest = qty
        if unwind:
            batches = (room_qty / largest).to_integral_value(rounding=ROUND_CEILING)
            if room_qty < batches * minimum:
                return None, '按当前每腿上限和两地最小单额，分批退出会留下无法成交的余量。后台等待盘口恢复。', None
        bp = _net_bp(best_bid, best_ask)
        dynamic_blocked = False
        while qty >= minimum:
            if unwind:
                remaining = room_qty - qty
                batches = (remaining / largest).to_integral_value(rounding=ROUND_CEILING)
                # Each later tranche must fit the same cap and both market minima.
                if remaining < batches * minimum:
                    qty -= LOT
                    continue
            buy_quote, sell_quote = quote(buy, 'BUY', qty), quote(sell, 'SELL', qty)
            if buy_quote is not None and sell_quote is not None:
                cost, proceeds = qty * buy_quote.limit, qty * sell_quote.limit
                net_cost = cost * (ONE + FEE_RATE)
                net_proceeds = proceeds - qty * best_bid * FEE_RATE
                bp = (net_proceeds / net_cost - ONE) * BPS
                if (buy.min_notional <= cost <= cap and sell.min_notional <= proceeds
                        and cost * Decimal('1.001') <= buy_cash and bp >= threshold
                        and (unwind or cost + qty * best_bid <= room)):
                    projection = policy.project(bitget, gate, qty, buy_venue=buy_market['venue'])
                    if exceeds_bp(net_proceeds, net_cost, projection.threshold_bp):
                        hedge_reserve = dict(account_id=buy_key, quote=str(cost * Decimal('1.001')),
                                             base='0', risk='0' if unwind else str(cost))
                        return (sell_key, _command('SELL', sell_quote, sell), sell, hedge_reserve), None, str(bp)
                    dynamic_blocked = True
            qty -= LOT
        reason = ('扣费净价差未严格超过成交后库存动态 BP 门槛' if dynamic_blocked
                  else '含双边模拟费用的深度价差、资金或最小订单条件不足')
        return None, reason, str(bp)
    residual = D(group['first_qty']) - D(group['hedged_qty'])
    if residual <= 0:
        return None, None, None
    price = D(group['first_notional']) / D(group['first_qty'])
    limit = hedge_limit(group,target)
    qty = min(residual, buy_cash / (best_ask * Decimal('1.001')), cap / best_ask,
              sum((s for _, s in buy.asks), ZERO))
    qty = max(ZERO, qty // LOT * LOT)
    sweep = _bounded('BUY', qty, limit, buy) if qty else None
    if sweep is None:
        return None, '首腿已经成交，余量等待最小额、价格或资金条件', str(_net_bp(price, best_ask))
    return (buy_key, _command('BUY', sweep, buy), buy, None), None, str(_net_bp(price, sweep.limit))
