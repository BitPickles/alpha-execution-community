"""A confirmed, one-group intent on the installed native venue pair."""
from decimal import Decimal, ROUND_CEILING, localcontext
from hashlib import sha256
import json
import re

from .production_controls import COMMAND, RECEIPT, group_alias, read_control
from .production_journal import ACCOUNT_LEDGER_HALT, ACTIVE, COMPLETED, LEASE_TIMEOUT, OWNER_CHECK_HALTS
from .workspace_lease_recovery import historical_run, run_intent, verify_originals
from .production_risk import require
from .workspace_binding import EXECUTION_OBSERVATION_MS, PAIR_TEMPLATE, canonical, challenge, specification


CLOSE = 'openai:production:paired-close:'
RELEASE = 'openai:production:paired-funds-release'
CONTROL = 'openai:production:paired-control:'
RESUME = 'openai:production:paired-resume:'
ROUND_START = 'openai:production:paired-round-start:'
ZERO = Decimal(0)
FUNDS_WAIT = {'INSUFFICIENT_AVAILABLE_FUNDS','ACCOUNT_RECONCILIATION_REQUIRED','ACCOUNT_SNAPSHOT_STALE'}
ORIGINAL_DISPLAY_MS = 5000


def tag_plan(execution, rule, group):
    fields = execution.store.load()
    plan = execution.journal.active(fields=fields)
    require(plan and plan['group']==group and plan['strategyVersion']==rule['decision'], 'PAIRED_OWNERSHIP_UNVERIFIED')
    command = read_control(fields,CLOSE+rule['decision']) if rule['action']=='CLOSE' else rule['decision']
    execution.store.add(ACTIVE,canonical(dict(plan,pairedAction=rule['action'],pairedCommand=command)))


def reserve(execution, spec, group, buy, sell, terms):
    from lib.fee_cost import QUOTE_ASSET
    from lib.pair_reservations import FundsUnavailable, PairReservations
    from .once_run import BASE
    ledger = PairReservations(execution.pair_reservation_path,clock=execution.clock)
    costs = {(buy,execution.ids[buy],'SPOT',QUOTE_ASSET):terms.estimated_quote_cost,
             (sell,execution.ids[sell],'SPOT',BASE[sell]):terms.canonical_quantity}
    portfolio = getattr(execution,'portfolio',None)
    balances = {key:dict(available=execution.accounts[key[0]]['balances'][key[3]][1],
                         locks=portfolio.reflected(key,execution.accounts) if portfolio else {}) for key in costs}
    try:
        evidence = ledger.reserve(group,spec['id'],spec['revision'],costs,balances,
                                  observed_at_ms=min(execution.accounts[v]['at_ms'] for v in (buy,sell)))
    except FundsUnavailable as error:
        from .production_risk import ProductionBlocked
        execution.paired_funds_warning = dict(code=str(error),venue=error.pool[0] if error.pool else None)
        raise ProductionBlocked(str(error)) from None
    execution.paired_funds_warning = dict(code='LOW_AVAILABLE_FUNDS',low=evidence['low']) if evidence['low'] else None
    if evidence['low']:
        execution.store.audit('production_pair_funds_low',dict(group=group,strategyId=spec['id'],low=evidence['low']))


def release_reconciled(execution):
    from lib.pair_reservations import FundsUnavailable, PairReservations
    item = read_control(execution.store.load(),RELEASE)
    if item:
        ledger=PairReservations(execution.pair_reservation_path,clock=execution.clock)
        try:
            ledger.settle(item['group'],reconciled_at_ms=item['atMs'])
        except FundsUnavailable as error:
            require(str(error)=='RESERVATION_NOT_FOUND' and item['outcome']=='NEVER_DISPATCHED',
                    'PAIRED_RESERVATION_RECONCILIATION_REQUIRED')
        execution.store.add(RELEASE,b'null')


def apply_pending_controls(execution,fields):
    if read_control(fields,RELEASE):
        release_reconciled(execution)
    bound=execution.operator.workspace.current(fields)
    if (not bound or not read_control(fields,CONTROL+bound['decision']) or
            execution.journal.active(fields=fields) or execution.operator.preference(fields=fields)!='RUN'):
        return
    with execution.store.transaction():
        # A strategy control may have changed since the scheduler read its initial snapshot.
        fields=execution.store.load()
        current=execution.operator.workspace.current(fields)
        if (current!=bound or not read_control(fields,CONTROL+bound['decision']) or
                execution.journal.active(fields=fields) or execution.operator.preference(fields=fields)!='RUN'):
            return
        close=read_control(fields,CLOSE+bound['decision'])
        if not close or _close_receipt(execution.operator,fields,close)['status']!='PENDING':
            execution.operator.set_preference('PAUSED','OWNER_PAUSED')


def owned(fields, decision):
    groups = []
    for key,raw in fields.items():
        if key.startswith(COMPLETED):
            item = json.loads(raw)
            if item.get('strategyVersion') == decision:
                groups.append(dict(item,groupId=key[len(COMPLETED):]))
    return sorted(groups,key=lambda row:(row['atMs'],row['groupId']))


