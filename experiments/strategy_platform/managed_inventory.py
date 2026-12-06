"""Wall-clock scheduling state for the opt-in local inventory planner."""

from . import inventory
from .ledger import event, exposure


def state_for(instance):
    return instance.get('managed_inventory_runs', {}).get(instance['definition_digest'])


def bind(instance, definition):
    logic = definition['signal_logic']
    if logic['mode'] == 'managed_inventory':
        runs = instance.setdefault('managed_inventory_runs', {})
        runs.setdefault(definition['digest'], dict(
            interval=logic['interval_seconds'], limit=logic['max_rounds'], completed=0, checks=0,
            phase='READY', next_at=None, last_at=None, reason=None))


def start(rule, now):
    if rule['phase'] not in ('SCHEDULED', 'WAITING_MARKET', 'SETTLING'):
        next_at = now if rule['last_at'] is None else max(now, rule['last_at'] + rule['interval'])
        rule.update(phase='SCHEDULED', next_at=next_at, reason=None)


def stop(rule, status):
    if rule['phase'] not in ('COMPLETE', 'SETTLING'):
        rule.update(phase=status, next_at=None, reason=None)


def check(state, instance, target, now):
    rule = state_for(instance)
    if (instance['status'] != 'RUNNING' or rule['completed'] >= rule['limit']
            or rule['next_at'] is None or now < rule['next_at']):
        return False
    if state['market_scenario'] in ('disconnect', 'mismatch'):
        decision, reason, spread = None, '等待模拟账户与盘口恢复一致。', None
    else:
        decision, reason, spread = inventory.plan(state, instance, target, now)
    rule.update(checks=rule['checks'] + 1, last_at=now)
    instance.update(reason=reason, spread_bp=spread, heartbeat_at=now)
    if decision is None:
        if rule['reason'] != reason:
            event(state, now, 'WAIT', reason, instance=instance)
        rule.update(phase='WAITING_MARKET', next_at=now + rule['interval'], reason=reason)
        return False
    rule.update(phase='SETTLING', next_at=None, reason=None)
    return True


def finish_attempt(state, instance, now, *, filled, reason=None):
    rule = state_for(instance)
    if filled:
        rule['completed'] += 1
    if rule['completed'] >= rule['limit']:
        reason = '已达到成交轮数上限，已换仓的库存保留在各自模拟账户。'
        rule.update(phase='COMPLETE', next_at=None, reason=reason)
        instance.update(status='STOPPED', reason=reason)
        if exposure(state, instance) == 0:
            state['active_instance'] = None
    elif instance['status'] == 'RUNNING':
        rule.update(phase='SCHEDULED', next_at=now + rule['interval'], reason=reason)
    else:
        rule.update(phase=instance['status'], next_at=None, reason=reason)


def view(instance):
    rule = state_for(instance)
    if rule is None:
        return None
    return dict(mode='MANAGED_INVENTORY', status=rule['phase'], intervalSeconds=rule['interval'],
                maxRounds=rule['limit'], completedRounds=rule['completed'], checks=rule['checks'],
                nextCheckAt=rule['next_at'], lastCheckAt=rule['last_at'],
                reason=rule['reason'] or instance.get('reason'))
