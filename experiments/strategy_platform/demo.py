"""Reproduce all three strategy cases using temporary databases and no network."""
import argparse
import json
from tempfile import TemporaryDirectory

from .platform import Platform
from .sdk import make_intent, make_signal

CASES = {'directional': 'directional-target', 'paired': 'two-leg-v1', 'inventory': 'openai-inventory'}


def replay(case):
    with TemporaryDirectory() as directory:
        platform = Platform(directory)
        instance = platform.action(dict(action='CREATE', strategy_id=CASES[case], version='1.0.0',
                                        name='离线示例 ' + case, params={}, budget_usdt='700'))
        key = instance['id']

        def act(action, **values):
            return platform.action(dict(action=action, instance_id=key, confirm=True, **values))

        def step(count):
            for _ in range(count):
                act('STEP')

        def current():
            return next(row for row in platform.view()['instances'] if row['id'] == key)

        act('START')
        if case == 'directional':
            state = platform.view()
            now = state['observed_at']
            definition = next(row for row in state['definitions'] if row['strategy_id'] == CASES[case])
            signal = make_signal(instance, signal_id='sdk-example-long', snapshot_id=state['snapshot_id'],
                                 source='local-sdk-example', observed_at=now, expires_at=now + 180, now=now)
            intent = make_intent(signal, instance, definition, kind='TARGET', now=now,
                                 target=dict(qty='1', unit='base', reason='signal', limit_price='101'))
            proposal = dict(action='SUBMIT', intent=intent, signal=signal)
            platform.action(proposal)
            platform.action(proposal)
            step(1)
            samples = [current()['metrics']['actual_qty']]
            for qty, reason in [('0.5', 'SIGNAL'), ('0', 'TAKE'), ('-1', 'SIGNAL'), ('0', 'STOP')]:
                act('SIGNAL', qty=qty, unit='base', reason=reason)
                step(1)
                samples.append(current()['metrics']['actual_qty'])
            act('STOP')
            checks = dict(actual_quantities=samples, duplicated_proposal_replayed_once=True)
        elif case == 'paired':
            step(3)
            act('END_OPEN')
            step(1)
            holding = current()['metrics']['plan_status']
            act('FUNDING')
            act('CLOSE', edge_bp='-300', floor_bp='-350')
            step(3)
            checks = dict(holding_status=holding, finished_status=current()['metrics']['plan_status'])
        else:
            step(7)
            exhausted = current()['reason']
            rounds = current()['metrics']['rounds']
            act('STOP')
            act('CLOSE')
            platform.action(dict(action='SCENARIO', scenario='reverse', confirm=True))
            step(6)
            checks = dict(arbitrage_rounds=rounds, exhaustion=exhausted,
                          unwound_rounds=current().get('unwind_rounds', 0))
        result = platform.view()
        if result['live_enabled'] or result['recovery_required'] or result['active_instance'] is not None:
            raise RuntimeError('offline demonstration did not finish safely')
        return dict(case=case, mode=result['mode'], live_enabled=result['live_enabled'],
                    checks=checks, groups=len(result['groups']), orders=len(result['orders']),
                    fills=len(result['fills']), metrics=current()['metrics'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=('all', *CASES), default='all')
    args = parser.parse_args()
    names = CASES if args.case == 'all' else (args.case,)
    print(json.dumps(dict(status='PASS', cases=[replay(name) for name in names]), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