def _movements(execution,fields,group):
    stored=group.get('pairedMovements')
    if stored:
        return {venue:Decimal(value) for venue,value in stored.items()}
    from .once_run import BASE,FEE_COMPONENTS_KEY
    from .production_journal import SYMBOLS
    from nautilus_trader.model.enums import OrderSide
    net=dict.fromkeys(BASE,ZERO)
    if group['outcome'] in ('NEVER_DISPATCHED','VERIFIED_ZERO_FILL'):
        return net
    history=getattr(execution,'paired_original_movements',None)
    if history is None:
        history=execution.paired_original_movements={}
    key=group['groupId']
    if key in history:
        return history[key]
    intentions={row['client_order_id']:row for row in execution.store.intentions() if row['group_id']==key}
    require(set(intentions)==set(group['ids']),'PAIRED_OWNERSHIP_UNVERIFIED')
    for cid in group['ids']:
        order=execution.journal._native(cid)
        venue=next((venue for venue,instrument in SYMBOLS.items() if instrument==order.instrument_id),None)
        if not intentions[cid]['dispatch_attempted']:
            require(venue and order.status.name=='INITIALIZED' and not order.venue_order_id and order.filled_qty.as_decimal()==0,
                    'PAIRED_OWNERSHIP_UNVERIFIED')
            continue
        require(venue and order.is_closed,'PAIRED_OWNERSHIP_UNVERIFIED')
        components=read_control(fields,FEE_COMPONENTS_KEY+cid)
        require(components is not None,'PAIRED_OWNERSHIP_UNVERIFIED')
        net[venue] += order.filled_qty.as_decimal() * (1 if order.side==OrderSide.BUY else -1)
        net[venue] -= sum((Decimal(amount) for parts in components.values() for asset,amount in parts if asset==BASE[venue]),ZERO)
    history[key]=net
    return net


def settled_notional(orders,movement):
    """Use executed prices for the lots still held after any same-venue recovery."""
    from nautilus_trader.model.enums import OrderSide
    from .production_run import _filled_notional
    values={}
    for venue,amount in movement.items():
        buys=amount>0
        fills=[o for v,o in orders if v==venue and (o.side==OrderSide.BUY)==buys and o.filled_qty.as_decimal()>0]
        qty=sum((o.filled_qty.as_decimal() for o in fills),ZERO)
        require(not amount or qty,'PAIRED_OWNERSHIP_UNVERIFIED')
        values[venue]=format(abs(amount)*sum((_filled_notional(o) for o in fills),ZERO)/qty if qty else ZERO,'f')
    return values


def policy(workspace, fields, bound):
    """Return only the original decision's attributable lots and ordered authority."""
    if not bound:
        return None
    spec, decision = bound['spec'],bound['decision']
    completed = owned(fields,decision)
    net={leg['venue']:ZERO for leg in spec['legs']}
    capital=dict.fromkeys(net,ZERO)
    for group in completed:
        if group['outcome']=='OWNER_RETAINED':
            if group.get('pairedAction')!='CLOSE':
                continue
            # The owner takes the interrupted slice of an older paired holding.
            # Release its two attributable lots without recording synthetic venue fills.
            remainder=group['ownerRemainder']
            first=remainder['firstVenue']
            actual={v:Decimal(n) for v,n in remainder['movements'].items()}
            require(net[first] and abs(actual[first])<=abs(net[first]) and actual[first]*net[first]<=0,
                    'PAIRED_OWNERSHIP_UNVERIFIED')
            share=abs(actual[first]/net[first])
            movement={}
            for venue,holding in net.items():
                require(abs(actual[venue])<=abs(holding) and actual[venue]*holding<=0,'PAIRED_OWNERSHIP_UNVERIFIED')
                released=max(abs(actual[venue]),abs(holding)*share)
                movement[venue]=-released if holding>0 else released
        else:
            movement=_movements(workspace.execution,fields,group)
        for venue,amount in movement.items():
            if not amount:
                continue
            before=net[venue]
            if spec['templateId']==PAIR_TEMPLATE:
                # Capital tracks open inventory at its actual entry price. A closed lot releases its basis.
                if before*amount<0:
                    require(abs(amount)<=abs(before),'PAIRED_OWNERSHIP_UNVERIFIED')
                    capital[venue]*=(abs(before)-abs(amount))/abs(before)
                else:
                    require(venue in group.get('pairedNotionalUsdt',{}),'PAIRED_CAPITAL_UNVERIFIED')
                    capital[venue]+=Decimal(group['pairedNotionalUsdt'][venue])
            net[venue]+=amount
    custom=spec['templateId']==PAIR_TEMPLATE
    if custom:
        legs=spec['legs']
        limits=spec['settings']['limits']
        caps={leg['venue']:Decimal(limits[key]) if limits[key] else None
              for leg,key in zip(legs,('firstLegUsdt','secondLegUsdt'))}
        require(all(net[l['venue']]*(1 if l['side']=='BUY' else -1)>=0 for l in legs),'PAIRED_OWNERSHIP_UNVERIFIED')
        sizing=spec['settings']['sizing']
        quantity=Decimal(sizing['firstQuantity']) if sizing.get('firstQuantity') else None
        entry=spec['settings']['entry']
    else:
        from .production_policy import MAX_QUANTITY, DEFAULT_BP_POLICY
        first=next((v for v,amount in net.items() if amount<0),spec['legs'][0]['venue'])
        legs=[dict(l,marketId=l['venue']+'/SPOT/'+l['symbol'],side='SELL' if l['venue']==first else 'BUY')
              for l in sorted(spec['legs'],key=lambda l:l['venue']!=first)]
        require(sum(net.values(),ZERO)==0,'PAIRED_OWNERSHIP_UNVERIFIED')
        quantity=MAX_QUANTITY
        sizing=dict(mode='QUANTITY_RATIO',firstQuantity=str(quantity),secondPerFirst='1')
        caps=dict.fromkeys(net,Decimal(spec['settings']['maxLegUsdt']))
        entry=dict(mode='INVENTORY_BP',minNetBp=str(DEFAULT_BP_POLICY.min_bp),maxNetBp=str(DEFAULT_BP_POLICY.max_bp),
                   targetFirstShare='0.5')
    openings = [group for group in completed if group.get('pairedAction')=='OPEN']
    closings = [group for group in completed if group.get('pairedAction')=='CLOSE']
    lots={venue:abs(value) for venue,value in net.items()}
    residual=lots[legs[0]['venue']]
    close = read_control(fields, CLOSE + decision)
    reverse = bool(close)
    if reverse:
        quantity = residual
    # A possible venue submission consumes the one-shot, even when the IOC filled zero.
    # A strictly local, reconciled pre-wire rejection can be retried with fresh books.
    condition = read_control(fields, CONTROL+decision)
    started=read_control(fields,ROUND_START+decision)
    current_openings=[g for g in openings if not started or (g['atMs'],g['groupId'])>tuple(started)]
    used = any(row['outcome'] not in ('NEVER_DISPATCHED','OWNER_RETAINED') for row in current_openings)
    opened_once = custom and spec['settings']['executionMode']=='ONE_SHOT' and used
    if reverse:
        step=sizing.get('firstQuantity')
        if step:
            quantity=min(quantity,Decimal(step))
        finished = [row for row in closings if row.get('pairedCommand')==close and row['outcome']!='NEVER_DISPATCHED']
        used = bool(finished and Decimal(finished[-1]['pairedQuantity'])==0)
    else:
        used = bool(condition) or opened_once
    first = legs[0]['venue']
    buy = next(l['venue'] for l in legs if l['side']==('SELL' if reverse else 'BUY'))
    sell = next(l['venue'] for l in legs if l['venue']!=buy)
    return dict(spec=spec,decision=decision,first=first,buy=buy,sell=sell,quantity=quantity,residual=residual,
                entryBp=Decimal(entry['minNetBp']),entryRule=entry,action='CLOSE' if reverse else 'OPEN',
                canEnter=(quantity is None or quantity>0) and not used,openedOnce=opened_once,
                opening=bool(openings),closed=bool(closings),
                groups=completed,legs=legs,qtyByVenue=lots,sizeRule=sizing,legCaps=caps,control=condition,capital=sum(capital.values(),ZERO))


