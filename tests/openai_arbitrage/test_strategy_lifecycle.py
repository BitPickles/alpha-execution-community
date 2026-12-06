"""Full Windows execution path with captured exchanges, temporary keys and an isolated ledger."""
from decimal import Decimal as D
from secrets import token_hex
from types import SimpleNamespace
import os
import unittest

from experiments.openai_arbitrage.windows_workspaces import StrategyDrivers
from experiments.openai_arbitrage.paired_workflow import owned
from tests.openai_arbitrage import test_paired_native_sizing as sizing


@unittest.skipUnless(os.name=="nt","requires the Windows transport capture")
class StrategyLifecycleTests(unittest.TestCase):
    setup_service=sizing.NativeSizingTests.setup_service
    wait=sizing.NativeSizingTests.wait
    bind=sizing.NativeSizingTests.bind

    def scenario(self, scene):
        driver,spec,decision=self.bind(scene,dict(mode="QUANTITY_RATIO",firstQuantity="0.04",secondPerFirst="1"),
            limits=dict(firstLegUsdt="100",secondLegUsdt="100",maxRoundLossUsdt="1",maxDailyLossUsdt="3"))
        engine=scene.service.engine
        host=StrategyDrivers(SimpleNamespace(for_strategy=lambda _:scene.service))
        return driver,spec,decision,engine,host

    def await_phase(self,driver,spec,scene,phase):
        def read():
            state=driver.execution_for(spec).get("lifecycle")
            return state if state and state["phase"]==phase else None
        try:
            return self.wait(read,service=scene.service,limit=16)
        except AssertionError as error:
            self.fail((str(error),driver.execution_for(spec),scene.service.failure,scene.world.operations))

    def decide(self,host,spec,action,review,command=None):
        return host.strategy_balance(spec,dict(id=command or token_hex(16),action=action,
            strategy=spec["id"],revision=spec["revision"],review=review))

    def test_finish_cancels_known_partial_while_fee_reads_are_unavailable(self):
        from threading import Event
        from urllib.parse import urlsplit

        with self.setup_service(resting=True) as scene:
            driver, spec, _, engine, _ = self.scenario(scene)
            order_id = next(iter(scene.world.live_orders))
            fee_read, resumed = Event(), Event()
            respond = scene.network.respond

            def delayed_fees(venue, wire):
                path = urlsplit(wire.url).path
                if not resumed.is_set() and path.endswith(('/trade/fills', '/spot/my_trades')):
                    fee_read.set()
                    return 503, {'code': '40015'} if venue == 'bitget' else {'label': 'SERVER_ERROR'}
                return respond(venue, wire)

            scene.network.respond = delayed_fees
            scene.world.fill(order_id, D('.005'))
            cid = token_hex(16)
            self.assertEqual(driver.control(spec, 'FINISH', cid)['status'], 'PENDING')
            self.wait(lambda: any(op[1] == 'CANCEL' for op in scene.world.operations), service=scene.service)
            self.wait(fee_read.is_set, service=scene.service)
            self.assertEqual(driver.lookup_control(spec, cid)['status'], 'PENDING')
            self.assertTrue(engine.journal.active())
            resumed.set()
            state = self.await_phase(driver, spec, scene, 'CHOICE')
            self.assertEqual(D(state['remaining']), D('.035'))
            self.assertEqual([op[1] for op in scene.world.operations], ['IOC', 'GTC', 'CANCEL'])

    def test_finish_checks_other_known_working_orders_after_one_lookup_fails(self):
        from unittest.mock import Mock, patch
        from experiments.openai_arbitrage import strategy_lifecycle as lifecycle
        from experiments.openai_arbitrage.venue_execution import ExecutionBlocked

        state = {'id': 'owner', 'phase': 'CHECK', 'mode': 'FINISH'}
        decision = 'decision'
        fields = {lifecycle.CONTROL + decision: lifecycle.canonical(state)}
        orders = [SimpleNamespace(client_order_id=cid, venue_order_id=venue_id, is_closed=False)
                  for cid, venue_id in (('first', '1001'), ('second', '1002'))]
        engine = Mock(spec=['operator', 'journal', 'clock', 'store', '_cancel_bounded_hedge', 'lifecycle_next_read'])
        engine.lifecycle_next_read, engine.clock.return_value = 0, 10000
        engine.operator.workspace.current.return_value = {'decision': decision}
        engine.journal.active.return_value = {'strategyVersion': decision, 'group': 'group'}
        engine.journal.recovery_orders.return_value = orders
        engine.store.intentions.return_value = [{'client_order_id': o.client_order_id, 'cancel_attempted': 0} for o in orders]
        engine._cancel_bounded_hedge.side_effect = [ExecutionBlocked('ORIGINAL_ORDER_UNVERIFIED'), True]
        with patch.object(lifecycle, 'update') as update, self.assertRaisesRegex(ExecutionBlocked, 'ORIGINAL_ORDER_UNVERIFIED'):
            lifecycle.tick(engine, fields)
        self.assertEqual([call.args[0] for call in engine._cancel_bounded_hedge.call_args_list], orders)
        update.assert_called_once_with(engine, decision, state, 'CANCEL')

    def test_freeze_cancel_late_fill_retain_restart(self):
        with self.setup_service(resting=True) as scene:
            driver,spec,decision,engine,host=self.scenario(scene)
            scene.world.fill_when_cancel=D(".005")
            cid=token_hex(16)
            self.assertEqual(driver.control(spec,"FREEZE",cid)["status"],"PENDING")
            current=self.await_phase(driver,spec,scene,"CHOICE")
            self.assertEqual(D(current["remaining"]),D(".035"))
            self.assertEqual(driver.control(spec,"FREEZE",cid)["status"],"COMPLETED")
            self.assertFalse(driver.execution_for(spec)["canResume"])
            self.assertEqual([x[1] for x in scene.world.operations],["IOC","GTC","CANCEL"])
            case=host.strategy_balance(spec)
            self.assertEqual(self.decide(host,spec,"retain-exposure",case["handoff"]["review"])[0],202)
            self.await_phase(driver,spec,scene,"DONE")
            self.assertEqual(owned(engine.store.load(),decision)[-1]["outcome"],"OWNER_RETAINED")
            self.assertEqual(D(host.strategy_balance(spec)["netExposure"]["quantity"]),D(".035"))
            scene.service.close()
            scene.service=scene.open()
            from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
            driver=PairedStrategyDriver(scene.book.center,scene.service.driver)
            self.wait(lambda:scene.service.engine and scene.service.engine.startup_complete,service=scene.service)
            self.wait(lambda:driver.execution_for(spec).get("canResume"),service=scene.service)
            resume=token_hex(16)
            self.assertEqual(driver.control(spec,"RESUME",resume)["status"],"PENDING")
            self.wait(lambda:driver.lookup_control(spec,resume)["status"]!="PENDING",service=scene.service)
            self.assertEqual(driver.lookup_control(spec,resume)["status"],"COMPLETED",driver.lookup_control(spec,resume))
            try:
                self.wait(lambda:len(scene.world.operations)>=5,service=scene.service,limit=35)
            except AssertionError as error:
                self.fail((str(error),driver.execution_for(spec),scene.service.engine.operator.status(),scene.world.operations))
            self.assertEqual([x[1] for x in scene.world.operations][:5],["IOC","GTC","CANCEL","IOC","GTC"])

    def test_pause_at_first_ack_never_dispatches_automatic_second_leg(self):
        with self.setup_service(resting=True) as scene:
            scene.market.low_edge='710.00'
            driver,spec,_=self.bind(scene,dict(mode='QUANTITY_RATIO',firstQuantity='0.02',secondPerFirst='1'),wait_for_fill=False)
            first=scene.world.respond
            requests=[]
            def captured(venue,wire):
                result=first(venue,wire)
                if not requests and scene.world.operations and scene.world.operations[-1][1]=='IOC':
                    requests.append('pending')
                    requests[0]=driver.control(spec,'FREEZE',token_hex(16))
                return result
            scene.world.respond=captured
            scene.market.low_edge=None
            state=self.await_phase(driver,spec,scene,'CHOICE')
            self.assertEqual(requests[0]['status'],'PENDING')
            self.assertEqual(D(state['remaining']),D('.02'))
            self.assertEqual([r[1] for r in scene.world.operations],['IOC'])

    def test_unconfirmed_original_stays_pending_until_the_exchange_replies(self):
        with self.setup_service(resting=True) as scene:
            driver,spec,_,engine,_=self.scenario(scene)
            scene.known=False
            cid=token_hex(16)
            self.assertEqual(driver.control(spec,'FREEZE',cid)['status'],'PENDING')
            self.wait(lambda:engine.recovery_failures>0 or engine.orders_uncertain,service=scene.service)
            self.assertEqual(driver.lookup_control(spec,cid)['status'],'PENDING')
            self.assertNotEqual(driver.execution_for(spec)['lifecycle']['phase'],'CHOICE')
            self.assertEqual([x[1] for x in scene.world.operations],['IOC','GTC'])
            scene.known=True
            self.await_phase(driver,spec,scene,'CHOICE')
            self.assertEqual([x[1] for x in scene.world.operations],['IOC','GTC','CANCEL'])

    def test_quote_price_change_does_not_send_at_worse_price(self):
        with self.setup_service(resting=True) as scene:
            driver,spec,_,engine,host=self.scenario(scene)
            self.assertEqual(driver.control(spec,'FINISH',token_hex(16))['status'],'PENDING')
            offer=self.await_phase(driver,spec,scene,'CHOICE')['offer']
            self.assertFalse(driver.execution_for(spec)['canResume'])
            self.assertEqual(driver.control(spec,'RESUME',token_hex(16))['status'],'BLOCKED')
            scene.market.close_book=('bitget','779.00','780.00')
            self.assertEqual(self.decide(host,spec,'finish-hedge',offer['review'])[0],202)
            self.wait(lambda:(host.strategy_balance(spec).get('job') or {}).get('status')=='BLOCKED',service=scene.service)
            self.assertEqual([x[1] for x in scene.world.operations],['IOC','GTC','CANCEL'])
            self.assertTrue(engine.journal.active())

    def test_freeze_takes_over_legacy_close_and_starts_a_new_round(self):
        with self.setup_service(resting=True) as scene:
            driver,spec,decision,engine,host=self.scenario(scene)
            oid,row=next(iter(scene.world.live_orders.items()))
            scene.world.fill(oid,scene.world._remaining(row))
            self.wait(lambda:engine.journal.active() is None,service=scene.service)
            preview=driver.close_preview(spec)
            self.assertEqual(preview['state'],'READY',preview)
            scene.market.reverse=True
            command=token_hex(16)
            self.assertEqual(driver.close_strategy(spec,command,preview['scopeToken'])['status'],'PENDING')
            self.wait(lambda:len(scene.world.operations)>=4,service=scene.service,limit=28)
            self.assertEqual(driver.control(spec,'FREEZE',token_hex(16))['status'],'PENDING')
            self.await_phase(driver,spec,scene,'CHOICE')
            handoff=host.strategy_balance(spec)['handoff']
            self.assertEqual(self.decide(host,spec,'retain-exposure',handoff['review'])[0],202)
            self.await_phase(driver,spec,scene,'DONE')
            self.assertEqual(driver.lookup_close(spec,command)['status'],'BLOCKED')
            self.assertEqual(driver.close_preview(spec)['state'],'BLOCKED')
            scene.market.reverse=False
            self.wait(lambda:driver.execution_for(spec).get('canResume'),service=scene.service)
            self.assertEqual(driver.control(spec,'RESUME',token_hex(16))['status'],'PENDING')
            self.wait(lambda:len(scene.world.operations)>=7,service=scene.service,limit=30)
            self.assertEqual([op[1] for op in scene.world.operations],['IOC','GTC','IOC','GTC','CANCEL','IOC','GTC'])

    def test_finish_of_completed_pair_leaves_matched_positions_in_place(self):
        from experiments.openai_arbitrage.owner_exposure import ROUND_OPENING
        from experiments.openai_arbitrage.production_controls import read_control
        from experiments.openai_arbitrage.production_journal import ACCOUNT_LEDGER_HALT
        with self.setup_service(resting=True) as scene:
            driver,spec,decision,engine,_=self.scenario(scene)
            original_group=engine.journal.active()['group']
            oid,row=next(iter(scene.world.live_orders.items()))
            scene.world.fill(oid,scene.world._remaining(row))
            self.wait(lambda:engine.journal.active() is None,service=scene.service)
            before=[x[1] for x in scene.world.operations]
            first_opening=read_control(engine.store.load(),ROUND_OPENING)
            self.assertEqual(first_opening['command'],decision)
            finish=token_hex(16)
            self.assertEqual(driver.control(spec,'FINISH',finish)['status'],'COMPLETED')
            stopped=driver.execution_for(spec)['lifecycle']
            self.assertEqual(stopped['phase'],'DONE')
            self.assertEqual(stopped['lastNetExposure']['atMs'],engine.owner_account_sample['atMs'])
            self.assertEqual([x[1] for x in scene.world.operations],before)
            self.assertTrue(driver.execution_for(spec)['canResume'])
            self.assertEqual(engine.operator.preference(),'PAUSED')
            from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
            # A 1.3.17 ledger can still have its old balance-only halt after FINISH.
            engine.freeze(ACCOUNT_LEDGER_HALT)
            scene.service.close()
            scene.world.balances['bitget']['USDT']+=D('444.02841800')
            scene.world.balances['bitget']['BGB']-=D('.11778776')
            scene.world.balances['gate']['OPENAI']+=D('.01')
            new_cash=scene.world.balances['bitget']['USDT']
            scene.market.low_edge='710.00'
            scene.service=scene.open()
            driver=PairedStrategyDriver(scene.book.center,scene.service.driver)
            self.wait(lambda:scene.service.engine and scene.service.engine.startup_complete,service=scene.service)
            self.wait(lambda:driver.execution_for(spec).get('canResume'),service=scene.service)
            engine=scene.service.engine
            self.assertIsNone(engine.owner_account_sample)
            self.assertNotIn('lastNetExposure',driver.execution_for(spec)['lifecycle'])
            self.assertEqual(read_control(engine.store.load(),ROUND_OPENING),first_opening)
            self.assertEqual(engine.journal.halt_reason(),ACCOUNT_LEDGER_HALT)
            self.assertFalse(driver.strategy_balance(spec)['halted'])
            self.assertEqual([x[1] for x in scene.world.operations],before)
            start=token_hex(16)
            result=driver.control(spec,'RESUME',start)
            self.assertEqual(result['status'],'PENDING',result)
            self.wait(lambda:driver.lookup_control(spec,start)['status']!='PENDING',service=scene.service)
            self.assertEqual(driver.control(spec,'RESUME',start)['status'],'COMPLETED')
            latest=read_control(engine.store.load(),ROUND_OPENING)
            self.assertNotEqual(latest['command'],first_opening['command'])
            self.assertEqual(D(latest['opening']['bitget']['balances']['USDT']['total']),new_cash)
            self.assertIsNone(engine.journal.halt_reason())
            self.assertEqual(D(driver.strategy_balance(spec)['netExposure']['quantity']),0)
            scene.market.low_edge=None
            self.wait(lambda:len(scene.world.operations)>=len(before)+2,service=scene.service,limit=35)
            engine=scene.service.engine
            self.assertNotEqual(engine.journal.active()['group'],original_group)
            self.assertIn(original_group,[group['groupId'] for group in owned(engine.store.load(),decision)])
            self.assertEqual(driver.lookup_control(spec,finish)['status'],'COMPLETED')
            self.assertEqual([x[1] for x in scene.world.operations],before+['IOC','GTC'])

    def test_start_after_finish_requires_a_fresh_exchange_snapshot_before_any_new_baseline(self):
        from unittest.mock import patch
        from experiments.openai_arbitrage.owner_exposure import ROUND_OPENING
        from experiments.openai_arbitrage.production_risk import ProductionBlocked
        with self.setup_service(resting=True) as scene:
            scene.market.low_edge='710.00'
            driver,spec,_=self.bind(scene,dict(mode='QUANTITY_RATIO',firstQuantity='0.02',secondPerFirst='1'),wait_for_fill=False)
            engine=scene.service.engine
            with patch.object(engine,'_accounts',side_effect=ProductionBlocked('PRODUCTION_OPEN_ORDERS_REMAIN')) as read:
                original=engine.store.load()[ROUND_OPENING]
                self.assertEqual(driver.control(spec,'FINISH',token_hex(16))['status'],'COMPLETED')
                self.assertEqual(read.call_count,0)
                start=token_hex(16)
                self.assertEqual(driver.control(spec,'RESUME',start)['status'],'PENDING')
                self.wait(lambda:driver.lookup_control(spec,start)['status']=='BLOCKED',service=scene.service)
                self.assertGreater(read.call_count,0)
            self.assertEqual(engine.store.load()[ROUND_OPENING],original)
            self.assertEqual(driver.execution_for(spec)['lifecycle']['phase'],'DONE')
            self.assertEqual(engine.operator.preference(),'PAUSED')
            self.assertFalse(scene.world.operations)

    def test_fill_at_finish_closes_from_originals_and_counts_only_real_deposits_at_next_start(self):
        from unittest.mock import patch
        from experiments.openai_arbitrage.owner_exposure import FINISH_FLOWS, ROUND_OPENING
        from experiments.openai_arbitrage.production_controls import read_control
        with self.setup_service(resting=True) as scene:
            driver,spec,decision,engine,_=self.scenario(scene)
            def account_events():
                return [len(account.events) for account in engine.store.load_accounts().values()]
            with engine._tick_lock:
                before=account_events()
                first=read_control(engine.store.load(),ROUND_OPENING)
                start_cash=(engine.manual_quote_delta,engine.gate_external_quote)
                group=engine.journal.active()['group']
                scene.world.fill_when_cancel=D('.04')
                scene.market.low_edge='710.00'
                scene.world.balances['bitget']['USDT']+=D('12.3456')
                stop=token_hex(16)
                self.assertEqual(driver.control(spec,'FINISH',stop)['status'],'PENDING')
            with patch.object(engine,'_accounts',side_effect=AssertionError('FINISH polled balances')):
                self.await_phase(driver,spec,scene,'DONE')
            self.assertEqual(account_events(),before)
            self.assertEqual(read_control(engine.store.load(),ROUND_OPENING),first)
            pending=read_control(engine.store.load(),FINISH_FLOWS)
            self.assertEqual((pending['decision'],pending['group']),(decision,group))
            self.assertEqual(owned(engine.store.load(),decision)[-1]['outcome'],'PAIRED')
            self.assertTrue(driver.execution_for(spec)['canResume'])
            start=token_hex(16)
            self.assertEqual(driver.control(spec,'RESUME',start)['status'],'PENDING')
            self.wait(lambda:driver.lookup_control(spec,start)['status']!='PENDING',service=scene.service)
            self.assertEqual(driver.lookup_control(spec,start)['status'],'COMPLETED')
            self.assertIsNone(read_control(engine.store.load(),FINISH_FLOWS))
            self.assertEqual((engine.manual_quote_delta-start_cash[0],engine.gate_external_quote-start_cash[1]),
                             (D('12.3456'),D(0)))
            self.assertEqual(driver.control(spec,'RESUME',start)['status'],'COMPLETED')
            self.assertEqual([row[1] for row in scene.world.operations],['IOC','GTC','CANCEL'])
            self.assertEqual(driver.control(spec,'FINISH',token_hex(16))['status'],'COMPLETED')
            scene.world.balances['bitget']['USDT']-=D('2')
            again=token_hex(16)
            self.assertEqual(driver.control(spec,'RESUME',again)['status'],'PENDING')
            self.wait(lambda:driver.lookup_control(spec,again)['status']!='PENDING',service=scene.service)
            self.assertEqual(driver.lookup_control(spec,again)['status'],'COMPLETED')
            self.assertEqual(engine.manual_quote_delta-start_cash[0],D('10.3456'))

    def test_restarted_finish_with_remainder_quotes_without_wallet_and_only_sends_after_confirmation(self):
        from unittest.mock import patch
        from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
        with self.setup_service(resting=True) as scene:
            driver,spec,_,engine,host=self.scenario(scene)
            scene.market.close_book=('bitget','740.00','741.00')
            stop=token_hex(16)
            self.assertEqual(driver.control(spec,'FINISH',stop)['status'],'PENDING')
            previous=self.await_phase(driver,spec,scene,'CHOICE')['offer']
            scene.service.close()
            scene.service=scene.open()
            driver=PairedStrategyDriver(scene.book.center,scene.service.driver)
            self.wait(lambda:scene.service.engine and scene.service.engine.startup_complete,service=scene.service)
            engine=scene.service.engine
            self.assertIsNone(engine.accounts)
            with patch.object(engine,'_accounts',side_effect=AssertionError('preview polled the wallet')):
                def new_quote():
                    stage=driver.execution_for(spec)['lifecycle']
                    offer=stage.get('offer')
                    return offer if offer and offer['review']!=previous['review'] and offer['expiresAt']>engine.clock()+6000 else None
                offer=self.wait(new_quote,service=scene.service,limit=22)
            self.assertEqual([row[1] for row in scene.world.operations],['IOC','GTC','CANCEL'])
            self.assertEqual(self.decide(host,spec,'finish-hedge',offer['review'])[0],202)
            self.await_phase(driver,spec,scene,'DONE')
            self.assertEqual([row[1] for row in scene.world.operations],['IOC','GTC','CANCEL','FOK'])

    def test_finish_over_budget_can_retain_but_cannot_submit(self):
        with self.setup_service(resting=True) as scene:
            driver,spec,decision,engine,host=self.scenario(scene)
            scene.market.close_book=('bitget','700.00','701.00')
            self.assertEqual(driver.control(spec,'FINISH',token_hex(16))['status'],'PENDING')
            current=self.await_phase(driver,spec,scene,'CHOICE')
            self.assertEqual(current.get('note'),'PRODUCTION_LOSS_LIMIT',current)
            self.assertLess(D(current['estimate']['estimatedPnl']),-1)
            self.assertNotIn('offer',current)
            handoff=host.strategy_balance(spec)['handoff']
            self.assertEqual(self.decide(host,spec,'retain-exposure',handoff['review'])[0],202)
            self.await_phase(driver,spec,scene,'DONE')
            self.assertEqual([x[1] for x in scene.world.operations],['IOC','GTC','CANCEL'])
            self.assertTrue(driver.execution_for(spec)['canResume'])

    def test_finish_requires_current_quote_and_completes_only_after_fill(self):
        with self.setup_service(resting=True) as scene:
            driver,spec,decision,engine,host=self.scenario(scene)
            scene.market.close_book=("bitget","740.00","741.00")
            self.assertEqual(driver.control(spec,"FINISH",token_hex(16))["status"],"PENDING")
            current=self.await_phase(driver,spec,scene,"CHOICE")
            self.assertIn("offer",current,current)
            offer=current["offer"]
            self.assertEqual(D(offer["quantity"]),D(".04"))
            self.assertEqual(D(offer["estimatedPnl"]),D("-.4"))
            self.assertGreaterEqual(D(offer["estimatedPnl"]),D(offer["worstPnl"]))
            self.assertEqual(self.decide(host,spec,"finish-hedge","a"*64)[0],409)
            self.assertEqual([x[1] for x in scene.world.operations],["IOC","GTC","CANCEL"])
            cid=token_hex(16)
            self.assertEqual(self.decide(host,spec,"finish-hedge",offer["review"],cid)[0],202)
            self.await_phase(driver,spec,scene,"DONE")
            self.assertIn(self.decide(host,spec,"finish-hedge",offer["review"],cid)[0],(200,202))
            self.assertEqual([x[1] for x in scene.world.operations],["IOC","GTC","CANCEL","FOK"])
            self.assertEqual(owned(engine.store.load(),decision)[-1]["outcome"],"PAIRED")
            self.assertEqual(engine.journal.halt_reason(),'PRODUCTION_REALIZED_NET_LOSS')
            self.assertFalse(driver.execution_for(spec)["canResume"])
