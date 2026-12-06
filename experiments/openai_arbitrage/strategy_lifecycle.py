"""Durable, strategy-scoped freeze and finish of the current pair."""
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from hashlib import sha256

from nautilus_trader.model.enums import OrderSide

from .once_run import _order
from .production_controls import COMMAND, PAIR_HALTS, RECEIPT, canonical, group_alias, read_control
from .paired_workflow import CLOSE, CONTROL
from .production_journal import ACCOUNT_LEDGER_HALT, ACTIVE, ENDED_HEDGE_HALT, HALT
from .production_risk import ProductionBlocked, require

ZERO = Decimal(0)
LABELS = {
    'CHECK': '已冻结自动下单，正在核对原单',
    'CANCEL': '正在撤销本策略挂单，等待交易所回报',
    'CHOICE': '挂单已清，等待你处理剩余敞口',
    'SETTLING': '已提交配平请求，正在核对成交',
    'DONE': '已完成',
}


_cancel_order = ContextVar('paired_owner_cancel',default=None)
_wallet_owner = ContextVar('paired_finish_wallet_owner',default=None)


class FinishReadStopped(RuntimeError):
    """An earlier worker cycle no longer owns the account read."""


def check_wallet_read(execution):
    finished=execution.finished_exposure
    if finished is not None and _wallet_owner.get()!=(execution,finished[:2]):
        raise FinishReadStopped('PRODUCTION_CONTROL_STATE_CHANGED')


@contextmanager
def owner_wallet_read(execution):
    finished=execution.finished_exposure
    token=_wallet_owner.set((execution,finished[:2]) if finished is not None else None)
    try:
        yield
    finally:
        _wallet_owner.reset(token)


@contextmanager
def cancel_scope(authority, order):
    token=_cancel_order.set((authority,order))
    try:
        yield
    finally:
        _cancel_order.reset(token)


def scoped_cancel(authority):
    scope=_cancel_order.get()
    if not scope or scope[0] is not authority or not getattr(authority,'workspace_install',None):
        return False
    return bool(authority.operator and authority.operator.execution.journal.lifecycle_cancel(scope[1]))


def marker(fields, decision):
    value = read_control(fields, CONTROL + decision) if decision else None
    return value if value and value.get('mode') in ('FREEZE', 'FINISH') else None


def public(state):
    return {k: state[k] for k in ('id','mode','phase','name','remaining','offer','estimate','note','atMs') if k in state}


def start(e, bound, row):
    decision = bound['decision']
    with e.store.transaction():
        fields = e.store.load()
        require(e.operator.workspace.current(fields)==bound, 'WORKSPACE_BINDING_CHANGED')
        plan = e.journal.active(fields=fields)
        require(not plan or plan.get('strategyVersion')==decision, 'PAIRED_OWNERSHIP_UNVERIFIED')
        close_id=read_control(fields,CLOSE+decision)
        if close_id:
            close_receipt=read_control(fields,RECEIPT+close_id)
            require(close_receipt and close_receipt['result']['decision']==decision,'PAIRED_OWNERSHIP_UNVERIFIED')
            close_receipt['interrupted']=row['id']
            e.store.add(RECEIPT+close_id,canonical(close_receipt))
            e.store.add(CLOSE+decision,b'null')
        previous = marker(fields, decision)
        if previous and previous['phase']=='DONE' and previous['mode']=='FINISH':
            require(row['operation']=='FINISH', 'PAIRED_RESUME_UNAVAILABLE')
        if previous:
            prior = read_control(fields, RECEIPT + previous['id'])
            if prior and prior['result']['status']=='PENDING':
                prior['result'].update(status='BLOCKED',message='已由后续策略操作接管。')
                e.store.add(RECEIPT + previous['id'], canonical(prior))
        pause_id = sha256(canonical(['freeze',decision,row['id']])).hexdigest()[:32]
        code, _ = e.operator._request_locked(dict(action='pause',id=pause_id))
        require(code==200, 'PRODUCTION_OPERATOR_PAUSED')
        if plan:
            e.operator.take_over(group_alias(plan['group']))
        state = dict(id=row['id'],mode=row['operation'],phase='CHECK' if plan else 'DONE',
                     operation='PAUSE' if row['operation']=='FREEZE' else 'STOP',atMs=e.clock())
        if state['mode']=='FINISH':
            from .owner_exposure import before_finish
            if previous and previous['mode']=='FINISH':
                saved=getattr(e,'finished_exposure',None)
                exposure=saved[2] if saved and saved[:2]==(decision,previous['id']) else None
            else:
                exposure=before_finish(e,fields,decision,state['atMs'])
        result = dict(id=row['id'],strategyId=bound['spec']['id'],strategyRevision=bound['spec']['revision'],
                      status='PENDING' if plan else 'COMPLETED')
        e.store.add(CONTROL + decision, canonical(state))
        e.store.add(RECEIPT + row['id'], canonical(dict(request=row,result=result)))
    if state['mode']=='FINISH':
        e.finished_exposure=(decision,state['id'],exposure)
    else:
        e.finished_exposure=None
    return (202 if plan else 200), result


