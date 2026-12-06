"""Owner-sized Windows orders, partial native fills, inventory basis and a scoped reverse."""
from decimal import Decimal as D
import os
from secrets import token_hex
from threading import Event
from time import time_ns
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
from experiments.openai_arbitrage.paired_workflow import owned
from experiments.openai_arbitrage.workspace_binding import specification
from tests.openai_arbitrage import test_windows_workspace as native


@unittest.skipUnless(os.name=='nt','requires the Windows protected order capture')
class NativeSizingTests(unittest.TestCase):
    setup_service=native.WindowsWorkspaceTests.setup_service
    wait=native.WindowsWorkspaceTests.wait

    def bind(self,scene,sizing,*,mode='ONE_SHOT',limits=None,wait_for_fill=True):
        legs=[dict(leg,marketId=leg['venue']+'/SPOT/'+leg['symbol'],side='BUY' if leg['venue']=='gate' else 'SELL')
              for leg in sorted(scene.spec['legs'],key=lambda l:l['venue']!='gate')]
        rules=dict(executionMode=mode,sizing=sizing,entry={'mode':'FIXED_BP','minNetBp':'17'},
            hedge={'minNetBp':'13'},limits=limits or dict(firstLegUsdt='45',secondLegUsdt='58',maxRoundLossUsdt='1',maxDailyLossUsdt='3'))
        spec=specification(dict(id=scene.spec['id'],revision=1,templateId='custom-two-leg',name='本次配量',legs=legs,settings=rules))
        worker=scene.service
        driver=PairedStrategyDriver(scene.book.center,worker.driver)
        self.assertEqual(driver.prepare(spec)['status'],'PREPARING')
        self.wait(lambda:worker.installation_state(spec)['code']=='INSTALLED',service=worker)
        inspected=driver.inspect(spec)
        self.assertEqual(inspected['state'],'READY',inspected)
        command=token_hex(16)
        self.assertEqual(driver.confirm(spec,command,inspected['scopeToken'])['status'],'PENDING')
        self.wait(lambda:(driver.lookup(command) or {}).get('status')=='ACTIVE',service=worker)
        if wait_for_fill:
            self.wait(lambda:len(scene.world.operations)>=2,service=worker)
        return driver,spec,command

    def test_custom_templates_recheck_the_original_account_read_before_first_entry(self):
        for mode in ('ONE_SHOT','CONTINUOUS'):
            with self.subTest(mode=mode),self.setup_service(resting=True) as scene:
                scene.market.low_edge='800.00'
                sizing=dict(mode='QUANTITY_RATIO',firstQuantity='0.04',secondPerFirst='1.5')
                driver,spec,decision=self.bind(scene,sizing,mode=mode,wait_for_fill=False)
                # Fail one signed GET on the native worker's own refresh cycle.
                # The worker owns both the engine and the lifetime of its ledger.
                respond = scene.network.respond
                failed_read = Event()
                def fail_first_gate_read(venue, wire):
                    if (venue == 'gate' and wire.method == 'GET' and not failed_read.is_set()
                            and urlsplit(wire.url).path == '/api/v4/spot/accounts'):
                        failed_read.set()
                        return 400, {'label':'INVALID_PARAM_VALUE','message':'captured account read failed'}
                    return respond(venue, wire)

                with patch.object(scene.network, 'respond', fail_first_gate_read):
                    self.assertTrue(failed_read.wait(35), 'worker did not read the Gate account')
                    self.wait(lambda: driver.execution_for(spec).get('canCheckResume'), service=scene.service)
                before=driver.execution_for(spec)
                self.assertEqual((before['canCheckResume'],before['progress']['checkResumeVenue'],before['runIntent']),
                                 (True,'gate','RUN'))
                engine=scene.service.engine
                self.assertEqual((engine.operator.preference(),scene.world.count_writes()),('PAUSED',0))
                command=token_hex(16)
                self.assertEqual(driver.control(spec,'CHECK_RESUME',command)['status'],'PENDING')
                def recovered():
                    result=driver.lookup_control(spec,command)
                    if result['status']=='BLOCKED':
                        self.fail(result)
                    return result['status']=='COMPLETED'
                self.wait(recovered,service=scene.service,limit=35)
                self.assertEqual(engine.operator.workspace.current(engine.store.load())['decision'],decision)
                self.assertEqual((engine.journal.halt_reason(),engine.operator.preference(),scene.world.count_writes()),(None,'RUN',0))

    def test_partial_first_and_two_actual_unequal_lots_survive_restart_and_close_only_original_holdings(self):
        with self.setup_service(resting=True) as scene:
            scene.world.gate_first_partial=True
            scene.world.gate_fee=D('0.03')
            driver,spec,decision=self.bind(scene,dict(mode='QUANTITY_RATIO',firstQuantity='0.04',secondPerFirst='1.5'))
            world=scene.world
            self.assertEqual([(v,type) for v,type,_ in world.operations],[('gate','IOC'),('bitget','GTC')])
            first,second=world.operations
            self.assertEqual((D(first[2]['amount']),D(second[2]['qty'])),(D('.04'),D('.03')))
            oid,row=next(iter(world.live_orders.items()))
            world.fill(oid,D('.011'))
            self.wait(lambda:(scene.service.engine.hedge_progress or {}).get('confirmedHedgeFill') and
                      D(scene.service.engine.hedge_progress['confirmedHedgeFill'])==D('.011'),service=scene.service)
            self.assertEqual(scene.service.engine.exposure,D('.019'))
            scene.known=False
            self.wait(lambda:scene.service.engine.recovery_failures>0 and scene.service.engine.orders_uncertain,service=scene.service)
            checking=driver.execution_for(spec)['progress']['group']
            self.assertFalse(checking['reconciled'])
            self.assertIsNone(checking['remaining'])
            self.assertEqual(len(world.operations),2)
            scene.known=True
            self.wait(lambda:(scene.service.engine.paired_balance or {}).get('secondRemaining')==D('.019'),service=scene.service)
            world.fill(oid,world._remaining(row))
            self.wait(lambda:not scene.service.engine.journal.active(),service=scene.service)
            original,=owned(scene.service.engine.store.load(),decision)
            self.assertEqual({k:D(v) for k,v in original['pairedMovements'].items()},{'gate':D('.02'),'bitget':D('-.03')})
            self.assertEqual(D(original['realizedPnlUsdt']),D('.57'))
            self.assertEqual(D(original['inventoryCost']['quantity']),D('-.01'))
            scene.service.close()
            restored=scene.open()
            self.wait(lambda:restored.engine and restored.engine.startup_complete,service=restored)
            driver=PairedStrategyDriver(scene.book.center,restored.driver)
            self.assertEqual(len(world.operations),2)
            self.assertEqual(driver.execution_for(spec)['state'],'STOPPED')
            self.assertNotEqual(driver.close_preview(dict(spec,id='ls-'+token_hex(16)))['state'],'READY')
            snapshot=driver.close_preview(spec)
            self.assertEqual([(leg['side'],D(leg['quantity'])) for leg in snapshot['legs']],[('SELL',D('.02')),('BUY',D('.03'))])
            scene.market.reverse=True
            close_id=token_hex(16)
            self.assertEqual(driver.close_strategy(spec,close_id,snapshot['scopeToken'])['status'],'PENDING')
            self.wait(lambda:len(world.operations)>=4,service=restored,limit=28)
            self.assertEqual((D(world.operations[2][2]['amount']),D(world.operations[3][2]['qty'])),(D('.02'),D('.03')))
            i,r=next((i,r) for i,r in world.live_orders.items() if world._open(r))
            world.fill(i,world._remaining(r))
            self.wait(lambda:(driver.lookup_close(spec,close_id) or {}).get('status')=='COMPLETED',service=restored)
            closure=owned(restored.engine.store.load(),decision)
            self.assertEqual(len(closure),2)
            self.assertEqual(D(closure[-1]['inventoryCost']['quantity']),0)
            self.assertEqual(sum(D(r['realizedPnlUsdt']) for r in closure),D('1.44'))
            self.assertEqual(driver.execution_for(spec)['positions'],[])
            self.assertEqual(world.count_writes(),4)

    def test_unequal_partial_hedge_late_fill_and_only_the_breakeven_first_venue_remainder(self):
        with self.setup_service(resting=True) as scene:
            world=scene.world
            world.gate_first_partial=True
            world.gate_fee=D('.03')
            _,_,decision=self.bind(scene,dict(mode='QUANTITY_RATIO',firstQuantity='0.04',secondPerFirst='1.5'))
            engine=scene.service.engine
            self.assertTrue(engine.limits.close_at_first_venue)
            oid,row=next(iter(world.live_orders.items()))
            world.fill(oid,D('.006'))
            scene.market.reverse=True
            scene.market.close_book=('gate','751.0','752.0')
            self.wait(lambda:engine.paired_balance and engine.paired_balance['secondRemaining']==D('.024'),service=scene.service)
            deadline=self.wait(lambda:(engine.hedge_progress or {}).get('reevaluateAtMs'),service=scene.service)
            self.wait(lambda:engine.clock()>deadline+550,service=scene.service)
            # The first leg paid 751.50/unit including its actual fee. A previously
            # profitable partial hedge cannot subsidize a reversal at 751.
            self.assertFalse(any(v=='gate' and tif=='FOK' for v,tif,_ in world.operations))
            world.fill_when_cancel=D('.003')
            scene.market.close_book=('gate','760.0','761.0')
            self.wait(lambda:any(v=='gate' and t=='FOK' for v,t,_ in world.operations),service=scene.service,limit=28)
            self.assertEqual([(v,t) for v,t,_ in world.operations],[('gate','IOC'),('bitget','GTC'),('bitget','CANCEL'),('gate','FOK')])
            self.assertEqual(D(world.operations[-1][2]['amount']),D('.014'))
            self.wait(lambda:not engine.journal.active(),service=scene.service)
            closed,=owned(engine.store.load(),decision)
            self.assertEqual(closed['outcome'],'FIRST_VENUE_CLOSED')
            self.assertEqual({k:D(v) for k,v in closed['pairedMovements'].items()},{'gate':D('.006'),'bitget':D('-.009')})
            self.assertGreaterEqual(D(closed['realizedPnlUsdt']),0)

    def test_first_base_asset_fee_is_accounted_after_the_gross_hedge(self):
        with self.setup_service(resting=True) as scene:
            world=scene.world
            world.gate_first_partial=True
            world.gate_fee=D('.0002')
            reply=world.respond
            def native_commission(venue,wire):
                if venue=='gate' and '/spot/my_trades' in wire.url and world.operations:
                    self.assertTrue(any(tif=='GTC' for _,tif,_ in world.operations),
                                    'B must be submitted before the first fee query')
                data=reply(venue,wire)
                if venue=='gate' and wire.method=='POST':
                    order,fills,_=next(iter(world.orders.values()))
                    self.assertEqual(order['side'],'buy')
                    fills[0]['fee_currency']='OPENAI'
                    world.balances['gate']['OPENAI']-=world.gate_fee
                    world.balances['gate']['USDT']+=world.gate_fee
                return data
            with patch.object(world,'respond',side_effect=native_commission):
                _,_,decision=self.bind(scene,dict(mode='QUANTITY_RATIO',firstQuantity='0.04',secondPerFirst='1.5'))
                self.assertEqual(D(world.operations[1][2]['qty']),D('.03'))
                balance=self.wait(lambda:scene.service.engine.paired_balance,service=scene.service)
                self.assertEqual(balance['firstRemaining'],D('.0198'))
                self.assertEqual(balance['secondRemaining'],D('.03'))
                oid,row=next(iter(world.live_orders.items()))
                world.fill(oid,world._remaining(row))
                self.wait(lambda:not scene.service.engine.journal.active(),service=scene.service)
            record,=owned(scene.service.engine.store.load(),decision)
            self.assertEqual({k:D(v) for k,v in record['pairedMovements'].items()},{'gate':D('.0198'),'bitget':D('-.03')})
            self.assertEqual(D(record['realizedPnlUsdt']),D('.444'))
            self.assertEqual(D(record['inventoryCost']['quantity']),D('-.0102'))

    def test_stale_fee_price_keeps_verified_unequal_lots_but_wont_settle_or_quote(self):
        from experiments.openai_arbitrage.production_risk import ProductionBlocked
        with self.setup_service(resting=True) as scene:
            _,_,decision=self.bind(scene,dict(mode='QUANTITY_RATIO',firstQuantity='0.02',secondPerFirst='1.5'))
            engine,world=scene.service.engine,scene.world
            observed,fresh=Event(),Event()
            def fee_book(venue,stage):
                self.assertEqual((venue,stage),('bitget','fee_mark'))
                now=time_ns()//1_000_000
                quoted=now if fresh.is_set() else now-3000
                observed.set()
                return (dict(error=None,rtt_ms=1,received_at_ms=now),
                        dict(code='00000',requestTime=quoted,data=dict(ts=quoted,bids=[['4.99','10']],asks=[['5','10']])))
            with patch('experiments.openai_arbitrage.market._get',side_effect=fee_book):
                with engine._tick_lock:
                    oid,row=next(iter(world.live_orders.items()))
                    world.fill(oid,world._remaining(row))
                    world.orders[oid][1][-1]['feeDetail']=[dict(feeCoin='BGB',fee='0.001')]
                    world.balances['bitget']['BGB']-=D('.001')
                self.assertTrue(observed.wait(12))
                with engine._tick_lock:
                    self.assertEqual(engine.exposure,D(0))
                    self.assertEqual(engine.paired_balance['movements'],{'gate':D('.02'),'bitget':D('-.03')})
                    self.assertNotIn('firstUnitCash',engine.paired_balance)
                    plan=engine.journal.active()
                    self.assertEqual(plan['strategyVersion'],decision)
                    self.assertEqual(owned(engine.store.load(),decision),[])
                    with self.assertRaisesRegex(ProductionBlocked,'PAIRED_FIRST_CASH_UNVERIFIED'):
                        engine._bounded_quote({}, {},plan,[],D(0),None)
                fresh.set()
                self.wait(lambda:not engine.journal.active(),service=scene.service,limit=30)
            record,=owned(engine.store.load(),decision)
            self.assertEqual({k:D(v) for k,v in record['pairedMovements'].items()},{'gate':D('.02'),'bitget':D('-.03')})
            self.assertEqual(len(world.operations),2)

    def test_accepted_zero_then_incremental_fills_submit_only_uncovered_quantity(self):
        with self.setup_service(resting=True) as scene:
            world=scene.world
            world.gate_first_partial=True
            reply=world.respond
            zero,partial,final=Event(),Event(),Event()
            first_hedge_filled, repeated, bill_ready = Event(), Event(), Event()
            repeated_reads = 0
            def observations(venue,wire):
                nonlocal repeated_reads
                data=reply(venue,wire)
                if venue=='gate' and wire.method=='GET' and '/spot/orders/' in wire.url and world.operations:
                    if not partial.is_set() or not final.is_set():
                        data=dict(data)
                        filled=D('.01') if partial.is_set() else D(0)
                        data.update(status='open',finish_as='open',filled_amount=str(filled),
                                    left=str(D(data['amount'])-filled))
                        zero.set()
                        if first_hedge_filled.is_set():
                            repeated_reads += 1
                            if repeated_reads >= 3:
                                repeated.set()
                if venue == 'gate' and '/spot/my_trades' in wire.url and not bill_ready.is_set():
                    return [dict(row, fee=None) for row in data]
                return data
            with patch.object(world,'respond',side_effect=observations):
                _, _, decision = self.bind(scene,dict(mode='QUANTITY_RATIO',firstQuantity='0.04',secondPerFirst='1.5'),wait_for_fill=False)
                self.assertTrue(zero.wait(12))
                self.assertEqual([kind for _,kind,_ in world.operations],['IOC'])
                partial.set()
                self.wait(lambda:len(world.operations)==2,service=scene.service)
                with scene.service.engine._tick_lock:
                    oid, row = next(iter(world.live_orders.items()))
                    world.fill(oid, world._remaining(row))
                    first_hedge_filled.set()
                self.assertTrue(repeated.wait(14))
                self.assertEqual(len(world.operations), 2)
                final.set()
                self.wait(lambda:len(world.operations)==3,service=scene.service)
                self.assertEqual([D(op[2]['qty']) for op in world.operations[1:]],[D('.015'),D('.015')])
                with scene.service.engine._tick_lock:
                    for oid,row in world.live_orders.items():
                        if world._open(row):
                            world.fill(oid,world._remaining(row))
                    bill_ready.set()
                self.wait(lambda:not scene.service.engine.journal.active(),service=scene.service,limit=28)
                record, = owned(scene.service.engine.store.load(), decision)
                self.assertEqual({v:D(q) for v,q in record['pairedMovements'].items()},
                                 {'gate':D('.02'), 'bitget':D('-.03')})
                self.assertEqual(len(world.operations),3)

    def test_same_cumulative_fill_with_changed_value_does_not_send_another_hedge(self):
        with self.setup_service(resting=True) as scene:
            world = scene.world
            world.gate_first_partial = True
            respond = world.respond
            revised = Event()

            def changed_value(venue, wire):
                result = respond(venue, wire)
                if venue == 'gate' and wire.method == 'GET' and '/spot/orders/' in wire.url and world.operations:
                    # Both reports individually satisfy the original buy limit, but the
                    # same 0.02 units cannot have two different cumulative trade values.
                    result = dict(result, status='open', finish_as='open', filled_amount='0.02',
                                  left=str(D(result['amount']) - D('.02')), filled_total='14.8' if revised.is_set() else '8')
                return result

            with patch.object(world, 'respond', side_effect=changed_value):
                self.bind(scene, dict(mode='EQUAL_NOTIONAL', firstNotionalUsdt='30'))
                revised.set()
                engine = scene.service.engine
                self.wait(lambda: engine.journal.halt_reason() or len(world.operations) > 2, service=scene.service)
                self.assertEqual([kind for _, kind, _ in world.operations], ['IOC', 'GTC'])
                self.assertEqual(engine.journal.halt_reason(), 'PAIRED_FILL_VALUE_CONFLICT')
                self.assertEqual(len(engine.journal.active()['ids']), 2)

    def test_external_cancel_of_earlier_partial_hedge_waits_for_owner_review(self):
        with self.setup_service(resting=True) as scene:
            world = scene.world
            world.gate_first_partial = True
            final = Event()
            respond = world.respond

            def first_report(venue, wire):
                result = respond(venue, wire)
                if venue == 'gate' and wire.method == 'GET' and '/spot/orders/' in wire.url and not final.is_set():
                    return dict(result, status='open', finish_as='open', filled_amount='0.01',
                                left=str(D(result['amount']) - D('.01')))
                return result

            with patch.object(world, 'respond', side_effect=first_report):
                self.bind(scene, dict(mode='QUANTITY_RATIO', firstQuantity='0.04', secondPerFirst='1.5'))
                engine = scene.service.engine
                final.set()
                self.wait(lambda: len(world.operations) == 3, service=scene.service)
                with engine._tick_lock:
                    (first_id, first), (second_id, second) = world.live_orders.items()
                    world.fill(first_id, D('.003'))
                    first.update(orderStatus='cancelled', updatedTime=str(int(first['updatedTime']) + 1))
                self.wait(lambda: D((engine.hedge_progress or {}).get('confirmedHedgeFill', '0')) == D('.003'),
                          service=scene.service)
                self.assertEqual(len(world.operations), 3)
                with engine._tick_lock:
                    world.fill(second_id, world._remaining(second))
                self.wait(lambda: engine.journal.halt_reason() or len(world.operations) > 3, service=scene.service)
                self.assertEqual([kind for _, kind, _ in world.operations], ['IOC', 'GTC', 'GTC'])
                self.assertEqual(engine.journal.halt_reason(), 'PRODUCTION_HEDGE_ORDER_ENDED')
                review = engine.operator.status()['recovery']
                command = dict(action='resume-hedge', id=token_hex(16), group=review['group'], order=review['endedOrder'])
                self.assertEqual(engine.operator.request(command)[0], 202)
                self.wait(lambda: len(world.operations) == 4, service=scene.service)
                self.assertEqual(D(world.operations[-1][2]['qty']), D('.012'))
                with engine._tick_lock:
                    replacement_id, replacement = list(world.live_orders.items())[-1]
                    world.fill(replacement_id, world._remaining(replacement))
                self.wait(lambda: not engine.journal.active(), service=scene.service)
                self.assertEqual(len(world.operations), 4)

    def test_fee_pending_after_hedge_restart_reconciles_the_same_orders(self):
        with self.setup_service(resting=True) as scene:
            world=scene.world
            world.gate_first_partial=True
            reply=world.respond
            waiting,available=Event(),Event()
            def delayed_bill(venue,wire):
                data=reply(venue,wire)
                if venue=='gate' and '/spot/my_trades' in wire.url and world.operations and not available.is_set():
                    self.assertEqual([kind for _,kind,_ in world.operations],['IOC','GTC'])
                    waiting.set()
                    return [dict(row,fee=None) for row in data]
                return data
            with patch.object(world,'respond',side_effect=delayed_bill):
                _,_,decision=self.bind(scene,dict(mode='QUANTITY_RATIO',firstQuantity='0.04',secondPerFirst='1.5'))
                self.assertTrue(waiting.wait(12))
                oid,row=next(iter(world.live_orders.items()))
                scene.service.close()
                world.fill(oid,world._remaining(row))
                available.set()
                restored=scene.open()
                self.wait(lambda:restored.engine and bool(owned(restored.engine.store.load(),decision)),service=restored,limit=30)
                self.assertEqual([kind for _,kind,_ in world.operations],['IOC','GTC'])

    def test_equal_notional_uses_better_actual_ioc_price_and_names_the_grid_remainder(self):
        with self.setup_service(resting=True) as scene:
            world=scene.world
            world.gate_first_partial=True
            reply=world.respond
            def better_fill(venue,wire):
                data=reply(venue,wire)
                if venue=='gate' and wire.method=='POST':
                    order,fills,_=next(iter(world.orders.values()))
                    self.assertEqual((D(order['price']),D(fills[0]['amount'])),(D('750'),D('.02')))
                    fills[0]['price']='745.0'
                    world.balances['gate']['USDT']+=D('.10')
                return data
            with patch.object(world,'respond',side_effect=better_fill):
                _,_,decision=self.bind(scene,dict(mode='EQUAL_NOTIONAL',firstNotionalUsdt='30'))
                self.assertEqual((D(world.operations[0][2]['amount']),D(world.operations[1][2]['qty'])),(D('.04'),D('.0191')))
                oid,row=next(iter(world.live_orders.items()))
                world.fill(oid,world._remaining(row))
                self.wait(lambda:not scene.service.engine.journal.active(),service=scene.service)
            record,=owned(scene.service.engine.store.load(),decision)
            self.assertEqual({k:D(v) for k,v in record['pairedMovements'].items()},{'gate':D('.02'),'bitget':D('-.0191')})
            self.assertTrue(0<D(record['roundingQuantity'])<D('.0001'))
            self.assertEqual(D(record['realizedPnlUsdt']),D('.0191')*D('35'))

    def test_paired_inventory_does_not_consume_the_next_round_single_leg_budget(self):
        with self.setup_service(resting=True) as scene:
            rule=dict(mode='QUANTITY_RATIO',firstQuantity='0.04',secondPerFirst='0.5')
            limits=dict(firstLegUsdt='45',secondLegUsdt='21',maxRoundLossUsdt='1',maxDailyLossUsdt='3')
            driver,spec,decision=self.bind(scene,rule,mode='CONTINUOUS',limits=limits)
            engine=scene.service.engine
            for number in (1,2):
                self.wait(lambda:len(scene.world.operations)>=2*number,service=scene.service,limit=28)
                oid,row=next((i,o) for i,o in scene.world.live_orders.items() if scene.world._open(o))
                self.assertEqual(D(row['qty']),D('.02'))
                scene.world.fill(oid,scene.world._remaining(row))
                self.wait(lambda:not engine.journal.active(),service=scene.service)
                groups=owned(engine.store.load(),decision)
                self.assertEqual(len(groups),number)
                self.assertEqual(D(groups[-1]['inventoryCost']['quantity']),number*D('.02'))
                self.assertEqual(engine.exposure,D('0'))
            self.assertEqual(scene.world.count_writes(),4)
            self.assertEqual({r['side']:D(r['quantity']) for r in driver.execution_for(spec)['positions']},
                             {'BUY':D('.08'),'SELL':D('.04')})
