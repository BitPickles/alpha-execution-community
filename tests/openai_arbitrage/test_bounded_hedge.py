"""Capture the exact FOK, GTC and cancel wires against isolated native ledgers."""
from contextlib import closing, ExitStack
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from nautilus_trader.model.enums import OrderSide, OrderStatus

from experiments.openai_arbitrage.once_run import _order
from experiments.openai_arbitrage.production_dashboard import _project_orders
from experiments.openai_arbitrage.production_hedge import first_leg_selection
from experiments.openai_arbitrage.production_journal import COMPLETED, ENDED_HEDGE_HALT, HEDGE_TERMS_FAILURE, HEDGE_TERMS_HALT, PROFIT_SHORTFALL
from experiments.openai_arbitrage.production_controls import OperatorControls, canonical, grant_review, group_alias
from experiments.openai_arbitrage.production_risk import ApprovedLimits, DEPTH_FIRST_HEDGE, ProductionBlocked
from experiments.openai_arbitrage.production_run import ProductionExecution
from integrations.nautilus.phase2.persistence import DurableNativeStore
import test_production_service as service


D = Decimal
LIMITS = replace(service.LIMITS, hedge_policy=DEPTH_FIRST_HEDGE)


class DepthMarket(service.CapturedMarkets):
    extra_depth_venue = None
    close_book = None

    def read(self):
        snapshot = super().read()
        if self.extra_depth_venue:
            row = snapshot['markets'][self.extra_depth_venue]
            for side in ('bids','asks'):
                row[side][0][1] = '0.2500'
            if self.extra_depth_venue == 'gate':
                self.current = replace(self.current, bids=tuple(map(tuple,row['bids'])), asks=tuple(map(tuple,row['asks'])))
                snapshot['gate_view'] = self.current
        if self.close_book:
            venue,bid,ask = self.close_book
            row = snapshot['markets'][venue]
            row.update(bids=[[bid,'0.2500']],asks=[[ask,'0.2500']])
            if venue=='gate':
                self.current = replace(self.current,bids=tuple(map(tuple,row['bids'])),asks=tuple(map(tuple,row['asks'])))
                snapshot['gate_view'] = self.current
        return snapshot


