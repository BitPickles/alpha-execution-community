"""Bind a platform instance to the frozen two-leg planner and its local replay."""
from dataclasses import replace
from decimal import Decimal

from experiments.two_leg.accounting import summarize
from experiments.two_leg.model import Account
from experiments.two_leg.replay import Simulation, books_for

from .ledger import D, PAIRED, ZERO, apply_fill, event, scope


class PairedReplay(Simulation):
    def __init__(self, directory, clock, budget_usdt):
        super().__init__(directory, clock)
        self.cap = D(budget_usdt) / 2

    def sync(self):
        plan = self.engine.read()['plan']
        if plan is None or plan['status'] in ('DRAFT', 'COMPLETE'):
            return False
        self.venue.bind(plan)
        frame = self.venue.snapshot(plan, self.clock())
        if frame.complete:
            accounts = {}
            for leg, market_price in (('A', Decimal(50000)), ('B', Decimal(50800))):
                position = frame.positions[leg]
                gross = abs(position) * market_price
                accounts[leg] = Account(max(ZERO, self.cap - gross), max(ZERO, Decimal(1) + position),
                                        self.cap, gross, ZERO, position)
            frame = replace(frame, accounts=accounts)
        return self.engine.reconcile(frame)


def mirror(state, instance, group, plan, *, audit, now):
    """Project existing plan and its authoritative fills into common views."""
    group.update(source='TWO_LEG_OFFLINE_REPLAY', plan_id=plan['id'], phase=plan['phase'], status=plan['status'],
                 reason=plan['reason'])
    current_group = plan['group']
    instance['paired'] = dict(matched_open_usdt=plan['matched_open_usdt'], matched_close_usdt=plan['matched_close_usdt'],
                              position_base=plan['position_base'], phase=plan['phase'], plan_status=plan['status'],
                              opening=plan['opening'], closing=plan['closing'], budgets=plan['budgets'],
                              unpaired_qty=current_group['unpaired_qty'] if current_group else '0', reason=plan['reason'])
    for oid, original in plan['orders'].items():
        if oid not in state['orders']:
            account_id = scope(PAIRED[0 if original['leg'] == 'A' else 1])
            state['orders'][oid] = dict(original, instance_id=instance['id'], group_id=group['id'],
                                        native_group_id=original['group'], account_id=account_id,
                                        reducing=original['phase'] == 'CLOSE', filled_qty='0')
            group['order_ids'].append(oid)
    for fill in plan['fills']:
        apply_fill(state, state['orders'][fill['order_id']], fill, now)
    for oid, original in plan['orders'].items():
        order = state['orders'][oid]
        order.update(state=original['state'], status=original['state'], venue_order_id=original['venue_order_id'])
    if len(audit) < group.get('paired_audit_cursor', 0):
        raise ValueError('双腿审计记录不完整')
    for row in audit[group.get('paired_audit_cursor', 0):]:
        event(state, row['time'], 'PAIR_' + row['type'], row['message'], instance=instance, group=group['id'],
              order=row.get('order'))
    group['paired_audit_cursor'] = len(audit)


def align_legacy_order_states(snapshot):
    """Older pair mirrors kept the latest native state in status and the first observation in state."""
    for gid, group in snapshot['groups'].items():
        if (group.get('id') != gid or group.get('kind') != 'PAIRED'
                or group.get('source') != 'TWO_LEG_OFFLINE_REPLAY' or not group.get('plan_id')):
            continue
        for oid in group['order_ids']:
            order = snapshot['orders'].get(oid)
            if (order and order.get('state') != order.get('status')
                    and order.get('id') == oid and order.get('group_id') == gid
                    and order.get('instance_id') == group['instance_id'] and order.get('plan_id') == group['plan_id']
                    and order.get('native_group_id') and order['native_group_id'] == order.get('group')
                    and order.get('status') in ('PENDING', 'WORKING', 'CANCEL_PENDING', 'TERMINAL')):
                order['state'] = order['status']


def valuation(state, instance, plan, venue, now):
    """Reuse the original executable-depth estimate with common ledger facts."""
    if plan['status'] == 'COMPLETE':
        return {}
    scenarios = {'stale', 'disconnect', 'mismatch', 'incomparable'}
    market = 'stale' if not venue['connected'] or state['market_scenario'] in scenarios else venue['market']
    book = books_for(plan, now, market)
    legs = {scope(row): name for name, row in zip(('A', 'B'), PAIRED, strict=True)}
    funding = [
        dict(id=row['id'], leg=legs[row['account_id']], kind='FUNDING', time=row['at'], amount_usdt=row['amount'])
        for row in state['ledger'].values()
        if row['instance_id'] == instance['id'] and row['type'] == 'FUNDING_ACTUAL' and row['currency'] == 'USDT'
    ]
    facts = dict(plan, cashflows=funding, cashflow_coverage=dict(FUNDING=bool(funding), BORROW=True, OTHER=True))
    report = summarize(facts, book, now, exit_fee_bps={'A': '5', 'B': '5'})
    exit_view = report['exit']
    return dict(exit_coverage=exit_view['coverage'], exit_gross=exit_view['gross'], exit_fee=exit_view['fees'],
                exit_net=exit_view['net'], actual_open_spread_bp=report['opening_spread_bp'])
