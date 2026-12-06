"""Capture owner controls through the real HTTP handler over in-memory transport and two simulated venues."""
from collections import Counter
from contextlib import nullcontext
from decimal import Decimal
import json
from threading import Event
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from experiments.openai_arbitrage.owner_exposure import FINISH_FLOWS, ROUND_OPENING
from experiments.openai_arbitrage.paired_workflow import RECEIPT
from experiments.openai_arbitrage.production_controls import read_control
from experiments.openai_arbitrage.production_journal import BITGET_MANUAL_QUOTE_DELTA
from experiments.openai_arbitrage.production_run import OWNER_BALANCE
from tests.dashboard_v2.isolated_strategy_workbench import request


def balance_reads(scene):
    paths = ('/api/v3/account/assets', '/api/v4/spot/accounts')
    return Counter(venue for venue, method, path in scene.network.paths if method == 'GET' and path in paths)


def native_account_history(engine):
    return {str(key): len(account.events) for key, account in engine.store.load_accounts().items()}


def check_rounds(case, scene, spec, decision, engine, server, headers):
    selected = '/api/operations/v1/live-strategies/' + spec['id']
    world = scene.world

    def route(suffix, body=None):
        return json.loads(request(server, selected + suffix, headers, body))

    def submit(action):
        body = dict(action=action, revision=spec['revision'], requestId=str(uuid4()))
        return route('/control', body)['control']

    def await_receipt(receipt):
        def completed():
            current = route('/progress')['control']
            case.assertEqual(current['id'], receipt['id'])
            case.assertNotEqual(current['status'], 'BLOCKED', current)
            return current['status'] == 'COMPLETED'
        case.wait(completed, service=scene.service, limit=30)
        return receipt['id']

    def opening():
        return read_control(engine.store.load(), ROUND_OPENING)

    def opening_count():
        return sum(row['code'] == 'production_strategy_round_started' for row in engine.store.audits())

    def finish(last_fill=None):
        # Delimit a single worker tick so the venue can fill before the owner request, while the native group is still open.
        with engine._tick_lock if last_fill else nullcontext():
            before = (balance_reads(scene), opening(), opening_count(), native_account_history(engine), list(world.operations))
            if last_fill:
                last_fill()
                case.assertIsNotNone(engine.journal.active())
            receipt = submit('FINISH')
            if last_fill:
                case.assertEqual(receipt['status'], 'PENDING')
        await_receipt(receipt)
        def ended():
            run = route('/progress').get('execution') or {}
            return run if (run.get('lifecycle') or {}).get('phase') == 'DONE' else None
        run = case.wait(ended, service=scene.service)
        case.assertEqual((run['lifecycle']['mode'], run['lifecycle']['phase']), ('FINISH', 'DONE'))
        case.assertTrue(run['canResume'])
        case.assertEqual(engine.operator.preference(), 'PAUSED')
        case.assertEqual((balance_reads(scene), opening(), opening_count(), native_account_history(engine), world.operations), before)

    def start():
        before = balance_reads(scene)
        previous_count = opening_count()
        command = await_receipt(submit('RESUME'))
        native = read_control(engine.store.load(), RECEIPT + command)['nativeContinue']
        case.assertEqual(opening()['command'], native)
        case.assertEqual(opening_count(), previous_count + 1)
        case.assertEqual(engine.operator.preference(), 'RUN')
        for venue in ('gate', 'bitget'):
            case.assertGreater(balance_reads(scene)[venue], before[venue])
            case.assertEqual(Decimal(opening()['opening'][venue]['balances']['USDT']['total']),
                             world.balances[venue]['USDT'])
        return command

    def attributed_cash():
        fields = engine.store.load()
        return tuple(Decimal(fields.get(key, b'0').decode()) for key in (BITGET_MANUAL_QUOTE_DELTA, OWNER_BALANCE+'gate-quote'))

    # The exchange reports the last fill before FINISH. The worker must reconcile this original without a wallet snapshot.
    case.assertEqual(opening()['command'], decision)
    oid, row = next(iter(world.live_orders.items()))
    original_group = engine.journal.active()['group']
    opening_cash = {v: Decimal(opening()['opening'][v]['balances']['USDT']['total']) for v in ('bitget', 'gate')}
    outside = attributed_cash()
    case.assertEqual([op[1] for op in world.operations], ['IOC', 'GTC'])
    def fill_last_leg():
        case.assertTrue(world._open(row))
        world.fill(oid, world._remaining(row))
        case.assertFalse(world._open(row))
    finish(last_fill=fill_last_leg)
    scene.market.low_edge = '710.00'  # No further trading opportunity during the measured rounds.
    case.assertIsNone(engine.journal.active())
    flows = read_control(engine.store.load(), FINISH_FLOWS)
    case.assertEqual((flows['decision'], flows['group']), (decision, original_group))
    pair_cash = {v: world.balances[v]['USDT'] - opening_cash[v] for v in opening_cash}
    case.assertLess(pair_cash['gate'], 0)
    case.assertGreater(pair_cash['bitget'], 0)
    case.assertEqual({v: Decimal(x) for v, x in flows['quote'].items()}, pair_cash)
    first = start()
    case.assertEqual(attributed_cash(), outside)
    case.assertIsNone(read_control(engine.store.load(), FINISH_FLOWS))
    finish()
    stopped = (balance_reads(scene), opening(), opening_count(), native_account_history(engine))
    world.balances['bitget']['USDT'] += Decimal('444.02841800')
    world.balances['bitget']['BGB'] -= Decimal('.11778776')
    world.balances['gate']['OPENAI'] += Decimal('.01')
    with patch.object(engine, 'tick', wraps=engine.tick) as ticks:
        scene.market.low_edge = None
        route('')
        route('/progress')
        route('/balance')
        case.wait(lambda: ticks.call_count >= 2, service=scene.service)
    scene.market.low_edge = '710.00'
    case.assertEqual((balance_reads(scene), opening(), opening_count(), native_account_history(engine)), stopped)
    second = start()
    case.assertNotEqual(first, second)
    case.assertEqual(attributed_cash(), (outside[0]+Decimal('444.02841800'), outside[1]))
    case.assertEqual(Decimal(opening()['opening']['bitget']['balances']['BGB']['total']), world.balances['bitget']['BGB'])
    case.assertEqual(Decimal(opening()['opening']['gate']['balances']['OPENAI']['total']), world.balances['gate']['OPENAI'])
    finish()
    case.assertEqual([op[1] for op in world.operations], ['IOC', 'GTC'])
    case.assertFalse(world.live_orders and any(world._remaining(row) for row in world.live_orders.values()))