def required_bp(rule):
    if rule['spec']['templateId']!=PAIR_TEMPLATE:
        return None
    entry=rule['entryRule']
    if entry['mode']=='FIXED_BP':
        return Decimal(entry['minNetBp'])
    from .production_policy import DEFAULT_BP_POLICY
    from experiments.two_leg.market import CALC_PRECISION
    minimum,maximum,target=map(Decimal,(entry['minNetBp'],entry['maxNetBp'],entry['targetFirstShare']))
    first=rule['first']
    def project(inventory,books,buy,sell,bought,sold):
        with localcontext() as context:
            context.prec=CALC_PRECISION
            mark={v:(book.best_ask.price+book.best_bid.price)/2 for v,book in books.items()}
            values={v:inv.owned_base*mark[v] for v,inv in inventory.items()}
            after=dict(values)
            after[buy]+=bought*mark[buy]
            after[sell]-=sold*mark[sell]
            total,following=sum(values.values(),ZERO),sum(after.values(),ZERO)
            require(total>0 and following>0 and min(after.values())>=0,'PAIRED_INVENTORY_UNVERIFIED')
            before_gap=abs(values[first]-target*total)
            deviation=after[first]-target*following
            if abs(deviation)*total<=before_gap*following:
                return minimum
            available_side=(1-target if deviation>0 else target)*(1-2*DEFAULT_BP_POLICY.reserve_ratio)
            context.rounding=ROUND_CEILING
            z=min(Decimal(1),abs(deviation)/(following*available_side))
            return minimum+(maximum-minimum)*z**DEFAULT_BP_POLICY.curve_power
    return project


def _close_receipt(op, fields, command, spec=None):
    item = read_control(fields,RECEIPT+command)
    if not item:
        return None
    request = item['request']
    require(request['action']=='paired-close' and request['id']==command and (spec is None or request['spec']==spec),
            'ACTION_ID_CONFLICT')
    result = item['result']
    groups = owned(fields,result['decision'])
    matching = [group for group in groups if group.get('pairedCommand')==command and group.get('outcome')!='NEVER_DISPATCHED']
    group = matching[-1] if matching else None
    closed = sum((abs(Decimal(group.get('pairedMovements',{}).get(result.get('firstVenue'),group['pairedQuantity'])))
                  for group in matching),ZERO)
    target=Decimal(result['quantity'])
    require(closed<=target,'PAIRED_OWNERSHIP_UNVERIFIED')
    status = ('COMPLETED' if closed==target else 'BLOCKED' if group and
              not Decimal(group['pairedQuantity']) else 'PENDING')
    response=dict(id=command,strategyId=request['spec']['id'],strategyRevision=request['spec']['revision'],
                  status=status,groupId=group_alias(group['groupId']) if group else None)
    if status!='COMPLETED' and item.get('interrupted'):
        response.update(status='BLOCKED',code='PAIRED_CLOSE_INTERRUPTED',message='这次平仓已由策略暂停或结束接管。')
    elif status=='BLOCKED':
        response.update(code='PAIRED_CLOSE_ZERO_FILL',message='本组已核对，仍有策略持仓。可查看最新平仓确认单。')
    return response