class RestingExchange(service.CapturedExchange):
    def __init__(self):
        super().__init__()
        self.live_orders = {}
        self.maker_rate = '0'
        self.lose_lookup = False
        self.lose_ack = False
        self.lose_cancel_ack = False
        self.fill_when_cancel = None
        self.operations = []
        self.unknown_open = False

    def _locked(self, venue, asset):
        return sum((self._remaining(row)*(D(row['price']) if row['side']=='buy' else D(1))
                    for order_id,row in self.live_orders.items() if self._open(row) and (
                        row.get('orderId') == order_id if venue=='bitget' else row.get('id') == order_id)
                    and asset==('USDT' if row['side']=='buy' else ('PREOPAI' if venue=='bitget' else 'OPENAI'))),D(0))

    @staticmethod
    def _open(row):
        return row.get('orderStatus') in ('live','partially_filled') or row.get('status')=='open'

    @staticmethod
    def _remaining(row):
        return D(row['left']) if 'left' in row else D(row['qty']) - D(row['cumExecQty'])

    def fill(self, order_id, quantity, price=None):
        row = self.live_orders[order_id]
        venue = 'bitget' if 'orderId' in row else 'gate'
        quote = self.balances[venue]
        base = 'PREOPAI' if venue=='bitget' else 'OPENAI'
        direction = 1 if row['side']=='buy' else -1
        price = price or D(row['price'])
        quote[base] += direction*quantity
        quote['USDT'] -= direction*quantity*price
        left = self._remaining(row) - quantity
        fills = self.orders[order_id][1]
        stamp = str(max(time.time_ns()//1_000_000, int(row.get('update_time_ms') or row['updatedTime']) + 1))
        trade = f'9{order_id}{len(fills)+1}'
        if venue=='bitget':
            row.update(orderStatus='partially_filled' if left else 'filled',
                       cumExecQty=str(D(row['qty'])-left),updatedTime=stamp)
            fills.append(dict(orderId=order_id,execId=trade,category='SPOT',symbol='PREOPAIUSDT',side=row['side'],
                              execQty=str(quantity),execPrice=str(price),tradeScope='maker',createdTime=stamp,
                              feeDetail=[{'feeCoin':'USDT','fee':'0'}]))
        else:
            row.update(status='open' if left else 'closed',finish_as='open' if left else 'filled',
                       left=str(left),filled_amount=str(D(row['amount'])-left),update_time_ms=stamp)
            fills.append(dict(order_id=order_id,id=trade,currency_pair='OPENAI_USDT',side=row['side'],amount=str(quantity),
                              price=str(price),role='maker',fee='0',fee_currency='USDT',create_time_ms=stamp))

    def respond(self, venue, wire):
        path = urlsplit(wire.url).path
        data = json.loads(wire.body) if wire.body else {}
        tif = data.get('timeInForce',data.get('time_in_force'))
        if wire.method=='DELETE' or path.endswith('/cancel-order'):
            order_id = data['orderId'] if venue=='bitget' else path.rsplit('/',1)[-1]
            row = self.live_orders[order_id]
            self.operations.append((venue,'CANCEL',order_id))
            assert sum(intent['cancel_attempted'] for intent in self.store.intentions()) == sum(
                action=='CANCEL' for _,action,_ in self.operations)
            if self.fill_when_cancel is not None:
                self.fill(order_id,self.fill_when_cancel)
                self.fill_when_cancel = None
            if self._open(row):
                if venue=='bitget':
                    row['orderStatus'] = 'cancelled'
                else:
                    row.update(status='cancelled',finish_as='cancelled')
            if self.lose_cancel_ack:
                self.lose_cancel_ack = False
                self.lose_lookup = True
                raise TimeoutError()
            return self._reply(venue,{})
        if tif=='gtc':
            self.calls.append((venue,wire.method,path))
            count = sum(method=='POST' for _,method,_ in self.calls)
            assert sum(row['dispatch_attempted'] for row in self.store.intentions()) == count
            order_id = str(1000+count)
            stamp = str(time.time_ns()//1_000_000)
            if venue=='bitget':
                token = data['clientOid']
                row = dict(orderId=order_id,clientOid=token,symbol='PREOPAIUSDT',category='SPOT',side=data['side'],
                           orderStatus='live',qty=data['qty'],cumExecQty='0',price=data['price'],timeInForce='gtc',
                           orderType='limit',createdTime=stamp,updatedTime=stamp)
                ack = self._reply(venue,dict(orderId=order_id,clientOid=token))
            else:
                token = data['text']
                row = dict(id=order_id,text=token,currency_pair='OPENAI_USDT',account='unified',side=data['side'],
                           status='open',finish_as='open',left=data['amount'],amount=data['amount'],filled_amount='0',
                           price=data['price'],time_in_force='gtc',type='limit',create_time_ms=stamp,update_time_ms=stamp)
                ack = self.gate_reply('success',0,201,payload=dict(id=order_id,text=token))
            self.live_orders[order_id] = row
            self.orders[order_id] = row,[],token
            self.operations.append((venue,'GTC',data))
            if self.lose_ack:
                self.lose_ack = False
                self.lose_lookup = True
                raise TimeoutError()
            return ack
        if tif in ('fok','ioc'):
            self.operations.append((venue,tif.upper(),data))
        if self.lose_lookup and (path.endswith('/order-info') or '/spot/orders/' in path):
            raise TimeoutError()
        if venue=='gate' and '/spot/orders/t-' in path:
            token = path.rsplit('/',1)[-1]
            return next(row for row,_,client_id in self.orders.values() if client_id==token)
        reply = super().respond(venue,wire)
        if path.endswith('/spot/fee'):
            reply['maker_fee'] = self.maker_rate
        if path.endswith('/account/fee-rate'):
            reply['data']['makerFeeRate'] = self.maker_rate
        if path.endswith('/account/assets'):
            for row in reply['data']['assets']:
                locked = self._locked(venue,row['coin'])
                row.update(locked=str(locked),available=str(D(row['balance'])-locked))
        if path.endswith('/spot/accounts'):
            for row in reply:
                locked = self._locked(venue,row['currency'])
                row.update(locked=str(locked),available=str(D(row['available'])-locked))
        if path.endswith('/unfilled-orders'):
            reply['data']['list'] = [row for row in self.live_orders.values() if 'orderId' in row and self._open(row)]
            if self.unknown_open:
                reply['data']['list'].append({'orderId':'9929'})
        if path.endswith('/spot/open_orders'):
            live = [row for row in self.live_orders.values() if 'id' in row and self._open(row)]
            reply = [dict(currency_pair='OPENAI_USDT',total=len(live),orders=live)]
        return reply


class BoundedHedgeTests(unittest.TestCase):
    def setUp(self):
        bands = patch('experiments.openai_arbitrage.production_run.capture_hedge_price_band',
                      side_effect=lambda _: (D('650'),D('850'),time.time_ns()//1_000_000))
        bands.start()
        self.addCleanup(bands.stop)

    def engine(self, stack, directory, world, market, *, initialize=True, limits=LIMITS):
        store = stack.enter_context(closing(DurableNativeStore(Path(directory)/'native.sqlite3',initialize=initialize)))
        world.store = store
        return stack.enter_context(closing(
            ProductionExecution(store,world.bridges(),market.read,accounts=service.IDS,limits=limits)))

    def test_thinner_gate_or_tie_buys_first_and_only_one_hedge_rests(self):
        for extra in (None,'bitget'):
            with self.subTest(extra=extra), TemporaryDirectory() as directory, ExitStack() as stack:
                world, market = RestingExchange(),DepthMarket()
                market.extra_depth_venue = extra
                engine = self.engine(stack,directory,world,market)
                engine.tick(market.read())
                self.assertEqual([(v,a,d['side']) for v,a,d in world.operations],
                                 [('gate','IOC','buy'),('bitget','GTC','sell')])
                engine.tick(market.read())
                self.assertEqual(engine.state,'HEDGE_WORKING')
                self.assertEqual(engine.exposure,D('0.1000'))
                self.assertFalse(engine.projection()['writeEnabled'])
                engine.tick(market.read())
                self.assertEqual(len(world.operations),2)

    def test_lower_unhedged_amount_sizes_the_order_and_stays_with_the_recoverable_group(self):
        with TemporaryDirectory() as directory:
            world,market = RestingExchange(),DepthMarket()
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market,limits=replace(LIMITS,max_exposure=D('18')))
                self.assertEqual(engine._entry_scope({'buyOn':['gate'],'maxLegUsdt':'100'}),((('gate','bitget'),),D('18')))
                engine.tick(market.read())
                self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC'])
                for _,_,order in world.operations:
                    notional = D(order['price'])*D(order.get('qty') or order['amount'])
                    self.assertGreater(notional,0)
                    self.assertLessEqual(notional,D('18'))
                self.assertEqual(D(engine.journal.active()['plannedHedge']['maxLegUsdt']),D('18'))
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market,initialize=False)
                engine.tick(market.read())
                self.assertEqual(D(engine.journal.active()['plannedHedge']['maxLegUsdt']),D('18'))
                self.assertEqual(len(world.operations),2)

    def test_first_leg_coverage_compares_each_order_quantity_and_includes_ten_percent_boundary(self):
        terms = SimpleNamespace(buy_price=D('750'),sell_price=D('780'),
                                buy_quantity=D('0.1000'),sell_quantity=D('0.2000'))
        books = {'gate':SimpleNamespace(asks=[('750','0.2200'),('751','5')]),
                 'bitget':SimpleNamespace(bids=[('780','0.4000'),('779','6')])}
        selection = first_leg_selection(books,'gate','bitget',terms)
        self.assertEqual(selection,dict(venue='gate',reason='GATE_TIE',coverage={'gate':'2.2','bitget':'2'}))
        books['gate'].asks[0] = ('750','0.2201')
        selection = first_leg_selection(books,'gate','bitget',terms)
        self.assertEqual(selection,dict(venue='bitget',reason='THINNER_DEPTH',coverage={'gate':'2.201','bitget':'2'}))

    def test_order_group_projects_final_selection_before_and_after_settlement_and_restart(self):
        with TemporaryDirectory() as directory:
            world, market = RestingExchange(),DepthMarket()
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market)
                final_check = engine._first_check

                def add_depth_before_wire(*args):
                    market.extra_depth_venue = 'bitget'
                    return final_check(*args)

                # The initial snapshot is tied. The final snapshot still picks
                # Gate but for a different reason, with a different multiple.
                with patch.object(engine,'_first_check',side_effect=add_depth_before_wire):
                    engine.tick(market.read())
                expected = dict(venue='gate',reason='THINNER_DEPTH',coverage={'gate':'1','bitget':'2.5'})
                self.assertEqual(engine.journal.active()['firstLegSelection'],expected)
                row, = _project_orders(engine.store,'production')[0]['groups']
                self.assertEqual(row['status'],'RECOVERY_REQUIRED')
                self.assertEqual(row['firstLegSelection'],expected)
                timing = row['hedgeTiming']
                self.assertEqual(timing['confirmation'],'SUBMIT_RESPONSE')
                self.assertGreaterEqual(timing['localFillReportToSubmitMs'],0)
                self.assertIsNone(timing['firstFillToSubmitMs'])
                self.assertEqual(timing['submitToAckMs'],timing['hedgeConfirmedAtMs']-timing['hedgeSubmitAtMs'])
                world.fill('1002',D('0.1000'))
                engine.tick(market.read())
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market,initialize=False)
                finished, = _project_orders(engine.store,'production')[0]['groups']
                self.assertEqual(finished['id'],row['id'])
                self.assertEqual(finished['status'],'PAIRED')
                self.assertEqual(finished['firstLegSelection'],expected)
                settled=finished['hedgeTiming']
                self.assertEqual(settled['localFillReportToSubmitMs'],timing['localFillReportToSubmitMs'])
                self.assertGreaterEqual(settled['firstFillToSubmitMs'],0)
                self.assertEqual(settled['firstFillToAckMs'],settled['firstFillToSubmitMs']+timing['submitToAckMs'])

    def test_lost_hedge_ack_is_projected_as_order_query_without_direct_ack_timing(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(),DepthMarket()
            world.lose_ack = True
            engine = self.engine(stack,directory,world,market)
            engine.tick(market.read())
            self.assertEqual(len(world.operations),2)
            world.lose_lookup = False
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            row, = _project_orders(engine.store,'production')[0]['groups']
            timing = row['hedgeTiming']
            self.assertEqual(timing['confirmation'],'ORDER_QUERY')
            self.assertGreaterEqual(timing['firstFillToSubmitMs'],0)
            self.assertIsNone(timing['submitToAckMs'])
            self.assertIsNone(timing['firstFillToAckMs'])

    def test_first_leg_selection_change_before_send_does_not_dispatch(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(),DepthMarket()
            engine = self.engine(stack,directory,world,market)
            final_check = engine._first_check

            def add_depth_before_wire(*args):
                market.extra_depth_venue = 'gate'
                return final_check(*args)

            with patch.object(engine,'_first_check',side_effect=add_depth_before_wire):
                engine.tick(market.read())
            self.assertEqual(world.operations,[])
            row, = _project_orders(engine.store,'production')[0]['groups']
            self.assertEqual(row['status'],'NEVER_DISPATCHED')
            self.assertNotIn('firstLegSelection',row)

    def test_bitget_first_keeps_original_gate_price_then_reprices_after_ack_window(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(),DepthMarket()
            market.extra_depth_venue = 'gate'
            engine = self.engine(stack,directory,world,market)
            respond = world.respond

            def move_gate_ask_after_entry(venue, wire):
                reply = respond(venue,wire)
                if venue=='bitget' and wire.method=='POST':
                    market.close_book = ('gate','769.0','770.0')
                return reply

            with patch.object(world,'respond',side_effect=move_gate_ask_after_entry):
                engine.tick(market.read())
            self.assertEqual([(v,a,d['side']) for v,a,d in world.operations],
                             [('bitget','IOC','sell'),('gate','GTC','buy')])
            self.assertEqual(D(world.operations[-1][2]['price']),D('750'))
            pending = engine.journal.recovery_orders()[-1]
            accepted = engine.journal.hedge_accepted_at(pending)
            with patch.object(engine,'clock',return_value=accepted+1999):
                engine.tick(market.read())
            self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC'])
            with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                engine.tick(market.read())
            self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC','CANCEL'])
            engine.tick(market.read())
            self.assertEqual(D(world.operations[-1][2]['price']),D('770'))
            world.fill('1003',D('0.1000'),D('770'))
            engine.tick(market.read())
            self.assertIsNone(engine.journal.active())
            self.assertIsNone(engine.journal.halt_reason())
            self.assertEqual(engine.last_pnl,D('1'))
            self.assertEqual(engine.exposure,D(0))
            self.assertEqual(len(world.operations),4)

    def test_partial_fill_during_cancel_reprices_only_proven_remaining_quantity(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(),DepthMarket()
            engine = self.engine(stack,directory,world,market)
            engine.tick(market.read())
            world.fill('1002',D('0.0300'))
            engine.tick(market.read())
            self.assertEqual(engine.exposure,D('0.0700'))
            self.assertEqual(engine.journal.recovery_orders()[-1].status,OrderStatus.PARTIALLY_FILLED)
            world.maker_rate = '0.01'
            market.close_book = ('bitget','770.00','781.00')
            world.fill_when_cancel = D('0.0200')
            world.lose_cancel_ack = True
            with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                engine.tick(market.read())
            self.assertEqual(engine.state,'ORDER_RECOVERY')
            self.assertEqual([a for _,a,_ in world.operations],['IOC','GTC','CANCEL'])
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertEqual(len(world.operations),3)
            world.lose_lookup = False
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertEqual([a for _,a,_ in world.operations],['IOC','GTC','CANCEL','GTC'])
            self.assertEqual(D(world.operations[-1][2]['qty']),D('0.0500'))
            self.assertLess(D(world.operations[-1][2]['price']),D(world.operations[1][2]['price']))
            world.fill('1003',D('0.0500'),D('770'))
            engine.tick(market.read())
            self.assertIsNone(engine.journal.active())
            settled, = [json.loads(val) for key,val in engine.store.load().items() if key.startswith(COMPLETED)]
            self.assertEqual(settled['outcome'],'PAIRED')
            self.assertEqual(len(settled['ids']),3)

    def test_full_fill_during_lost_cancel_ack_completes_without_a_replacement(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(), DepthMarket()
            engine = self.engine(stack, directory, world, market)
            engine.tick(market.read())
            group = engine.journal.active()['group']
            world.fill('1002', D('.03'))
            engine.tick(market.read())
            world.maker_rate = '0.01'
            market.close_book = ('bitget', '770.00', '781.00')
            world.fill_when_cancel = D('.07')
            world.lose_cancel_ack = True
            with patch.object(engine.journal, 'hedge_accepted_at', side_effect=lambda _: engine.clock() - 2000):
                engine.tick(market.read())
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertEqual(engine.journal.active()['group'], group)
            self.assertEqual([kind for _, kind, _ in world.operations], ['IOC', 'GTC', 'CANCEL'])
            world.lose_lookup = False
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertIsNone(engine.journal.active())
            self.assertEqual(engine.exposure, D(0))
            self.assertEqual(json.loads(engine.store.load()[COMPLETED + group])['outcome'], 'PAIRED')
            self.assertEqual([kind for _, kind, _ in world.operations], ['IOC', 'GTC', 'CANCEL'])

    def test_finish_cancel_with_unprojected_fill_requires_the_same_persisted_venue_order(self):
        from experiments.openai_arbitrage.paired_workflow import CONTROL
        from experiments.openai_arbitrage.production_journal import ACTIVE
        from integrations.nautilus.phase2.persistence import PersistenceError

        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(), DepthMarket()
            engine = self.engine(stack, directory, world, market)
            engine.tick(market.read())
            native = engine.journal.recovery_orders()[-1]
            world.fill('1002', D('.02'))
            report, _ = engine.clients['bitget']._order_observation(native)
            self.assertLess(native.filled_qty, report.filled_qty)
            with self.assertRaisesRegex(ProductionBlocked, 'PRODUCTION_HEDGE_CANCEL_UNVERIFIED'):
                engine.journal.record_bounded_cancel(native, report)
            version = 'c' * 32
            plan = dict(engine.journal.active(), strategyVersion=version)
            ack_key = 'openai:ack:' + str(native.client_order_id)
            ack = engine.store.load()[ack_key]
            with engine.store.transaction():
                engine.store.add(ACTIVE, canonical(plan))
                engine.store.add(CONTROL + version, canonical(dict(mode='FINISH', phase='CANCEL')))
                engine.store.add(ack_key, b'9999')
            with self.assertRaisesRegex(ProductionBlocked, 'PRODUCTION_HEDGE_CANCEL_UNVERIFIED'):
                engine.journal.record_bounded_cancel(native, report)
            self.assertFalse(any(row['cancel_attempted'] for row in engine.store.intentions()))
            engine.store.add(ack_key, ack)
            engine.journal.record_bounded_cancel(native, report)
            self.assertEqual([row['client_order_id'] for row in engine.store.intentions() if row['cancel_attempted']],
                             [str(native.client_order_id)])
            with self.assertRaisesRegex(PersistenceError, 'dispatch_already_attempted'):
                engine.journal.record_bounded_cancel(native, report)
            self.assertEqual(engine.journal.recovery_orders()[-1].filled_qty, native.filled_qty)

    def test_incident_price_uses_depth_and_respects_venue_band_and_fee_floor(self):
        from experiments.openai_arbitrage.production_hedge import hedge_price
        from experiments.openai_arbitrage.production_policy import Inventory

        book = SimpleNamespace(min_qty=D('0.0001'),min_notional=D('1'),
                               bids=[('730.00','0.0100'),('729.90','0.0100')])
        args = dict(venue='bitget',side=OrderSide.SELL,quantity=D('0.0183'),
                    cash_flow=D('-12.4843204128862023653072'),minimum_pnl=D(0),fee_rate=D('0.002'),
                    inventory=Inventory(D('1'),D('100')),remaining_notional=D('200'),book=book)
        bound = hedge_price(**args,venue_bound=D('715.67'))
        self.assertEqual(bound.minimum,D('727.29'))
        self.assertEqual(bound.limit,D('729.90'))
        self.assertTrue(bound.executable)
        bound = hedge_price(**args,venue_bound=D('731.01'))
        self.assertEqual(bound.limit,D('731.01'))
        self.assertFalse(bound.executable)
        book.bids = [('727.28','1')]
        bound = hedge_price(**args,venue_bound=D('715.67'))
        self.assertEqual(bound.limit,D('727.29'))
        self.assertFalse(bound.executable)

    def test_shortfall_threshold_allows_current_group_to_finish_and_halts_across_restarts(self):
        world,market = RestingExchange(),DepthMarket()
        with TemporaryDirectory() as directory:
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market)
                engine.store.add(PROFIT_SHORTFALL,json.dumps('4.90').encode())
                engine.tick(market.read())
                plan = engine.journal.active()
                self.assertEqual(D(plan['expectedNetProfitUsdt']),D(3))
                market.close_book = ('bitget','778.00','781.00')
                with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                    engine.tick(market.read())
                self.assertEqual([a for _,a,_ in world.operations],['IOC','GTC','CANCEL'])
                engine.tick(market.read())
                self.assertEqual(D(world.operations[-1][2]['price']),D('778'))
                self.assertEqual(engine.journal.remaining_profit_shortfall(),D('0.10'))
                world.fill('1003',D('0.1000'),D('778'))
                engine.tick(market.read())
                closed = json.loads(engine.store.load()[COMPLETED+plan['group']])
                self.assertEqual(D(closed['realizedPnlUsdt']),D('2.8'))
                self.assertEqual(D(closed['profitShortfallUsdt']),D('0.2'))
                self.assertEqual(D(closed['accumulatedProfitShortfallUsdt']),D('5.10'))
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market,initialize=False)
                engine.tick(market.read())
                self.assertEqual(engine.journal.halt_reason(),'PRODUCTION_HEDGE_SHORTFALL_LIMIT')
                self.assertFalse(engine.projection()['writeEnabled'])
                self.assertEqual(engine.journal.remaining_profit_shortfall(),D(0))
                self.assertEqual(len(world.operations),4)

    def test_partial_first_ioc_hedges_the_confirmed_net_quantity_and_scales_expectation(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            world.gate_first_partial = True
            engine = self.engine(stack,directory,world,market)
            engine.tick(market.read())
            self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC'])
            self.assertEqual(D(world.operations[-1][2]['qty']),D('0.05'))
            self.assertEqual(D(world.operations[-1][2]['price']),D('780'))
            plan = engine.journal.active()
            self.assertEqual(D(plan['firstNetQuantity']),D('0.05'))
            world.fill('1002',D('0.0500'))
            engine.tick(market.read())
            closed = json.loads(engine.store.load()[COMPLETED+plan['group']])
            self.assertEqual(D(closed['expectedNetProfitUsdt']),D('1.5'))
            self.assertEqual(D(closed['profitShortfallUsdt']),D(0))

    def test_entry_uses_the_curve_and_hedge_reprices_at_the_10_bp_floor(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            engine = self.engine(stack,directory,world,market,limits=replace(LIMITS,close_at_first_venue=True))
            market.close_book = ('bitget','750.90','754.00')
            engine.tick(market.read())
            self.assertEqual(world.operations,[])

            market.close_book = ('bitget','753.75','754.00')
            engine.tick(market.read())
            self.assertEqual(engine.journal.active()['plannedHedge']['floorBp'],'10')
            self.assertEqual(D(world.operations[-1][2]['price']),D('753.75'))
            market.close_book = ('bitget','750.74','754.00')
            with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                engine.tick(market.read())
                self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC'])
                # The first venue could close, but a hedge at the new floor takes priority.
                market.reverse = True
                market.close_book = ('bitget','750.75','754.00')
                engine.tick(market.read())
            self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC','CANCEL'])
            engine.tick(market.read())
            self.assertEqual(world.operations[-1][:2],('bitget','GTC'))
            self.assertEqual(D(world.operations[-1][2]['price']),D('750.75'))

    def test_restarted_group_can_reprice_below_ten_using_its_original_five_bp_floor(self):
        with TemporaryDirectory() as directory:
            world,market = RestingExchange(),DepthMarket()
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market)
                engine.selected_settings = dict(buyOn=['gate'],maxLegUsdt='200',totalCapitalUsdt='',
                                                quoteByVenue={'gate':'250','bitget':'285'},hedgeFloorBp='5')
                engine.tick(market.read())
                self.assertEqual([a for _,a,_ in world.operations],['IOC','GTC'])
                self.assertEqual(engine.journal.active()['plannedHedge']['floorBp'],'5')
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market,initialize=False)
                market.close_book = ('bitget','750.45','754.00')  # 6 BP after buying at 750.
                with patch.object(engine.journal,'hedge_accepted_at',return_value=engine.clock()-2000):
                    engine.tick(market.read())
                    engine.tick(market.read())
                self.assertEqual([a for _,a,_ in world.operations],['IOC','GTC','CANCEL','GTC'])
                self.assertEqual(D(world.operations[-1][2]['price']),D('750.45'))
                self.assertEqual(engine.journal.active()['plannedHedge']['floorBp'],'5')

    def test_planned_hedge_can_close_at_break_even_after_the_wait_and_verified_cancel(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            market.close_book = ('bitget','753.75','754.00')
            engine = self.engine(stack,directory,world,market,limits=replace(LIMITS,close_at_first_venue=True))
            engine.tick(market.read())
            group = engine.journal.active()['group']
            market.reverse = True
            market.close_book = ('gate','750.0','751.0')
            with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-1999):
                engine.tick(market.read())
            self.assertEqual([(v,a) for v,a,_ in world.operations],[('gate','IOC'),('bitget','GTC')])

            world.fill_when_cancel = D('0.0100')
            world.lose_cancel_ack = True
            with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                engine.tick(market.read())
            self.assertEqual(world.operations[-1][:2],('bitget','CANCEL'))
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertEqual(len(world.operations),3)
            self.assertFalse(engine.projection()['writeEnabled'])

            world.lose_lookup = False
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            venue,action,order = world.operations[-1]
            self.assertEqual((venue,action,order['side']),('gate','FOK','sell'))
            self.assertEqual(D(order['amount']),D('0.0900'))
            self.assertEqual(D(order['price']),D('750.0'))
            engine.tick(market.read())
            self.assertEqual(engine.exposure,D(0))
            closed = json.loads(engine.store.load()[COMPLETED+group])
            self.assertEqual(closed['outcome'],'FIRST_VENUE_CLOSED')
            self.assertEqual(D(closed['profitShortfallUsdt']),D('0.3375'))

    def test_empty_first_venue_close_restores_the_previous_hedge_limit(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            market.close_book = ('bitget','753.75','754.00')
            engine = self.engine(stack,directory,world,market,limits=replace(LIMITS,close_at_first_venue=True))
            engine.tick(market.read())
            market.reverse = True
            market.close_book = ('gate','750.0','751.0')
            world.gate_reject = True
            with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                engine.tick(market.read())
            engine.tick(market.read())
            self.assertEqual(world.operations[-1][:2],('gate','FOK'))
            engine.tick(market.read())
            self.assertEqual([(v,a) for v,a,_ in world.operations],
                             [('gate','IOC'),('bitget','GTC'),('bitget','CANCEL'),('gate','FOK'),('bitget','GTC')])
            self.assertEqual(D(world.operations[-1][2]['price']),D('753.75'))

    def test_repricing_does_not_cancel_a_remaining_order_below_the_new_order_minimum(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            market.close_book = ('bitget','753.75','754.00')
            engine = self.engine(stack,directory,world,market)
            engine.tick(market.read())
            world.fill('1002',D('0.0950'))
            market.close_book = ('bitget','752.85','754.00')
            with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                engine.tick(market.read())
            self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC'])
            self.assertEqual(engine.exposure,D('0.0050'))
            self.assertEqual(engine.state,'HEDGE_WORKING')

    def test_repricing_rechecks_below_floor_after_cancel_and_restores_original_price(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            market.close_book = ('bitget','753.75','754.00')
            engine = self.engine(stack,directory,world,market)
            engine.tick(market.read())
            market.close_book = ('bitget','752.85','754.00')
            with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                engine.tick(market.read())
            self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC','CANCEL'])
            market.close_book = ('bitget','750.74','754.00')
            engine.tick(market.read())
            self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC','CANCEL','GTC'])
            self.assertEqual(D(world.operations[-1][2]['price']),D('753.75'))

    def test_managed_threshold_closes_new_order_channel_and_opens_warning(self):
        parent = service.ContinuousServiceTests()
        with TemporaryDirectory() as directory:
            world,market = RestingExchange(),DepthMarket()
            with parent._authorized_runtime(directory,world,market) as (store,engine):
                parent._managed_runtime(engine)
                limits = engine.authority.operating_limits | {'hedgePolicy':DEPTH_FIRST_HEDGE}
                engine.authority.operating_limits = limits
                engine.authority.owner_grant = grant_review({'accounts':service.IDS},limits)
                engine.limits = engine.authority.limits = ApprovedLimits.parse(limits)
                engine.startup()
                engine.operator.set_preference('RUN','FIXTURE_START')
                store.add(PROFIT_SHORTFALL,json.dumps('4.90').encode())
                engine.tick(market.read())
                market.close_book = ('bitget','778.00','781.00')
                with patch.object(engine.journal,'hedge_accepted_at',side_effect=lambda _:engine.clock()-2000):
                    engine.tick(market.read())
                engine.tick(market.read())
                world.fill('1003',D('0.1000'),D('778'))
                engine.tick(market.read())
                status = engine.projection()
                self.assertFalse(status['writeEnabled'])
                self.assertEqual(status['orderChannelAlert']['reason'],'PRODUCTION_HEDGE_SHORTFALL_LIMIT')
                self.assertEqual(engine.operator.preference(),'PAUSED')
                engine.tick(market.read())
                self.assertEqual(len(world.operations),4)

    def test_unknown_order_after_restart_queries_without_duplicate(self):
        with TemporaryDirectory() as directory:
            world, market = RestingExchange(),DepthMarket()
            world.lose_ack = True
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market)
                engine.tick(market.read())
                self.assertEqual(engine.state,'ORDER_RECOVERY')
            with ExitStack() as stack:
                engine = self.engine(stack,directory,world,market,initialize=False)
                engine.tick(market.read())
                self.assertEqual(engine.state,'ORDER_RECOVERY')
                self.assertEqual(len(world.operations),2)
                world.lose_lookup = False
                engine.recovery_retry_at = 0
                engine.tick(market.read())
                self.assertEqual(engine.state,'HEDGE_WORKING')
                world.unknown_open = True
                engine.tick(market.read())
                self.assertEqual(engine.state,'ORDER_RECOVERY')
                self.assertEqual(len(world.operations),2)
                world.unknown_open = False
                world.fill('1002',D('0.1000'),D('780'))
                engine.recovery_retry_at = 0
                engine.tick(market.read())
                self.assertIsNone(engine.journal.active())
                self.assertTrue(engine.arm)

    def test_exhausted_daily_budget_blocks_first_wire(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(),DepthMarket()
            engine = self.engine(stack,directory,world,market)
            engine.startup()
            engine.store.add(COMPLETED+'old',json.dumps(
                dict(atMs=engine.clock(),realizedPnlUsdt=str(-LIMITS.max_daily_loss),outcome='PAIRED')).encode())
            engine.tick(market.read())
            self.assertEqual(world.operations,[])
            self.assertIsNone(engine.journal.active())

    def test_final_check_rereads_daily_loss_after_preparing_the_first_intent(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(), DepthMarket()
            engine = self.engine(stack, directory, world, market)
            engine.startup()
            prepare = engine.journal.prepare_first

            def prepare_then_spend_daily_budget(*args, **kwargs):
                prepare(*args, **kwargs)
                engine.store.add(COMPLETED + 'fixture-loss', json.dumps(dict(
                    atMs=engine.clock(), realizedPnlUsdt=str(-LIMITS.max_daily_loss),
                    outcome='PAIRED')).encode())

            with patch.object(engine.journal, 'prepare_first', side_effect=prepare_then_spend_daily_budget):
                engine.tick(market.read())

            self.assertEqual(world.operations, [])
            self.assertIsNone(engine.journal.active())
            self.assertEqual([row['dispatch_attempted'] for row in engine.store.intentions()], [0])
            self.assertEqual(engine.exposure, D(0))

    def test_gate_first_ioc_zero_fill_never_triggers_a_hedge(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(),DepthMarket()
            world.gate_no_fill = True
            engine = self.engine(stack,directory,world,market)
            engine.tick(market.read())
            self.assertEqual([(venue,action) for venue,action,_ in world.operations],[('gate','IOC')])
            self.assertIsNone(engine.journal.active())
            self.assertEqual(engine.exposure,D(0))

    def test_first_ack_unknown_has_no_hedge_until_original_fill_is_verified(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world, market = RestingExchange(),DepthMarket()
            world.lost_ack = world.lose_lookup = True
            engine = self.engine(stack,directory,world,market)
            engine.tick(market.read())
            self.assertEqual(engine.state,'ORDER_RECOVERY')
            self.assertEqual([action for _,action,_ in world.operations],['IOC'])
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertEqual(len(world.operations),1)
            world.lose_lookup = False
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC'])

    def test_managed_grant_keeps_new_orders_closed_until_reconciled_resume(self):
        parent = service.ContinuousServiceTests()
        with TemporaryDirectory() as directory:
            world, market = RestingExchange(),DepthMarket()
            deduct_reads = []
            respond = world.respond

            def record_deduct_reads(venue, wire):
                if venue == 'bitget' and urlsplit(wire.url).path.endswith('/account/deduct-info'):
                    deduct_reads.append(time.monotonic())
                return respond(venue, wire)

            with (parent._authorized_runtime(directory,world,market) as (_,engine),
                  patch.object(world, 'respond', side_effect=record_deduct_reads)):
                parent._managed_runtime(engine)
                engine._account_read_wait = Event().wait
                with self.assertRaisesRegex(ProductionBlocked,'PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED'):
                    engine.authority.require_bounded_hedge()
                limits = engine.authority.operating_limits | {'hedgePolicy':DEPTH_FIRST_HEDGE}
                engine.authority.operating_limits = limits
                engine.authority.owner_grant = grant_review({'accounts':service.IDS},limits)
                engine.limits = engine.authority.limits = ApprovedLimits.parse(limits)
                engine.startup()
                engine.operator.set_preference('RUN','FIXTURE_START')
                engine.tick(market.read())
                self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC'])
                self.assertFalse(engine.projection()['writeEnabled'])
                self.assertEqual(engine.projection()['unfinishedPair']['hedge']['state'],'CHECKING')
                engine.tick(market.read())
                self.assertTrue(engine.projection()['hedgeInProgress'])
                self.assertEqual(engine.state,'HEDGE_WORKING')
                group = group_alias(engine.journal.active()['group'])
                self.assertEqual(engine.operator_blocker({'action':'recover','group':group}),'PRODUCTION_HEDGE_AUTOMATIC')
                world.fill('1002',D('0.1000'),D('780'))
                engine.tick(market.read())
                self.assertFalse(engine.projection()['writeEnabled'])
                self.assertEqual(engine.last_pnl,D('3'))
                engine.tick(market.read())
                self.assertTrue(engine.projection()['writeEnabled'])
                self.assertEqual(engine.operator.preference(),'RUN')
                self.assertEqual(len(world.operations),2)
                self.assertGreater(len(deduct_reads), 2)
                self.assertTrue(all(b - a >= 1.0 for a, b in zip(deduct_reads, deduct_reads[1:])), deduct_reads)

    def start_historical_hedge(self,engine,market):
        engine.startup()
        buy,sell,terms,risk = engine._opportunities(market.read())[0]
        venue = 'bitget' if market.extra_depth_venue=='gate' else 'gate'
        side = OrderSide.BUY if venue==buy else OrderSide.SELL
        quantity,price = (terms.buy_quantity,terms.buy_price) if side==OrderSide.BUY else (terms.sell_quantity,terms.sell_price)
        group = 'c'*32
        first = _order(venue,side,quantity,price,group,production=True)
        engine.journal.prepare_first(group,first,sell_venue=sell,buy_venue=buy,limits=engine.limits,
                                     risk=risk,at_ms=engine.clock(),hedge_terms=terms,first_venue=venue)
        engine._dispatch(first,lambda:engine._first_check(buy,sell,terms,venue))
        engine._step_bounded_hedge(engine.journal.active())

    def test_external_partial_cancel_resumes_only_the_reviewed_group_after_restart(self):
        parent = service.ContinuousServiceTests()
        world, market = RestingExchange(), DepthMarket()
        with TemporaryDirectory() as directory, parent._authorized_runtime(directory,world,market) as (store,engine):
            parent._managed_runtime(engine)
            limits = engine.authority.operating_limits | {'hedgePolicy': DEPTH_FIRST_HEDGE}
            engine.authority.operating_limits = limits
            engine.authority.owner_grant = grant_review({'accounts':service.IDS}, limits)
            engine.limits = engine.authority.limits = ApprovedLimits.parse(limits)
            engine.startup()
            engine.operator.set_preference('RUN','FIXTURE_START')
            engine.tick(market.read())
            engine.tick(market.read())

            original = world.live_orders['1002']
            world.fill('1002', D('0.0400'))
            original.update(orderStatus='cancelled', updatedTime=str(int(original['updatedTime']) + 1))
            engine.tick(market.read())
            facts = engine.projection()
            review = facts['operator']['recovery']
            self.assertEqual((facts['durableHalt'], review['action']), (ENDED_HEDGE_HALT, 'REVIEW_ENDED_HEDGE'))
            self.assertEqual(facts['unfinishedPair']['hedge']['endedStatus'], 'CANCELED')
            self.assertEqual(D(facts['unfinishedPair']['hedge']['confirmedHedgeFill']), D('0.0400'))
            self.assertEqual(D(facts['exposureQuantity']), D('0.0600'))
            self.assertEqual(engine.operator.preference(), 'PAUSED')
            request = dict(action='resume-hedge', id='c'*32, group=review['group'], order=review['endedOrder'])
            self.assertEqual(engine.operator.request({k:v for k,v in request.items() if k!='order'})[0], 409)
            self.assertEqual(engine.operator.request(dict(request,order='ord-'+'c'*20))[0], 409)

            world.lose_lookup = True
            engine.tick(market.read())
            self.assertFalse(engine.operator.status()['recovery']['canResumeHedge'])
            self.assertEqual(engine.projection()['lastRequestFailure']['group'], review['group'])
            self.assertEqual(engine.operator.request(request)[0], 409)
            world.lose_lookup = False
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            check = dict(action='check-original', id='9'*32, group=review['group'])
            self.assertIsNone(engine.operator.receipt(check['id']))
            self.assertEqual(engine.operator.request(check)[0], 202)
            self.assertEqual(engine.operator.receipt(check['id'])['status'], 'CHECKING')
            self.assertEqual(engine.operator.request(dict(action='pause', id='8'*32))[0], 200)
            interrupted = engine.operator.receipt(check['id'])
            self.assertEqual((interrupted['status'], interrupted['group']), ('INTERRUPTED', review['group']))
            self.assertEqual(engine.operator.request(check)[1], interrupted)
            self.assertEqual(engine.operator.request(request)[0], 202)
            self.assertEqual(engine.operator.receipt(request['id'])['status'], 'CHECKING')
            self.assertEqual(len(world.operations), 2)

            engine.session.close()
            engine.session = None
            store.close()
            with closing(DurableNativeStore(Path(directory)/'native.sqlite3', initialize=False)) as restored:
                world.store = restored
                authority = engine.authority
                with closing(ProductionExecution(restored, world.bridges(authority), market.read,
                                                 authority=authority)) as worker:
                    worker.tick(market.read())
                    self.assertEqual(worker.operator.request(request)[1]['status'], 'DONE')
                    worker.tick(market.read())
                    self.assertEqual([op for _,op,_ in world.operations], ['IOC','GTC','GTC'])
                    replacement = world.live_orders['1003']
                    self.assertEqual(D(replacement['qty']), D('0.0600'))
                    self.assertNotEqual(replacement['clientOid'], original['clientOid'])
                    self.assertEqual(worker.operator.request(request)[1]['status'], 'DONE')
                    self.assertEqual(len(world.operations), 3)
                    world.fill('1003', D('0.0600'))
                    worker.tick(market.read())
                    worker.tick(market.read())
                    self.assertIsNone(worker.journal.active())
                    self.assertIsNone(worker.journal.halt_reason())
                    self.assertEqual(worker.operator.preference(), 'PAUSED')
                    self.assertFalse(worker.projection()['writeEnabled'])
                    receipt = worker.operator.request(request)[1]
                    self.assertEqual(receipt, worker.operator.status()['job'])
                    self.assertEqual(receipt['evidence']['outcome'], 'PAIRED')
                    self.assertIs(receipt['evidence']['pairPending'], False)
                    self.assertEqual(worker.operator.request(dict(action='pause', id='7'*32))[0], 200)
                    self.assertEqual(worker.operator.status()['job']['id'], '7'*32)
                    self.assertEqual(worker.operator.receipt(request['id']), receipt)
                    self.assertEqual(worker.operator.status()['recentGroupRequests'],
                        [dict(id=request['id'],group=review['group'],action='resume-hedge')])
                    self.assertEqual(worker.operator.request(request)[1], receipt)
                    self.assertEqual(len(world.operations), 3)

    def test_native_owner_rebuilds_each_groups_latest_request_from_older_receipts(self):
        from experiments.openai_arbitrage.production_controls import COMMAND, RECEIPT, OperatorControls, canonical
        from types import SimpleNamespace
        ga, gb = 'grp-'+'1'*20, 'grp-'+'2'*20
        with TemporaryDirectory() as folder:
            path = Path(folder)/'native.sqlite3'
            with closing(DurableNativeStore(path,initialize=True)) as store:
                # The pre-index format already stores the accepted command, its audit sequence and exact request receipt.
                for letter,group in [('a',ga),('b',gb),('c',ga)]:
                    command = dict(action='check-original',id=letter*32,group=group)
                    with store.transaction():
                        result = dict(command,status='DONE')
                        store.add(COMMAND,canonical(result))
                        store.add(RECEIPT+command['id'],canonical(dict(request=command,result=result)))
                        store.audit('production_operator_action',dict(id=command['id'],action=command['action']))
            with closing(DurableNativeStore(path,initialize=False)) as store:
                controls = OperatorControls(SimpleNamespace(store=store))
                self.assertEqual(controls.recent_group_requests(store.load(), result),
                    [dict(action='check-original',id='c'*32,group=ga),dict(action='check-original',id='b'*32,group=gb)])
                self.assertEqual(controls.receipt('a'*32)['group'],ga)
                self.assertEqual(controls.receipt('b'*32)['group'],gb)

    def test_operator_takeover_does_not_cancel_and_receipt_follows_actual_wire(self):
        parent = service.ContinuousServiceTests()
        for terminal_race in (None,'before-check','at-cancel'):
            with self.subTest(terminal_race=terminal_race), TemporaryDirectory() as directory:
                world,market = RestingExchange(),DepthMarket()
                with parent._authorized_runtime(directory,world,market) as (_,engine):
                    parent._managed_runtime(engine)
                    limits = engine.authority.operating_limits | {'hedgePolicy':DEPTH_FIRST_HEDGE}
                    engine.authority.operating_limits = limits
                    engine.authority.owner_grant = grant_review({'accounts':service.IDS},limits)
                    engine.limits = engine.authority.limits = ApprovedLimits.parse(limits)
                    engine.startup()
                    engine.operator.set_preference('RUN','FIXTURE_START')
                    engine.tick(market.read())
                    engine.tick(market.read())
                    group = group_alias(engine.journal.active()['group'])
                    take = dict(action='take-over',id='a'*32,group=group)
                    self.assertEqual(engine.operator.request(take)[0],202)
                    engine.tick(market.read())
                    engine.startup_complete = False
                    engine.operator = OperatorControls(engine)
                    engine.authority.bind_operator(engine.operator)
                    engine.tick(market.read())
                    self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC'])
                    plan = engine.operator.status()['recovery']
                    self.assertEqual(plan['controlledBy'],'USER')
                    self.assertEqual(engine.operator.preference(),'PAUSED')
                    cancel = dict(action='cancel-hedge',id='b'*32,group=group,order=plan['cancelOrder'])
                    wrong = dict(cancel,order='ord-'+'e'*20)
                    self.assertEqual(engine.operator.request(wrong)[1]['reason'],'PRODUCTION_HEDGE_CANCEL_UNVERIFIED')
                    self.assertEqual(engine.operator.request(cancel)[0],202)
                    send = engine._cancel_bounded_hedge
                    engine.arm,engine.startup_complete,engine.hedge_progress = False,False,None
                    engine.operator = OperatorControls(engine)
                    engine.authority.bind_operator(engine.operator)
                    if terminal_race == 'before-check':
                        original = engine.journal.recovery_orders()[-1]
                        world.fill('1002',original.leaves_qty.as_decimal(),original.price.as_decimal())

                    def race(order):
                        if terminal_race == 'at-cancel':
                            world.fill('1002',order.leaves_qty.as_decimal(),order.price.as_decimal())
                        return send(order)

                    with patch.object(engine,'_cancel_bounded_hedge',side_effect=race):
                        engine.tick(market.read())
                    receipt = engine.operator.request(cancel)[1]
                    if terminal_race:
                        self.assertEqual(receipt['evidence'],dict(status='ORIGINAL_CHANGED',order=cancel['order'],
                                                                 pairPending=False))
                        self.assertEqual(len(world.operations),2)
                    else:
                        self.assertEqual(receipt['evidence']['status'],'CANCEL_REQUESTED')
                        self.assertNotIn('cancelOrder',engine.operator.status()['recovery'])
                        self.assertEqual(engine.operator.request(dict(cancel,id='c'*32))[1]['reason'],
                                         'PRODUCTION_HEDGE_CANCEL_UNVERIFIED')
                        self.assertEqual([action for _,action,_ in world.operations],['IOC','GTC','CANCEL'])

    def test_first_venue_close_waits_for_cancel_and_only_closes_verified_residual(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            market.extra_depth_venue = 'gate'
            engine = self.engine(stack,directory,world,market,limits=replace(LIMITS,close_at_first_venue=True))
            self.start_historical_hedge(engine,market)
            self.assertEqual([(v,a) for v,a,_ in world.operations],[('bitget','FOK'),('gate','GTC')])
            group = engine.journal.active()['group']
            market.close_book = ('bitget','739.00','740.00')
            world.fill_when_cancel = D('0.0400')
            world.lose_cancel_ack = True
            engine.tick(market.read())
            self.assertEqual([(v,a) for v,a,_ in world.operations][-1],('gate','CANCEL'))
            self.assertFalse(engine.projection()['writeEnabled'])
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertEqual(len(world.operations),3)
            world.lose_lookup = False
            engine.recovery_retry_at = 0
            engine.tick(market.read())
            self.assertEqual([(v,a) for v,a,_ in world.operations][-1],('bitget','FOK'))
            self.assertEqual(D(world.operations[-1][2]['qty']),D('0.0600'))
            engine.tick(market.read())
            self.assertEqual(engine.exposure,D(0))
            self.assertGreaterEqual(engine.last_pnl,D(0))
            closure = json.loads(engine.store.load()[COMPLETED+group])
            self.assertEqual(closure['outcome'],'FIRST_VENUE_CLOSED')
            self.assertEqual(len(closure['firstVenueCloseIds']),1)

    def test_gate_first_close_uses_fee_adjusted_sell_price(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            world.maker_rate = '0.01'
            engine = self.engine(stack,directory,world,market,limits=replace(LIMITS,close_at_first_venue=True))
            self.start_historical_hedge(engine,market)
            self.assertEqual([(v,a) for v,a,_ in world.operations],[('gate','FOK'),('bitget','GTC')])
            market.close_book = ('gate','755.0','756.0')
            engine.tick(market.read())
            self.assertEqual(len(world.operations),2)
            market.close_book = ('gate','760.0','761.0')
            engine.tick(market.read())
            self.assertEqual([(v,a) for v,a,_ in world.operations][-1],('bitget','CANCEL'))
            engine.tick(market.read())
            v,action,order = world.operations[-1]
            self.assertEqual((v,action,order['side']),('gate','FOK','sell'))
            self.assertGreaterEqual(D(order['price'])*D('0.99'),D('750'))
            engine.tick(market.read())
            self.assertEqual(engine.exposure,D(0))
            self.assertGreaterEqual(engine.last_pnl,D(0))

    def test_lost_first_venue_price_restores_the_hedge_at_the_verified_residual(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            world,market = RestingExchange(),DepthMarket()
            market.extra_depth_venue = 'gate'
            engine = self.engine(stack,directory,world,market,limits=replace(LIMITS,close_at_first_venue=True))
            self.start_historical_hedge(engine,market)
            world.fill_when_cancel = D('0.0400')
            market.close_book = ('bitget','739.00','740.00')
            engine.tick(market.read())
            self.assertEqual([(v,a) for v,a,_ in world.operations],
                             [('bitget','FOK'),('gate','GTC'),('gate','CANCEL')])
            market.close_book = ('bitget','810.00','811.00')
            engine.tick(market.read())
            v,action,order = world.operations[-1]
            self.assertEqual((v,action,order['side']),('gate','GTC','buy'))
            self.assertEqual(D(order['amount']),D('0.0600'))
            self.assertFalse(engine.projection()['writeEnabled'])

    def test_legacy_gate_hedge_rests_at_original_limit_and_resumes_after_full_fill(self):
        from types import SimpleNamespace

        parent = service.ContinuousServiceTests()
        with TemporaryDirectory() as directory:
            world,market = RestingExchange(),DepthMarket()
            with parent._authorized_runtime(directory,world,market) as (store,engine):
                engine.startup()
                group = 'f'*32
                quantity,sell,limit = D('0.0234'),D('736.73'),D('732.4')
                first = _order('bitget',OrderSide.SELL,quantity,sell,group,production=True)
                original = _order('gate',OrderSide.BUY,quantity,limit,group,production=True)
                risk = dict(buy_venue='gate',buy_notional=quantity*limit,sell_notional=quantity*sell,
                    quote_needed=quantity*limit,allocated_capital=D(600),current_exposure=D(0),
                    resulting_exposure=quantity*sell,projected_loss=D(0),realized_daily_loss=D(0))
                engine.journal.prepare_first(group,first,sell_venue='bitget',buy_venue='gate',limits=service.LIMITS,
                    risk=risk,at_ms=engine.clock(),hedge_terms=SimpleNamespace(buy_quantity=quantity,buy_price=limit))
                engine._dispatch(first,engine.clock)
                engine._recover()
                engine.journal.prepare_hedge(original,canonical_first_fill=quantity)
                parent._managed_runtime(engine)
                engine.freeze(HEDGE_TERMS_HALT)
                store.add(HEDGE_TERMS_FAILURE,canonical(dict(group=group_alias(group),venue='gate',checks=['DEPTH_INSUFFICIENT'])))
                limits = engine.authority.operating_limits | {'hedgePolicy':DEPTH_FIRST_HEDGE}
                engine.authority.operating_limits = limits
                engine.authority.owner_grant = grant_review({'accounts':service.IDS},limits)
                engine.limits = engine.authority.limits = ApprovedLimits.parse(limits)
                alias = group_alias(group)
                plan = engine.operator.status()['recovery']
                self.assertTrue(plan['canCheckOriginal'])
                self.assertTrue(plan['canResumeHedge'])
                self.assertEqual(engine.operator.request(dict(action='continue', id='e'*32))[1]['reason'],
                                 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
                self.assertEqual(engine.operator.request(dict(action='resume-hedge', id='e'*32, group=group_alias('a'*32)))[1]['reason'],
                                 'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
                check = dict(action='check-original', id='c'*32, group=alias)
                resume = dict(action='resume-hedge', id='e'*32, group=alias)
                with patch.object(engine.authority, 'owner_grant', None):
                    self.assertEqual(engine.operator.request(resume)[1]['reason'],
                                     'PRODUCTION_MANAGED_GRANT_UNVERIFIED')
                    self.assertEqual(engine.operator.request(check)[0], 202)
                    engine.tick(market.read())
                    receipt = engine.operator.request(check)[1]
                self.assertEqual(receipt['evidence'], dict(status='ORIGINAL_CHECKED', pairPending=True,
                                                          openOrders=0, exposureQuantity='-0.0234'))
                self.assertEqual(engine.operator.preference(), 'PAUSED')
                self.assertEqual([(venue, kind) for venue, kind, _ in world.operations], [('bitget', 'FOK')])

                self.assertEqual(engine.operator.request(resume)[0], 202)
                engine.tick(market.read())
                self.assertEqual(engine.journal.active()['legacyGateLimit'],'732.4')
                self.assertFalse(engine.projection()['writeEnabled'])
                world.lose_ack = True
                engine.tick(market.read())
                self.assertEqual([(v,tif) for v,tif,_ in world.operations],[('bitget','FOK'),('gate','GTC')])
                self.assertEqual(D(world.operations[-1][2]['price']),limit)
                self.assertEqual(D(world.operations[-1][2]['amount']),quantity)
                self.assertFalse(engine.projection()['writeEnabled'])
                world.lose_lookup = False
                engine.startup_complete = False
                engine.recovery_retry_at = 0
                engine.operator = OperatorControls(engine)
                engine.authority.bind_operator(engine.operator)
                engine.tick(market.read())
                self.assertEqual(engine.projection()['unfinishedPair']['hedge']['state'],'WORKING')
                world.fill('1002',D('0.0100'),limit)
                engine.tick(market.read())
                self.assertEqual(engine.exposure,D('-0.0134'))
                self.assertFalse(engine.projection()['writeEnabled'])
                world.fill('1002',D('0.0134'),limit)
                engine.tick(market.read())
                engine.tick(market.read())
                self.assertIsNone(engine.journal.active())
                self.assertEqual(engine.exposure,D(0))
                self.assertTrue(engine.projection()['writeEnabled'])
                self.assertEqual(len(world.operations),2)
                self.assertEqual(json.loads(store.load()[COMPLETED+group])['outcome'],'PAIRED')
                old = next(row for row in store.intentions() if row['client_order_id']==str(original.client_order_id))
                self.assertEqual(old['dispatch_attempted'],0)
