"""Evidence required before an owner can recheck an idle strategy's original authorization."""
from contextlib import closing
import json
from .production_controls import COMMAND, RECEIPT, read_control
from .production_journal import COMPLETED, OWNER_CHECK_HALTS, VENUE_UNCONFIRMED, idle_account_read_venue
from .production_risk import ProductionBlocked, require
from .workspace_binding import challenge


def _installed_scope(authority, spec):
    marker=getattr(authority,'workspace_install',None) or {}
    revision=marker.get('strategyRevision')
    if marker.get('strategyId')!=spec['id'] or type(revision) is not int or not 1<=revision<=spec['revision']:
        return False
    if revision==spec['revision']:
        return marker.get('scopeDigest')==challenge(spec)
    # A draft may be edited after preparation. Verify the sealed selection and its original
    # digest separately from the owner's later, final approval.
    prepared=getattr(authority,'spec',None) or {}
    return (prepared.get('id')==spec['id'] and prepared.get('revision')==revision and prepared.get('legs')==spec['legs']
            and marker.get('scopeDigest')==challenge(prepared))


def historical_run(execution, fields, bound, rule):
    """Return the exact eligible halt for the original owner's still-current run, or None."""
    halt=execution.journal.halt_reason(fields=fields)
    if (not bound or bound.get('phase')!='ACTIVE' or not getattr(execution.authority,'managed',False)
            or halt not in OWNER_CHECK_HALTS or execution.journal.active(fields=fields)
            or rule['control'] or rule['action']!='OPEN' or rule['openedOnce']
            or execution.operator.preference(fields=fields)!='PAUSED' or execution.operator.manual_group(fields=fields)):
        return None
    spec,decision=bound['spec'],bound['decision']
    saved=read_control(fields,RECEIPT+decision) or {}
    request,result=saved.get('request') or {},saved.get('result') or {}
    evidence=result.get('evidence') or {}
    if (not _installed_scope(execution.authority,spec) or result.get('status')!='DONE'
            or request.get('action') not in ('workspace-bind','paired-bind') or result.get('action')!=request['action']
            or request.get('id')!=decision or result.get('id')!=decision or request.get('spec')!=spec
            or request.get('scopeToken')!=bound.get('scopeToken') or evidence.get('runPreference')!='RUN'
            or evidence.get('strategyVersion')!=decision or evidence.get('strategyId')!=spec['id']
            or evidence.get('strategyRevision')!=spec['revision']):
        return None
    try:
        execution.operator.workspace._check_keys(spec,request.get('proofs'),challenge(spec))
    except ProductionBlocked:
        return None
    # Older pause requests can be accepted even when the preference is already PAUSED.
    # The audit sequence establishes their order relative to the freeze without using wall clocks.
    with execution.store.lock:
        with closing(execution.store.db.execute(
                """SELECT seq,code,details,at_ns FROM audit WHERE code IN ('production_halt','production_operator_action',
                   'production_operator_preference') ORDER BY seq DESC""")) as rows:
            system_pause=False
            incident=None
            for seq,code,raw,at_ns in rows:
                event=json.loads(raw)
                if code=='production_operator_action':
                    if event.get('action')=='pause':
                        return None
                elif code=='production_halt':
                    if incident or not system_pause or event.get('reason')!=halt or event.get('activeGroup') is not False:
                        return None
                    incident=dict(halt=halt)
                    if halt==VENUE_UNCONFIRMED:
                        venue=idle_account_read_venue(execution.store,seq,event,at_ns)
                        if venue not in {leg['venue'] for leg in spec['legs']}:
                            return None
                        incident.update(venue=venue,haltSeq=seq)
                elif event.get('preference')=='PAUSED':
                    if system_pause or event.get('reason')!=halt:
                        return None
                    system_pause=True
                elif event.get('preference')=='RUN':
                    return incident if event.get('reason') in ('WORKSPACE_OWNER_CONFIRMED','DASHBOARD_CONTINUE') else None
    return None


def run_intent(execution, fields, rule, historical):
    control=rule['control'] or {}
    if control.get('operation')=='STOP' or rule['openedOnce'] and rule['action']=='OPEN':
        return 'STOPPED'
    if control.get('operation')=='PAUSE':
        return 'PAUSED'
    if historical or execution.operator.preference(fields=fields)=='RUN':
        return 'RUN'
    job=read_control(fields,COMMAND) or {}
    if job.get('action')=='pause':
        return 'PAUSED'
    with execution.store.newest_audit_details('production_operator_preference') as changes:
        for row in changes:
            if row.get('preference')=='PAUSED' and row.get('reason') in ('DASHBOARD_PAUSE','OWNER_PAUSED','DASHBOARD_TAKE_OVER'):
                return 'PAUSED'
            if row.get('preference')=='RUN':
                return 'RUN'
    return 'UNKNOWN'


def verify_originals(execution):
    fields,orders,intents=execution.store.load_order_snapshot()
    require(not execution.journal.active(fields=fields),'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
    originals={str(cid):order for cid,order in orders.items()}
    require(set(originals)=={row['client_order_id'] for row in intents},'PRODUCTION_DURABLE_DISPATCH_UNVERIFIED')
    for row in intents:
        cid=row['client_order_id']
        require(isinstance(row.get('group_id'),str),'PRODUCTION_DURABLE_DISPATCH_UNVERIFIED')
        closed=read_control(fields,COMPLETED+row['group_id']) or {}
        order=originals[cid]
        require(cid in closed.get('ids',()),'PRODUCTION_DURABLE_DISPATCH_UNVERIFIED')
        if row['dispatch_attempted']:
            require(order.is_closed and closed.get('outcome')!='NEVER_DISPATCHED','PRODUCTION_DURABLE_DISPATCH_UNVERIFIED')
        else:
            require(not order.is_open and order.venue_order_id is None and not order.filled_qty.as_decimal()
                    and 'openai:ack:'+cid not in fields,'PRODUCTION_DURABLE_DISPATCH_UNVERIFIED')