def _public_group(group):
    return dict(groupId=group_alias(group['groupId']),atMs=group['atMs'],outcome=group['outcome'],
                action=group.get('pairedAction'),quantity=group.get('pairedQuantity'),realizedPnlUsdt=group['realizedPnlUsdt'])


def _original_identity(orders):
    return tuple((str(o.client_order_id),str(o.venue_order_id),o.status.name,str(o.filled_qty)) for o in orders)


def original_observation(e,bound,plan,orders,fees):
    """Keep an immutable view of an acknowledged hedge after both venues and their balances reconciled."""
    from .once_run import BASE
    from nautilus_trader.model.enums import OrderSide
    originals=[o for _,o in orders]
    if (len(orders)<2 or not originals[-1].is_open or not all(o.venue_order_id for o in originals)
            or [str(o.client_order_id) for o in originals]!=plan['ids'] or e.exposure is None):
        return None
    first,second=orders[0][0],orders[-1][0]
    if first==second:
        return None
    totals=dict.fromkeys((first,second),ZERO)
    for venue,order in orders:
        totals[venue]+=order.filled_qty.as_decimal()*(1 if order.side==OrderSide.BUY else -1)
    for venue,components in fees.items():
        totals[venue]-=sum((Decimal(n) for parts in components.values() for asset,n in parts if asset==BASE[venue]),ZERO)
    balance=e.paired_balance or {}
    remaining,first_remaining=abs(e.exposure),None
    if balance.get('group')==plan['group']:
        remaining=abs(balance['secondRemaining'])
        first_remaining=format(abs(balance['firstRemaining']),'f')
    covered=sum((o.filled_qty.as_decimal() for v,o in orders[1:] if v==second),ZERO)
    local=sum((o.filled_qty.as_decimal() for v,o in orders[1:] if v==first),ZERO)
    stamp=min(e.last_recovery_at,e.account_at)
    group=dict(group=group_alias(plan['group']),firstFilled=str(originals[0].filled_qty),hedged=format(covered,'f'),
               remaining=format(remaining,'f'),firstRemaining=first_remaining,firstVenueClosed=format(local,'f'),
               firstUnit=BASE[first],hedgeUnit=BASE[second],remainingUnit=BASE[second],
               unit=BASE[first] if BASE[first]==BASE[second] else None,reconciled=True,
               positionChanges={v:format(value,'f') for v,value in totals.items()},
               observedAtMs=stamp,validUntilMs=stamp+ORIGINAL_DISPLAY_MS)
    return dict(strategyId=bound['spec']['id'],revision=bound['spec']['revision'],decision=bound['decision'],
                groupId=plan['group'],ids=tuple(plan['ids']),originals=_original_identity(originals),group=group)


def _progress(e,plan,halt,identity=None):
    if not plan:
        return None,None,None
    from .once_run import BASE,FEE_COMPONENTS_KEY
    from .production_journal import SYMBOLS
    from nautilus_trader.model.enums import OrderSide
    orders = e.journal.recovery_orders()
    previous=getattr(e,'display_last_originals',None)
    if (not halt and previous and identity and getattr(e,'display_original_check',False) and e.orders_uncertain
            and e.state in ('HEDGE_WORKING','HEDGE_CHECKING') and not e.reason
            and (previous['strategyId'],previous['revision'])==(identity['strategyId'],identity['strategyRevision'])
            and (previous['decision'],previous['groupId'],previous['ids'])==
                (plan.get('strategyVersion'),plan['group'],tuple(plan['ids']))
            and _original_identity(orders)==previous['originals']
            and previous['group']['observedAtMs']<=e.clock()<previous['group']['validUntilMs']):
        return dict(previous['group'],refreshStatus='UPDATING'),'HEDGING','正在配平'
    first = orders[0] if orders else None
    known = bool(first and first.venue_order_id)
    reconciled = known and not e.orders_uncertain
    first_fill = str(first.filled_qty) if known else plan.get('firstFilled')
    first_venue=plan.get('firstVenue') or plan['sell']
    second=plan['buy'] if first_venue==plan['sell'] else plan['sell']
    working=any(order.is_open for order in orders[1:])
    covered=remaining=local_close=None
    position_changes=None
    first_remaining=None
    if reconciled:
        if all(order.venue_order_id for order in orders):
            covered=format(sum((order.filled_qty.as_decimal() for order in orders[1:] if order.instrument_id==SYMBOLS[second]),ZERO),'f')
            local_close=format(sum((order.filled_qty.as_decimal() for order in orders[1:] if order.instrument_id==SYMBOLS[first_venue]),ZERO),'f')
            fields=e.store.load()
            moves=dict.fromkeys((first_venue,second),ZERO)
            for order in orders:
                venue=first_venue if order.instrument_id==SYMBOLS[first_venue] else second
                components=read_control(fields,FEE_COMPONENTS_KEY+str(order.client_order_id))
                if components is None:
                    break
                moves[venue]+=order.filled_qty.as_decimal()*(1 if order.side==OrderSide.BUY else -1)
                moves[venue]-=sum((Decimal(amount) for trade in components.values() for asset,amount in trade if asset==BASE[venue]),ZERO)
            else:
                position_changes={venue:format(value,'f') for venue,value in moves.items()}
        if e.exposure is not None:
            remaining = format(abs(e.exposure),'f')
        balance=getattr(e,'paired_balance',None) or {}
        if balance.get('group')==plan['group']:
            remaining=format(abs(balance['secondRemaining']),'f')
            first_remaining=format(abs(balance['firstRemaining']),'f')
    group=dict(group=group_alias(plan['group']),firstFilled=first_fill,hedged=covered if reconciled else None,
               remaining=remaining,firstUnit=BASE[first_venue],hedgeUnit=BASE[second],remainingUnit=BASE[second],
               firstVenueClosed=local_close,firstRemaining=first_remaining,positionChanges=position_changes,
               unit=BASE[first_venue] if BASE[first_venue]==BASE[second] else None,reconciled=reconciled)
    if halt:
        return group,'NEEDS_OWNER','需要你处理'
    if not reconciled or e.state=='ORDER_RECOVERY' or any(not order.venue_order_id for order in orders):
        return group,'CHECKING_ORDER','正在核对原单'
    if working or len(orders)>1:
        return group,'HEDGING','正在配平'
    if first_fill and Decimal(first_fill)>0:
        return group,'FIRST_FILLED','首腿已成交'
    return group,'FIRST_WORKING','首腿已提交'


