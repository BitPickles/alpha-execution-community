"""Windows DPAPI, real signed bytes and the native order journal, using fresh accounts and no network."""
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from decimal import Decimal
import os
import json
from pathlib import Path
from secrets import token_hex
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep, time_ns
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from account_center.vault import VaultError
from experiments.openai_arbitrage import windows_workspace as runtime
from experiments.openai_arbitrage.production_controls import group_alias
from experiments.openai_arbitrage.production_policy import MARKETS
from experiments.openai_arbitrage.production_risk import DEPTH_FIRST_HEDGE
from experiments.openai_arbitrage.windows_authority import INSTALL, SIGNERS
from experiments.openai_arbitrage.windows_private import PrivateState
from experiments.openai_arbitrage.workspace_binding import specification
from integrations.nautilus.phase2.persistence import DurableNativeStore
from tests.account_center import test_live_evidence as accounts
from tests.openai_arbitrage.test_windows_signed_transport import PackageFixture, WindowsCapture


@unittest.skipUnless(os.name=='nt','Windows same-user execution')
class WindowsWorkspaceTests(unittest.TestCase):
    def test_workspace_withdraws_engine_before_closing_resources(self):
        observations = []
        original_close = runtime.ProductionExecution.close
        with self.setup_service(resting=True) as scene:
            def inspect_shutdown(engine):
                with scene.service.lock:
                    observations.append((scene.service.engine is None, scene.service.observer is None))
                original_close(engine)

            with patch.object(runtime.ProductionExecution, 'close', inspect_shutdown):
                self.ready(scene)
                scene.service.close()
        self.assertEqual(observations, [(True, True)])

    def test_native_ledger_close_waits_for_current_reader(self):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError
        from threading import Event
        from integrations.nautilus.phase2.persistence import PersistenceError

        started = Event()
        with TemporaryDirectory() as directory, closing(DurableNativeStore(
                Path(directory) / 'ledger.sqlite3', initialize=True)) as store, ThreadPoolExecutor(1) as pool:
            def close_store():
                started.set()
                store.close()

            with store.lock:
                future = pool.submit(close_store)
                self.assertTrue(started.wait(5))
                with self.assertRaises(TimeoutError):
                    future.result(timeout=.25)
                self.assertEqual(store.load(), {})
            future.result(timeout=5)
            with self.assertRaisesRegex(PersistenceError, 'native_store_closed'):
                store.load()

    def test_clock_fault_retains_venue_and_measured_skew_for_the_workbench(self):
        snapshot = {'markets':{'bitget':{'errors':[dict(code='CLOCK_SKEW_FUTURE',aheadMs=1285)]}}}
        failure = runtime._preparation_failure('startup',runtime.MarketPause('BITGET_TIMING_UNVERIFIED'),market=snapshot)
        self.assertEqual(failure.result['code'],'WORKSPACE_MARKET_CLOCK_SKEW')
        self.assertEqual((failure.details['venue'],failure.details['aheadMs']),('bitget',1285))
        self.assertIn('同步时钟',failure.result['message'])

    def wait(self, predicate, *, service=None, limit=14):
        end=monotonic()+limit
        while monotonic()<end:
            if result:=predicate():
                return result
            sleep(.05)
        self.fail((getattr(service,'failure',None), service and service.status().get('executionReason')))

    @contextmanager
    def setup_service(self, *, lost=False, wrong_uid=False, resting=False):
        with patch.object(sys,'path',[str(Path(__file__).parent),*sys.path]):
            import test_production_service as native
            from test_workspace_strategy import SelectedExchange
            from test_bounded_hedge import DepthMarket, RestingExchange
        book=accounts.LiveEvidenceTests()
        book.setUp()
        self.addCleanup(book.doCleanups)
        for leg in book.legs:
            leg['symbol']=MARKETS[leg['venue']]
        book.data['gate']['verification_checks']['live_scope']['pairs']=[MARKETS['gate']]
        with book.center.store.connect(write=True) as db:
            db.execute('UPDATE credentials SET next_verify_at=0')
        for leg in book.legs:
            book.retest(leg)
        spec=specification(dict(id='ls-'+token_hex(16), name='全新 Windows 现货两腿',revision=1,templateId='openai-spot-inventory',
            legs=book.legs,settings=dict(buyOn=['gate'],maxLegUsdt='18',totalCapitalUsdt='1000',
            quoteByVenue={'bitget':'285','gate':'250'},riskLimits=dict(maxExposureUsdt='180',maxRoundLossUsdt='5',maxDailyLossUsdt='20'))))
        ids={venue:row['identity']['uid'] for venue,row in book.data.items()}
        if wrong_uid:
            ids['bitget']='901234567890'
        package=PackageFixture()
        market=DepthMarket() if resting else native.CapturedMarkets()
        world=RestingExchange() if resting else SelectedExchange(book.keys)
        if resting:
            spec['hedgePolicy'] = DEPTH_FIRST_HEDGE
            market.extra_depth_venue = 'gate'
        world.lost_ack=lost
        world.gate_reply=package.module.GateOrderReply
        scene=SimpleNamespace(world=world,book=book,spec=spec,market=market,package=package,known=not lost,owner=None)
        def respond(venue,wire):
            if wire.method=='POST':
                world.store=scene.owner.engine.store
            if venue=='bitget' and urlsplit(wire.url).path.endswith('/order-info') and not scene.known:
                return 400,{'code':'43001'}
            try:
                reply=world.respond(venue,wire)
            except TimeoutError:
                raise subprocess.TimeoutExpired('captured-windows-curl',timeout=4) from None
            if resting and '/account/main_keys' in wire.url:
                reply[0]['key'] = book.keys['gate']['apiKey']
            if type(reply) is package.module.GateOrderReply:
                return reply.http_status,reply.payload
            return 200,reply
        def sample():
            snap=market.read()
            if world.count_writes()>=2 and not resting:
                snap['execution_fresh']=False
                snap['execution_samples']=[{'execution_blockers':['SYNTHETIC_MARKET_PAUSED']}]
            return snap
        feed=SimpleNamespace(wait_update=lambda stop,delay,not_before:stop.wait(.2))
        scene.network=WindowsCapture(package,book.keys,respond)
        with TemporaryDirectory(prefix='alpha-win-native-') as root, ExitStack() as stack:
            path=Path(root)/'native'
            scene.directory=path
            stack.enter_context(patch('scripts.windows_workspace_release.WindowsExecutionPackage',PackageFixture))
            stack.enter_context(patch.object(native,'IDS',ids))
            stack.enter_context(patch.object(runtime,'_markets',return_value=(SimpleNamespace(sample=sample,read_fresh=market.read),feed)))
            stack.enter_context(patch.object(runtime,'POLL_SECONDS',.17))
            stack.enter_context(patch('experiments.openai_arbitrage.production_run.capture_hedge_price_band',
                                      side_effect=lambda _: (Decimal(650),Decimal(850),time_ns()//1_000_000)))
            stack.enter_context(patch.object(socket.socket,'connect',side_effect=AssertionError('external connection attempted')))
            stack.enter_context(patch.object(subprocess,'run',side_effect=scene.network))
            def open_service():
                service=runtime.WindowsWorkspace(path,book.center,package)
                scene.owner=service
                service.start()
                stack.callback(service.close)
                return service
            scene.open=open_service
            scene.service=open_service()
            yield scene

    def test_expired_first_signer_proof_recovers_to_the_same_review_before_any_order(self):
        with self.setup_service() as scene:
            service, accounts = scene.service, scene.book.center
            initial_checks = list(scene.book.calls)
            hold = accounts.hold_live_legs
            delayed = Event()
            events = []
            service.record_preparation = lambda spec, result, details: events.append(
                (result['code'], details['stage'], scene.world.count_writes()))

            @contextmanager
            def slow_first_proof(legs, *, challenge, lease_until_ms=None):
                with hold(legs, challenge=challenge, lease_until_ms=lease_until_ms) as proofs:
                    if lease_until_ms and not delayed.is_set():
                        delayed.set()
                        remaining = max(0, lease_until_ms - time_ns() // 1_000_000)
                        sleep(remaining / 1000 + .1)
                    yield proofs

            with patch.object(accounts, 'hold_live_legs', slow_first_proof):
                self.assertEqual(service.driver.prepare(scene.spec)['status'],'PREPARING')
                self.wait(lambda: any(code=='INSTALLED' for code,_,_ in events),service=service,limit=30)
                self.assertEqual(service.driver.inspect(scene.spec)['state'],'READY')
            self.assertTrue(delayed.is_set())
            self.assertEqual(events,[('WORKSPACE_LEASE_EXPIRED','accounts',0),('INSTALLED','startup',0)])
            self.assertEqual(scene.book.calls,initial_checks)
            self.assertIsNone(service.engine.authority.owner_grant)
            self.assertEqual(scene.world.count_writes(),0)

    def ready(self,scene):
        service = scene.service
        self.assertEqual(service.driver.inspect(scene.spec)['code'],'INSTALL_REQUIRED')
        self.assertIsNone(service.installation_id)
        self.assertEqual(service.ledger()['production'],None)
        self.assertFalse(scene.directory.exists())
        self.assertEqual(service.driver.prepare(scene.spec)['status'],'PREPARING')
        self.wait(lambda:service.installation_id and service.engine and service.engine.startup_complete,service=service)
        self.assertEqual(service.engine.operator.preference(),'PAUSED')
        self.assertEqual(service.engine.native_startup,'SEEDED_FROM_SIGNED_GET')
        self.assertIsNone(service.engine.authority.owner_grant)
        self.assertEqual(scene.world.count_writes(),0)
        self.assertGreaterEqual(scene.world.calls.count(('bitget','GET','/api/v3/account/info')),2)
        self.assertGreaterEqual(scene.world.calls.count(('gate','GET','/api/v4/spot/fee')),2)
        self.assertRegex(service.installation_id,'^[a-f0-9]{32}$')
        review=service.driver.inspect(scene.spec)
        self.assertEqual(review['state'],'READY',review)
        return review

    def activate(self,scene):
        review=self.ready(scene)
        uid=token_hex(16)
        self.assertIsNone(scene.service.driver.lookup(uid))
        self.assertEqual(scene.service.driver.confirm(scene.spec,uid,review['scopeToken'])['status'],'PENDING')
        self.wait(lambda:scene.service.driver.lookup(uid)['status']=='ACTIVE',service=scene.service)
        return uid,review

    def test_dpapi_staged_only_for_selected_scope_one_durable_decision_and_real_two_legs(self):
        with self.setup_service() as scene:
            uid,review=self.activate(scene)
            service=scene.service
            self.wait(lambda:scene.world.count_writes()==2,service=service)
            self.wait(lambda:service.ledger()['production']['groups'][0]['status']=='PAIRED',service=service)
            self.assertEqual(service.driver.confirm(scene.spec,uid,review['scopeToken']),service.driver.lookup(uid))
            ledger=service.ledger()['production']
            self.assertEqual((ledger['totalOrders'],len(ledger['groups'])),(2,1))
            self.assertEqual({(row['venue'],row['side'],row['status']) for row in ledger['orders']},
                             {('bitget','SELL','FILLED'),('gate','BUY','FILLED')})
            self.assertEqual(ledger['orders'][0]['filledQty'],ledger['orders'][1]['filledQty'])
            for action in ('authorize','test-strategy','continue','configure-strategy'):
                self.assertGreaterEqual(service.operator(dict(action=action,id=token_hex(16)))[0],400)
            self.assertEqual(service.receipt(uid)['receipt']['status'],'DONE')
            self.assertEqual(service.receipt(token_hex(16))['state'],'NOT_FOUND')
            identity=service.installation_id
            self.assertIsNotNone(identity)
            scope=scene.directory/INSTALL
            contents=(scene.directory/SIGNERS).read_bytes()+scope.read_bytes()
            for materials in scene.book.keys.values():
                for key in materials.values():
                    self.assertNotIn(key.encode(),contents)
            service.close()
            restored=scene.open()
            self.wait(lambda:restored.engine and restored.engine.startup_complete,service=restored)
            self.assertEqual(restored.installation_id,identity)
            self.assertEqual(restored.driver.lookup(uid)['strategyId'],scene.spec['id'])
            self.assertEqual(scene.world.count_writes(),2)

    def test_confirmed_custom_one_shot_uses_the_native_first_leg_and_never_repeats(self):
        from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
        from experiments.openai_arbitrage.paired_workflow import owned
        with self.setup_service(resting=True) as scene:
            scene.market.low_edge='800.00'
            legs = [dict(leg,marketId=leg['venue']+'/SPOT/'+leg['symbol'],
                         side='BUY' if leg['venue']=='gate' else 'SELL')
                    for leg in sorted(scene.spec['legs'],key=lambda l:l['venue']!='gate')]
            spec=specification(dict(id=scene.spec['id'],revision=1,templateId='custom-two-leg',name='单次盘口',
                legs=legs,settings=dict(executionMode='ONE_SHOT',sizing=dict(mode='QUANTITY_RATIO',firstQuantity='0.02',secondPerFirst='1'),
                    entry=dict(mode='FIXED_BP',minNetBp='17'),hedge={'minNetBp':'13'},limits={'firstLegUsdt':'20','secondLegUsdt':'20'})))
            svc=scene.service
            driver=PairedStrategyDriver(scene.book.center,svc.driver)
            self.assertEqual(svc.prepare(spec)['status'],'PREPARING')
            self.wait(lambda:svc.installation_state(spec)['code']=='INSTALLED',service=svc)
            review=driver.inspect(spec)
            self.assertEqual(review['state'],'READY',review)
            self.assertEqual(scene.world.count_writes(),0)
            uid=token_hex(16)
            self.assertEqual(driver.confirm(spec,uid,review['scopeToken'])['status'],'PENDING')
            self.wait(lambda:(driver.lookup(uid) or {}).get('status')=='ACTIVE',service=svc)
            def expire_before_order(*args):
                scene.market.low_edge='800.00'
                raise runtime.MarketPause('PRODUCTION_FINAL_BOOK_EXPIRED')
            with patch.object(svc.engine,'_first_check',side_effect=expire_before_order):
                scene.market.low_edge=None
                self.wait(lambda:any(r['outcome']=='NEVER_DISPATCHED' for r in owned(svc.engine.store.load(),uid)),
                          service=svc)
            self.assertEqual(scene.world.count_writes(),0)
            self.assertEqual(svc.dashboard.trades(spec['id'])['rows'],[])
            self.assertEqual(driver.lookup(uid)['status'],'ACTIVE')
            scene.market.low_edge=None
            self.wait(lambda:len(scene.world.operations)>=2,service=svc)
            self.assertEqual([(v,kind) for v,kind,_ in scene.world.operations[:2]],[('gate','IOC'),('bitget','GTC')])
            group=svc.engine.journal.active()
            self.assertEqual((group['pairedAction'],group['strategyVersion'],group['plannedHedge']['floorBp']),('OPEN',uid,'13'))
            def observed_group():
                current=driver.execution_for(spec).get('progress') or {}
                bars=current.get('group') or {}
                return bars if current.get('stage')=='HEDGING' and bars.get('reconciled') else None
            bars=self.wait(observed_group,service=svc)
            self.assertEqual(bars['group'],group_alias(group['group']))
            self.assertEqual((Decimal(bars['firstFilled']),Decimal(bars['hedged']),Decimal(bars['remaining'])),
                             (Decimal('.02'),Decimal(0),Decimal('.02')))
            stop=token_hex(16)
            self.assertEqual(driver.control(spec,'STOP',stop)['status'],'PENDING')
            self.assertEqual(driver.lookup_control(spec,stop)['status'],'PENDING')
            open_orders=[(i,row) for i,row in scene.world.live_orders.items() if scene.world._open(row)]
            if open_orders:
                identifier,row=open_orders[0]
                scene.world.fill(identifier,scene.world._remaining(row))
            self.wait(lambda:not svc.engine.journal.active(),service=svc)
            result=driver.execution_for(spec)
            self.assertEqual((result['state'],len(result['positions'])),('STOPPED',2),result)
            self.assertTrue(result['canArchive'])
            self.assertEqual(driver.lookup_control(spec,stop)['status'],'COMPLETED')
            self.assertEqual(result['progress']['stage'],'STOPPED')
            self.assertEqual({Decimal(p['quantity']) for p in result['positions']},{Decimal('0.02')})
            self.assertEqual(driver.confirm(spec,uid,review['scopeToken'])['status'],'ACTIVE')
            self.assertEqual(scene.world.count_writes(),2)
            other=dict(spec,id='ls-'+token_hex(16))
            self.assertNotEqual(driver.close_preview(other)['state'],'READY')
            scene.market.reverse=True
            close=driver.close_preview(spec)
            self.assertEqual(close['state'],'READY',close)
            self.assertEqual([(l['marketId'],l['side'],Decimal(l['quantity'])) for l in close['legs']],
                             [(l['marketId'],'SELL' if l['side']=='BUY' else 'BUY',Decimal('.02')) for l in spec['legs']])
            cid=token_hex(16)
            self.assertEqual(driver.close_strategy(spec,cid,close['scopeToken'])['status'],'PENDING')
            self.wait(lambda:len(scene.world.operations)>=4,service=svc,limit=25)
            live=[(i,row) for i,row in scene.world.live_orders.items() if scene.world._open(row)]
            if live:
                identifier,row=live[0]
                scene.world.fill(identifier,scene.world._remaining(row))
            self.wait(lambda:(driver.lookup_close(spec,cid) or {}).get('status')=='COMPLETED',service=svc)
            self.assertRegex(driver.lookup_close(spec,cid)['groupId'],r'^grp-[a-f0-9]{20}$')
            flat=driver.execution_for(spec)
            self.assertEqual((flat['positions'],flat['canArchive']),([],True))

    def test_stale_books_report_only_a_recent_worker_cycle_for_an_idle_strategy(self):
        from experiments.openai_arbitrage.paired_workflow import query
        with self.setup_service(resting=True) as scene:
            scene.market.low_edge='800.00'
            self.activate(scene)
            engine=scene.service.engine
            self.wait(lambda: engine.last_completed_cycle_ms and engine.state=='WAITING' and not engine.reason,service=scene.service)
            with engine._tick_lock:
                at=engine.clock()
                fields=engine.store.load()
                workspace=engine.operator.workspace
                bound=workspace.current(fields)
                request=dict(action='paired-status',spec=bound['spec'])
                self.assertIsNone(engine.journal.active(fields=fields))
                with patch.object(engine,'workspace_market',{'received_at_ms':at-9000}), patch.object(engine,'clock',return_value=at):
                    with patch.object(engine,'last_completed_cycle_ms',at-5200):
                        _,seen=query(workspace,request,fields,bound)
                        self.assertEqual((seen['progress']['stage'],seen['progress']['directions'],seen['validUntilMs']),
                                         ('WAITING_CONDITIONS',[],at+800))
                    with patch.object(engine,'last_completed_cycle_ms',at-6500):
                        _,lost=query(workspace,request,fields,bound)
                        self.assertEqual(lost['state'],'UNKNOWN')
            self.assertEqual(scene.world.count_writes(),0)

    def test_owner_reconciles_a_purchase_seen_on_restart_and_can_resume(self):
        from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
        from experiments.openai_arbitrage.windows_workspaces import StrategyDrivers

        with self.setup_service(resting=True) as scene:
            scene.market.low_edge='800.00'
            self.activate(scene)
            scene.service.close()
            scene.world.balances['gate']['OPENAI'] += Decimal('0.01')
            scene.world.balances['gate']['USDT'] -= Decimal('7.5')
            service=scene.open()
            host=StrategyDrivers(SimpleNamespace(for_strategy=lambda _:service))
            owner=PairedStrategyDriver(scene.book.center,service.driver)
            self.wait(lambda:service.engine and service.engine.startup_complete and service.engine.balance_mismatch,
                      service=service)
            inspect=lambda:host.strategy_balance(scene.spec)
            def submit(action):
                case=inspect()
                return host.strategy_balance(scene.spec,dict(id=token_hex(16),action=action,
                    strategy=scene.spec['id'],revision=scene.spec['revision'],review=case['review']))
            self.assertTrue(inspect()['halted'])
            self.assertEqual(submit('dismiss-balance')[0],202)
            self.wait(lambda:inspect()['dismissed'],service=service)
            self.assertEqual(owner.execution_for(scene.spec)['progress']['stage'],'PAUSED')
            self.assertEqual(submit('record-external-balance')[0],202)
            self.wait(lambda:owner.execution_for(scene.spec).get('canResume'),service=service)
            self.assertFalse(inspect()['halted'])
            self.assertEqual(service.engine.operator.preference(),'PAUSED')
            command=token_hex(16)
            self.assertEqual(owner.control(scene.spec,'RESUME',command)['status'],'PENDING')
            self.wait(lambda:(owner.lookup_control(scene.spec,command) or {}).get('status')=='COMPLETED',service=service)
            self.assertEqual(scene.world.count_writes(),0)

    def test_legacy_inventory_pause_resumes_through_the_same_owned_strategy(self):
        from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
        with self.setup_service(resting=True) as scene:
            scene.market.low_edge='800.00'
            decision,_=self.activate(scene)
            service=scene.service
            driver=PairedStrategyDriver(scene.book.center,service.driver)
            paused=service.operator(dict(action='pause',id=token_hex(16)))
            self.assertEqual(paused[1]['status'],'DONE')
            self.wait(lambda:driver.execution_for(scene.spec).get('canResume'),service=service)
            command=token_hex(16)
            self.assertEqual(driver.control(scene.spec,'RESUME',command)['status'],'PENDING')
            self.wait(lambda:(driver.lookup_control(scene.spec,command) or {}).get('status')=='COMPLETED',service=service)
            with service.engine.operator.lock:
                self.assertEqual(driver.lookup_control(scene.spec,command)['status'],'COMPLETED')
                self.assertIsNone(driver.lookup_control(scene.spec,token_hex(16)))
            self.assertEqual(service.engine.operator.workspace.current(service.engine.store.load())['decision'],decision)
            self.assertEqual(service.engine.operator.preference(),'RUN')
            self.assertEqual(scene.world.count_writes(),0)

    def test_original_inventory_owner_can_stop_and_close_only_its_settled_lots(self):
        from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
        with self.setup_service(resting=True) as scene:
            self.activate(scene)
            svc=scene.service
            driver=PairedStrategyDriver(scene.book.center,svc.driver)
            self.wait(lambda:len(scene.world.operations)==2,service=svc)
            self.assertEqual(driver.control(scene.spec,'STOP',token_hex(16))['status'],'PENDING')
            identifier,row=next((i,row) for i,row in scene.world.live_orders.items() if scene.world._open(row))
            original=scene.world._remaining(row)
            scene.world.fill(identifier,original)
            self.wait(lambda:not svc.engine.journal.active(),service=svc)
            stopped=driver.execution_for(scene.spec)
            self.assertTrue(stopped['canArchive'])
            self.assertFalse(stopped['canResume'])
            self.assertEqual(driver.control(scene.spec,'RESUME',token_hex(16))['status'],'BLOCKED')
            self.assertEqual({Decimal(p['quantity']) for p in stopped['positions']},{original})
            scene.market.reverse=True
            preview=driver.close_preview(scene.spec)
            self.assertEqual(preview['state'],'READY',preview)
            self.assertEqual([l['marketId'].split('/')[0] for l in preview['legs']],[l['venue'] for l in scene.spec['legs']])
            command=token_hex(16)
            self.assertEqual(driver.close_strategy(scene.spec,command,preview['scopeToken'])['status'],'PENDING')
            self.assertEqual(svc.engine._opportunities(scene.market.read()),[])
            scene.market.close_book=('bitget','699.90','700.00')
            self.wait(lambda:len(scene.world.operations)>=4,service=svc,limit=26)
            identifier,row=next((i,row) for i,row in scene.world.live_orders.items() if scene.world._open(row))
            scene.world.fill(identifier,scene.world._remaining(row))
            self.wait(lambda:(driver.lookup_close(scene.spec,command) or {}).get('status')=='COMPLETED',service=svc)
            self.assertEqual(driver.execution_for(scene.spec)['positions'],[])

    def test_custom_continuous_inventory_rules_reenter_within_the_total_capital_ceiling(self):
        from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
        with self.setup_service(resting=True) as scene:
            legs=[dict(l,marketId=l['venue']+'/SPOT/'+l['symbol'],side='BUY' if l['venue']=='gate' else 'SELL')
                  for l in scene.spec['legs']]
            spec=specification(dict(id=scene.spec['id'],revision=1,templateId='custom-two-leg',name='库存门槛',
                legs=legs,settings=dict(executionMode='CONTINUOUS',sizing=dict(mode='QUANTITY_RATIO',firstQuantity='0.02',secondPerFirst='1'),
                    entry=dict(mode='INVENTORY_BP',minNetBp='6',maxNetBp='20',targetFirstShare='0.6'),
                    hedge={'minNetBp':'13'},limits={'firstLegUsdt':'20','secondLegUsdt':'30','totalUsdt':'68'})))
            svc=scene.service
            driver=PairedStrategyDriver(scene.book.center,svc.driver)
            self.assertEqual(svc.prepare(spec)['status'],'PREPARING')
            self.wait(lambda:svc.installation_state(spec).get('code')=='INSTALLED',service=svc)
            review=driver.inspect(spec)
            self.assertEqual(review['state'],'READY',review)
            command=token_hex(16)
            driver.confirm(spec,command,review['scopeToken'])
            for count in (2,4):
                self.wait(lambda:len(scene.world.operations)>=count,service=svc,limit=28)
                identifier,row=next((i,row) for i,row in scene.world.live_orders.items() if scene.world._open(row))
                scene.world.fill(identifier,scene.world._remaining(row))
                self.wait(lambda:not svc.engine.journal.active(),service=svc)
            rule=svc.engine._paired_policy()
            self.assertEqual(rule['qtyByVenue'],dict.fromkeys(('bitget','gate'),Decimal('.04')))
            self.assertTrue(0<rule['capital']<=68)
            self.assertGreater(rule['capital']*Decimal('1.5'),68)
            self.assertEqual(svc.engine._opportunities(scene.market.read()),[])
            self.assertEqual(scene.world.count_writes(),4)

    def test_inventory_floor_reprices_only_the_remaining_leg_on_the_windows_signer(self):
        with self.setup_service(resting=True) as scene:
            del scene.spec['settings']['riskLimits']['maxExposureUsdt']
            scene.spec['settings']['hedgeFloorBp'] = '17.125'
            _,review = self.activate(scene)
            self.assertEqual(review['hedge']['floorBp'],'17.125')
            self.assertEqual(review['limits']['maxExposureUsdt'],scene.spec['settings']['maxLegUsdt'])
            engine,world = scene.service.engine,scene.world
            self.wait(lambda:len(world.operations)>=2,service=scene.service)
            self.assertEqual([(v,a) for v,a,_ in world.operations],[('bitget','IOC'),('gate','GTC')])
            self.assertEqual(Decimal(world.operations[1][2]['price']),Decimal(750))
            self.assertEqual(engine.journal.active()['plannedHedge']['floorBp'],'17.125')
            self.assertEqual(engine.projection()['rules']['hedgeFloorBp'],'17.125')
            # At 779 the group would earn ~12.84 BP, enough for the old 10 but below this owner's floor.
            scene.market.close_book=('gate','778.0','779.0')
            deadline = self.wait(lambda: (engine.hedge_progress or {}).get('reevaluateAtMs'),service=scene.service)
            self.wait(lambda:engine.clock()>deadline+550,service=scene.service)
            self.assertEqual(len(world.operations),2)
            scene.market.close_book=('gate','778.0','778.5')
            self.wait(lambda:len(world.operations)>=4,service=scene.service)
            self.assertEqual([(v,a) for v,a,_ in world.operations[2:]],[('gate','CANCEL'),('gate','GTC')])
            self.assertEqual(Decimal(world.operations[-1][2]['price']),Decimal('778.5'))
            self.assertEqual(world.operations[-1][2]['amount'],world.operations[1][2]['amount'])
            scene.market.live=False
            order_id,row=next((i,row) for i,row in world.live_orders.items() if world._open(row))
            world.fill(order_id,world._remaining(row))
            self.wait(lambda:not engine.journal.active(),service=scene.service)
            self.assertEqual(engine.exposure,0)
            self.assertEqual(len(world.operations),4)

    def test_lost_wire_reply_restart_and_same_original_resolution(self):
        with self.setup_service(lost=True) as scene:
            uid,_=self.activate(scene)
            service=scene.service
            self.wait(lambda:scene.world.count_writes()==1,service=service)
            engine=service.engine
            group=self.wait(lambda:engine.journal.active(),service=service)
            alias=group_alias(group['group'])
            first=engine.store.intentions()[0]['client_order_id']
            self.wait(lambda:service.status().get('unfinishedPair'),service=service)
            self.assertIsNone(service.status()['exposureUsdt'])
            self.assertEqual(service.original_read('grp-'+'d'*20,scene.package.revision)['reason'],'GROUP_CHANGED')
            before=service.original_read(alias,scene.package.revision)
            self.assertEqual(before['status'],'OBSERVED',before)
            self.assertNotEqual(before['venues']['bitget']['orders'][0]['order']['state'],'VERIFIED')
            service.close()
            scene.known=True
            resumed=scene.open()
            self.wait(lambda:resumed.engine and resumed.engine.startup_complete,service=resumed)
            self.wait(lambda:resumed.status().get('unfinishedPair'),service=resumed)
            proof=resumed.original_read(alias,scene.package.revision)
            self.assertEqual(proof['status'],'OBSERVED',proof)
            bitget=proof['venues']['bitget']['orders'][0]
            self.assertEqual((bitget['order']['status'],bitget['fills']['count']),('FILLED',1))
            self.assertEqual(resumed.engine.store.intentions()[0]['client_order_id'],first)
            self.assertEqual(resumed.driver.lookup(uid)['status'],'ACTIVE')
            self.assertEqual(scene.world.count_writes(),1)
            check_id=token_hex(16)
            checked=resumed.operator(dict(action='check-original',id=check_id,group=alias))
            self.assertIn(checked[0],(200,202),checked)
            self.wait(lambda:resumed.receipt(check_id)['receipt']['status']=='DONE',service=resumed)
            self.assertEqual(scene.world.count_writes(),1)
            recovery=dict(action='recover',id=token_hex(16),group=alias)
            self.assertEqual(resumed.operator(recovery)[0],202)
            def resolved():
                receipt=resumed.receipt(recovery['id'])['receipt']
                return receipt if receipt['status'] in ('DONE','BLOCKED') else None
            final=self.wait(resolved,service=resumed)
            self.assertEqual(final['status'],'DONE',final)
            self.assertEqual(resumed.operator(recovery)[0],200)
            ledger=resumed.ledger()['production']
            self.assertEqual((ledger['totalOrders'],len(ledger['groups']),ledger['groups'][0]['status']),(2,1,'PAIRED'))
            self.assertEqual(scene.world.count_writes(),2)

    def test_signed_identity_mismatch_never_seeds_or_claims_and_dpapi_copy_rejected(self):
        with self.setup_service(wrong_uid=True) as scene:
            service=scene.service
            self.assertEqual(service.driver.prepare(scene.spec)['status'],'PREPARING')
            self.wait(lambda:service.failure,service=service)
            self.assertIsNone(service.installation_id)
            self.assertNotEqual(service.driver.inspect(scene.spec)['state'],'READY')
            self.assertEqual(scene.world.count_writes(),0)
            with closing(DurableNativeStore(scene.directory/runtime.DATABASE,read_only=True)) as store:
                self.assertFalse(store.load().get('openai:opening'))
            other=PrivateState(scene.directory.parent/'other')
            other.directory_ready()
            shutil.copyfile(scene.directory/INSTALL,other.directory/INSTALL)
            with self.assertRaises(VaultError):
                other.load(INSTALL)
            service.close()
            (scene.directory/runtime.DATABASE).unlink()
            restored=scene.open()
            self.assertFalse(restored.directory.joinpath(runtime.DATABASE).exists())
            self.assertNotEqual(restored.driver.inspect(scene.spec).get('action'),'prepare')
            self.assertEqual(scene.world.count_writes(),0)

    def test_exact_credential_disable_blocks_active_signer_across_a_restart(self):
        from experiments.openai_arbitrage.venue_execution import Route
        from monitoring.contracts import Problem
        with self.setup_service() as scene:
            scene.market.low_edge='800.00'
            identifier,_=self.activate(scene)
            service=scene.service
            self.assertEqual(scene.world.count_writes(),0)
            gate=next(leg for leg in scene.book.legs if leg['venue']=='gate')
            scene.book.center.change_credential(accounts.OWNER,gate['accountId'],gate['credentialId'],'disable',{})
            sent=len(scene.network.paths)
            with self.assertRaises(RuntimeError):
                service.engine.bridges['gate']._call(Route('GET','/spot/fee',{'currency_pair':MARKETS['gate']}))
            with self.assertRaises(Problem):
                service.driver.inspect(scene.spec)
            scene.market.low_edge=None
            self.assertEqual(service.driver.lookup(identifier)['status'],'ACTIVE')
            service.close()
            restored=scene.open()
            self.wait(lambda:restored.failure=='WORKSPACE_PERMISSION_UNVERIFIED',service=restored)
            self.assertIsNone(restored.engine)
            self.assertEqual(len(scene.network.paths),sent)
            self.assertEqual(scene.world.count_writes(),0)

    def test_budget_equity_and_market_decisions_reload_from_this_windows_ledger(self):
        with self.setup_service() as scene:
            scene.market.low_edge='799.00'
            self.activate(scene)
            service=scene.service
            def equity():
                current=service.status()
                service.dashboard.sample_equity(current)
                rows=service.ledger()['equity']
                return (current,rows) if rows and current.get('state')=='WAITING' else None
            current,points=self.wait(equity,service=service)
            from experiments.openai_arbitrage.production_dashboard import _equity
            from experiments.openai_arbitrage.production_journal import BUDGET_EPOCH
            fields=service.engine.store.load()
            for unpriced in (b'null',b'{}',b'[]'):
                self.assertIsNone(_equity(current,dict(fields,**{BUDGET_EPOCH:unpriced}),service.engine.clock()))
            with patch.object(service.dashboard,'_series',side_effect=OSError('chart unavailable')):
                service.dashboard.sample_equity(current)
            epoch,value=_equity(current,fields,service.engine.clock())
            self.assertRegex(epoch,'^[0-9a-f]{64}$')
            self.assertEqual(Decimal(points[-1]['valueUsdt']),Decimal(value))
            prior=self.wait(lambda:service.engine.projection()['opportunityFunnel'],service=service)
            service.close()
            restored=scene.open()
            self.wait(lambda:restored.engine and restored.engine.startup_complete,service=restored)
            now=self.wait(lambda:restored.engine.projection()['opportunityFunnel'],service=restored)
            self.assertEqual(now['sinceAtMs'],prior['sinceAtMs'])
            self.assertGreaterEqual(now['directions']['gate->bitget']['counts']['marketValid'],
                                    prior['directions']['gate->bitget']['counts']['marketValid'])
            self.assertIn(points[-1],restored.ledger()['equity'])
            self.assertEqual(scene.world.count_writes(),0)

    def test_unlimited_equity_is_scoped_to_the_activated_strategy_and_excludes_outside_cash(self):
        from experiments.openai_arbitrage.once_run import BASE
        from experiments.openai_arbitrage.production_dashboard import _equity, _equity_owner
        from experiments.openai_arbitrage.production_journal import BUDGET_EPOCH, BITGET_MANUAL_QUOTE_DELTA
        from hashlib import sha256
        with self.setup_service() as scene:
            scene.market.low_edge = '799.00'
            scene.spec['settings'].update(totalCapitalUsdt='',quoteByVenue=dict.fromkeys(MARKETS,''))
            self.activate(scene)
            service = scene.service
            def scoped_snapshot():
                current=service.status()
                service.dashboard.sample_equity(current)
                curve=service.ledger().get('strategyEquity') or {}
                return (current,curve) if curve.get('points') and current.get('executionState')=='WAITING' else None
            current,curve=self.wait(scoped_snapshot,service=service)
            fields=service.engine.store.load()
            owner={'id':scene.spec['id'],'revision':scene.spec['revision']}
            self.assertEqual(_equity_owner(current,fields),owner)
            self.assertEqual({k:curve[k] for k in owner},owner)
            self.assertIsNone(_equity_owner(dict(current,operator={}),fields))
            self.assertEqual(curve['basis'],'STRATEGY_NET_CHANGE')
            self.assertEqual(Decimal(curve['points'][-1]['valueUsdt']),0)
            dashboard=service.dashboard
            actual=dashboard._history
            historic=[dict(atMs=current['lastSampleAtMs']-7_200_000,valueUsdt='192.35',owner=owner),
                      dict(atMs=current['lastSampleAtMs']-3_600_000,valueUsdt='287.70',owner=dict(owner,id='ls-'+'e'*32))]
            with patch.object(dashboard,'_history',side_effect=lambda path=None:actual(path) if path else dict(points=historic)):
                migrated=dashboard.snapshot(current)
            self.assertEqual(len(migrated['equity']),2)
            migrated_curve=migrated['strategyEquity']
            self.assertEqual(migrated_curve['points'],curve['points'])
            self.assertEqual(migrated_curve['reference'],dict(basis='SHARED_ACCOUNT_REFERENCE',points=[
                dict(atMs=historic[0]['atMs'],valueUsdt='192.35')]))
            self.assertEqual(scene.world.count_writes(),0)
            opening=json.loads(fields['openai:opening'])
            for venue in MARKETS:
                opening['opening'][venue]['balances']['USDT'].update(total='110',available='90')
            raw=json.dumps(opening).encode()
            funds=deepcopy(current)
            for venue in MARKETS:
                funds['balances'][venue]['USDT']['total']='115'
                funds['balances'][venue][BASE[venue]]['total']='1'
                funds['markets'][venue]['bid']='10'
            epoch=json.loads(fields[BUDGET_EPOCH])
            for caps,expected in ((('',''),'210'),(('40',''),'160'),(('','30'),'150'),(('40','30'),'100')):
                epoch.update(openingSha256=sha256(raw).hexdigest(),quoteCaps=dict(zip(('bitget','gate'),caps)))
                evidence={**fields,'openai:opening':raw,BUDGET_EPOCH:json.dumps(epoch).encode()}
                now=funds['lastSampleAtMs']
                self.assertEqual(Decimal(_equity(funds,evidence,now)[1]),Decimal(expected))
                self.assertEqual(Decimal(_equity(funds,dict(evidence,**{BITGET_MANUAL_QUOTE_DELTA:b'5'}),now)[1]),Decimal(expected)-5)
                self.assertIsNone(_equity(funds,evidence,now+31_000))
                self.assertIsNone(_equity(dict(funds,orders=1),evidence,now))

    def test_unused_scope_can_be_reprepared_while_other_account_writers_and_active_replacement_are_blocked(self):
        with self.setup_service() as scene:
            self.ready(scene)
            original=scene.service.installation_id
            upgraded=deepcopy(scene.spec)
            upgraded['hedgePolicy']=DEPTH_FIRST_HEDGE
            upgraded['settings']['hedgeFloorBp']='10'
            del upgraded['settings']['riskLimits']['maxExposureUsdt']
            self.assertEqual(scene.service.driver.inspect(upgraded)['action'],'prepare')
            upgraded['settings']['hedgeFloorBp']='9'
            self.assertEqual(scene.service.driver.inspect(upgraded)['code'],'WORKSPACE_BINDING_CHANGED')
            other=runtime.WindowsWorkspace(scene.directory,scene.book.center,scene.package)
            other.start()
            try:
                self.assertEqual(other.failure,'WINDOWS_ACCOUNT_WORKER_BUSY')
                self.assertIsNone(other.engine)
            finally:
                other.close()
            another=runtime.WindowsWorkspace(scene.directory.parent/'other',scene.book.center,scene.package)
            another.start()
            try:
                self.assertEqual(another.driver.prepare(scene.spec)['status'],'PREPARING')
                self.wait(lambda:another.failure=='WINDOWS_ACCOUNT_WORKER_BUSY',service=another)
                self.assertIsNone(another.installation_id)
            finally:
                another.close()
            service=scene.service
            newer=deepcopy(scene.spec)
            newer['revision']=2
            newer['settings']['riskLimits']['maxRoundLossUsdt']='4'
            self.assertEqual(service.driver.inspect(newer)['action'],'prepare')
            self.assertEqual(service.driver.prepare(newer)['status'],'PREPARING')
            self.wait(lambda:service.installation_id and service.engine and service.engine.startup_complete,service=service)
            selected=service.installation_id
            self.assertNotEqual(original,selected)
            self.assertTrue((scene.directory/INSTALL).is_file())
            self.assertTrue(service.directory.name.startswith('scope-'))
            self.assertEqual(scene.world.count_writes(),0)
            final=service.driver.inspect(newer)
            self.assertEqual(final['state'],'READY',final)
            identifier=token_hex(16)
            self.assertEqual(service.driver.confirm(newer,identifier,final['scopeToken'])['status'],'PENDING')
            self.wait(lambda:service.driver.lookup(identifier)['status']=='ACTIVE',service=service)
            changed=deepcopy(newer)
            changed['revision']=3
            changed['settings']['riskLimits']['maxRoundLossUsdt']='6'
            self.assertNotEqual(service.driver.inspect(changed).get('action'),'prepare')
            self.assertEqual(service.driver.prepare(changed)['status'],'BLOCKED')
            service.close()
            reopened=scene.open()
            self.wait(lambda:reopened.engine and reopened.engine.startup_complete,service=reopened)
            self.assertEqual(reopened.installation_id,selected)
            self.assertEqual(reopened.driver.lookup(identifier)['strategyRevision'],2)

    def test_owner_paused_untraded_strategy_rotates_verified_same_account_and_retains_native_receipts(self):
        with self.setup_service() as scene:
            scene.market.low_edge='799.00'
            service=scene.service
            self.ready(scene)
            original_limits=deepcopy(scene.spec['settings']['riskLimits'])
            # A later reviewed revision can legitimately keep the previously sealed risk limits.
            scene.spec=deepcopy(scene.spec)
            scene.spec['revision']+=1
            del scene.spec['settings']['riskLimits']
            review=service.driver.inspect(scene.spec)
            self.assertEqual(review['limits'],original_limits)
            original=token_hex(16)
            self.assertEqual(service.driver.confirm(scene.spec,original,review['scopeToken'])['status'],'PENDING')
            self.wait(lambda:service.driver.lookup(original)['status']=='ACTIVE',service=service)
            first_identity=service.installation_id
            leg=next(v for v in scene.book.legs if v['venue']=='gate')
            draft=deepcopy(scene.spec)
            draft['id']='ls-'+token_hex(16)
            new=next(v for v in draft['legs'] if v['venue']=='gate')
            new['generation']+=1
            self.assertEqual(service.driver.inspect(draft)['code'],'WORKSPACE_ROTATION_BLOCKED')
            pause=token_hex(16)
            self.assertEqual(service.operator(dict(action='pause',id=pause))[0],200)
            old_opening=service.engine.store.load()['openai:opening']
            keys=dict(apiKey=token_hex(20),secret=token_hex(32))
            scene.book.keys['gate']=keys
            scene.book.center.change_credential(accounts.OWNER,leg['accountId'],leg['credentialId'],'replace',{'materials':keys})
            different=deepcopy(draft)
            different['settings']['maxLegUsdt']='17'
            self.assertEqual(service.driver.inspect(different)['code'],'WORKSPACE_ROTATION_BLOCKED')
            self.assertEqual(service.driver.inspect(draft)['action'],'prepare')
            self.assertTrue(service.installation_state(draft)['rotation'])
            handoff=scene.book.center.handoff_live_legs
            def different_uid(legs,*,challenge,install):
                return handoff(legs,challenge=challenge,install=lambda keys,ids:install(keys,dict(ids,gate='90000000')))
            with patch.object(scene.book.center,'handoff_live_legs',side_effect=different_uid):
                with self.assertRaisesRegex(runtime.ProductionBlocked,'^WORKSPACE_SIGNER_MISMATCH$'):
                    service.driver.prepare(draft)
            self.assertEqual(service.installation_id,first_identity)
            self.assertEqual(service.driver.prepare(draft)['status'],'PREPARING')
            self.wait(lambda:service.installation_id and service.installation_id!=first_identity,service=service)
            self.assertIsNone(service.engine.authority.owner_grant)
            self.assertEqual(service.engine.operator.preference(),'PAUSED')
            self.assertEqual(service.engine.store.load()['openai:opening'],old_opening)
            self.assertEqual(service.driver.lookup(original)['strategyId'],scene.spec['id'])
            self.assertEqual(service.receipt(pause)['receipt']['status'],'DONE')
            self.assertEqual(scene.world.count_writes(),0)
            second=token_hex(16)
            scope=service.driver.inspect(draft)
            self.assertEqual(scope['state'],'READY',scope)
            self.assertEqual(scope['limits'],original_limits)
            self.assertNotIn('riskLimits',service.marker['strategy']['settings'])
            self.assertEqual(service.driver.confirm(draft,second,scope['scopeToken'])['status'],'PENDING')
            self.wait(lambda:service.driver.lookup(second)['status']=='ACTIVE',service=service)
            scene.market.low_edge=None
            self.wait(lambda:scene.world.count_writes()==2,service=service)
            self.wait(lambda:service.ledger()['production']['groups'][0]['status']=='PAIRED',service=service)
            self.assertEqual(service.ledger()['production']['groups'][0]['strategyVersion'],second)

    def test_credential_revoked_after_first_wire_retains_one_original_and_blocks_hedge(self):
        with self.setup_service() as scene:
            scene.market.low_edge='799.00'
            decision,_=self.activate(scene)
            service=scene.service
            revoked=Event()
            dispatch=service.engine._dispatch
            def disable(order,check):
                result=dispatch(order,check)
                if scene.world.count_writes()==1 and not revoked.is_set():
                    leg=next(row for row in scene.spec['legs'] if row['venue']=='gate')
                    scene.book.center.change_credential(accounts.OWNER,leg['accountId'],leg['credentialId'],'disable',{})
                    revoked.set()
                return result
            with patch.object(service.engine,'_dispatch',side_effect=disable):
                scene.market.low_edge=None
                self.assertTrue(revoked.wait(8))
                self.wait(lambda:service.status().get('unfinishedPair'),service=service)
            active=service.engine.journal.active()
            self.assertEqual(active['strategyVersion'],decision)
            self.assertEqual(scene.world.count_writes(),1)
            identifier=service.engine.store.intentions()[0]['client_order_id']
            from experiments.dashboard_v2.m4_observation_export import observation_projection
            def credential_blocked():
                state=observation_projection(service.status())
                return state if state['executionReason']=='WORKSPACE_CREDENTIAL_SIGNING_REQUIRED' else None
            proof=self.wait(credential_blocked,service=service)
            self.assertEqual(proof['operator']['recovery']['group'],group_alias(active['group']))
            fresh=deepcopy(scene.spec)
            fresh['id']='ls-'+token_hex(16)
            block=service.installation_state(fresh)
            self.assertEqual((block['code'],block['actionHref']),('WORKSPACE_EXISTING_GROUP','#group/'+group_alias(active['group'])))
            self.assertEqual(service.engine.store.intentions()[0]['client_order_id'],identifier)
