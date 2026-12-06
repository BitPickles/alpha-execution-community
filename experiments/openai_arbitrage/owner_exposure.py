"""Owner handoff of the remaining spot inventory after the original orders are terminal."""
from decimal import Decimal
from hashlib import sha256

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderFilled

from .once_run import BASE, FEE_COMPONENTS_KEY, _position_recheck
from lib.fee_cost import QUOTE_ASSET
from .production_controls import PAIR_HALTS, canonical, group_alias, read_control
from .production_journal import ACCOUNT_LEDGER_HALT, ENDED_HEDGE_HALT
from .production_risk import require


ZERO = Decimal(0)
CARRIED = 'openai:production:owner-retained-inventory'
ROUND_OPENING = 'openai:production:strategy-round-opening'
FINISH_FLOWS = 'openai:production:uncheckpointed-finish-flows'
RECEIPT = 'openai:production:owner-inventory-receipt:'


def totals(rows):
    return dict(atMs=min(row['at_ms'] for row in rows.values()),
                observed={v:row['at_ms'] for v,row in rows.items()},
                shared=any(row.get('peer_debits') for row in rows.values()),
                amounts={v:rows[v]['balances'][asset][0] for v,asset in BASE.items()})


def net_quantity(sample, opening):
    return sum((sample['amounts'][v]-Decimal(opening[v]['balances'][asset]['total'])
                for v,asset in BASE.items()),ZERO)


def original_quote_flows(orders, fees):
    from .portfolio_accounts import original_flows
    from decimal import localcontext
    with localcontext() as precision:
        precision.prec=80
        quote=dict.fromkeys(BASE,ZERO)
        for venue,order in orders:
            trades={str(event.trade_id):fees[venue][str(event.trade_id)] for event in order.events
                    if isinstance(event,OrderFilled)}
            quote[venue]+=original_flows(venue,order,trades).get(QUOTE_ASSET,ZERO)
        return quote


def remember_finish_flows(store, decision, group, flows):
    store.add(FINISH_FLOWS,canonical(dict(decision=decision,group=group,quote={v:str(n) for v,n in flows.items()})))


def valuation(quantity, market):
    if not market or not market.get('execution_fresh'):
        return None
    side='asks' if quantity < ZERO else 'bids'
    prices=[Decimal(market['markets'][v][side][0][0]) for v in BASE]
    return abs(quantity)*max(prices)


def view(execution, fields, *, sample=None):
    sample=execution.owner_account_sample if sample is None else sample
    raw=read_control(fields,ROUND_OPENING) or read_control(fields,'openai:opening')
    if not sample or not raw:
        return None
    quantity=net_quantity(sample,raw['opening'])
    carried=bool(read_control(fields,CARRIED))
    if carried:
        quantity=net_quantity(sample,read_control(fields,'openai:opening')['opening'])
    market=execution.workspace_market
    price_at=(market or {}).get('received_at_ms')
    amount=valuation(quantity,market) if price_at and 0 <= execution.clock()-price_at < 5000 else None
    return dict(quantity=str(quantity),carried=carried,holdings=str(sum(sample['amounts'].values(),ZERO)),
                usdt=str(amount) if amount is not None else None,atMs=sample['atMs'],
                byVenue={v:str(n) for v,n in sample['amounts'].items()})


def before_finish(execution,fields,decision,at):
    sample=execution.owner_account_sample
    opening=read_control(fields,ROUND_OPENING)
    if (not sample or sample.get('shared',True) or not opening or opening['decision']!=decision
            or not all(opening['opening'][v]['observed_at_ms']<=sample['observed'][v]<=at for v in BASE)):
        return None
    return view(execution,fields,sample=sample)


def remaining(execution,bound,fields):
    plan=execution.journal.active(fields=fields)
    if not plan or plan.get('strategyVersion')!=bound['decision']:
        return None
    orders=execution.journal.recovery_orders()
    group=group_alias(plan['group'])
    if not orders or not orders[0].filled_qty.as_decimal():
        return None
    fill_at=max((event.ts_event//1_000_000 for order in orders for event in order.events
                 if isinstance(event,OrderFilled)),default=0)
    if not all(o.is_closed for o in orders):
        return dict(group=group,review=None,fillAtMs=fill_at)
    flows=dict.fromkeys(BASE,ZERO)
    fees_by_venue={v:{} for v in BASE}
    originals=[]
    gross=ZERO
    facts=[]
    for order in orders:
        venue=order.instrument_id.venue.value.lower()
        qty=order.filled_qty.as_decimal()
        fees=read_control(fields,FEE_COMPONENTS_KEY+str(order.client_order_id))
        if qty and not fees:
            return dict(group=group,review=None,fillAtMs=fill_at)
        movement=qty if order.side==OrderSide.BUY else -qty
        gross+=movement
        flows[venue]+=movement
        originals.append((venue,order))
        fees_by_venue[venue].update(fees or {})
        flows[venue]-=sum((Decimal(n) for parts in (fees or {}).values() for asset,n in parts if asset==BASE[venue]),ZERO)
        facts.append([str(order.client_order_id),str(order.venue_order_id),order.status.name,str(qty),fees])
    quantity=sum(flows.values(),ZERO)
    if 'pairedSizing' in plan:
        from .paired_sizing import lot_balance
        outstanding=lot_balance(plan,originals,fees_by_venue)['exposure']
    else:
        outstanding=gross
    if outstanding==ZERO:
        return None
    review=sha256(canonical([bound['decision'],plan['group'],facts])).hexdigest()
    return dict(group=group,review=review,quantity=str(quantity),outstanding=str(outstanding),fillAtMs=fill_at,movements={v:str(n) for v,n in flows.items()})