def _control_receipt(e,fields,command):
    item=read_control(fields,RECEIPT+command)
    if not item:
        return None
    require(item['request']['action']=='paired-control' and item['request']['id']==command,'ACTION_ID_CONFLICT')
    result=item['result']
    if result['status']=='PENDING':
        if native := item.get('nativeContinue'):
            original=read_control(fields,RECEIPT+native)
            if not original:
                return result
            receipt=e.operator._receipt_result(original,fields)
            require(receipt.get('id')==native and receipt.get('action')=='continue','ACTION_ID_CONFLICT')
            if receipt['status']=='DONE':
                return dict(result,status='COMPLETED')
            if receipt['status'] in ('BLOCKED','INTERRUPTED'):
                return dict(result,status='BLOCKED',code=receipt.get('reason') or 'PRODUCTION_CONTROL_STATE_CHANGED')
        else:
            active=e.journal.active(fields=fields)
            if not active or item.get('originalGroup') and active['group']!=item['originalGroup']:
                return dict(result,status='COMPLETED')
    return result


def completed_round(control):
    return bool(control and control.get('phase')=='DONE' and
                (control.get('mode'),control.get('operation')) in (('FREEZE','PAUSE'),('FINISH','STOP')))


def ended_round(execution, fields):
    if execution.operator is None or execution.journal.active(fields=fields):
        return None
    bound=execution.operator.workspace.current(fields)
    control=read_control(fields,CONTROL+bound['decision']) if bound and bound['phase']=='ACTIVE' else None
    if completed_round(control) and control['mode']=='FINISH' and execution.operator.preference(fields=fields)=='PAUSED':
        return control
    return None


def starts_ended_round(execution,fields,job):
    control=ended_round(execution,fields)
    return bool(control and job['action']=='continue' and
                read_control(fields,RESUME+job['id'])==dict(decision=job.get('strategyVersion'),pause=control)
                and execution.operator.workspace.current(fields)['decision']==job.get('strategyVersion'))


def resume_allowed(execution,fields,bound,rule):
    halt=execution.journal.halt_reason(fields=fields)
    if (not bound or bound['phase']!='ACTIVE' or execution.operator.preference(fields=fields)!='PAUSED'
            or execution.journal.active(fields=fields) or halt and not (halt==ACCOUNT_LEDGER_HALT and ended_round(execution,fields))
            or read_control(fields,CLOSE+bound['decision'])):
        return False
    control=rule['control']
    if control:
        if control.get('mode'):
            return completed_round(control)
        if control.get('operation')!='PAUSE':
            return False
    else:
        # Old M4 cards paused through the native operator before a per-strategy pause marker existed.
        job=read_control(fields,COMMAND) or {}
        reconciled = (job.get('action') in ('inspect-balance','record-external-balance','retain-exposure')
                      and (job.get('strategy'),job.get('revision')) == (bound['spec']['id'],bound['spec']['revision'])
                      and (job.get('evidence') or {}).get('status') in ('BALANCE_RECONCILED','OWNER_RETAINED'))
        if (job.get('action')!='pause' and not reconciled) or job.get('status')!='DONE':
            with execution.store.newest_audit_details('production_operator_preference') as changes:
                if next(changes,None)!={'preference':'PAUSED','reason':'DASHBOARD_PAUSE'}:
                    return False
    return not rule['openedOnce']


