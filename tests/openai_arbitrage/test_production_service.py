"""Acceptance scenarios through the same continuous tick and final signed wire boundary."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderFilled

from experiments.openai_arbitrage.gate_book import BookUnavailable, GateView
from experiments.openai_arbitrage.gate_feed import GateFeed
from experiments.openai_arbitrage.curl_diagnostics import CurlDiagnostics
from experiments.openai_arbitrage.mac_readonly import _load_pinned_sources
from experiments.openai_arbitrage.once_run import FEE_COMPONENTS_KEY, _order
from experiments.openai_arbitrage.production_alerts import WriteAlert
from experiments.openai_arbitrage.production_authority import ProductionAuthority
from experiments.openai_arbitrage.production_dashboard import DashboardLedger, _equity
from experiments.openai_arbitrage.production_funnel import OpportunityFunnel
from experiments.openai_arbitrage.production_journal import (ACCOUNT_LEDGER_HALT, BITGET_MANUAL_QUOTE_DELTA, COMPLETED,
                                                            HEDGE_TERMS_HALT)
from experiments.openai_arbitrage.production_risk import ApprovedLimits, ProductionBlocked, RealizedLossPolicy
from experiments.openai_arbitrage.production_run import (ACCOUNT_LEASE_MS, MAX_SNAPSHOT_SKEW_MS, NATIVE_FILL_HALT,
                                                        RETRY_MAX_MS, MarketPause, ProductionExecution)
from experiments.openai_arbitrage.venue_execution import (CaptureWire, ExecutionBlocked, Route,
                                                          SignedSpotBridge, VenueRequestUnconfirmed)
from integrations.nautilus.phase2.persistence import DurableNativeStore
from test_production_policy import snapshot
from test_venue_execution import CREDENTIALS, HTTP404, fake_exchange


D = Decimal
IDS = {'bitget':'12345','gate':'67890'}
LIMITS = ApprovedLimits.parse(dict(quoteByVenue={'bitget':'300','gate':'300'},totalCapitalUsdt='1000',
                                   maxExposureUsdt='180',maxDailyLossUsdt='20',maxRoundLossUsdt='5'))


class CapturedMarkets:
    def __init__(self):
        self.book = GateFeed()
        self.book.view = lambda:self.current
        self.book.verify = lambda view:None
        self.live = True
        self.reverse = False
        self.low_edge = None

    def read(self):
        now = time.time_ns()//1_000_000
        mono = time.monotonic()
        result = snapshot(fresh=self.live)
        markets = result['markets']
        for row in markets.values():
            row.update(source_at_ms=now,observed_at_ms=now,received_at_ms=now,response_generated_at_ms=now)
        markets['bitget'].update(bids=[['780.00','0.1000']],asks=[['781.00','0.1000']])
        markets['gate'].update(bids=[['749.0','0.1000']],asks=[['750.0','0.1000']])
        if self.reverse:
            markets['bitget'].update(bids=[['749.00','0.1000']],asks=[['750.00','0.1000']])
            markets['gate'].update(bids=[['780.0','0.1000']],asks=[['781.0','0.1000']])
        if self.low_edge is not None:
            if self.reverse:
                markets['bitget'].update(bids=[['799.00','0.0200']],asks=[['800.00','0.0200']])
                markets['gate'].update(bids=[[self.low_edge,'0.0200']],asks=[['806.0','0.0200']])
            else:
                markets['bitget'].update(bids=[[self.low_edge,'0.0200']],asks=[['806.00','0.0200']])
                markets['gate'].update(bids=[['799.0','0.0200']],asks=[['800.0','0.0200']])
        self.current = GateView(1,1,now,now,now,now,mono,mono,tuple(map(tuple,markets['gate']['bids'])),
                                tuple(map(tuple,markets['gate']['asks'])))
        result.update(received_at_ms=now,gate_view=self.current,gate_feed=self.book)
        return result


@dataclass
class FixtureGateReply:
    outcome: str
    curl_exit: int
    http_status: int
    label: str | None = None
    trace_id: str | None = None
    payload: dict | None = None

    def evidence(self):
        return dict(outcome=self.outcome,curl_exit=self.curl_exit,http_status=self.http_status,
                    exchange_label=self.label,trace_id=self.trace_id)


class FixtureTransportError(RuntimeError):
    retryable = True


class CapturedExchange:
    def __init__(self, *, gate_no_fill=False, lost_ack=False, first_partial=False, first_fee='0', gate_fee='0',
                 gate_reject=False, platform_fee=False, second_partial=False):
        self.gate_no_fill,self.lost_ack,self.first_partial = gate_no_fill,lost_ack,first_partial
        self.first_fee = D(first_fee)
        self.gate_fee = D(gate_fee)
        self.gate_reject,self.platform_fee = gate_reject,platform_fee
        self.second_partial = second_partial
        self.balances = {'bitget':{'PREOPAI':D('0.3'),'USDT':D(300),'BGB':D(20)},
                         'gate':{'OPENAI':D('0.05'),'USDT':D(300),'GT':D(20)}}
        self.orders = {}
        self.calls = []
        self.store = None

    def bridges(self, authority=None):
        root = os.environ.get('OPENAI_CAPTURE_PINNED_SOURCE')
        source = Path(root) if root else None
        exchange = _load_pinned_sources(source,owner=source.stat().st_uid)[0] if source else fake_exchange()
        if not root:
            exchange.GateOrderReply = FixtureGateReply
            exchange.ExchangeTransportError = FixtureTransportError
        self.gate_reply = exchange.GateOrderReply
        if authority is not None:
            def transport(method,url,*,body=None,**options):
                return self.respond('bitget' if urlsplit(url).hostname=='api.bitget.com' else 'gate',
                                    SimpleNamespace(method=method,url=url,body=body))
            exchange._curl_json_once = transport
        bridges = {}
        for venue in IDS:
            capture = CaptureWire([])
            capture.exchange = lambda wire,venue=venue:self.respond(venue,wire)
            credentials = {k:v for k,v in CREDENTIALS.items() if venue=='bitget' or k!='passphrase'}
            bridges[venue] = SignedSpotBridge(venue,exchange,credentials,authority=authority,
                                              capture=capture if authority is None else None,production=True)
        return bridges

    def respond(self,venue,wire):
        url = urlsplit(wire.url)
        query = {k:v[0] for k,v in parse_qs(url.query).items()}
        route = url.path
        self.calls.append((venue,wire.method,route))
        if route.endswith('/account/main_keys'):
            return [dict(key=CREDENTIALS['api_key'],user_id=IDS['gate'],state=1,
                         perms=[dict(name='spot',read_only=False)],currency_pairs=['OPENAI_USDT'],
                         ip_whitelist=['8.8.8.8'])]
        if wire.method=='POST':
            data = json.loads(wire.body)
            count = sum(method=='POST' for _,method,_ in self.calls)
            if sum(row['dispatch_attempted'] for row in self.store.intentions())!=count:
                raise AssertionError('transport preceded durable intent')
            if venue=='gate' and self.gate_reject:
                return self.gate_reply('rejected',0,400,'FOK_NOT_FILL','fixture-trace-123')
            number = str(1000+count)
            quote = self.balances[venue]
            base = 'PREOPAI' if venue=='bitget' else 'OPENAI'
            token = data['clientOid'] if venue=='bitget' else data['text']
            qty = D(data['qty'] if venue=='bitget' else data['amount'])
            price = D(data['price'])
            partial = (venue=='bitget' and self.first_partial or count==2 and self.second_partial
                       or venue=='gate' and count==1 and data['time_in_force']=='ioc'
                       and getattr(self,'gate_first_partial',False))
            done = D(0) if venue=='gate' and self.gate_no_fill else (qty/2 if partial else qty)
            fee = (self.first_fee if venue=='bitget' else self.gate_fee) if done else D(0)
            side = data['side']
            direction = 1 if side=='buy' else -1
            quote[base] += direction*done
            fee_currency = 'GT' if venue=='gate' and self.platform_fee else 'USDT'
            quote['USDT'] -= direction*done*price
            quote[fee_currency] -= fee
            stamp = str(time.time_ns()//1_000_000)
            if venue=='bitget':
                order = dict(orderId=number,clientOid=token,symbol='PREOPAIUSDT',category='SPOT',side=side,
                            orderStatus='filled' if qty==done else 'cancelled',qty=str(qty),cumExecQty=str(done),
                            price=str(price),timeInForce=data['timeInForce'],orderType='limit',createdTime=stamp,updatedTime=stamp)
                fill = dict(orderId=number,execId='9'+number,category='SPOT',symbol='PREOPAIUSDT',side=side,
                            execQty=str(done),execPrice=str(price),tradeScope='taker',createdTime=stamp,
                            feeDetail=[{'feeCoin':'USDT','fee':str(fee)}])
                ack = {'orderId':number,'clientOid':token}
            else:
                order = dict(id=number,text=token,currency_pair='OPENAI_USDT',account='unified',side=side,
                             status='closed',finish_as='filled' if done==qty else data['time_in_force'],left=str(qty-done),
                             amount=str(qty),filled_amount=str(done),price=str(price),time_in_force=data['time_in_force'],
                             type='limit',create_time_ms=stamp,update_time_ms=stamp)
                fill = dict(order_id=number,id='9'+number,currency_pair='OPENAI_USDT',side=side,amount=str(done),
                            price=str(price),role='taker',fee=str(fee),fee_currency=fee_currency,create_time_ms=stamp)
                ack = {'id':number,'text':token}
            self.orders[number] = (order,[fill] if done else [],token)
            if self.lost_ack and count==1:
                raise TimeoutError()
            return self._reply(venue,ack) if venue=='bitget' else self.gate_reply('success',0,201,payload=ack)
        if route.endswith('/account/info'):
            return self._reply(venue,dict(userId=IDS[venue],permissions=['uta_mgt','uta_trade'],permType='read_and_write'))
        if route.endswith('/account/deduct-info'):
            return self._reply(venue,{'deduct':'off'})
        if route.endswith('/account/fee-rate'):
            return self._reply(venue,{'takerFeeRate':'0'})
        if route.endswith('/spot/fee'):
            return dict(user_id=IDS[venue],currency_pair='OPENAI_USDT',taker_fee='0',gt_discount=self.platform_fee,
                        debit_fee=1 if self.platform_fee else 0)
        if route.endswith('/account/assets'):
            return self._reply(venue,dict(unrealisedPnl='0',usdtUnrealisedPnl='0',btcUnrealizedPnl='0',
                      assets=[dict(coin=k,balance=str(v),available=str(v),locked='0',debt='0')
                              for k,v in self.balances[venue].items()]))
        if route.endswith('/spot/accounts'):
            return [dict(currency=query['currency'],available=str(self.balances[venue][query['currency']]),locked='0')]
        if route.endswith('/unfilled-orders') or route.endswith('/spot/open_orders'):
            return self._reply(venue,{'list':[],'cursor':''} if venue=='bitget' else [])
        if route.endswith('/order-info'):
            token = query.get('clientOid')
            order = self.orders.get(query.get('orderId')) or next((v for v in self.orders.values() if v[2]==token),None)
            return self._reply(venue,order[0])
        if '/spot/orders/' in route:
            order = self.orders.get(route.rsplit('/',1)[1])
            if order is None:
                raise HTTP404()
            return order[0]
        if route.endswith('/fills') or route.endswith('/spot/my_trades'):
            values = self.orders[query.get('orderId',query.get('order_id'))][1]
            return self._reply(venue,dict(list=values,cursor='') if venue=='bitget' else values)
        raise AssertionError(route)

    @staticmethod
    def _reply(venue,value):
        return {'code':'00000','data':value} if venue=='bitget' else value

    def count_writes(self):
        return sum(method=='POST' for _,method,_ in self.calls)


class GateNewestFirstExchange(CapturedExchange):
    def respond(self, venue, wire):
        response = super().respond(venue,wire)
        if venue=='gate' and wire.method=='POST':
            order, fills, token = self.orders['1002']
            fill, = fills
            at_ms = int(fill['create_time_ms'])
            qty, fee = D(fill['amount']), D(fill['fee'])
            recent = dict(fill,amount=str(qty*D('0.37')),fee=str(fee*D('0.37')))
            earlier = dict(fill,id='81002',amount=str(qty*D('0.63')),fee=str(fee*D('0.63')),
                           create_time_ms=str(at_ms-1))
            self.orders['1002'] = order,[recent,earlier],token
        return response


class ContinuousServiceTests(unittest.TestCase):
    def test_today_realized_pnl_rolls_at_beijing_midnight(self):
        midnight = int(datetime.fromisoformat('2026-11-15T00:00:00+08:00').timestamp() * 1000)
        utc_midnight = midnight + 8 * 3_600_000
        next_midnight = midnight + 24 * 3_600_000
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                engine.startup()
                settlements = (
                    (midnight-1,'-1.25','-1.25','1.25'),
                    (midnight,'-2.50','-2.50','3.75'),
                    (utc_midnight-1,'3','0.50','3.75'),
                    (utc_midnight,'4','4.50','0'),
                    (next_midnight,'0.75','0.75','0'),
                )
                total = D(0)
                for number,(now,pnl,today,risk_loss) in enumerate(settlements):
                    with self.subTest(now=now):
                        store.add(COMPLETED+str(number),json.dumps(dict(atMs=now,realizedPnlUsdt=pnl)).encode())
                        engine.account_at = now
                        with patch.object(engine,'clock',return_value=now):
                            snapshot = engine.projection()
                        total += D(pnl)
                        self.assertEqual(snapshot['todayPnlTimezone'],'UTC+08:00')
                        self.assertEqual(D(snapshot['todayPnlUsdt']),D(today))
                        self.assertEqual(D(snapshot['realizedPnlUsdt']),total)
                        self.assertEqual(engine.journal.daily_losses(now),D(risk_loss))

    def _runtime(self,path,world,markets,*,initialize):
        store = DurableNativeStore(path,initialize=initialize)
        world.store = store
        engine = ProductionExecution(store,world.bridges(),markets.read,accounts=IDS,limits=LIMITS)
        return store,engine

    def _managed_runtime(self,engine):
        from experiments.openai_arbitrage.production_controls import OperatorControls, grant_review

        authority = engine.authority
        authority.preflight,authority.claimed,authority.restart_read_only = True,False,False
        authority.managed = True
        authority.operating_limits = dict(quoteByVenue={'bitget':'300','gate':'300'},totalCapitalUsdt='1000',
                                          maxExposureUsdt='180',maxDailyLossUsdt='20',maxRoundLossUsdt='5')
        authority.owner_grant = grant_review(dict(accounts=IDS),authority.operating_limits)
        authority.check_managed_build = lambda **kw: None
        engine.operator = OperatorControls(engine)
        authority.bind_operator(engine.operator)
        engine.read_only,engine.arm = True,False

    def test_dashboard_pause_survives_restart_and_network_recovery_uses_existing_grant(self):
        from experiments.openai_arbitrage.production_controls import OperatorControls

        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                engine.startup()
                self._managed_runtime(engine)
                with patch.object(engine,'_trade') as trade:
                    run = dict(id='a'*32,action='continue')
                    self.assertEqual(engine.operator.request(run)[0],202)
                    engine.tick(market.read())
                    with patch.object(store,'verify_integrity',wraps=store.verify_integrity) as verify:
                        self.assertTrue(engine.projection()['writeEnabled'])
                    verify.assert_called_once()
                    trade.assert_not_called()
                    market.live = False
                    engine.tick(market.read())
                    self.assertEqual(engine.operator.preference(),'RUN')
                    self.assertFalse(engine.projection()['writeEnabled'])
                    market.live = True
                    engine.arm, engine.startup_complete = False,False
                    engine.operator = OperatorControls(engine)
                    engine.authority.bind_operator(engine.operator)
                    engine.tick(market.read())
                    self.assertTrue(engine.projection()['writeEnabled'])
                    self.assertEqual(engine.operator.request(dict(id='b'*32,action='pause'))[0],200)
                    engine.arm, engine.startup_complete = False,False
                    engine.operator = OperatorControls(engine)
                    engine.authority.bind_operator(engine.operator)
                    trade.reset_mock()
                    engine.tick(market.read())
                    self.assertEqual(engine.operator.preference(),'PAUSED')
                    self.assertFalse(engine.projection()['writeEnabled'])
                    trade.assert_not_called()

    def test_old_pending_continue_cannot_arm_a_now_idle_strategy(self):
        with TemporaryDirectory() as directory:
            world, market = CapturedExchange(), CapturedMarkets()
            with self._authorized_runtime(directory, world, market) as (store, engine):
                engine.startup()
                self._managed_runtime(engine)
                request = dict(action='continue', id='a'*32)
                with store.transaction():
                    engine.operator._record(dict(request, status='CHECKING', reason=None,
                                                 createdAtMs=engine.clock(), nextAtMs=engine.clock()))
                engine.tick(market.read())
                status, receipt = engine.operator.request(request)
                self.assertEqual((status, receipt['status'], receipt['reason']),
                                 (200, 'BLOCKED', 'PRODUCTION_START_REQUEST_REVIEW_CHANGED'))
                self.assertEqual(engine.operator.preference(), 'PAUSED')
                self.assertFalse(engine.projection()['writeEnabled'])
                self.assertEqual(world.count_writes(), 0)

    def test_scoped_reads_report_exact_key_evidence_without_a_test_order(self):
        from experiments.openai_arbitrage.once_authority import OnceBlocked
        from experiments.openai_arbitrage.venue_execution import GatePermissionUnavailable

        world, market = CapturedExchange(), CapturedMarkets()
        with TemporaryDirectory() as directory, self._authorized_runtime(directory,world,market) as (_,engine):
            engine.startup()
            evidence = engine.projection()['keyScopeChecks']['venues']
            self.assertEqual({venue:result['state'] for venue,result in evidence.items()},
                             dict(bitget='VERIFIED',gate='VERIFIED'))
            self.assertTrue(all(type(result['checkedAtMs']) is int for result in evidence.values()))
            response = world.respond
            def read_only(venue,wire):
                data = response(venue,wire)
                if urlsplit(wire.url).path.endswith('/v3/account/info'):
                    data = dict(data,data=dict(data['data'],permType='read-only'))
                return data
            with patch.object(world,'respond',side_effect=read_only), self.assertRaisesRegex(OnceBlocked,'READ_ONLY'):
                engine._accounts()
            self.assertEqual(engine.projection()['keyScopeChecks']['venues']['bitget']['state'],'READ_ONLY')
            rejected = RuntimeError('private-response')
            rejected.status = 403
            with patch.object(engine.bridges['gate'],'verify_gate_trade_key',
                              side_effect=GatePermissionUnavailable(rejected)), self.assertRaises(GatePermissionUnavailable):
                engine._verify_gate()
            facts = engine.projection()
            self.assertEqual(facts['keyScopeChecks']['venues']['gate']['state'],'LOOKUP_DENIED')
            self.assertEqual(facts['keyScopeChecks']['venues']['gate']['httpStatus'],403)
            self.assertNotIn('private-response',str(facts['keyScopeChecks']))
            self.assertEqual(facts['accounts']['gate'],'已核对')
            self.assertEqual(world.count_writes(),0)

    def test_saved_strategy_caps_entry_and_its_trial_stops_after_one_group(self):
        from experiments.openai_arbitrage.production_controls import OperatorControls, strategy_scope

        world,market = CapturedExchange(),CapturedMarkets()
        settings = dict(buyOn=['gate'], quoteByVenue={'bitget':'285','gate':'250'},
                        totalCapitalUsdt='1000', maxLegUsdt='18')
        version = 'a'*32
        save = dict(action='configure-strategy',id=version,version=None,settings=settings)
        with TemporaryDirectory() as directory, self._authorized_runtime(directory,world,market) as (store,engine):
            self._managed_runtime(engine)
            engine.startup()
            bad = dict(save,id='b'*32,settings=dict(settings,maxLegUsdt='999'))
            self.assertEqual(engine.operator.request(bad)[0],202)
            engine.tick(market.read())
            self.assertEqual(engine.operator.request(bad)[1]['reason'],'PRODUCTION_STRATEGY_SETTINGS_OUTSIDE_SCOPE')
            self.assertIsNone(engine.operator.configured())
            self.assertEqual(engine.operator.request(save)[0],202)
            engine.tick(market.read())
            self.assertEqual(engine.operator.configured(),dict(version=version,settings=settings,
                                                              scope=strategy_scope(engine.authority.grant)))
            self.assertEqual(world.count_writes(),0)
            self.assertEqual(engine.operator.request(dict(id='c'*32,action='continue'))[1]['reason'],
                             'PRODUCTION_STRATEGY_SETTINGS_CHANGED')
            trial = dict(action='test-strategy',id='d'*32,strategyVersion=version,previousJob=version)
            self.assertEqual(engine.operator.request(trial)[0],202)
            with patch.object(engine,'_transition',side_effect=OSError('synthetic projection failure')):
                engine.tick(market.read())
            self.assertEqual(engine.operator.request(trial)[1]['status'],'DONE')
            self.assertEqual(engine.operator.test_run()['status'],'WAITING')
            self.assertEqual(world.count_writes(),0)
            snapshot = market.read()
            buy, _, terms, _ = engine._opportunities(snapshot)[0]
            self.assertEqual(buy,'gate')
            rows = engine.observed_opportunities(snapshot)
            self.assertEqual([row['buy_venue'] for row in rows], ['gate'])
            self.assertEqual(D(rows[0]['canonicalQuantity']), terms.canonical_quantity)
            self.assertEqual(D(rows[0]['inventoryThresholdBp']), terms.inventory_threshold_bp)
            market.reverse = True
            self.assertEqual(engine._opportunities(market.read()),[])
            market.reverse = False
            engine.tick(market.read())
            current = engine.operator.test_run()
            self.assertEqual(current['status'],'PROCESSING')
            self.assertEqual(world.count_writes(),2)
            result = json.loads(store.load()[COMPLETED+current['group']])
            for order in store.load_orders().values():
                self.assertLessEqual(order.quantity.as_decimal()*order.price.as_decimal(),D('18'))
            self.assertEqual(result['outcome'],'PAIRED')
            new = dict(trial,id='e'*32,previousJob=trial['id'])
            self.assertEqual(engine.operator.request(new)[1]['reason'],'PRODUCTION_STRATEGY_TEST_PENDING')
            engine.arm,engine.startup_complete = False,False
            engine.operator = OperatorControls(engine)
            engine.authority.bind_operator(engine.operator)
            for _ in range(3):
                engine.tick(market.read())
            self.assertEqual(engine.operator.test_run(),dict(current,status='DONE',outcome='PAIRED'))
            self.assertEqual(engine.operator.preference(),'PAUSED')
            self.assertEqual(world.count_writes(),2)

    def test_start_job_that_expired_before_running_keeps_strategy_paused(self):
        from experiments.openai_arbitrage.production_controls import RECOVERY_RETRY_MS

        world,market = CapturedExchange(),CapturedMarkets()
        with TemporaryDirectory() as directory, self._authorized_runtime(directory,world,market) as (_,engine):
            self._managed_runtime(engine)
            engine.startup()
            start = dict(action='continue',id='a'*32)
            self.assertEqual(engine.operator.request(start)[0],202)
            with patch.object(engine,'clock',return_value=engine.clock()+RECOVERY_RETRY_MS):
                engine.tick(market.read())
            self.assertEqual(engine.operator.request(start)[1]['reason'],'PRODUCTION_START_REQUEST_EXPIRED')
            self.assertEqual(engine.operator.preference(),'PAUSED')
            self.assertEqual(world.count_writes(),0)

    def test_managed_idle_market_tick_checks_controls_with_one_ledger_snapshot(self):
        world, market = CapturedExchange(), CapturedMarkets()
        market.low_edge = '800.01'
        with TemporaryDirectory() as directory, self._authorized_runtime(directory,world,market) as (store,engine):
            self._managed_runtime(engine)
            engine.startup()
            engine.operator.set_preference('RUN', 'FIXTURE')
            engine.tick(market.read())
            self.assertTrue(engine.projection()['writeEnabled'])

            with patch.object(store, 'verify_integrity', wraps=store.verify_integrity) as verify:
                engine.tick(market.read())

            # The scheduler checks for a due job, then reads the open-trading controls together.
            self.assertEqual(verify.call_count, 2)
            self.assertTrue(engine.projection()['writeEnabled'])
            self.assertEqual(world.count_writes(), 0)

    def test_managed_fee_valuation_resumes_after_reconciliation_and_two_fresh_observations(self):
        world, market = CapturedExchange(platform_fee=True,gate_fee='0.001'), CapturedMarkets()
        with TemporaryDirectory() as directory, self._authorized_runtime(directory,world,market) as (store,engine):
            engine.startup()
            self._managed_runtime(engine)
            engine.operator.set_preference('RUN','DASHBOARD_CONTINUE')
            engine.arm = True
            with patch('experiments.openai_arbitrage.production_run.capture_fee_mark',
                       side_effect=ValueError('FEE_MARK_EXPIRED')):
                engine.tick(market.read())
            group = engine.journal.active()
            self.assertEqual(world.count_writes(),2)
            self.assertEqual(engine.reason,'FEE_MARK_EXPIRED')
            self.assertEqual(engine.operator.preference(),'RUN')
            self.assertFalse(engine.projection()['writeEnabled'])
            self.assertFalse(group.get('operatorContinuation',False))
            incident = engine.write_alert.record['id']

            engine.recovery_retry_at = 0
            with (patch('experiments.openai_arbitrage.production_run.capture_fee_mark',
                        side_effect=lambda *_:dict(price='4',observedAtMs=engine.clock())),
                  patch.object(engine,'_trade') as trade):
                engine.tick(market.read())
                self.assertIsNone(engine.journal.active())
                self.assertEqual(engine.operator.preference(),'RUN')
                self.assertEqual(engine.exposure,D(0))
                self.assertEqual(world.count_writes(),2)
                older_sample = market.read()
                older_sample['received_at_ms'] -= MAX_SNAPSHOT_SKEW_MS+1
                engine.tick(older_sample)
                first_proof = engine.write_alert.record['recoveredSnapshotAtMs']
                self.assertIsNotNone(first_proof)
                self.assertIsNone(engine.write_alert.record['resolvedAtMs'])
                self.assertTrue(engine.projection()['writeEnabled'])
                trade.assert_not_called()
                with patch.object(engine,'clock',return_value=first_proof+10):
                    sample = dict(market.read(),received_at_ms=first_proof+1)
                    engine.tick(dict(sample, bitget_cached=True))
                    self.assertIsNone(engine.write_alert.record['resolvedAtMs'])
                    self.assertEqual(engine.write_alert.record['recoveredSnapshotAtMs'], first_proof)
                    engine.tick(sample)
                self.assertEqual(engine.write_alert.record['id'],incident)
                self.assertIsNotNone(engine.write_alert.record['resolvedAtMs'])
                trade.assert_not_called()
                engine.tick(market.read())
                trade.assert_called_once()

    def test_managed_update_rechecks_accounts_before_arming_with_the_same_grant(self):
        world,market = CapturedExchange(),CapturedMarkets()
        with TemporaryDirectory() as directory, self._authorized_runtime(directory,world,market) as (store,engine):
            engine.startup()
            self._managed_runtime(engine)
            engine.operator.set_preference('RUN','DASHBOARD_CONTINUE')
            authority = engine.authority
            grant = authority.owner_grant
            with (patch.object(authority,'check_managed_build',
                               side_effect=ProductionBlocked('PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED')) as check,
                  patch.object(engine,'_trade') as trade):
                engine.tick(market.read())
                projection = engine.projection()
                self.assertEqual(projection['executionState'],'ACCOUNT_PAUSED')
                self.assertEqual(projection['accounts'],{'bitget':'已核对','gate':'已核对'})
                self.assertEqual(projection['orders'],0)
                self.assertFalse(projection['writeEnabled'])
                self.assertIsNone(engine.journal.halt_reason())
                self.assertEqual(engine.operator.preference(),'RUN')
                trade.assert_not_called()
                check.side_effect = None
                for _ in range(4):
                    time.sleep(.01)
                    engine.tick(market.read())
                    if engine.write_alert.record['resolvedAtMs']:
                        break
                self.assertIsNotNone(engine.write_alert.record['resolvedAtMs'])
                self.assertTrue(engine.projection()['writeEnabled'])
                self.assertIs(authority.owner_grant,grant)
                trade.assert_not_called()
                self.assertEqual(world.count_writes(),0)

    def test_dashboard_generic_recovery_keeps_original_cap_and_retries_only_before_wire(self):
        from experiments.openai_arbitrage.production_controls import COMMAND, group_alias, read_control
        from types import SimpleNamespace

        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(platform_fee=True,gate_fee='0.001'),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                engine.startup()
                group = 'e'*32
                qty,price,sell = D('0.0150'),D('751.0'),D('780.00')
                order = _order('bitget',OrderSide.SELL,qty,sell,group,production=True)
                risk = dict(buy_venue='gate',buy_notional=qty*price,sell_notional=qty*sell,quote_needed=D(12),
                            allocated_capital=D(900),current_exposure=D(0),resulting_exposure=D(12),
                            projected_loss=D(0),realized_daily_loss=D(0))
                engine.journal.prepare_first(group,order,sell_venue='bitget',buy_venue='gate',limits=LIMITS,
                    risk=risk,at_ms=engine.clock(),hedge_terms=SimpleNamespace(buy_price=price,buy_quantity=qty))
                engine._dispatch(order,lambda:engine.clock())
                engine._recover()
                engine.freeze(HEDGE_TERMS_HALT)
                self._managed_runtime(engine)
                respond = world.respond
                def response(venue,wire):
                    if '/spot/fee?' in wire.url:
                        return dict(user_id=IDS['gate'],currency_pair='OPENAI_USDT',taker_fee='0.001',
                                    gt_taker_fee='0.0008',gt_discount=True,debit_fee=1)
                    return respond(venue,wire)
                read = engine.read_book
                attempts = []
                def delayed_book():
                    attempts.append(1)
                    if len(attempts)==1:
                        raise MarketPause('BITGET_SNAPSHOT_TOO_OLD')
                    return read()
                engine.read_book = delayed_book
                group_id = group_alias(group)
                request = dict(id='a'*32,action='recover',group=group_id)
                with patch.object(world,'respond',side_effect=response), patch(
                        'experiments.openai_arbitrage.production_run.capture_fee_mark',
                        side_effect=lambda *_:dict(price='4',observedAtMs=engine.clock())):
                    self.assertEqual(engine.operator.request(request)[0],202)
                    self.assertEqual(engine.operator.request(request)[0],200)
                    self.assertEqual(engine.operator.request(dict(request,id='b'*32))[0],409)
                    engine.tick(market.read())
                    self.assertEqual(world.count_writes(),1)
                    job = read_control(store.load(),COMMAND)
                    self.assertEqual((job['status'],job['reason']),('WAITING','BITGET_SNAPSHOT_TOO_OLD'))
                    # Market clocks remain real; only queue scheduling is advanced.
                    job['nextAtMs'] = engine.clock()
                    from experiments.openai_arbitrage.production_controls import canonical
                    store.add(COMMAND,canonical(job))
                    engine.tick(market.read())
                    self.assertEqual(world.count_writes(),2)
                    self.assertIsNone(engine.journal.active())
                    self.assertFalse(engine.projection()['writeEnabled'])
                    self.assertEqual(engine.operator.preference(),'PAUSED')
                    self.assertEqual(read_control(store.load(),COMMAND)['status'],'DONE')
                    self.assertEqual(engine.operator.request(request)[0],200)
                    self.assertEqual(world.count_writes(),2)

    def test_community_has_no_preapproved_incident(self):
        from experiments.openai_arbitrage import production_controls as controls
        self.assertFalse(hasattr(controls, "INCIDENT"))

    def test_dashboard_balance_confirmation_requires_matching_transfer_and_clears_only_its_incident(self):
        from experiments.openai_arbitrage.production_controls import COMMAND, read_control
        from nautilus_trader.model.identifiers import AccountId

        for movement in ('TRANSFER_IN','ORDER_DEALT_IN'):
            with self.subTest(movement=movement), TemporaryDirectory() as directory:
                world,market = CapturedExchange(),CapturedMarkets()
                with self._authorized_runtime(directory,world,market) as (store,engine):
                    engine.startup()
                    self._managed_runtime(engine)
                    account = store.load_account(AccountId('BITGET-'+IDS['bitget']))
                    change_at = account.last_event.ts_event//1_000_000+1
                    world.balances['bitget']['USDT'] += D(25)
                    respond = world.respond
                    def response(venue,wire):
                        url = urlsplit(wire.url)
                        if url.path.endswith('/financial-records'):
                            asset = parse_qs(url.query)['coin'][0]
                            records = [] if asset!='USDT' else [dict(id='123456',coin=asset,category='SPOT',
                                    amount='25',balance='325',fee='0',ts=str(change_at),type=movement)]
                            return world._reply('bitget',dict(list=records,cursor=None))
                        return respond(venue,wire)
                    engine.accounts = None
                    with patch.object(world,'respond',side_effect=response):
                        engine.tick(market.read())
                        self.assertEqual(engine.journal.halt_reason(),ACCOUNT_LEDGER_HALT)
                        mismatch = engine.projection()['balanceMismatch']
                        self.assertEqual(mismatch['assetsByVenue'], {'bitget': ['USDT']})
                        balance = mismatch['balancesByVenue']['bitget']['USDT']
                        self.assertEqual(tuple(D(balance[source]['total']) for source in ('ledger','exchange','delta')),
                                         (D(300), D(325), D(25)))
                        self.assertEqual(D(balance['delta']['available']), D(25))
                        self.assertEqual(engine.manual_quote_delta, D(0))
                        self.assertEqual(world.count_writes(), 0)
                        review = engine.operator_review
                        self.assertEqual(review['assets']['USDT']['difference'],'25')
                        request = dict(id='b'*32,action='accept-balance',review=review['id'])
                        self.assertEqual(engine.operator.request(request)[0],202)
                        engine.tick(market.read())
                        result = read_control(store.load(),COMMAND)
                        if movement=='TRANSFER_IN':
                            self.assertEqual(result['status'],'DONE',(result,
                                list(map(tuple,store.db.execute("SELECT details FROM audit WHERE code='production_operator_unverified'")))))
                            self.assertEqual(engine.manual_quote_delta,D(25))
                            self.assertIsNone(engine.journal.halt_reason())
                            self.assertTrue(engine.write_alert.record['balanceResolved'])
                            self.assertEqual(engine.operator.request(request)[0],200)
                            engine._reconcile_idle()
                            self.assertIsNone(engine.operator_review)
                            self.assertIsNone(engine.projection()['balanceMismatch'])
                        else:
                            self.assertEqual(result['reason'],'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED')
                            self.assertEqual(engine.journal.halt_reason(),ACCOUNT_LEDGER_HALT)
                            self.assertIsNone(engine.write_alert.record['resolvedAtMs'])
                        self.assertEqual(world.count_writes(),0)

    def test_owner_reviews_external_purchase_without_trading(self):
        from experiments.openai_arbitrage.production_controls import canonical
        from experiments.openai_arbitrage.workspace_binding import BINDING
        from experiments.openai_arbitrage.paired_workflow import resume_allowed

        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                engine.startup()
                self._managed_runtime(engine)
                spec = dict(id='ls-'+'3'*32,revision=1)
                bound = dict(spec=spec,phase='ACTIVE',decision='a'*32)
                store.add(BINDING,canonical(bound))
                def view():
                    return engine.owner_balance(bound,store.load())
                def command(action, number):
                    row = dict(action=action,id=format(number,'032x'),strategy=spec['id'],revision=1)
                    if action != 'inspect-balance':
                        row['review'] = view()['review']
                    return row
                world.balances['gate']['OPENAI'] += D('0.01')
                world.balances['gate']['USDT'] -= D('7.50')
                with self.assertRaisesRegex(ProductionBlocked,ACCOUNT_LEDGER_HALT):
                    engine._reconcile_idle()
                engine.freeze(ACCOUNT_LEDGER_HALT)
                self.assertEqual(set(view()['mismatch']['balancesByVenue']['gate']),{'OPENAI','USDT'})
                ignore = command('dismiss-balance',1)
                self.assertEqual(engine.operator.request(dict(ignore,revision=2))[0],409)
                self.assertEqual(engine.operator.request(ignore)[0],202)
                engine.operator.tick()
                self.assertTrue(view()['dismissed'])
                self.assertEqual(engine.journal.halt_reason(),ACCOUNT_LEDGER_HALT)
                accept = command('record-external-balance',2)
                self.assertEqual(engine.operator.request(accept)[0],202)
                world.balances['gate']['USDT'] -= D('0.10')
                engine.operator.tick()
                self.assertEqual(view()['job']['reason'],'PRODUCTION_BALANCE_REVIEW_CHANGED')
                self.assertFalse(view()['dismissed'])
                self.assertEqual(engine.journal.halt_reason(),ACCOUNT_LEDGER_HALT)
                accept = command('record-external-balance',3)
                with patch.object(engine.journal,'active',return_value={'group':'pending'}):
                    self.assertEqual(engine.operator.request(accept)[0],409)
                self.assertEqual(engine.operator.request(accept)[0],202)
                engine.operator.tick()
                self.assertEqual(view()['job']['status'],'DONE',view()['job'])
                self.assertIsNone(engine.journal.halt_reason())
                engine._reconcile_idle()
                self.assertFalse(view()['halted'])
                self.assertEqual(engine.operator.preference(),'PAUSED')
                self.assertTrue(resume_allowed(engine,store.load(),bound,dict(control=None,openedOnce=False)))
                self.assertEqual(engine.operator.request(accept)[0],200)
                self.assertEqual(world.count_writes(),0)

    def test_community_rejects_owner_specific_recovery_grants(self):
        from experiments.openai_arbitrage.production_run import ProductionExecution
        from types import SimpleNamespace
        engine = SimpleNamespace(read_only=True, arm=False, authority=SimpleNamespace(preflight=True), _restore_recovery_currencies=lambda: None, journal=SimpleNamespace(active=lambda: None))
        with self.assertRaisesRegex(RuntimeError, "LEGACY_RECOVERY_UNAVAILABLE"):
            ProductionExecution.recover_gate_buy_once(engine, {"group": "sample", "originalAtMs": 1234}, preflight=True)

    def test_community_rejects_legacy_gate_exit(self):
        from experiments.openai_arbitrage.production_gate_exit import verified_inactive_orders, verify_wire
        self.assertEqual(tuple(verified_inactive_orders(None, {}, {})), ())
        with self.assertRaisesRegex(RuntimeError, "LEGACY_RECOVERY_UNAVAILABLE"):
            verify_wire(None, None)

    def test_community_rejects_legacy_cover(self):
        from experiments.openai_arbitrage.production_cover import cover_originals, is_cover
        self.assertFalse(is_cover({}))
        with self.assertRaisesRegex(RuntimeError, "LEGACY_RECOVERY_UNAVAILABLE"):
            is_cover({"purpose": "COVER_BITGET"})
        with self.assertRaisesRegex(RuntimeError, "LEGACY_RECOVERY_UNAVAILABLE"):
            cover_originals(None, {})

    @contextmanager
    def _authorized_runtime(self, directory, world, markets, limits=LIMITS):
        """Real submit guards and claim, with isolated marker files and fake HTTP."""
        from experiments.openai_arbitrage.once_authority import _read
        folder = Path(directory)
        once = folder/'once'
        once.mkdir()
        (once/'STOP').write_bytes(b'NO_NEW_ORDERS\n')
        (once/'WRITE_CLOSED').write_bytes(b'ONE_SHOT_WRITES_REVOKED\n')
        approval = folder/'approval.json'
        approval.write_bytes(b'isolated signed fixture')
        digest = sha256(approval.read_bytes()).hexdigest()
        armed = folder/'WRITE_ARMED'
        armed.write_bytes(digest.encode()+b'\n')
        if os.name != 'nt':
            for path in (approval,armed,once/'STOP',once/'WRITE_CLOSED'):
                path.chmod(0o440)
        authority = object.__new__(ProductionAuthority)
        authority.live,authority.preflight,authority.closed,authority.claimed = True,False,False,False
        authority.uid = os.getuid() if hasattr(os, 'getuid') else 0
        platform_os = os
        def read_marker(path, *, mode=None, owner=0, limit=4_194_304):
            # This isolated directory belongs to the unprivileged macOS test user.
            # Exercise the production descriptor, mode and owner checks against that fixture owner.
            self.assertTrue(Path(path).resolve().is_relative_to(folder.resolve()))
            return _read(path,mode=mode,owner=os.getuid() if owner==0 else owner,limit=limit)

        if os.name == 'nt':
            platform_os = SimpleNamespace(**(vars(os) | dict(getuid=lambda: 0, geteuid=lambda: 0,
                                                            O_NOFOLLOW=0, O_NONBLOCK=0)))

            def read_marker(path, *, mode=None, owner=0, limit=4_194_304):
                # Windows exercises the wire guards with fixture markers. POSIX verifies ownership and mode.
                target = Path(path).resolve()
                self.assertTrue(target.is_relative_to(folder.resolve()))
                data = target.read_bytes()
                self.assertLessEqual(len(data), limit)
                return data

            def claim_fixture():
                authority._require_write_marker()
                path = folder / (authority.grant['activation'] + '.claim')
                try:
                    with path.open('xb') as claim:
                        claim.write(digest.encode('ascii') + b'\n')
                except FileExistsError:
                    return False
                authority.claimed = True
                return True

            authority.arm_once = claim_fixture

        authority.wall,authority.monotonic = time.time(),time.monotonic()
        authority.state,authority.limits,authority.digest = folder,limits,digest
        authority.grant = dict(accounts=IDS,activation='d'*64,expiresAt=int(time.time())+300)
        real_run = subprocess.run
        def isolated_process_list(argv, *args, **kwargs):
            # The no-network test sandbox denies host-wide process enumeration.
            if argv==['/bin/ps','-axo','command=']:
                return subprocess.CompletedProcess(argv,0,b'isolated fixture worker\n')
            return real_run(argv,*args,**kwargs)
        with patch.multiple('experiments.openai_arbitrage.production_authority',ROOT=folder,
                            APPROVAL=approval,ARMED=armed,ONCE_ROOT=once,os=platform_os,
                            _read=read_marker), \
             patch('experiments.openai_arbitrage.production_authority.subprocess.run',side_effect=isolated_process_list), \
             patch('experiments.openai_arbitrage.production_run.historical_gate_trade',return_value=True), \
             closing(DurableNativeStore(folder/'native.sqlite3',initialize=True)) as store:
            world.store = store
            with patch('experiments.openai_arbitrage.production_funnel.os', platform_os):
                funnel = OpportunityFunnel(folder,'a'*40)
            with closing(ProductionExecution(store,world.bridges(authority),markets.read,
                                             authority=authority,funnel=funnel)) as engine:
                yield store,engine

    def test_authorized_account_retry_resumes_same_claim_and_records_native_funnel(self):
        for failures in (1,3,9):
            with self.subTest(failures=failures), TemporaryDirectory() as directory:
                world,market = CapturedExchange(),CapturedMarkets()
                with self._authorized_runtime(directory,world,market) as (store,engine):
                    engine.startup()
                    self.assertTrue(engine.authority.claimed)
                    self.assertFalse(engine.fixture)
                    self.assertFalse(engine.read_only)
                    engine.account_at -= 16_000
                    respond = world.respond
                    transport = engine.bridges['gate'].exchange.ExchangeTransportError

                    def failed(venue,wire):
                        if venue=='gate' and wire.url.startswith('https://api.gateio.ws/api/v4/spot/open_orders'):
                            raise transport('isolated response timeout' if failures==1 else 'Temporary HTTP 429 from exchange')
                        return respond(venue,wire)

                    with patch.object(world,'respond',side_effect=failed) as requests:
                        for _ in range(failures):
                            engine.account_retry_at = 0
                            engine.tick(market.read())
                            previous_calls = requests.call_count
                            engine.tick(market.read())
                            self.assertEqual(requests.call_count,previous_calls)
                            self.assertEqual(engine.state,'ACCOUNT_PAUSED')
                            self.assertFalse(engine.projection()['writeEnabled'])
                            self.assertLessEqual(engine.account_retry_at-engine.clock(),RETRY_MAX_MS)
                            self.assertIsNone(engine.journal.halt_reason())
                            self.assertFalse(store.intentions())
                    self.assertEqual(world.count_writes(),0)
                    engine.account_retry_at = 0
                    # The worker lock drops a callback arriving during a signed GET.
                    callbacks = []
                    def concurrent(venue,wire):
                        if not callbacks:
                            callbacks.append(True)
                            worker = Thread(target=engine.tick,args=(market.read(),))
                            worker.start()
                            worker.join(timeout=1)
                            self.assertFalse(worker.is_alive())
                        return respond(venue,wire)
                    with patch.object(world,'respond',side_effect=concurrent):
                        engine.tick(market.read())
                    self.assertEqual(world.count_writes(),2)
                    self.assertTrue(engine.authority.claimed)
                    self.assertEqual(sum(route.endswith('/account/main_keys') for _,_,route in world.calls),2)
                    self.assertIsNone(engine.journal.halt_reason())
                    self.assertEqual(engine.projection()['opportunityFunnel']['directions']['gate->bitget']['native'],
                                     dict(intent=1,attempt=1,confirmed=1,filled=1,paired=1))
                    self.assertFalse(engine.authority.arm_once())

    def test_opportunity_window_deduplicates_repeated_books_and_survives_restart(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            world,market = CapturedExchange(),CapturedMarkets()
            market.low_edge = '799.00'
            store,engine = self._runtime(folder/'native.sqlite3',world,market,initialize=True)
            with closing(store),closing(engine):
                engine.funnel = OpportunityFunnel(folder,'a'*40)
                first = market.read()
                engine.tick(first)
                engine.tick(first)
                engine.funnel = OpportunityFunnel(folder,'a'*40)
                engine.tick(dict(first,received_at_ms=first['received_at_ms']+1))
                self.assertEqual(world.count_writes(),0)
                projection = engine.projection()['opportunityFunnel']
                for row in projection['directions'].values():
                    self.assertEqual(row['counts'],{'marketValid':2,'candidate':1})
                    self.assertEqual(row['rejections'],{'candidate:DYNAMIC_BP_NOT_MET':1})
                    self.assertEqual(row['native']['intent'],0)

    def test_authorized_retry_keeps_expired_revoked_and_over_budget_cases_closed(self):
        for blocker in ('expiry','scope','capital'):
            with self.subTest(blocker=blocker), TemporaryDirectory() as directory:
                world,market = CapturedExchange(),CapturedMarkets()
                limits = replace(LIMITS,total_capital=D(650)) if blocker=='capital' else LIMITS
                with self._authorized_runtime(directory,world,market,limits) as (store,engine):
                    engine.startup()
                    engine.account_at -= 16_000
                    with patch.object(engine,'_accounts',side_effect=self._account_timeout()):
                        engine.tick(market.read())
                    self.assertEqual(engine.state,'ACCOUNT_PAUSED')
                    if blocker=='expiry':
                        engine.authority.grant['expiresAt'] = int(time.time())-1
                    respond = world.respond
                    def read(venue,wire):
                        result = respond(venue,wire)
                        if blocker=='scope' and wire.url.endswith('/account/main_keys'):
                            result[0]['perms'][0]['read_only'] = True
                        return result
                    engine.account_retry_at = 0
                    with patch.object(world,'respond',side_effect=read):
                        engine.tick(market.read())
                    self.assertEqual(engine.state,'FROZEN')
                    self.assertEqual(engine.journal.halt_reason(),{
                        'expiry':'PRODUCTION_WRITE_AUTHORIZATION_EXPIRED','scope':'GATE_KEY_PERMISSIONS_UNVERIFIED',
                        'capital':'PRODUCTION_CAPITAL_LIMIT'}[blocker])
                    self.assertFalse(store.intentions())
                    self.assertEqual(world.count_writes(),0)

    def test_dashboard_reads_native_fills_without_mutating_orders_or_exposing_account_ids(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            world, market = CapturedExchange(), CapturedMarkets()
            store, engine = self._runtime(path/'openai-production-native.sqlite3',world,market,initialize=True)
            with closing(store), closing(engine):
                store.path.chmod(0o600)
                engine.tick(market.read())
                runtime = dict(engine.projection(), sourceRevision='a'*40, state='WAITING',
                               lastSampleAtMs=engine.clock())
                export = DashboardLedger(path, path/'no-historical-ledger.sqlite3')
                before = store.audits()
                result = export.snapshot(runtime)
                self.assertIsNone(result['acceptance'])
                rows = result['production']['orders']
                self.assertEqual(len(rows),2)
                self.assertEqual({row['venue'] for row in rows},set(IDS))
                self.assertTrue(all(row['status']=='FILLED' and row['fills'][0]['fees'] is not None for row in rows))
                self.assertTrue(all(row['id'].startswith('ord-') and row['exchangeId'].startswith('venue-') for row in rows))
                self.assertTrue(all(str(order.client_order_id) not in json.dumps(result) for order in store.load_orders().values()))
                self.assertEqual(result['reservedUsdt'],'0')
                self.assertIsNone(export.snapshot(dict(runtime,unfinishedPair={'state':'RECOVERY_REQUIRED'}))['reservedUsdt'])
                self.assertEqual(store.audits(),before)
                self.assertEqual(world.count_writes(),2)

    def test_dashboard_equity_excludes_account_cash_outside_budget_and_needs_fresh_evidence(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            world, market = CapturedExchange(), CapturedMarkets()
            store, engine = self._runtime(path/'openai-production-native.sqlite3',world,market,initialize=True)
            with closing(store), closing(engine):
                store.path.chmod(0o600)
                engine.startup()
                now = engine.clock()
                runtime = dict(engine.projection(), state='WAITING', lastSampleAtMs=now,
                               markets={v:dict(state='FRESH',bid='10') for v in IDS})
                result = _equity(runtime, store.load(), now)
                holdings = sum(D(runtime['balances'][v][asset]['total']) for v,asset in
                               [('bitget','PREOPAI'),('gate','OPENAI')])
                self.assertEqual(D(result[1]),2 * D('300') + holdings * D('10'))
                self.assertIsNone(_equity(runtime, store.load(), now+31_000))
                DashboardLedger(path, path/'no-historical-ledger.sqlite3').sample_equity(runtime)
                reopened = DashboardLedger(path, path/'no-historical-ledger.sqlite3')
                self.assertEqual(reopened._series(),[dict(atMs=now,valueUsdt=result[1])])

    def test_signed_curl_failures_keep_numeric_evidence_and_hide_request_data(self):
        source = os.environ.get('OPENAI_CAPTURE_PINNED_SOURCE')
        if not source:
            self.skipTest('pinned macOS transport required')
        path = Path(source)
        exchange, _ = _load_pinned_sources(path,owner=path.stat().st_uid)
        bridge = SignedSpotBridge('bitget',exchange,CREDENTIALS,authority=self._read_authority(),production=True)
        cases = (
            (6,b'0.000000,0.000000,0.000000,0.010000','DNS_FAILED'),
            (28,b'0.010000,0.000000,0.000000,3.000000','CONNECT_TIMEOUT'),
            (35,b'0.010000,0.020000,0.000000,0.030000','TLS_FAILED'),
            (60,b'0.010000,0.020000,0.000000,0.030000','TLS_FAILED'),
            (28,b'0.010000,0.020000,0.000000,3.000000','TLS_TIMEOUT'),
            (28,b'0.010000,0.020000,0.040000,4.000000','TIMEOUT_AFTER_TLS'),
            (28,b'0.000000,0.000000,0.000000,3.000000','TIMEOUT_PHASE_UNVERIFIED'),
        )
        for exit_code, timings, category in cases:
            with self.subTest(category=category,exit_code=exit_code):
                def run(argv, *, input, **options):
                    self.assertEqual(argv,['/usr/bin/curl','--disable','--config','-'])
                    self.assertEqual(options['stderr'],subprocess.DEVNULL)
                    timing = re.search(rb'(__ALPHA_CURL_[a-f0-9]{32}__)',input)[1]
                    return subprocess.CompletedProcess(argv,exit_code,b'private fixture body'+timing+b','+timings)
                with patch('experiments.openai_arbitrage.curl_diagnostics.subprocess.run',side_effect=run) as transport:
                    with self.assertRaises(VenueRequestUnconfirmed) as failure:
                        bridge._call(Route('GET','/api/v3/account/assets'))
                transport.assert_called_once()
                evidence = failure.exception.evidence
                self.assertEqual(evidence['curlTransport']['category'],category)
                self.assertEqual(evidence['curlTransport']['curlExit'],exit_code)
                self.assertEqual(evidence['endpoint'],'/api/v3/account/assets')
                serialized = json.dumps(evidence)
                self.assertNotIn('private fixture body',serialized)
                self.assertTrue(all(value not in serialized for value in CREDENTIALS.values()))

    def test_curl_writeout_keeps_original_response_format(self):
        status = b'__OPENAI_ARB_HTTP_'+b'a'*32+b'__'
        config = b'silent\nwrite-out = "'+status+b'%{http_code}:%header{x-gate-trace-id}"\n'
        wire_response = b'{"ok":true}'+status+b'200:trace-fixture'

        def run(argv, *, input, **options):
            marker = re.search(rb'(__ALPHA_CURL_[a-f0-9]{32}__)',input)[1]
            return subprocess.CompletedProcess(argv,0,wire_response+marker+b',0.001000,0.002000,0.003000,0.006000')

        runner = CurlDiagnostics()
        with patch('experiments.openai_arbitrage.curl_diagnostics.subprocess.run',side_effect=run):
            reply = runner(['/usr/bin/curl'],input=config)
        self.assertEqual(reply.stdout,wire_response)
        self.assertEqual(runner.evidence,dict(curlExit=0,category=None,elapsedMs=6))

    @staticmethod
    def _read_authority():
        authority = object.__new__(ProductionAuthority)
        authority.live,authority.closed = False,False
        return authority

    @staticmethod
    def _account_timeout():
        error = VenueRequestUnconfirmed('gate','GET','/api/v4/spot/fee',FixtureTransportError('timeout'),
                                        FixtureTransportError)
        error.account_snapshot = True
        return error

    def test_startup_retry_after_seeding_keeps_the_original_opening_source(self):
        with TemporaryDirectory() as directory:
            world, market = CapturedExchange(), CapturedMarkets()
            store, engine = self._runtime(Path(directory)/'native.sqlite3', world, market, initialize=True)
            with closing(store), closing(engine):
                with patch.object(engine, '_refresh_native', side_effect=RuntimeError('simulated interruption')):
                    with self.assertRaisesRegex(RuntimeError, 'simulated interruption'):
                        engine.startup()
                opening = store.load()['openai:opening']
                engine.startup()
                self.assertTrue(engine.startup_complete)
                self.assertEqual(engine.native_startup, 'SEEDED_FROM_SIGNED_GET')
                self.assertEqual(store.load()['openai:opening'], opening)
                self.assertEqual(world.count_writes(), 0)

    def test_account_timeout_during_initial_startup_recovers_without_a_halt(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            store,engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
            with closing(store),closing(engine):
                market.live = False
                with patch.object(engine,'_accounts',side_effect=self._account_timeout()):
                    engine.tick(market.read())
                self.assertEqual(engine.state,'ACCOUNT_PAUSED')
                self.assertFalse(engine.startup_complete)
                self.assertIsNone(engine.journal.halt_reason())
                self.assertEqual(world.count_writes(),0)
                retry_at = engine.account_retry_at
                with patch.object(engine,'clock',return_value=retry_at):
                    engine.tick(market.read())
                self.assertEqual(engine.state,'MARKET_PAUSED')
                self.assertEqual(world.count_writes(),0)
                market.live = True
                with patch.object(engine,'clock',return_value=retry_at):
                    engine.tick(market.read())
                self.assertTrue(engine.startup_complete)
                self.assertEqual(world.count_writes(),2)

    def test_temporary_idle_account_get_waits_for_fresh_reconciliation(self):
        with TemporaryDirectory() as directory:
            world, market = CapturedExchange(), CapturedMarkets()
            store, engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
            with closing(store), closing(engine):
                engine.startup()
                engine.account_at -= 16_000
                respond = world.respond
                transport = engine.bridges['bitget'].exchange.ExchangeTransportError

                def unavailable(venue, wire):
                    if venue=='bitget' and urlsplit(wire.url).path=='/api/v3/account/assets':
                        raise transport('Temporary HTTP 429 from exchange')
                    return respond(venue,wire)

                with patch.object(world,'respond',side_effect=unavailable) as requests:
                    engine.tick(market.read())
                    attempts = requests.call_count
                    engine.tick(market.read())
                    self.assertEqual(requests.call_count,attempts)
                self.assertEqual(engine.state,'ACCOUNT_PAUSED')
                self.assertFalse(engine.projection()['writeEnabled'])
                self.assertIsNone(engine.journal.halt_reason())
                self.assertFalse(store.intentions())
                self.assertEqual(world.count_writes(),0)
                audit = [json.loads(row['details']) for row in store.audits() if row['code']=='production_request_failure']
                self.assertEqual(len(audit),1)
                self.assertEqual({key:value for key,value in audit[0].items() if key!='atMs'},
                                 dict(venue='bitget',method='GET',endpoint='/api/v3/account/assets',httpStatus=429,
                                      failure='HTTP',retryableRead=True,accountSnapshot=True))
                market.live = False
                retry_at = engine.account_retry_at
                with patch.object(engine,'clock',return_value=retry_at):
                    engine.tick(market.read())
                self.assertEqual(engine.state,'MARKET_PAUSED')
                self.assertIsNotNone(engine.accounts)
                self.assertEqual(engine.account_read_failures,0)
                self.assertEqual(world.count_writes(),0)
                market.live = True
                engine.tick(market.read())
                self.assertEqual(world.count_writes(),2)
                self.assertIsNone(engine.journal.halt_reason())

    def test_long_account_outage_has_capped_backoff_and_denied_access_latches(self):
        for transient in (True, False):
            with self.subTest(transient=transient), TemporaryDirectory() as directory:
                world, market = CapturedExchange(), CapturedMarkets()
                store, engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
                with closing(store), closing(engine):
                    engine.startup()
                    engine.account_at -= 16_000
                    respond = world.respond
                    transport = engine.bridges['gate'].exchange.ExchangeTransportError
                    denial = RuntimeError('response body must not be logged')
                    denial.status = 403

                    def unavailable(venue, wire):
                        if venue=='gate' and urlsplit(wire.url).path=='/api/v4/spot/fee':
                            raise transport('Exchange HTTPS transport failed') if transient else denial
                        return respond(venue,wire)

                    attempts = 10 if transient else 1
                    with patch.object(world,'respond',side_effect=unavailable):
                        for _ in range(attempts):
                            retry_at = max(time.time_ns()//1_000_000,engine.account_retry_at)
                            with patch.object(engine,'clock',return_value=retry_at):
                                engine.tick(market.read())
                                if transient:
                                    self.assertGreater(engine.account_retry_at,retry_at)
                                    self.assertLessEqual(engine.account_retry_at-retry_at,RETRY_MAX_MS)
                    self.assertEqual(engine.journal.halt_reason(),None if transient else 'PRODUCTION_VENUE_PERMISSION_DENIED')
                    self.assertEqual(world.count_writes(),0)
                    audit = [json.loads(row['details']) for row in store.audits() if row['code']=='production_request_failure']
                    self.assertEqual(len(audit),attempts)
                    self.assertEqual(audit[-1]['endpoint'],'/api/v4/spot/fee')
                    self.assertEqual(audit[-1]['httpStatus'],None if transient else 403)
                    self.assertNotIn('response body',json.dumps(audit))
                    self.assertEqual(engine.state,'ACCOUNT_PAUSED' if transient else 'FROZEN')
                    retry_at = max(time.time_ns()//1_000_000,engine.account_retry_at)
                    read_accounts = engine._accounts
                    def recovered_rows():
                        return {venue:dict(row,at_ms=retry_at) for venue,row in read_accounts().items()}
                    with patch.object(engine,'clock',return_value=retry_at), \
                            patch.object(engine,'_accounts',side_effect=recovered_rows):
                        engine.tick(market.read())
                    self.assertEqual(world.count_writes(),2 if transient else 0)

    def test_transient_account_get_after_gross_hedge_recovers_both_without_replay(self):
        with TemporaryDirectory() as directory:
            world, market = CapturedExchange(), CapturedMarkets()
            store, engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
            with closing(store), closing(engine):
                respond = world.respond
                transport = engine.bridges['gate'].exchange.ExchangeTransportError

                def unavailable(venue, wire):
                    if (world.count_writes()==2 and venue=='gate'
                            and urlsplit(wire.url).path=='/api/v4/spot/fee'):
                        raise transport('Exchange HTTPS transport failed')
                    return respond(venue,wire)

                with patch.object(world,'respond',side_effect=unavailable):
                    engine.tick(market.read())
                self.assertEqual(world.count_writes(),2)
                self.assertIsNone(engine.journal.halt_reason())
                self.assertEqual(engine.state,'ORDER_RECOVERY')
                self.assertIsNone(engine.exposure)
                self.assertIsNotNone(engine.journal.active())
                self.assertFalse(engine.arm)
                self.assertEqual(engine.account_read_failures,0)
                with patch.object(engine,'clock',return_value=engine.recovery_retry_at):
                    engine.tick(market.read())
                self.assertIsNone(engine.journal.halt_reason())
                self.assertIsNone(engine.journal.active())
                self.assertEqual(engine.exposure,D(0))
                self.assertEqual(world.count_writes(),2)

    def test_frozen_base_remains_in_total_capital_and_private_projection(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            store,engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
            with closing(store),closing(engine):
                engine.limits = replace(LIMITS,total_capital=D('800'))
                engine.startup()
                engine.accounts['bitget']['balances']['PREOPAI'] = (D('.3'),D('.1'),D('.2'))
                self.assertEqual(engine._opportunities(market.read()),[])
                row = engine.projection()['balances']['bitget']['PREOPAI']
                self.assertEqual({key:D(value) for key,value in row.items()},
                                 {'total':D('.3'),'available':D('.1'),'locked':D('.2')})
                self.assertEqual(world.count_writes(),0)

    def test_boot_repeat_cooldown_and_venue_receipt_settlement(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(),CapturedMarkets()
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('WAITING',None))
                self.assertEqual(world.count_writes(),2)
                self.assertEqual(engine.projection()['fills'],2)
                self.assertEqual(D(engine.projection()['realizedPnlUsdt']),D(3))
                engine.tick(market.read())
                self.assertEqual(world.count_writes(),2)
                # Advance the schedule without forging venue timestamps or balances.
                engine.clock = lambda:time.time_ns()//1_000_000+10_100
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('WAITING',None))
                self.assertEqual(world.count_writes(),4)
                self.assertEqual(len(store.load_orders()),4)
                self.assertEqual(D(engine.projection()['exposureQuantity']),D(0))

    def test_dynamic_65_bp_policy_controls_signed_writes_and_restarts(self):
        for worsening in (False,True):
            with self.subTest(worsening=worsening),TemporaryDirectory() as directory:
                path = Path(directory)/'native.sqlite3'
                world,market = CapturedExchange(first_fee='0.08'),CapturedMarkets()
                world.balances['bitget']['PREOPAI'],world.balances['gate']['OPENAI'] = D('.14'),D('.06')
                market.reverse = worsening
                market.low_edge = '805.2' if worsening else '805.20'
                store,engine = self._runtime(path,world,market,initialize=True)
                with closing(store),closing(engine):
                    engine.startup()
                    row = engine.observed_opportunities(market.read())[0 if worsening else 1]
                    self.assertEqual(D(row['netEdgeBp']),D(65))
                    self.assertIs(row['passesDynamicBp'],not worsening)
                    engine.tick(market.read())
                    self.assertEqual(world.count_writes(),0 if worsening else 2)
                    if not worsening:
                        # The actual first-leg fee leaves 15 BP. Entry policy must not block the protection leg.
                        self.assertEqual(D(engine.projection()['realizedPnlUsdt']),D('.024'))
                store,engine = self._runtime(path,world,market,initialize=False)
                with closing(store),closing(engine):
                    engine.tick(market.read())
                    self.assertEqual(engine.native_startup,'RESTORED_NATIVE_LEDGER')
                    self.assertEqual(world.count_writes(),0 if worsening else 2)

    def test_final_signed_guard_rejects_when_net_edge_reaches_exact_threshold(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            world.balances['bitget']['PREOPAI'],world.balances['gate']['OPENAI'] = D('.14'),D('.06')
            market.low_edge = '805.20'
            store,engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
            with closing(store),closing(engine):
                engine.startup()
                reads = 0
                def read():
                    nonlocal reads
                    reads += 1
                    if reads>=2:
                        market.low_edge = '802.40'
                    return market.read()
                engine.read_book = read
                engine.tick(dict(market.read(), bitget_cached=True))
                self.assertGreaterEqual(reads,2)
                self.assertEqual(world.count_writes(),0)
                self.assertFalse(any(row['dispatch_attempted'] for row in store.intentions()))
                self.assertIsNone(engine.journal.active())
                self.assertIsNone(engine.journal.halt_reason())
                self.assertEqual(engine.reason,'PRODUCTION_FINAL_OPPORTUNITY_CHANGED')
                engine.read_book = market.read
                market.low_edge = '805.20'
                engine.clock = lambda:time.time_ns()//1_000_000+10_100
                engine.tick(market.read())
                self.assertEqual(world.count_writes(),2)
                self.assertIsNone(engine.reason)

    def test_cached_candidate_that_expires_before_use_cannot_start_an_order(self):
        with TemporaryDirectory() as directory:
            world, market = CapturedExchange(), CapturedMarkets()
            store, engine = self._runtime(Path(directory) / 'native.sqlite3', world, market, initialize=True)
            with closing(store), closing(engine):
                engine.startup()
                cached = dict(market.read(), bitget_cached=True)
                cached['markets']['bitget']['source_at_ms'] -= 501
                with patch.object(engine, '_opportunities') as opportunities:
                    engine.tick(cached)
                opportunities.assert_not_called()
                self.assertEqual(world.count_writes(), 0)
                self.assertIsNone(engine.journal.active())

    def test_final_sequence_gap_closes_only_an_unsent_intent_and_reconciles_before_resuming(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            store,engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
            with closing(store),closing(engine):
                engine.startup()
                with patch.object(market.book,'verify',side_effect=BookUnavailable('GATE_SEQUENCE_GAP')):
                    engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('MARKET_PAUSED','GATE_SEQUENCE_GAP'))
                self.assertIsNone(engine.journal.active())
                self.assertIsNone(engine.journal.halt_reason())
                self.assertFalse(any(row['dispatch_attempted'] for row in store.intentions()))
                self.assertEqual(world.count_writes(),0)
                # Resynchronized quotes alone cannot release the pause.
                world.balances['gate']['USDT'] -= D(1)
                engine.tick(market.read())
                self.assertEqual(engine.journal.halt_reason(),'PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
                self.assertEqual(world.count_writes(),0)

    def test_partial_second_leg_retains_confirmed_exposure_without_resending(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(second_partial=True),CapturedMarkets()
            path = Path(directory)/'native.sqlite3'
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual(engine.journal.halt_reason(),'PRODUCTION_SECOND_LEG_EXPOSURE_REMAINS')
                self.assertEqual(engine.exposure,D('-.05'))
                self.assertEqual(world.count_writes(),2)
                self.assertEqual(sum(row['dispatch_attempted'] for row in store.intentions()),2)
            store,engine = self._runtime(path,world,market,initialize=False)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual(engine.exposure,D('-.05'))
                self.assertEqual(world.count_writes(),2)

    def test_final_book_expiry_after_durable_attempt_keeps_original_recovery(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            store,engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
            with closing(store),closing(engine):
                engine.startup()
                record = engine.journal.record_wire_attempt
                def expires_after_marker(order):
                    record(order)
                    raise MarketPause('PRODUCTION_FINAL_BOOK_EXPIRED')
                with patch.object(engine.journal,'record_wire_attempt',side_effect=expires_after_marker):
                    engine.tick(market.read())
                self.assertEqual(engine.state,'ORDER_RECOVERY')
                self.assertIsNotNone(engine.journal.active())
                self.assertEqual(sum(row['dispatch_attempted'] for row in store.intentions()),1)
                self.assertEqual(world.count_writes(),0)
                self.assertIsNone(engine.exposure)
                self.assertFalse(engine.arm)

    def test_other_direction_uses_gate_first_and_the_same_native_settlement(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(),CapturedMarkets()
            market.reverse = True
            world.balances['bitget']['PREOPAI'],world.balances['gate']['OPENAI'] = D('0.05'),D('0.3')
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('WAITING',None))
                self.assertEqual([venue for venue,method,_ in world.calls if method=='POST'],['gate','bitget'])
                self.assertEqual(engine.projection()['fills'],2)
                self.assertEqual(engine.exposure,D(0))

    def test_partial_then_gate_terminal_zero_preserves_exposure_on_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(first_partial=True,gate_no_fill=True),CapturedMarkets()
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('FROZEN','PRODUCTION_SECOND_LEG_EXPOSURE_REMAINS'))
                self.assertEqual(world.count_writes(),2)
                self.assertEqual(engine.exposure,D('-0.0500'))
            store,engine = self._runtime(path,world,market,initialize=False)
            with closing(store),closing(engine):
                start = len(world.calls)
                engine.tick(market.read())
                self.assertEqual(engine.state,'FROZEN')
                self.assertEqual(engine.exposure,D('-0.0500'))
                self.assertEqual(world.count_writes(),2)
                self.assertTrue(any(route.endswith('/order-info') for _,_,route in world.calls[start:]))
                self.assertTrue(any('/spot/orders/' in route for _,_,route in world.calls[start:]))

    def test_lost_original_ack_restart_queries_and_never_sends_hedge(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(lost_ack=True),CapturedMarkets()
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual(engine.state,'ORDER_RECOVERY')
                self.assertIsNone(engine.exposure)
                self.assertEqual(world.count_writes(),1)
            store,engine = self._runtime(path,world,market,initialize=False)
            with closing(store),closing(engine):
                engine.tick(market.read())
                engine.tick(market.read())
                self.assertEqual(engine.state,'FROZEN')
                self.assertEqual(engine.exposure,D('-0.1000'))
                self.assertEqual(world.count_writes(),1)

    def test_missing_original_after_ack_loss_remains_unknown_during_retries(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(lost_ack=True),CapturedMarkets()
            path = Path(directory)/'native.sqlite3'
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual(world.count_writes(),1)
                self.assertIsNone(engine.projection()['exposureUsdt'])
                respond = world.respond
                def not_found(venue,wire):
                    if urlsplit(wire.url).path.endswith('/order-info'):
                        raise HTTP404()
                    return respond(venue,wire)
                with patch.object(world,'respond',side_effect=not_found):
                    for _ in range(5):
                        with patch.object(engine,'clock',return_value=engine.recovery_retry_at):
                            engine.tick(market.read())
                        self.assertEqual(engine.state,'ORDER_RECOVERY')
                        self.assertIsNone(engine.exposure)
                        self.assertTrue(engine.orders_uncertain)
                        self.assertEqual(world.count_writes(),1)
                self.assertIsNotNone(engine.journal.active())

    def test_invalid_market_and_changed_balances_block_new_execution(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(),CapturedMarkets()
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.startup()
                market.live = False
                engine.tick(market.read())
                self.assertEqual(engine.state,'MARKET_PAUSED')
                self.assertEqual(world.count_writes(),0)
                world.balances['gate']['USDT'] -= 1
                engine.account_at -= 16_000
                engine.tick(market.read())
                self.assertEqual(engine.reason,'PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
                self.assertEqual(world.count_writes(),0)
            store,engine = self._runtime(path,world,market,initialize=False)
            with closing(store),closing(engine):
                market.live = True
                engine.tick(market.read())
                self.assertEqual(engine.state,'FROZEN')
                self.assertEqual(world.count_writes(),0)

    def test_frozen_preflight_reports_the_affected_assets_without_rewriting_balances(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                engine.authority.preflight,engine.read_only = True,True
                engine.startup()
                saved = engine._local_opening()
                world.balances['gate']['USDT'] -= 1
                world.balances['bitget']['BGB'] += 1
                engine.account_at -= 16_000
                engine.tick(market.read())
                facts = engine.projection()
                self.assertEqual(facts['balanceMismatch']['assetsByVenue'],{'bitget':['BGB'],'gate':['USDT']})
                self.assertIsNone(facts['balances'])
                self.assertFalse(facts['writeEnabled'])
                alert = facts['orderChannelAlert']
                self.assertEqual(alert['reason'],'PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
                self.assertGreater(engine.account_retry_at,engine.clock())
                self.assertEqual(engine._local_opening(),saved)
                world.balances['gate']['USDT'] += 1
                world.balances['bitget']['BGB'] -= 1
                engine.account_retry_at = 0
                with patch.object(engine.authority,'read_recovery_request',return_value=None):
                    engine.tick(market.read())
                facts = engine.projection()
                self.assertIsNone(facts['balanceMismatch'])
                self.assertEqual(facts['accounts'],dict.fromkeys(IDS,'已核对'))
                self.assertEqual(facts['orderChannelAlert'],alert)
                self.assertEqual(facts['executionState'],'FROZEN')
                self.assertEqual(world.count_writes(),0)

    def test_read_only_recovery_records_manual_bitget_change_and_preserves_strategy_history(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            world.balances['bitget']['USDT'] = D(500)
            with self._authorized_runtime(directory,world,market) as (store,engine):
                engine.tick(market.read())
                self.assertEqual(world.count_writes(),2)
                engine._reconcile_idle()
                orders = store.intentions()
                prior = {key:raw for key,raw in store.load().items() if key.startswith(COMPLETED)}
                prior_equity = _equity(dict(engine.projection(),state='WAITING',lastSampleAtMs=engine.clock(),
                                          markets={v:dict(state='FRESH',bid='10') for v in IDS}),store.load(),engine.clock())
                self.assertIsNotNone(prior_equity)
                engine.authority.preflight,engine.read_only,engine.arm = True,True,False
                world.balances['bitget']['BGB'] += D(1)
                world.balances['bitget']['USDT'] -= D(17)
                engine.account_at -= 16_000
                engine.tick(market.read())
                self.assertEqual(engine.journal.halt_reason(),ACCOUNT_LEDGER_HALT)
                request = dict(id='a'*32,halt=ACCOUNT_LEDGER_HALT,acceptBitgetBalanceChange=True)
                engine.account_retry_at = 0
                with patch.object(engine.authority,'read_recovery_request',return_value=(request,LIMITS)):
                    engine.tick(market.read())
                self.assertEqual(engine.verified_halt_request['outcome'],'RELEASED_READ_ONLY',engine.verified_halt_request)
                self.assertIsNone(engine.journal.halt_reason())
                self.assertIsNone(engine.write_alert.record['resolvedAtMs'])
                self.assertFalse(engine.projection()['writeEnabled'])
                self.assertEqual(D(engine.projection()['realizedPnlUsdt']), D(3))
                self.assertEqual(D(store.load()[BITGET_MANUAL_QUOTE_DELTA].decode()),D(-17))
                self.assertEqual(store.intentions(),orders)
                self.assertEqual({key:raw for key,raw in store.load().items() if key.startswith(COMPLETED)},prior)
                new_equity = _equity(dict(engine.projection(),state='WAITING',lastSampleAtMs=engine.clock(),
                                        markets={v:dict(state='FRESH',bid='10') for v in IDS}),store.load(),engine.clock())
                self.assertEqual(D(new_equity[1]),D(prior_equity[1]))
                self.assertEqual(world.count_writes(),2)
                self.assertTrue(store.verify_integrity())

    def test_manual_balance_recovery_rejects_changes_outside_the_owner_confirmed_assets(self):
        for venue,asset in (('gate','USDT'),('bitget','PREOPAI')):
            with self.subTest(venue=venue,asset=asset),TemporaryDirectory() as directory:
                world,market = CapturedExchange(),CapturedMarkets()
                with self._authorized_runtime(directory,world,market) as (store,engine):
                    engine.startup()
                    saved = engine._local_opening()
                    engine.authority.preflight,engine.read_only,engine.arm = True,True,False
                    world.balances['bitget']['USDT'] -= D(17)
                    world.balances[venue][asset] += D(1)
                    engine.account_at -= 16_000
                    engine.tick(market.read())
                    engine.account_retry_at = 0
                    request = dict(id='a'*32,halt=ACCOUNT_LEDGER_HALT,acceptBitgetBalanceChange=True)
                    with patch.object(engine.authority,'read_recovery_request',return_value=(request,LIMITS)):
                        engine.tick(market.read())
                    self.assertEqual(engine.verified_halt_request['reason'],'PRODUCTION_MANUAL_BALANCE_SCOPE_INVALID')
                    self.assertEqual(engine.journal.halt_reason(),ACCOUNT_LEDGER_HALT)
                    self.assertEqual(engine._local_opening(),saved)
                    self.assertNotIn(BITGET_MANUAL_QUOTE_DELTA,store.load())
                    self.assertEqual(world.count_writes(),0)

    def test_settled_negative_pnl_disarms_and_survives_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(gate_fee='4'),CapturedMarkets()
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('FROZEN','PRODUCTION_REALIZED_NET_LOSS'))
                self.assertEqual(world.count_writes(),2)
                self.assertEqual(engine.exposure,D(0))
                self.assertEqual(D(engine.projection()['realizedPnlUsdt']),D(-1))
                self.assertFalse(engine.arm)
            store,engine = self._runtime(path,world,market,initialize=False)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('FROZEN','PRODUCTION_REALIZED_NET_LOSS'))
                self.assertEqual(world.count_writes(),2)
                self.assertFalse(engine.arm)

    def test_new_round_halts_on_actual_net_loss_even_with_prior_small_loss_policy(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(gate_fee='3.01'),CapturedMarkets()
            limits = replace(LIMITS,realized_loss_policy=RealizedLossPolicy(D('0.05'),12,2))
            with self._authorized_runtime(directory,world,market,limits) as (store,engine):
                engine.tick(market.read())
                self.assertEqual(world.count_writes(),2)
                self.assertEqual(engine.journal.halt_reason(),'PRODUCTION_HEDGE_NET_LOSS')
                self.assertEqual(engine.last_pnl,D('-0.01'))
                self.assertEqual(engine.exposure,D(0))
                self.assertFalse(engine.arm)
                with closing(DurableNativeStore(store.path,read_only=True)) as reopened:
                    from experiments.openai_arbitrage.production_journal import ProductionJournal
                    self.assertEqual(ProductionJournal(reopened).halt_reason(),'PRODUCTION_HEDGE_NET_LOSS')

    def test_opted_in_loss_does_not_relax_hard_limits_or_normal_loss_stop(self):
        cases = (('3.10','PRODUCTION_REALIZED_NET_LOSS'),
                 ('8','PRODUCTION_REALIZED_ROUND_LIMIT'),('23','PRODUCTION_REALIZED_DAILY_LIMIT'))
        for fee,reason in cases:
            with self.subTest(fee=fee),TemporaryDirectory() as directory:
                world,market = CapturedExchange(gate_fee=fee),CapturedMarkets()
                limits = replace(LIMITS,realized_loss_policy=RealizedLossPolicy(D('0.05'),12,2))
                with self._authorized_runtime(directory,world,market,limits) as (_,engine):
                    engine.tick(market.read())
                    self.assertEqual(world.count_writes(),2)
                    self.assertEqual(engine.journal.halt_reason(),reason)
                    self.assertFalse(engine.arm)

    def test_authorized_unknown_ack_never_reopens_writes_or_replays(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(lost_ack=True),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('ORDER_RECOVERY','VENUE_REQUEST_UNCONFIRMED'))
                self.assertFalse(engine.arm)
                self.assertTrue(engine.orders_uncertain)
                self.assertEqual(world.count_writes(),1)
                calls_before_recovery = len(world.calls)
                engine.recovery_retry_at = 0
                engine.tick(market.read())
                engine.tick(market.read())
                self.assertIn(('bitget','GET','/api/v3/trade/order-info'),world.calls[calls_before_recovery:])
                self.assertEqual(world.count_writes(),1)
                self.assertEqual(sum(row['dispatch_attempted'] for row in store.intentions()),1)
                self.assertEqual((engine.state,engine.journal.halt_reason()),
                                 ('FROZEN','PRODUCTION_ORIGINAL_EXPOSURE_REMAINS'))

    def test_verified_fok_rejection_remains_native_terminal_without_hedge_retry(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(gate_reject=True),CapturedMarkets()
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('FROZEN','PRODUCTION_SECOND_LEG_EXPOSURE_REMAINS'))
                self.assertEqual(world.count_writes(),2)
                self.assertEqual(engine.exposure,D('-0.1000'))
                self.assertEqual({order.status.name for order in store.load_orders().values()},{'FILLED','REJECTED'})
                self.assertFalse(any('/spot/orders/' in route for _,_,route in world.calls))

    def test_actual_platform_fee_only_marked_after_both_captured_writes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(gate_fee='0.1',platform_fee=True),CapturedMarkets()
            store,engine = self._runtime(path,world,market,initialize=True)
            def mark(venue,amount):
                self.assertEqual((venue,amount,world.count_writes()),('gate',D('0.1'),2))
                return dict(price='10',observedAtMs=time.time_ns()//1_000_000)
            with closing(store),closing(engine),patch('experiments.openai_arbitrage.production_run.capture_fee_mark',mark):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('WAITING',None))
                self.assertEqual(D(engine.projection()['realizedPnlUsdt']),D(2))
                self.assertEqual(engine.projection()['fees']['gate'],'0.1 GT')

    def test_fee_quote_stop_only_recovers_after_pair_authority_and_risk_checks(self):
        for block in (None, 'revoked', 'expired', 'risk', 'fresh_activation_required'):
            with self.subTest(block=block), TemporaryDirectory() as directory:
                world = CapturedExchange(gate_fee='0.1',platform_fee=True)
                market = CapturedMarkets()
                stale = True

                def fee_book(venue, stage):
                    self.assertEqual((venue,stage,world.count_writes()),('gate','fee_mark',2))
                    now = time.time_ns()//1_000_000
                    quoted = now - 3000 if stale else now
                    return (dict(error=None,rtt_ms=1,received_at_ms=now),
                            dict(current=quoted,update=quoted,id='200',bids=[['9.99','10']],asks=[['10','10']]))

                with self._authorized_runtime(directory,world,market) as (store,engine), \
                     patch('experiments.openai_arbitrage.market._get',side_effect=fee_book):
                    engine.authority.grant['expiresAt'] = None
                    engine.startup()
                    self.assertTrue(engine.projection()['writeEnabled'])
                    engine.tick(market.read())
                    stopped = engine.projection()
                    incident = stopped['orderChannelAlert']
                    self.assertFalse(stopped['writeEnabled'])
                    self.assertEqual(incident['reason'],'FEE_MARK_EXPIRED')
                    self.assertIsNone(incident['resolvedAtMs'])
                    self.assertEqual(world.count_writes(),2)
                    self.assertEqual(engine.exposure,D(0))
                    self.assertEqual(engine.fee_recovery_group,engine.journal.active()['group'])
                    self.assertEqual(WriteAlert(store).record,incident)

                    stale = False
                    if block == 'revoked':
                        (Path(directory)/'WRITE_ARMED').unlink()
                    elif block == 'expired':
                        engine.authority.grant['expiresAt'] = int(time.time()) - 1
                    elif block == 'fresh_activation_required':
                        engine.fee_recovery_group = None
                        engine.read_only = True
                        engine.authority.claimed = False
                    risk = engine._check_resume_risk

                    def verify(snap):
                        if block == 'risk':
                            raise ProductionBlocked('PRODUCTION_CAPITAL_LIMIT')
                        risk(snap)

                    engine.recovery_retry_at = 0
                    with patch.object(engine,'_check_resume_risk', side_effect=verify):
                        confirming_sample = market.read()
                        engine.tick(confirming_sample)
                    recovered = engine.projection()
                    self.assertEqual(recovered['orderChannelAlert']['id'],incident['id'])
                    self.assertIsNotNone(recovered['orderChannelAlert']['reconciledAtMs'])
                    self.assertIsNone(recovered['orderChannelAlert']['resolvedAtMs'])
                    self.assertEqual(engine.last_pnl,D(2))
                    self.assertIsNone(engine.journal.active())
                    if block:
                        self.assertFalse(recovered['writeEnabled'])
                        self.assertEqual(recovered['orderChannelAlert']['blocker'],{
                            'revoked':'PRODUCTION_WRITE_AUTHORIZATION_REVOKED',
                            'expired':'PRODUCTION_WRITE_AUTHORIZATION_EXPIRED',
                            'risk':'PRODUCTION_CAPITAL_LIMIT',
                            'fresh_activation_required':'PRODUCTION_FRESH_ACTIVATION_REQUIRED',
                        }[block])
                    else:
                        self.assertTrue(recovered['writeEnabled'])
                        self.assertIsNotNone(recovered['orderChannelAlert']['recoveredSnapshotAtMs'])
                        engine.tick(confirming_sample)
                        self.assertIsNone(engine.write_alert.record['resolvedAtMs'])
                        time.sleep(.015)
                        engine.tick(market.read())
                        self.assertIsNotNone(engine.write_alert.record['resolvedAtMs'])
                    self.assertEqual(world.count_writes(),2)
                    self.assertEqual(len({row['group_id'] for row in store.intentions()}),1)
                    self.assertTrue(store.verify_integrity())

    def test_gate_newest_first_fills_keep_exchange_trades_and_settle(self):
        with TemporaryDirectory() as directory:
            world,market = GateNewestFirstExchange(gate_fee='0.01'),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('WAITING',None))
                self.assertEqual(world.count_writes(),2)
                self.assertIsNone(engine.journal.active())
                self.assertEqual(engine.exposure,D(0))
                self.assertEqual(engine.last_pnl,D('2.99'))
                order = next(o for o in store.load_orders().values() if o.instrument_id.venue.value=='GATE')
                fills = [e for e in order.events if isinstance(e,OrderFilled)]
                _,venue_fills,_ = world.orders['1002']
                self.assertEqual([(str(e.trade_id),e.last_qty.as_decimal(),e.last_px.as_decimal(),
                                   e.commission.as_decimal(),e.ts_event//1_000_000) for e in fills],
                                 [(f['id'],D(f['amount']),D(f['price']),D(f['fee']),int(f['create_time_ms']))
                                  for f in reversed(venue_fills)])
                self.assertTrue(store.verify_integrity())

    def test_native_inferred_fill_rolls_back_and_original_recovers_without_resend(self):
        with TemporaryDirectory() as directory:
            world,market = GateNewestFirstExchange(gate_fee='0.01'),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                native_fill = LiveExecutionEngine._reconcile_fill_report

                def skip_gate_fill(native,order,report,instrument):
                    if str(report.trade_id)=='91002':
                        return False
                    return native_fill(native,order,report,instrument)

                with patch.object(LiveExecutionEngine,'_reconcile_fill_report',skip_gate_fill):
                    engine.tick(market.read())
                self.assertEqual((engine.state,engine.reason),('FROZEN','PRODUCTION_NATIVE_FILL_MISMATCH'))
                self.assertEqual(world.count_writes(),2)
                self.assertIsNotNone(engine.journal.active())
                order = next(o for o in store.load_orders().values() if o.instrument_id.venue.value=='GATE')
                self.assertEqual(order.filled_qty.as_decimal(),D(0))
                self.assertNotIn(FEE_COMPONENTS_KEY+str(order.client_order_id),store.load())
                self.assertEqual(engine.cache.order(order.client_order_id).filled_qty.as_decimal(),D(0))
                self.assertTrue(store.verify_integrity())

                with patch.object(engine,'clock',return_value=engine.recovery_retry_at):
                    engine.tick(market.read())
                self.assertIsNone(engine.journal.active())
                self.assertEqual(engine.exposure,D(0))
                self.assertEqual(engine.state,'FROZEN')
                self.assertFalse(engine.arm)
                self.assertEqual(world.count_writes(),2)
                self.assertTrue(store.verify_integrity())

    def test_protected_repair_preserves_corrupt_history_and_reconciles_original_pair(self):
        from experiments.openai_arbitrage.production_run import _position_recheck
        with TemporaryDirectory() as directory:
            world,market = GateNewestFirstExchange(gate_fee='0.01'),CapturedMarkets()
            with self._authorized_runtime(directory,world,market) as (store,engine):
                mass_status = LiveExecutionEngine._reconcile_execution_mass_status

                def venue_order(native,mass):
                    for trades in mass.fill_reports.values():
                        trades.reverse()  # Reproduce the old runtime's response order.
                    return mass_status(native,mass)

                def old_post_commit_check(opening,orders,rows,fees):
                    if any(e.last_px.as_decimal()<0 for _,o in orders for e in o.events if isinstance(e,OrderFilled)):
                        raise ProductionBlocked(NATIVE_FILL_HALT)
                    return _position_recheck(opening,orders,rows,fees)

                with patch.object(LiveExecutionEngine,'_reconcile_execution_mass_status',venue_order), \
                     patch('experiments.openai_arbitrage.production_run._verify_native_order'), \
                     patch('experiments.openai_arbitrage.production_run._position_recheck',old_post_commit_check):
                    engine.tick(market.read())
                self.assertEqual(engine.journal.halt_reason(),NATIVE_FILL_HALT)
                self.assertFalse(engine.arm)
                with self.assertRaisesRegex(ProductionBlocked,'PRODUCTION_PROTECTED_PREFLIGHT_ONLY'):
                    engine.repair_frozen_fill()
                engine.authority.preflight = engine.read_only = True
                history = [tuple(r) for r in store.db.execute('SELECT * FROM event_history ORDER BY kind,entity_id,ordinal')]
                world.balances['gate']['USDT'] += D(1)
                with self.assertRaisesRegex(ProductionBlocked,'PRODUCTION_ACCOUNT_LEDGER_MISMATCH'):
                    engine.repair_frozen_fill()
                self.assertEqual(history,[tuple(r) for r in store.db.execute('SELECT * FROM event_history ORDER BY kind,entity_id,ordinal')])
                world.balances['gate']['USDT'] -= D(1)
                result = engine.repair_frozen_fill()
                self.assertEqual(result['status'],'ORIGINAL_PAIR_RECONCILED')
                self.assertEqual(result['fillsByVenue'],{'bitget':1,'gate':2})
                self.assertEqual(D(result['realizedPnlUsdt']),D('2.99'))
                self.assertIsNone(engine.journal.active())
                self.assertEqual(engine.journal.halt_reason(),NATIVE_FILL_HALT)
                self.assertEqual(world.count_writes(),2)
                for row in history:
                    self.assertIn(row,[tuple(r) for r in store.db.execute('SELECT * FROM event_history')])
                gate = next(o for o in store.restore_cache().orders() if o.instrument_id.venue.value=='GATE')
                self.assertTrue(all(e.last_px.as_decimal()>0 for e in gate.events if isinstance(e,OrderFilled)))
                self.assertTrue(store.verify_integrity())

    def test_production_activation_cannot_be_claimed_again_after_restart(self):
        with TemporaryDirectory() as directory,patch.object(ProductionAuthority,'_require_write_marker'):
            for expected in (True,False):
                worker = object.__new__(ProductionAuthority)
                worker.state,worker.grant,worker.digest = Path(directory),{'activation':'a'*64},'b'*64
                worker.claimed = False
                self.assertIs(worker.arm_once(),expected)
                self.assertIs(worker.claimed,expected)

    def test_undated_approval_changes_only_unused_budget_and_still_obeys_stop(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(),CapturedMarkets()
            market.low_edge = '799'
            limits = replace(LIMITS,replace_unused_budget=True)
            with self._authorized_runtime(directory,world,market,limits) as (store,engine):
                with closing(ProductionExecution(store,world.bridges(),market.read,accounts=IDS,
                                                 limits=replace(LIMITS,gate_quote=D(100)))) as prior:
                    prior.startup()
                engine.authority.grant['expiresAt'] = None
                engine.tick(market.read())
                self.assertTrue(engine.arm)
                self.assertTrue(engine.authority.claimed)
                self.assertEqual(engine._strategy_inventory()['gate'].quote,D(300))
                changes = [json.loads(row['details']) for row in store.audits()
                           if row['code']=='production_unused_budget_changed']
                self.assertEqual(changes,[{'previousQuoteCaps':{'bitget':'300','gate':'100'},
                                          'quoteCaps':{'bitget':'300','gate':'300'}}])
                self.assertFalse(engine.authority.arm_once())
                (Path(directory)/'STOP').touch()
                engine.tick(market.read())
                self.assertEqual(engine.journal.halt_reason(),'PRODUCTION_WRITE_AUTHORIZATION_REVOKED')
                self.assertFalse(engine.arm)
                self.assertEqual(world.count_writes(),0)

    def test_updated_budget_requires_exact_reconciled_cash_and_risk_before_writes(self):
        for mismatch in ('quote','capital'):
            with self.subTest(mismatch=mismatch), TemporaryDirectory() as directory:
                world,market = CapturedExchange(),CapturedMarkets()
                limits = replace(LIMITS,replace_unused_budget=True,
                                 gate_quote=D(299) if mismatch=='quote' else LIMITS.gate_quote,
                                 total_capital=D(650) if mismatch=='capital' else LIMITS.total_capital)
                with self._authorized_runtime(directory,world,market,limits) as (store,engine):
                    engine.tick(market.read())
                    self.assertEqual(engine.journal.halt_reason(),
                                     'PRODUCTION_BUDGET_CHANGE_UNVERIFIED' if mismatch=='quote' else 'PRODUCTION_CAPITAL_LIMIT')
                    self.assertFalse(engine.arm)
                    self.assertFalse(store.intentions())
                    self.assertEqual(world.count_writes(),0)

    def test_strategy_budget_keeps_original_cash_allocation_on_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(),CapturedMarkets()
            world.balances['gate']['USDT'] = D(900)
            store,engine = self._runtime(path,world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual(world.count_writes(),2)
                self.assertEqual(engine.budget_epoch[1]['gate'],D(300))
                self.assertEqual(engine._strategy_inventory()['gate'].quote,D(225))
            store,engine = self._runtime(path,world,market,initialize=False)
            with closing(store),closing(engine):
                engine.tick(market.read())
                self.assertEqual(engine.budget_epoch[1]['gate'],D(300))
                self.assertEqual(engine._strategy_inventory()['gate'].quote,D(225))
                self.assertEqual(world.count_writes(),2)
                with self.assertRaisesRegex(ProductionBlocked,'PRODUCTION_BUDGET_EPOCH_CHANGED'):
                    engine.journal.bind_budget_epoch(replace(LIMITS,gate_quote=D(301)))
                with self.assertRaisesRegex(ProductionBlocked,'PRODUCTION_BUDGET_CHANGE_UNVERIFIED'):
                    engine.journal.bind_budget_epoch(replace(LIMITS,gate_quote=D(900),replace_unused_budget=True),
                                                     reconciled_quote={'bitget':D(300),'gate':D(900)})

    def test_protected_preflight_cannot_claim_an_activation(self):
        worker = object.__new__(ProductionAuthority)
        worker.preflight = True
        with self.assertRaisesRegex(ProductionBlocked,'PRODUCTION_PROTECTED_PREFLIGHT_ONLY'):
            worker.arm_once()

    def test_expired_write_grant_and_restarted_worker_cannot_dispatch(self):
        for restarted in (False,True):
            with self.subTest(restarted=restarted),TemporaryDirectory() as directory:
                world,market = CapturedExchange(),CapturedMarkets()
                store,engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
                with closing(store),closing(engine):
                    engine.startup()
                    worker = self._read_authority()
                    worker.live,worker.preflight,worker.claimed = True,False,True
                    worker.restart_read_only = restarted
                    worker.uid = os.getuid()
                    worker.wall,worker.monotonic = time.time(),time.monotonic()
                    worker.grant = {'expiresAt':int(time.time())-1}
                    engine.authority = worker
                    engine.tick(market.read())
                    self.assertEqual(engine.journal.halt_reason(),'PRODUCTION_WRITE_AUTHORIZATION_REVOKED' if restarted
                                     else 'PRODUCTION_WRITE_AUTHORIZATION_EXPIRED')
                    self.assertFalse(engine.arm)
                    self.assertEqual(world.count_writes(),0)

    def test_halt_release_is_read_only_and_checks_actual_daily_loss(self):
        with TemporaryDirectory() as directory:
            world,market = CapturedExchange(gate_fee='4'),CapturedMarkets()
            store,engine = self._runtime(Path(directory)/'native.sqlite3',world,market,initialize=True)
            with closing(store),closing(engine):
                engine.tick(market.read())
                halt = 'PRODUCTION_REALIZED_NET_LOSS'
                self.assertEqual(engine.journal.halt_reason(),halt)
                self.assertEqual(world.count_writes(),2)
                worker = self._read_authority()
                worker.preflight = True
                engine.authority,engine.read_only = worker,True
                request = dict(id='a'*32,halt=halt)
                with patch.object(engine,'_verify_gate'), \
                        patch.object(worker,'read_recovery_request',return_value=(request,
                                     replace(LIMITS,max_daily_loss=D(1)))):
                    engine.tick(market.read())
                self.assertEqual(engine.verified_halt_request['reason'],'PRODUCTION_LOSS_LIMIT')
                self.assertEqual(engine.journal.halt_reason(),halt)
                engine.halt_review_at = 0
                with patch.object(engine,'_verify_gate'), \
                        patch.object(worker,'read_recovery_request',return_value=(request,LIMITS)):
                    engine.tick(market.read())
                self.assertIsNone(engine.journal.halt_reason())
                self.assertFalse(engine.arm)
                self.assertEqual(engine.verified_halt_request['outcome'],'RELEASED_READ_ONLY')
                self.assertEqual(world.count_writes(),2)
                self.assertIn('production_halt_released_read_only',[row['code'] for row in store.audits()])
                engine.journal.freeze(halt)
                with self.assertRaisesRegex(ProductionBlocked,'PRODUCTION_RECOVERY_HALT_CHANGED'):
                    engine.journal.release_halt_read_only(reason=halt,request_id=request['id'],at_ms=engine.clock())

    def test_account_observer_recovers_transient_read_without_clearing_durable_halt(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native.sqlite3'
            world,market = CapturedExchange(),CapturedMarkets()
            def make_observer(store):
                authority = object.__new__(ProductionAuthority)
                authority.live,authority.closed,authority.claimed = False,False,False
                authority.grant,authority.limits = {'accounts':IDS},None
                exchange = fake_exchange()
                bridges = {v:SignedSpotBridge(v,exchange,CREDENTIALS if v=='bitget' else {
                           k:value for k,value in CREDENTIALS.items() if k!='passphrase'},
                           authority=authority,production=True) for v in IDS}
                engine = ProductionExecution(store,bridges,market.read,authority=authority)
                engine._accounts = lambda:{v:dict(account_id=IDS[v],at_ms=time.time_ns()//1_000_000,
                    balances={asset:(amount,amount,D(0)) for asset,amount in balances.items()},
                    no_open_orders=True,taker_rate=D(0),platform_fee=None) for v,balances in world.balances.items()}
                return engine
            with closing(DurableNativeStore(path,initialize=True)) as store,closing(make_observer(store)) as observer:
                observer.tick(market.read())
                self.assertEqual(observer.state,'WAITING')
                observer.journal.freeze('VENUE_REQUEST_UNCONFIRMED')
            with closing(DurableNativeStore(path)) as store,closing(make_observer(store)) as observer:
                observer.tick(market.read())
                self.assertEqual(observer.state,'FROZEN')
                self.assertEqual(observer.projection()['durableHalt'],'VENUE_REQUEST_UNCONFIRMED')
                observer.account_at -= 16_000
                with patch.object(observer,'_accounts',side_effect=self._account_timeout()):
                    observer.tick(market.read())
                self.assertEqual(observer.state,'FROZEN')
                self.assertIsNone(observer.projection()['accounts'])
                observer.account_retry_at = 0
                observer.tick(market.read())
                self.assertEqual(observer.state,'FROZEN')
                self.assertIsNotNone(observer.projection()['accounts'])
                self.assertFalse(observer.projection()['writeEnabled'])
                self.assertEqual(observer.journal.halt_reason(),'VENUE_REQUEST_UNCONFIRMED')
                self.assertFalse(store.intentions())

    def test_protected_preflight_retries_transient_account_read_without_halting_ledger(self):
        with TemporaryDirectory() as directory, closing(DurableNativeStore(
                Path(directory)/'native.sqlite3',initialize=True)) as store:
            world,market = CapturedExchange(),CapturedMarkets()
            authority = object.__new__(ProductionAuthority)
            authority.live,authority.preflight,authority.closed = True,True,False
            authority.grant,authority.limits = {'accounts':IDS},None
            exchange = fake_exchange()
            def require_read(_,action):
                self.assertEqual(action,'read')
            with patch.object(ProductionAuthority,'require',require_read), \
                    patch('experiments.openai_arbitrage.production_run.historical_gate_trade',return_value=True), \
                    patch.object(SignedSpotBridge,'verify_gate_trade_key',
                                 side_effect=ExecutionBlocked('GATE_PERMISSION_API_UNAVAILABLE')) as permissions:
                bridges = {v:SignedSpotBridge(v,exchange,CREDENTIALS if v=='bitget' else {
                           k:value for k,value in CREDENTIALS.items() if k!='passphrase'},
                           authority=authority,production=True) for v in IDS}
                with closing(ProductionExecution(store,bridges,market.read,authority=authority)) as observer:
                    def accounts():
                        return {v:dict(account_id=IDS[v],at_ms=time.time_ns()//1_000_000,
                            balances={asset:(amount,amount,D(0)) for asset,amount in balances.items()},
                            no_open_orders=True,taker_rate=D(0),platform_fee=None) for v,balances in world.balances.items()}
                    with patch.object(observer,'_accounts',side_effect=accounts):
                        observer.tick(market.read())
                        self.assertEqual(observer.state,'WAITING')
                    observer.account_at -= 16_000
                    with patch.object(observer,'_accounts',side_effect=self._account_timeout()) as failed:
                        observer.tick(market.read())
                        observer.tick(market.read())
                        failed.assert_called_once()
                    self.assertEqual(observer.state,'ACCOUNT_PAUSED')
                    self.assertIsNone(observer.projection()['accounts'])
                    self.assertIsNone(observer.journal.halt_reason())
                    retry_at = observer.account_retry_at
                    observer.clock = lambda:retry_at
                    with patch.object(observer,'_accounts',side_effect=accounts):
                        observer.tick(market.read())
                    self.assertEqual(observer.state,'WAITING')
                    self.assertEqual(observer.reason,'PRODUCTION_GATE_MINIMUM_SCOPE_UNVERIFIED')
                    self.assertFalse(observer.projection()['writeEnabled'])
                    self.assertIsNone(observer.journal.halt_reason())
                    self.assertFalse(store.intentions())
                permissions.assert_called_once_with(IDS['gate'])