def handle(execution,job):
    from .production_run import BALANCE_FIELDS
    from .strategy_lifecycle import marker
    store=execution.store
    prior=read_control(store.load(),RECEIPT+job['id'])
    if prior:
        return prior
    fields=store.load()
    bound=execution.operator.workspace.current(fields)
    require(bound and bound['phase']=='ACTIVE' and (bound['spec']['id'],bound['spec']['revision'])==
            (job['strategy'],job['revision']),'WORKSPACE_BINDING_CHANGED')
    pending=remaining(execution,bound,fields)
    require(pending and pending['review']==job['review'],'PRODUCTION_BALANCE_REVIEW_CHANGED')
    control=marker(fields,bound['decision'])
    finishing=control is not None and control['mode']=='FINISH'
    orders,fees=execution._original_reports()
    rows=None if finishing else execution._accounts()
    fields=store.load()
    case=remaining(execution,bound,fields)
    require(case==pending and len(orders)==len(execution.journal.recovery_orders())
            and all(order.is_closed for _,order in orders),'PRODUCTION_ORIGINAL_ORDER_OPEN')
    plan=execution.journal.active(fields=fields)
    matched=False
    if rows is not None:
        opening=execution._local_opening()
        match,_,_,_,deltas=_position_recheck(opening,orders,rows,fees)
        # During a freeze, keep unrelated manual movements visible for the normal balance review.
        expected={}
        for v,row in rows.items():
            require(row['balances'].keys()==opening[v]['balances'].keys(),'PRODUCTION_MANUAL_BALANCE_SCOPE_INVALID')
            projected={asset:(values if match[v][asset] else tuple(value-Decimal(deltas[v][asset][key])
                          for value,key in zip(values,BALANCE_FIELDS,strict=True))) for asset,values in row['balances'].items()}
            expected[v]=dict(row,balances=projected)
        matched=all(all(assets.values()) for assets in match.values())
    halt=execution.journal.halt_reason(fields=fields)
    result=dict(status='OWNER_RETAINED',group=case['group'],quantity=case['quantity'])
    with store.transaction():
        from .production_controls import COMMAND
        latest=store.load()
        require(execution.operator.workspace.current(latest)==bound and execution.journal.active(fields=latest)==plan
                and marker(latest,bound['decision'])==control
                and (read_control(latest,COMMAND) or {}).get('id')==job['id'], 'PRODUCTION_CONTROL_STATE_CHANGED')
        if finishing:
            remember_finish_flows(store,bound['decision'],plan['group'],original_quote_flows(orders,fees))
        else:
            execution._commit_accounts(expected,reported=matched)
        plan['ownerRemainder']=dict(quantity=case['quantity'],movements=case['movements'],request=job['id'])
        if plan.get('pairedAction')=='CLOSE':
            plan['ownerRemainder']['firstVenue']=plan.get('firstVenue') or (plan['buy'] if plan['firstSide']=='BUY' else plan['sell'])
        execution.journal._close(plan,execution.clock(),ZERO,'OWNER_RETAINED')
        execution.operator.release_group()
        store.add(CARRIED,b'true')
        store.add(RECEIPT+job['id'],canonical(result))
        store.audit('production_owner_retained_remainder',dict(**result,review=job['review'],strategy=job['strategy']))
        if halt in PAIR_HALTS | {ENDED_HEDGE_HALT,ACCOUNT_LEDGER_HALT} and (matched or halt!=ACCOUNT_LEDGER_HALT):
            execution.journal.release_halt_read_only(reason=halt,request_id=job['id'],at_ms=execution.clock())
    execution.journal._started_here=None
    execution.owner_retained=True
    execution._refresh_native()
    if rows is not None:
        execution._accept_accounts(rows)
        execution._observe_idle_balances(rows)
    execution.exposure,execution.orders_uncertain=ZERO,False
    if not finishing and not matched:
        execution.freeze(ACCOUNT_LEDGER_HALT)
    else:
        execution.arm=False
        execution.resume_check_required=True
        if not finishing:
            execution.write_alert.reconciled(execution.clock())
        execution._transition('FROZEN' if execution.journal.halt_reason() else 'WAITING',execution.journal.halt_reason())
    return result
