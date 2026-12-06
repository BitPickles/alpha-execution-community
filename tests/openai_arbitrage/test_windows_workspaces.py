"""Concurrent owner workflows against the same synthetic, authenticated exchange wallets."""
from contextlib import closing
from decimal import Decimal
import json
import os
from secrets import token_hex
from threading import RLock
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit

from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
from experiments.openai_arbitrage.venue_execution import client_text
from experiments.openai_arbitrage.windows_workspaces import WindowsWorkspaces
from experiments.openai_arbitrage.workspace_binding import specification
from tests.openai_arbitrage import test_windows_workspace as fixture


@unittest.skipUnless(os.name=='nt','protected Windows execution')
class PortfolioTests(unittest.TestCase):
    def wait(self, pool, predicate, limit=35):
        until = monotonic()+limit
        while monotonic() < until:
            if predicate():
                return
            sleep(.06)
        self.fail([(w.failure, w.engine and w.engine.state, w.engine and w.engine.reason,
                    w.engine and w.engine.journal.halt_reason(), w.engine and w.engine.balance_mismatch)
                   for w in pool.members()])

    def test_two_owner_confirmations_original_fills_shared_cash_and_isolated_close(self):
        setup = fixture.WindowsWorkspaceTests()
        self.addCleanup(setup.doCleanups)
        with setup.setup_service(resting=True) as scene, closing(WindowsWorkspaces(
                scene.directory,scene.book.center,scene.package)) as pool:
            scene.service.close()
            pool.start()
            legs = [dict(leg, marketId=leg['venue']+'/SPOT/'+leg['symbol'],
                         side='BUY' if leg['venue']=='gate' else 'SELL')
                    for leg in sorted(scene.spec['legs'],key=lambda i:i['venue']!='gate')]
            def strategy(quantity):
                return specification(dict(id='ls-'+token_hex(16), revision=1, templateId='custom-two-leg',
                    name='独立策略 '+quantity, legs=legs, settings=dict(executionMode='ONE_SHOT',
                    sizing=dict(mode='QUANTITY_RATIO',firstQuantity=quantity,secondPerFirst='1'),
                    entry=dict(mode='FIXED_BP',minNetBp='17'), hedge={'minNetBp':'13'},
                    limits={'firstLegUsdt':'30','secondLegUsdt':'30'})))
            a,b = strategy('0.02'),strategy('0.03')
            driver = PairedStrategyDriver(scene.book.center,pool.driver)
            scene.market.low_edge='800.00'
            consumed = {}
            deduction_reads = []
            network_lock = RLock()
            scene.owner=SimpleNamespace(engine=SimpleNamespace(store=SimpleNamespace(intentions=lambda:list(consumed.values()))))
            exchange=scene.network.respond
            def signed(venue, wire):
                with network_lock:
                    if venue=='bitget' and urlsplit(wire.url).path=='/api/v3/account/deduct-info':
                        deduction_reads.append(monotonic())
                    if wire.method=='POST':
                        body=json.loads(wire.body)
                        token=body.get('clientOid') or body['text']
                        matches=[]
                        for worker in pool.members():
                            engine=worker.engine
                            if engine:
                                _, orders, intents=engine.store.load_order_snapshot()
                                pending={r['client_order_id']:r for r in intents if r['dispatch_attempted']}
                                matches.extend(pending[str(cid)] for cid,o in orders.items()
                                    if str(cid) in pending and client_text(venue,o)==token)
                        self.assertEqual(len(matches),1)
                        self.assertNotIn(token,consumed)
                        consumed[token]=matches[0]
                    return exchange(venue,wire)
            scene.network.respond=signed
            for spec in (a,b):
                self.assertEqual(driver.inspect(spec)['code'],'INSTALL_REQUIRED')
                self.assertEqual(driver.prepare(spec)['status'],'PREPARING')
                self.wait(pool,lambda:pool.for_strategy(spec).installation_state(spec)['code']=='INSTALLED')
            one,two=pool.members()
            self.assertIsNot(one.engine.authority,two.engine.authority)
            self.assertNotEqual(one.installation_id,two.installation_id)
            self.assertEqual(one.engine.pair_reservation_path,two.engine.pair_reservation_path)
            decisions=[]
            for spec in (a,b):
                review=driver.inspect(spec)
                self.assertEqual(review['state'],'READY',review)
                decision=token_hex(16)
                self.assertEqual(driver.confirm(spec,decision,review['scopeToken'])['status'],'PENDING')
                self.wait(pool,lambda:(driver.lookup(decision) or {}).get('status')=='ACTIVE')
                decisions.append(decision)
            self.assertEqual(scene.world.count_writes(),0)
            self.assertEqual([driver.execution_for(spec)['progress']['stage'] for spec in (a,b)],
                             ['WAITING_SPREAD','WAITING_SPREAD'])
            pause, resume = token_hex(16),token_hex(16)
            self.assertEqual(driver.control(b,'PAUSE',pause)['status'],'COMPLETED')
            self.wait(pool,lambda:driver.execution_for(b).get('canResume'))
            self.assertFalse(driver.execution_for(a).get('canResume'))
            self.assertEqual(driver.execution_for(a)['progress']['stage'],'WAITING_SPREAD')
            self.assertEqual(driver.control(b,'RESUME',resume)['status'],'PENDING')
            self.wait(pool,lambda:(driver.lookup_control(b,resume) or {}).get('status')=='COMPLETED')
            self.wait(pool,lambda:driver.execution_for(b)['progress']['stage']=='WAITING_SPREAD')
            self.assertEqual(driver.control(b,'RESUME',resume)['status'],'COMPLETED')
            self.assertIsNone(driver.lookup_control(a,resume))
            self.assertEqual([worker.engine.operator.workspace.current(worker.engine.store.load())['decision']
                              for worker in (one,two)],decisions)
            self.assertEqual(scene.world.count_writes(),0)
            from experiments.openai_arbitrage.production_dashboard import _strategy_change
            from experiments.openai_arbitrage.once_run import BASE
            from time import time_ns
            from copy import deepcopy
            for spec, worker in ((a,one),(b,two)):
                snapshot=worker.engine.store.load_order_snapshot()
                status=deepcopy(worker.status())
                for venue in BASE:
                    self.assertGreater(Decimal(status['balances'][venue][BASE[venue]]['total']),0)
                    status['markets'][venue].update(bid='5000',ask='5100')
                self.assertEqual(_strategy_change(status,snapshot,dict(id=spec['id'],revision=1),time_ns()//1_000_000),'0')
            scene.market.low_edge=None
            self.wait(pool,lambda:len(scene.world.live_orders)==2)
            self.assertEqual(len(consumed),4)
            self.assertEqual(driver.control(b,'RESUME',token_hex(16))['status'],'BLOCKED')
            self.assertGreaterEqual(len(deduction_reads),4)
            self.assertTrue(all(later-earlier>=.98 for earlier,later in zip(deduction_reads,deduction_reads[1:])),
                            [round(b-a,3) for a,b in zip(deduction_reads,deduction_reads[1:])])
            self.assertEqual({row['qty'] for row in scene.world.live_orders.values()}, {'0.0200','0.0300'})
            self.assertTrue(all(w.engine.journal.active() for w in (one,two)))
            from experiments.dashboard_v2.windows_workspace_host import WindowsHost
            from experiments.dashboard_v2.m4_read_observation import receipt_scope
            from experiments.openai_arbitrage.production_controls import group_alias
            host=object.__new__(WindowsHost)
            host.workspace=pool
            host._workspace_owner_access=lambda ticket:ticket=='test-console-owner'
            for spec,worker in ((a,one),(b,two)):
                group=group_alias(worker.engine.journal.active()['group'])
                def group_visible():
                    view=host.read_group_status('test-console-owner',group)
                    binding=((view or {}).get('operator') or {}).get('workspaceStrategy') or {}
                    return view and receipt_scope(view)[0]==group and (binding.get('id'),binding.get('revision'))==(spec['id'],spec['revision'])
                self.wait(pool,group_visible)
                self.assertIsNone(host.read_group_status('foreign-ticket',group))
                detail=pool.driver.workspace_observation(spec)
                self.assertEqual(detail['status']['operator']['workspaceStrategy']['id'],spec['id'])
                self.assertIn('equity',detail['ledger'])
            self.assertIsNone(host.read_group_status('test-console-owner','grp-'+'0'*20))
            with network_lock:
                for identifier, row in scene.world.live_orders.items():
                    scene.world.fill(identifier, scene.world._remaining(row))
            self.wait(pool,lambda:all(not w.engine.journal.active() for w in (one,two)))
            self.wait(pool,lambda:all(driver.execution_for(spec).get('positions') for spec in (a,b)))
            self.assertEqual([Decimal(driver.execution_for(spec)['positions'][0]['quantity']) for spec in (a,b)],
                             [Decimal('.02'),Decimal('.03')])
            self.assertFalse(driver.execution_for(b).get('canResume'))
            from experiments.openai_arbitrage.portfolio_accounts import MOVEMENT
            from experiments.openai_arbitrage.once_run import FEE_COMPONENTS_KEY
            from experiments.openai_arbitrage.production_run import FEE_MARK
            for spec, worker in ((a,one),(b,two)):
                snapshot=worker.engine.store.load_order_snapshot()
                fields=snapshot[0]
                owner=dict(id=spec['id'],revision=1)
                def priced():
                    return _strategy_change(worker.status(),snapshot,owner,time_ns()//1_000_000)
                self.wait(pool,priced)
                current=worker.status()
                expected=Decimal(0)
                own=[json.loads(value) for key,value in fields.items() if key.startswith(MOVEMENT)]
                for venue in BASE:
                    venue_flows=[trade['flows'] for trade in own if trade['venue']==venue]
                    qty=sum(Decimal(flows.get(BASE[venue],0)) for flows in venue_flows)
                    price=Decimal(current['markets'][venue]['bid' if qty>0 else 'ask'])
                    expected+=sum(Decimal(flows.get('USDT',0)) for flows in venue_flows)+qty*price
                self.assertEqual(Decimal(priced()),expected)
                gate_cid=next(key[len(MOVEMENT):] for key,value in fields.items()
                              if key.startswith(MOVEMENT) and json.loads(value)['venue']=='gate')
                costs=json.loads(fields[FEE_COMPONENTS_KEY+gate_cid])
                next(iter(costs.values())).extend([['USDT','0.02'],['OPENAI','0.0001'],['GT','0.0014']])
                adjusted=dict(fields)
                adjusted[FEE_COMPONENTS_KEY+gate_cid]=json.dumps(costs).encode()
                adjusted.pop(FEE_MARK+gate_cid,None)
                self.assertIsNone(_strategy_change(current,(adjusted,*snapshot[1:]),owner,time_ns()//1_000_000))
                adjusted[FEE_MARK+gate_cid]=b'{"price":"30","amount":"0.0014"}'
                net=_strategy_change(current,(adjusted,*snapshot[1:]),owner,time_ns()//1_000_000)
                self.assertEqual(Decimal(net),expected-Decimal('.062')-Decimal('.0001')*Decimal(current['markets']['gate']['bid']))
                worker.dashboard.sample_equity(current)
                curve=pool.driver.workspace_observation(spec)['ledger']['strategyEquity']
                self.assertEqual((curve['id'],curve['revision'],curve['basis']),(spec['id'],1,'STRATEGY_NET_CHANGE'))
                self.assertTrue(curve['points'])
            scene.market.reverse=True
            close=driver.close_preview(a)
            self.assertEqual(close['state'],'READY',close)
            command=token_hex(16)
            self.assertEqual(driver.close_strategy(a,command,close['scopeToken'])['status'],'PENDING')
            self.wait(pool,lambda:len(scene.world.live_orders)==3)
            with network_lock:
                for identifier,row in scene.world.live_orders.items():
                    if scene.world._open(row):
                        scene.world.fill(identifier,scene.world._remaining(row))
            self.wait(pool,lambda:(driver.lookup_close(a,command) or {}).get('status')=='COMPLETED')
            self.assertEqual(driver.execution_for(a)['positions'],[])
            self.assertEqual(Decimal(driver.execution_for(b)['positions'][0]['quantity']),Decimal('.03'))
            self.assertEqual(len(pool.trade_history(a['id'])['rows']),2)
            self.assertEqual(len(pool.trade_history(b['id'])['rows']),1)
            overview=pool.trade_history('all')
            self.assertEqual(len(overview['rows']),3)
            self.assertEqual(overview['performance']['settledCount'],3)
            self.assertEqual({r['strategyId'] for r in overview['performance']['contributions']},{a['id'],b['id']})
            self.assertEqual(len(overview['recentFills']),len({f['id'] for f in overview['recentFills']}))
            self.assertTrue(overview['recentFills'])
            cards=overview['recentGroups']
            self.assertEqual({card['groupId'] for card in cards},{row['id'] for row in overview['rows']})
            for card in cards:
                original=pool.trade_history(card['strategyId'],group=card['groupId'])['rows'][0]
                self.assertEqual(Decimal(card['realizedPnlUsdt']),Decimal(original['realizedPnlUsdt']))
                self.assertEqual({leg['side'] for leg in card['legs']},{'BUY','SELL'})
                for leg in card['legs']:
                    fills=[f for order in original['orders'] if (order['venue'],order['side'])==(leg['venue'],leg['side']) for f in order['fills']]
                    size=sum(Decimal(f['qty']) for f in fills)
                    self.assertEqual(Decimal(leg['qty']),size)
                    self.assertEqual(Decimal(leg['price']),sum(Decimal(f['qty'])*Decimal(f['price']) for f in fills)/size)
            for fill in overview['recentFills']:
                original=pool.trade_history(fill['strategyId'],group=fill['groupId'])['rows'][0]
                order=next(o for o in original['orders'] if any(f['id']==fill['id'] for f in o['fills']))
                event=next(f for f in order['fills'] if f['id']==fill['id'])
                self.assertEqual((fill['venue'],fill['side'],fill['atMs'],fill['qty'],fill['price']),
                                 (order['venue'],order['side'],event['atMs'],event['qty'],event['price']))
            self.assertEqual(Decimal(overview['performance']['dailyNetUsdt']),
                             sum(Decimal(row['realizedPnlUsdt']) for row in overview['rows']))
            self.assertEqual([driver.lookup(d)['strategyId'] for d in decisions], [a['id'],b['id']])
            self.assertTrue(all(not w.engine.journal.halt_reason() for w in (one,two)))
            grants = [w.installation_id for w in (one,two)]
            pool.close()
            with closing(WindowsWorkspaces(scene.directory,scene.book.center,scene.package)) as restored:
                pool=restored
                pool.start()
                self.wait(pool,lambda:len(pool.members())==2 and all(w.engine and w.engine.startup_complete for w in pool.members()))
                driver=PairedStrategyDriver(scene.book.center,pool.driver)
                self.assertEqual([w.installation_id for w in pool.members()],grants)
                self.assertEqual([driver.lookup(d)['strategyId'] for d in decisions],[a['id'],b['id']])
                self.assertEqual(driver.execution_for(a)['positions'],[])
                self.assertEqual(Decimal(driver.execution_for(b)['positions'][0]['quantity']),Decimal('.03'))
                self.assertEqual(len(consumed),6)
                # An unrelated transfer has no authenticated original or fee and must remain a mismatch.
                scene.world.balances['gate']['USDT'] += Decimal('1')
                for w in pool.members():
                    with w.engine._tick_lock:
                        with self.assertRaisesRegex(RuntimeError,'PRODUCTION_ACCOUNT_LEDGER_MISMATCH'):
                            w.engine._reconcile_idle()
                        delta=w.engine.balance_mismatch['balancesByVenue']['gate']['USDT']['delta']
                        self.assertEqual(Decimal(delta['total']),1)