def check_unconfirmed_cancel(case, scene, spec, decision, engine, server, headers):
    selected = '/api/operations/v1/live-strategies/' + spec['id']
    def route(suffix, body=None):
        return json.loads(request(server, selected + suffix, headers, body))

    world = scene.world
    first_opening = read_control(engine.store.load(), ROUND_OPENING)
    case.assertEqual(first_opening['command'], decision)
    original_lookup = Event()
    respond = scene.network.respond
    def observe(venue, wire):
        path = urlsplit(wire.url).path
        if world.lose_lookup and wire.method == 'GET' and (path.endswith('/order-info') or '/spot/orders/' in path):
            original_lookup.set()
        return respond(venue, wire)

    with patch.object(scene.network, 'respond', observe):
        world.lose_cancel_ack = True
        request_body = dict(action='FINISH', revision=spec['revision'], requestId=str(uuid4()))
        receipt = route('/control', request_body)['control']
        case.assertEqual(receipt['status'], 'PENDING')
        cash_reads = balance_reads(scene)
        account_history = native_account_history(engine)
        case.assertTrue(original_lookup.wait(30), 'the original order was never queried after its cancellation reply was lost')
        pending = route('/progress')
        case.assertEqual((pending['control']['id'], pending['control']['status']), (receipt['id'], 'PENDING'))
        case.assertNotIn(pending['execution']['lifecycle']['phase'], ('CHOICE', 'DONE'))
        case.assertFalse(pending['execution']['canResume'])
        case.assertEqual([op[1] for op in world.operations], ['IOC', 'GTC', 'CANCEL'])
        world.lose_lookup = False
        def phase(expected):
            run = route('/progress').get('execution') or {}
            life = run.get('lifecycle') or {}
            return life if life.get('phase') == expected else None
        settled = case.wait(lambda: phase('CHOICE'), service=scene.service, limit=30)
        case.assertEqual(Decimal(settled['remaining']), Decimal('.04'))
        case.assertEqual(balance_reads(scene), cash_reads)
        case.assertEqual(route('/control', request_body)['control']['id'], receipt['id'])
        handoff = route('/balance')['handoff']
        route('/balance', dict(action='retain-exposure', id=uuid4().hex, revision=spec['revision'], review=handoff['review']))
        case.wait(lambda: phase('DONE'), service=scene.service, limit=30)
    case.assertEqual(engine.operator.preference(), 'PAUSED')
    case.assertEqual(read_control(engine.store.load(), ROUND_OPENING), first_opening)
    case.assertEqual(balance_reads(scene), cash_reads)
    case.assertEqual(native_account_history(engine), account_history)
    case.assertEqual([op[1] for op in world.operations], ['IOC', 'GTC', 'CANCEL'])
    case.assertFalse(any(world._open(row) for row in world.live_orders.values()))