def update(e, decision, old, phase, **facts):
    with e.store.transaction():
        current = marker(e.store.load(), decision)
        if current != old:
            return
        state = {k:v for k,v in old.items() if k not in ('remaining','offer','estimate','note')}
        state.update(phase=phase, **facts)
        if state == old:
            return
        state['atMs'] = e.clock()
        e.store.add(CONTROL + decision, canonical(state))
        if phase=='DONE' or phase=='CHOICE' and state['mode']=='FREEZE':
            item = read_control(e.store.load(), RECEIPT + state['id'])
            item['result'].update(status='COMPLETED',atMs=e.clock())
            e.store.add(RECEIPT + state['id'], canonical(item))


def sweep(levels, quantity):
    remaining, total = quantity, ZERO
    for px, size in levels:
        price, available = Decimal(px), Decimal(size)
        require(price>0 and available>0, 'PRODUCTION_FINAL_BOOK_EXPIRED')
        take = min(remaining,available)
        total += take*price
        remaining -= take
        if not remaining:
            return total,price
    return None


def preview_fee(e,venue):
    """Price a proposed order from its signed fee schedule without polling the wallet."""
    from .production_run import MAX_LEG, capture_fee_mark
    from .venue_execution import Route
    bridge=e.bridges[venue]
    if venue=='gate':
        fees=bridge._call(Route('GET','/spot/fee',{'currency_pair':bridge.symbol}))
        require(str(fees.get('user_id'))==str(e.ids[venue]) and fees.get('currency_pair',bridge.symbol)==bridge.symbol,
                'PRODUCTION_HEDGE_FEE_UNVERIFIED')
        taker,maker=fees.get('taker_fee'),fees.get('maker_fee')
    else:
        fees=bridge._call(Route('GET','/api/v3/account/fee-rate',{'category':'SPOT','symbol':bridge.symbol}))
        taker,maker=fees.get('takerFeeRate'),fees.get('makerFeeRate')
    try:
        taker,maker=Decimal(taker),Decimal(maker)
        require(taker.is_finite() and maker.is_finite() and 0<=taker<1 and -1<maker<1,
                'PRODUCTION_HEDGE_FEE_UNVERIFIED')
    except (TypeError,InvalidOperation):
        raise ProductionBlocked('PRODUCTION_HEDGE_FEE_UNVERIFIED') from None
    rate=max(taker,maker)
    if not rate:
        return rate,None
    bid=capture_fee_mark(venue,Decimal('-0.01'))
    quantity=(MAX_LEG*rate/Decimal(bid['price'])).quantize(Decimal('.00000001'),rounding=ROUND_CEILING)
    ask=capture_fee_mark(venue,quantity)
    return rate,dict(feeRate=max(rate,rate*Decimal(ask['price'])/Decimal(bid['price'])),
                     observedAtMs=min(bid['observedAtMs'],ask['observedAtMs']))