def finish_resume(execution, fields, job, bound):
    """Within the native continue commit, release only the pause that the console owner reviewed."""
    control=read_control(fields,CONTROL+bound['decision'])
    expected=read_control(fields,RESUME+job['id'])
    if expected and expected.get('halt') in OWNER_CHECK_HALTS:
        require(checked_halt_resume(execution,fields,job),'PRODUCTION_CONTROL_STATE_CHANGED')
        require(execution.exposure==0 and not execution.orders_uncertain
                and execution.ids==execution.authority.grant['accounts'],'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
        verify_originals(execution)
        from .market import MAX_SNAPSHOT_SKEW_MS
        from .production_run import ACCOUNT_LEASE_MS
        now=execution.clock()
        require(0<=now-execution.account_at<=ACCOUNT_LEASE_MS,'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
        require(type(execution.operator_ready_market_at) is int and 0<=now-execution.operator_ready_market_at<=MAX_SNAPSHOT_SKEW_MS,
                'PRODUCTION_FINAL_BOOK_EXPIRED')
        require(execution.journal.loss_pause_until(fields=fields)<=now,'PRODUCTION_REALIZED_LOSS_PAUSE')
        execution.journal.release_halt_read_only(reason=expected['halt'],request_id=job['id'],at_ms=execution.clock())
        execution.journal.confirm_startup(balances_match=True,no_open_orders=True)
        return
    if expected:
        require(expected==dict(decision=bound['decision'],pause=control),'PRODUCTION_CONTROL_STATE_CHANGED')
    if control:
        new_round=completed_round(control)
        can_release=(new_round and (control['mode']=='FREEZE' or expected is not None)
                     or not control.get('mode') and control.get('operation')=='PAUSE')
        require(can_release and not read_control(fields,CLOSE+bound['decision']),'PRODUCTION_CONTROL_STATE_CHANGED')
        if new_round:
            history=owned(fields,bound['decision'])
            if history:
                last=history[-1]
                execution.store.add(ROUND_START+bound['decision'],canonical([last['atMs'],last['groupId']]))
        execution.store.add(CONTROL+bound['decision'],b'null')


def checked_halt_resume(execution, fields, request):
    if request.get('action')!='continue':
        return False
    expected=read_control(fields,RESUME+request['id'])
    bound=execution.operator.workspace.current(fields)
    if not bound or not expected or bound['decision']!=request.get('strategyVersion'):
        return False
    incident=historical_run(execution,fields,bound,policy(execution.operator.workspace,fields,bound))
    return bool(incident and expected==dict(decision=bound['decision'],**incident))


def query(workspace,row,fields,bound):
    action,op,e = row['action'],workspace.operator,workspace.execution
    if action in {'paired-close','paired-close-receipt','paired-control','paired-control-receipt'}:
        require(type(row.get('id')) is str and re.fullmatch('[a-f0-9]{32}',row['id']),'INVALID_REQUEST')
    if action in ('paired-close-receipt','paired-control-receipt') and row.keys()=={'action','id'}:
        receipt = _close_receipt(op,fields,row['id']) if action=='paired-close-receipt' else _control_receipt(e,fields,row['id'])
        return 200,dict(id=row['id'],state='RECORDED' if receipt else 'NOT_FOUND',receipt=receipt)
    spec=specification(row.get('spec'))
    require(bound and bound['spec']==spec,'WORKSPACE_BINDING_CHANGED')
    if action=='paired-owner-balance':
        from .production_controls import OWNER_ACTIONS, validate_action
        if row.keys()=={'action','spec'}:
            return 200,e.owner_balance(bound,fields)
        request=row.get('command')
        require(row.keys()=={'action','spec','command'} and isinstance(request,dict) and validate_action(request)
                and request['action'] in OWNER_ACTIONS and (request['strategy'],request['revision'])==(spec['id'],spec['revision']),
                'INVALID_REQUEST')
        return op._request_locked(request)
    if action=='paired-control' and row.get('operation') in ('FREEZE','FINISH'):
        require(row.keys()=={'action','spec','id','operation'},'INVALID_REQUEST')
        previous=read_control(fields,RECEIPT+row['id'])
        if previous:
            require(previous['request']==row,'ACTION_ID_CONFLICT')
            return 200,_control_receipt(e,fields,row['id'])
        from .strategy_lifecycle import start
        return start(e,bound,row)
    rule = policy(workspace,fields,bound)
    plan=e.journal.active(fields=fields)
    require(not plan or plan.get('strategyVersion')==bound['decision'],'PAIRED_OWNERSHIP_UNVERIFIED')
    identity = dict(strategyId=spec['id'],strategyRevision=spec['revision'])
    if action=='paired-history' and row.keys()=={'action','spec'}:
        return 200,dict(state='CURRENT',groups=[dict(**identity,**_public_group(g)) for g in rule['groups']])
    if action=='paired-status' and row.keys()=={'action','spec'}:
        from . import strategy_lifecycle as lifecycle
        control=rule['control']
        operation=lifecycle.marker(fields,bound['decision'])
        preference=op.preference(fields=fields)
        paused=preference!='RUN' or bool(control)
        halt=e.journal.halt_reason(fields=fields)
        historical=historical_run(e,fields,bound,rule)
        intent=run_intent(e,fields,rule,historical)
        now=(e.workspace_market or {}).get('received_at_ms') or e.account_at or 0
        cycle=getattr(e,'last_completed_cycle_ms',None)
        at=e.clock()
        cycle_current=type(cycle) is int and 0<cycle<=at<cycle+EXECUTION_OBSERVATION_MS
        progress_group,stage,label=_progress(e,plan,halt,identity)
        warning=getattr(e,'paired_funds_warning',None)
        if halt:
            state,stage,label='RECOVERING','NEEDS_OWNER','需要处理'
            if halt == ACCOUNT_LEDGER_HALT and not plan and e.owner_balance(bound,fields)['dismissed']:
                state,stage,label='PAUSED','PAUSED','余额仍有差异，本次提醒已忽略'
        elif plan:
            state='ENABLED' if stage!='CHECKING_ORDER' else 'RECOVERING'
        elif rule['openedOnce'] and rule['action']=='OPEN' and not (control and control['operation']=='STOP'):
            state,stage,label='STOPPED','COMPLETED','本次交易已结束'
        elif paused and not (rule['action']=='CLOSE' and rule['canEnter']):
            state,stage,label=('STOPPED','STOPPED','已停止') if control and control['operation']=='STOP' else ('OWNER_PAUSED','PAUSED','已暂停')
        elif not rule['canEnter']:
            state,stage,label='STOPPED','COMPLETED','本次交易已结束'
        elif e.reason==LEASE_TIMEOUT and intent=='RUN':
            state,stage,label='RECOVERING','WAITING_CONNECTION','等待账户连接恢复'
        elif e.state!='WAITING' or not e.arm:
            state,stage,label='RECOVERING','CHECKING_ORDER','正在核对执行状态'
        elif warning and warning['code']=='INSUFFICIENT_AVAILABLE_FUNDS':
            state,stage,label='MONITORING','WAITING_FUNDS','等待可用资金'
        elif warning and warning['code']=='PRODUCTION_EXPOSURE_LIMIT':
            state,stage,label='MONITORING','WAITING_FUNDS','保留敞口与下一组交易合计超出敞口上限'
        elif warning and warning['code'] in ('PRODUCTION_CAPITAL_LIMIT','PRODUCTION_STRATEGY_CAPITAL_LIMIT'):
            state,stage,label='MONITORING','WAITING_FUNDS','剩余额度不足以开启下一组'
        else:
            state,stage,label='MONITORING','WAITING_SPREAD','等待价差'
        if not plan and (halt or state in ('OWNER_PAUSED','STOPPED')):
            # The local owner preference and latched halt come from this read of the native journal.
            now=e.clock()
        elif now<=0 or not 0<=at-now<5000:
            if cycle_current and stage=='WAITING_SPREAD' and intent=='RUN' and not e.reason:
                state,stage,label,now='MONITORING','WAITING_CONDITIONS','等待价差',cycle
            else:
                state,stage,label='UNKNOWN','UNKNOWN','正在核对最新运行状态'
        if operation:
            phase=operation['phase']
            ended=phase=='DONE' and operation['mode']=='FINISH'
            state='STOPPED' if ended else 'OWNER_PAUSED'
            stage='NEEDS_OWNER' if phase=='CHOICE' else ('STOPPED' if ended else 'PAUSED')
            label=('策略已结束' if ended else '策略已暂停') if phase=='DONE' else lifecycle.LABELS[phase]
            now=at
        positions=[]
        changes=(progress_group or {}).get('positionChanges') or {}
        for leg in rule['legs']:
            venue=leg['venue']
            quantity=rule['qtyByVenue'][venue]*(1 if leg['side']=='BUY' else -1)+Decimal(changes.get(venue,'0'))
            if quantity:
                positions.append(dict(marketId=leg['marketId'],quantity=format(abs(quantity),'f'),side='BUY' if quantity>0 else 'SELL'))
        group_action=None
        if progress_group:
            group_action=dict(label='查看并处理本组' if stage=='NEEDS_OWNER' else '查看这笔交易',
                              href='#trades/'+spec['id']+'/'+progress_group['group'])
        progress=dict(**identity,stage=stage,label=label,summary=label,reason=halt or e.reason,
                      actor='USER' if stage=='NEEDS_OWNER' else 'SYSTEM',observedAtMs=now,action=group_action,
                      group=progress_group,directions=[],fundsWarning=warning)
        if historical and historical.get('venue'):
            progress['checkResumeVenue']=historical['venue']
        valid_until=(cycle+EXECUTION_OBSERVATION_MS if stage=='WAITING_CONDITIONS'
                     else min(now+5000,(progress_group or {}).get('validUntilMs',now+5000)))
        if operation:
            valid_until=now+5000
        lifecycle_state=lifecycle.public(operation) if operation else None
        if operation and operation['mode']=='FINISH' and operation['phase']=='DONE':
            saved=getattr(e,'finished_exposure',None)
            if saved and saved[:2]==(bound['decision'],operation['id']) and saved[2] is not None:
                lifecycle_state['lastNetExposure']=saved[2]
        channel='UNKNOWN' if stage=='UNKNOWN' else 'DISABLED'
        if stage in ('WAITING_SPREAD','WAITING_CONDITIONS'):
            from .production_run import ACCOUNT_LEASE_MS
            heartbeat=e.accounts is not None and 0<=at-e.account_at<=ACCOUNT_LEASE_MS
            _,writes,reason=e.reported_channel(fields,plan,halt,heartbeat,dict(preference=preference))
            if writes and not reason:
                channel='REPORTED_OPEN'
            elif not progress['reason']:
                progress['reason']=reason or ('PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED' if not heartbeat else None)
        return 200,dict(**identity,state=state,progress=progress,positions=positions,lifecycleSupported=True,
                        lifecycle=lifecycle_state,fundsWarning=warning,openingChannel=channel,
                        runnerObservedAtMs=cycle if cycle_current else None,
                        runIntent=intent,canCheckResume=bool(historical) and not op.has_job(fields=fields),
                        canResume=state in ('OWNER_PAUSED','STOPPED') and resume_allowed(e,fields,bound,rule),
                        canArchive=state=='STOPPED' and not plan and not halt,observedAtMs=now,validUntilMs=valid_until)
    if action=='paired-control' and set(row) in ({'action','spec','id','operation'},{'action','spec','proofs','id','operation'}):
        require(row['operation'] in {'STOP','PAUSE','RESUME','CHECK_RESUME'},'INVALID_REQUEST')
        previous=read_control(fields,RECEIPT+row['id'])
        if previous:
            require(previous['request']==row,'ACTION_ID_CONFLICT')
            return 200,_control_receipt(e,fields,row['id'])
        from . import strategy_lifecycle as lifecycle
        current=lifecycle.marker(fields,bound['decision'])
        if current:
            require(row['operation']=='RESUME' and completed_round(current),
                    'PAIRED_RESUME_UNAVAILABLE')
        if row['operation'] in ('RESUME','CHECK_RESUME'):
            workspace._check_keys(spec,row.get('proofs'),challenge(spec))
            checking=row['operation']=='CHECK_RESUME'
            if checking:
                incident=historical_run(e,fields,bound,rule)
                require(incident,'PAIRED_CHECK_RESUME_UNAVAILABLE')
            else:
                require(resume_allowed(e,fields,bound,rule),'PAIRED_RESUME_UNAVAILABLE')
            native=sha256(canonical(['paired-lease-check' if checking else 'paired-continue',bound['decision'],row['id']])).hexdigest()[:32]
            previous_job=(read_control(fields,COMMAND) or {}).get('id')
            request=dict(action='continue',id=native,strategyVersion=bound['decision'],previousJob=previous_job)
            with op.store.transaction():
                marker=dict(decision=bound['decision'],**incident) if checking else dict(decision=bound['decision'],pause=rule['control'])
                op.store.add(RESUME+native,canonical(marker))
                code,receipt=op._request_locked(request)
                require(code in (200,202),receipt.get('reason') or 'PRODUCTION_CONTROL_STATE_CHANGED')
                result=dict(**identity,id=row['id'],status='PENDING')
                op.store.add(RECEIPT+row['id'],canonical(dict(request=row,result=result,nativeContinue=native)))
            return 202,result
        if rule['control'] and rule['control']['operation']=='STOP' and row['operation']=='PAUSE':
            require(False,'PAIRED_RESUME_UNAVAILABLE')
        result=dict(**identity,id=row['id'],status='PENDING' if plan else 'COMPLETED')
        with op.store.transaction():
            op.store.add(CONTROL+bound['decision'],canonical(dict(operation=row['operation'],id=row['id'])))
            if not plan:
                op.set_preference('PAUSED','OWNER_PAUSED')
            op.store.add(RECEIPT+row['id'],canonical(dict(request=row,result=result,originalGroup=plan['group'] if plan else None)))
        return 200,result
    workspace._check_keys(spec,row.get('proofs'),challenge(spec))
    if action=='paired-close':
        previous=_close_receipt(op,fields,row['id'],spec)
        if previous:
            require(read_control(fields,RECEIPT+row['id'])['request']==row,'ACTION_ID_CONFLICT')
            return 200,previous
    require(not (rule['control'] or {}).get('mode'),'PAIRED_CLOSE_UNAVAILABLE')
    old=read_control(fields,CLOSE+bound['decision'])
    require(not plan and not e.journal.halt_reason(fields=fields) and rule['residual']>0 and
            (not old or _close_receipt(op,fields,old)['status']=='BLOCKED') and
            (op.preference(fields=fields)=='RUN' or rule['control']),'PAIRED_CLOSE_UNAVAILABLE')
    token=sha256(canonical([challenge(spec),bound['decision'],[(g['groupId'],g['outcome']) for g in rule['groups']],
                            format(rule['residual'],'f'),'CLOSE'])).hexdigest()
    from .production_run import ACCOUNT_LEASE_MS
    now=e.account_at or 0
    require(0<=e.clock()-now<ACCOUNT_LEASE_MS,'PAIRED_CLOSE_SNAPSHOT_STALE')
    if action=='paired-close-review' and row.keys()=={'action','spec','proofs'}:
        proposed={l['venue']:dict(marketId=l['marketId'],quantity=format(rule['qtyByVenue'][l['venue']],'f'),
                   side='SELL' if l['side']=='BUY' else 'BUY') for l in rule['legs']}
        legs=[proposed[l['venue']] for l in spec['legs']]
        return 200,dict(**identity,state='READY',scopeToken=token,quantity=format(rule['residual'],'f'),legs=legs,
                        observedAtMs=now,validUntilMs=now+ACCOUNT_LEASE_MS)
    require(action=='paired-close' and row.keys()=={'action','spec','proofs','scopeToken','id'}
            and row['scopeToken']==token,'WORKSPACE_BINDING_CHANGED')
    with op.store.transaction():
        op.store.add(CLOSE+bound['decision'],canonical(row['id']))
        op.store.add(RECEIPT+row['id'],canonical(dict(request=row,result=dict(decision=bound['decision'],
                     firstVenue=rule['first'],quantity=format(rule['residual'],'f')))))
        if rule['control']:
            op.set_preference('RUN','OWNER_CONFIRMED_CLOSE')
    return 202,dict(**identity,id=row['id'],status='PENDING')