def quote(e, plan, orders, cash, *, approved=None, estimate=None):
    """Walk executable depth, then apply the existing funds, exchange band and loss bounds."""
    buy = plan['firstSide']=='SELL'
    side = OrderSide.BUY if buy else OrderSide.SELL
    venue = plan['buy'] if buy else plan['sell']
    qty = abs(e.exposure)
    basis = cash
    if 'pairedSizing' in plan:
        balance = e.paired_balance
        qty = balance['secondRemaining']
        basis = balance['firstUnitCash'] * qty * (1 if buy else -1)
    require(qty>0, 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
    from .production_run import ACCOUNT_LEASE_MS
    preview_only=approved is None and (e.accounts is None or not 0<=e.clock()-e.account_at<=ACCOUNT_LEASE_MS)
    if preview_only:
        rate,mark=preview_fee(e,venue)
    else:
        rate = e._bounded_rate(venue,side)
        mark = e._bounded_fee_mark(venue,rate)
    band = e._read_hedge_band(venue)
    terms = {}
    def projected(leg_cash):
        if 'pairedSizing' not in plan:
            return cash+leg_cash
        from .paired_sizing import settled_pnl
        from .paired_workflow import owned
        previous=next((g['inventoryCost'] for g in reversed(owned(e.store.load(),plan['strategyVersion'])) if 'inventoryCost' in g),{})
        positions=dict(balance['movements'])
        positions[venue]+=qty if buy else -qty
        cash_by_venue=dict(balance['cashByVenue'])
        cash_by_venue[venue]+=leg_cash
        return settled_pnl(plan,positions,cash_by_venue,cash+leg_cash,previous,balance['firstUnitCash'])[0]

    def check(snap, books):
        e._confirm_bounded_fee(mark)
        book = books[venue]
        depth = sweep(book.asks if buy else book.bids, qty)
        require(depth is not None, 'PRODUCTION_HEDGE_MARKET_UNAVAILABLE')
        total, edge = depth
        limit = Decimal(approved['limit']) if approved else edge
        require(edge<=limit if buy else edge>=limit, 'PRODUCTION_FINAL_OPPORTUNITY_CHANGED')
        fee = mark['feeRate'] if mark else rate
        factor = -(1+fee) if buy else 1-fee
        worst = projected(qty*limit*factor)
        estimate_pnl = projected(total*factor)
        if approved:
            require(qty==Decimal(approved['quantity']) and worst>=Decimal(approved['worstPnl']),
                    'PRODUCTION_FINAL_OPPORTUNITY_CHANGED')
        if estimate is not None:
            estimate.update(quantity=str(qty),average=str(total/qty),estimatedPnl=str(estimate_pnl),
                            worstPnl=str(worst),expiresAt=e.clock()+12000)
        from .production_policy import PRICE_GRID, QUANTITY_GRID
        require(not qty%QUANTITY_GRID and not limit%PRICE_GRID[venue], 'PRODUCTION_NATIVE_ORDER_LIMIT')
        loss = max(ZERO,-worst)
        e.limits.check_loss(loss,e.journal.daily_losses(e.clock()))
        bounds = plan.get('lossBounds') or {}
        if bounds:
            require(loss<=Decimal(bounds['roundUsdt']) and loss+e.journal.daily_losses(e.clock())<=Decimal(bounds['dailyUsdt']),
                    'PRODUCTION_LOSS_LIMIT')
        if preview_only:
            from .production_policy import MAX_LEG, MAX_QUANTITY
            maximum=e._venue_limit(side,band)
            require(qty<=MAX_QUANTITY and qty*limit<=MAX_LEG and
                    (maximum is None or (limit<=maximum if buy else limit>=maximum)),
                    'PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE')
        else:
            bound = e._bounded_quote(snap,books,plan,orders,cash,None,band=band,mark=mark,
                                     fixed_limit=limit,owner_loss=max(ZERO,-(basis+qty*limit*factor)))
            require(bound and bound.quantity==qty, 'PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE')
        terms.update(venue=venue,side=side.name,quantity=str(qty),limit=str(limit),average=str(total/qty),
                     estimatedPnl=str(estimate_pnl),worstPnl=str(worst))
    oldest = e._final_market(check)
    return terms,e._oldest_hedge_evidence(oldest,band,mark)


def _cancel_known_before_settlement(e, fields, plan, decision, state):
    from .mac_readonly import ReadOnlyRefused
    from .venue_execution import ExecutionBlocked

    attempts = {r['client_order_id']: r for r in e.store.intentions(group_id=plan['group'])}
    sent, first_error = False, None
    for order in e.journal.recovery_orders():
        cid = str(order.client_order_id)
        if (order.is_closed or attempts[cid]['cancel_attempted']
                or not (order.venue_order_id or fields.get('openai:ack:' + cid))):
            continue
        try:
            if e._cancel_bounded_hedge(order):
                sent = True
        except (ExecutionBlocked, ReadOnlyRefused, ProductionBlocked) as error:
            if isinstance(error, ProductionBlocked) and str(error) != 'PRODUCTION_HEDGE_CANCEL_UNVERIFIED':
                raise
            # An unavailable original must not keep another identified order on the book.
            if first_error is None:
                first_error = error
    if sent:
        update(e, decision, state, 'CANCEL')
    if first_error is not None:
        raise first_error
    return sent


def tick(e, fields):
    bound = e.operator.workspace.current(fields)
    decision = bound and bound['decision']
    state = marker(fields,decision)
    if not state:
        return False
    plan = e.journal.active(fields=fields)
    if not plan:
        if state['phase']!='DONE':
            e.operator.release_group()
            update(e,decision,state,'DONE')
        if state['mode']=='FINISH':
            e.arm,e.resume_check_required=False,True
            return True
        return False
    require(plan.get('strategyVersion')==decision, 'WORKSPACE_BINDING_CHANGED')
    if e.clock()<getattr(e,'lifecycle_next_read',0):
        return True
    e.lifecycle_next_read = e.clock()+(3000 if state['phase']=='CHOICE' else 1000)
    if (state['mode'] == 'FINISH' and state['phase'] in ('CHECK', 'CANCEL')
            and _cancel_known_before_settlement(e, fields, plan, decision, state)):
        return True
    # Reconcile every submitted native original, including older outstanding partial slices.
    orders, fees = e._original_reports(allow_open=True)
    working = [order for _,order in orders if order.is_open]
    if working:
        update(e,decision,state,'CANCEL')
        attempts = {r['client_order_id']:r for r in e.store.intentions()}
        for order in working:
            if not attempts[str(order.client_order_id)]['cancel_attempted']:
                e._cancel_bounded_hedge(order)
        return True
    cash=None
    try:
        if state['mode']=='FINISH':
            _,_,cash,_ = e._recover((orders,fees),finish_decision=decision)
        else:
            _,_,cash,_ = e._recover((orders,fees))
    except ProductionBlocked as error:
        if str(error)!=ACCOUNT_LEDGER_HALT:
            raise
        e.freeze(ACCOUNT_LEDGER_HALT)
    if not e.journal.active():
        e.operator.release_group()
        update(e,decision,state,'DONE')
        return True
    from .owner_exposure import remaining
    case = remaining(e,bound,e.store.load())
    if not case or not case.get('review'):
        update(e,decision,state,'CHECK')
        return True
    details = dict(remaining=case['quantity'])
    if cash is None:
        details['note']=ACCOUNT_LEDGER_HALT
    elif state['mode']=='FINISH':
        previous = state.get('offer') or {}
        if previous.get('originals')==case['review'] and e.clock()<previous['expiresAt']:
            details['offer'] = previous
        else:
            from .production_run import MarketPause, BookUnavailable
            from .venue_execution import ExecutionBlocked, VenueRequestUnconfirmed
            indicative = {}
            try:
                require(e.journal.halt_reason() in PAIR_HALTS | {None, ENDED_HEDGE_HALT},'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
                terms,_ = quote(e,plan,orders,cash,estimate=indicative)
                terms.update(originals=case['review'],expiresAt=e.clock()+12000)
                terms['review'] = sha256(canonical([decision,state['id'],terms])).hexdigest()
                details['offer'] = terms
            except (MarketPause,ProductionBlocked,BookUnavailable) as error:
                details['note'] = str(error)
                if indicative:
                    details['estimate'] = indicative
            except (ExecutionBlocked,VenueRequestUnconfirmed,ValueError,OSError):
                details['note']='PRODUCTION_FINAL_OPPORTUNITY_CHANGED'
    update(e,decision,state,'CHOICE',**details)
    return True


def current_offer(e, job):
    fields = e.store.load()
    bound = e.operator.workspace.current(fields)
    if not bound or (bound['spec']['id'],bound['spec']['revision'])!=(job['strategy'],job['revision']):
        return None
    state = marker(fields,bound['decision'])
    offer = (state or {}).get('offer')
    if (state and state['mode']=='FINISH' and state['phase']=='CHOICE' and offer and
            offer['review']==job['review'] and e.clock()<offer['expiresAt']):
        return bound,state,offer
    return None


def execute_offer(e, job):
    from .owner_exposure import remaining
    from .production_journal import _scope
    from .production_run import QUANTITY_GRID
    fields=e.store.load()
    plan=e.journal.active(fields=fields) or {}
    for permit in plan.get('ownerFinishOrders',{}).values():
        if permit['command']==job['id']:
            require(permit['review']==job['review'], 'ACTION_ID_CONFLICT')
            e.operator.pause('OWNER_FINISH_RECONCILIATION')
            return dict(status='CHECKING_ORIGINAL',group=group_alias(plan['group']))
    previous = current_offer(e,job)
    require(previous, 'PRODUCTION_FINAL_OPPORTUNITY_CHANGED')
    bound,state,offer = previous
    decision = bound['decision']
    e._load_strategy_settings(expected_version=decision)
    if e.authority.owner_grant is None:
        e.authority.load_managed_grant()
    e.authority.check_managed_build(require_grant=True)
    e.limits=e.authority.limits
    e.budget_epoch=e.journal.bind_budget_epoch(e.limits,create=False)
    with owner_wallet_read(e):
        orders,_,cash,_ = e._recover(finish_decision=decision,check_finish_funds=True)
    plan = e.journal.active()
    case = remaining(e,bound,e.store.load())
    require(plan and case and case['review']==offer['originals'] and all(o.is_closed for _,o in orders),
            'PRODUCTION_ORIGINAL_QUERY_REQUIRED')
    qty,limit = Decimal(offer['quantity']),Decimal(offer['limit'])
    side = OrderSide.BUY if offer['side']=='BUY' else OrderSide.SELL
    venue = offer['venue']
    suffix = sha256(canonical([plan['group'],job['id']])).hexdigest()[:24]
    order = _order(venue,side,qty.quantize(QUANTITY_GRID),limit,suffix,production=True)
    _scope(order,side=side,group=suffix,venue=venue)
    def check():
        require(e.clock()<offer['expiresAt'], 'PRODUCTION_FINAL_BOOK_EXPIRED')
        return quote(e,plan,orders,cash,approved=offer)[1]
    check()
    with e.store.transaction():
        fields = e.store.load()
        require(current_offer(e,job)==previous and read_control(fields,COMMAND)['id']==job['id'] and
                e.journal.active(fields=fields)==plan,'PRODUCTION_CONTROL_STATE_CHANGED')
        halt = e.journal.halt_reason(fields=fields)
        require(halt in PAIR_HALTS | {None,ENDED_HEDGE_HALT},'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
        if halt:
            # The original is reconciled above. The per-order final-send fence stays in force.
            e.store.add(HALT,b'null')
            e.store.audit('production_owner_finish_halt',dict(reason=halt,requestId=job['id'],group=plan['group']))
        cid = str(order.client_order_id)
        e.store.record_intent(order,plan['group'])
        plan['ids'].append(cid)
        plan['firstFilled'] = str(orders[0][1].filled_qty.as_decimal())
        plan.setdefault('ownerFinishOrders',{})[cid]=dict(command=job['id'],control=state['id'],**offer)
        e.store.add(ACTIVE,canonical(plan))
        update(e,decision,state,'SETTLING')
        e.operator.set_preference('RUN','OWNER_CONFIRMED_FINISH')
    try:
        e._dispatch(order,check)
    finally:
        with e.store.transaction():
            latest=marker(e.store.load(),decision)
            if latest and latest['id']==state['id']:
                e.operator.pause('OWNER_FINISH_RECONCILIATION')
    return dict(status='CHECKING_ORIGINAL',group=group_alias(plan['group']))
