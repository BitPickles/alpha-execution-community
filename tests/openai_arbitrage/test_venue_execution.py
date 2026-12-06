from asyncio import BaseEventLoop
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode

from nautilus_trader.accounting.accounts.cash import CashAccount
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import CancelOrder, SubmitOrder
from nautilus_trader.model.enums import AccountType, OrderSide, OrderStatus, TimeInForce
from nautilus_trader.model.events import AccountState
from nautilus_trader.model.identifiers import AccountId, ClientOrderId, Symbol, TraderId, VenueOrderId
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import AccountBalance, Currency, Money, Price, Quantity
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from experiments.openai_arbitrage.mac_readonly import AUTH, LEGACY_PATH, _load_legacy, _load_pinned_sources
from experiments.openai_arbitrage.venue_execution import (
    SYMBOLS, CaptureWire, ExecutionBlocked, OpenAIExecutionClient, SignedSpotBridge,
    Route, _live_route_allowed, _native_fills, _native_order, client_text,
)
from integrations.nautilus.phase2.persistence import DurableNativeStore, PersistenceError
from integrations.nautilus.phase2.recovery import RecoveryCoordinator
from integrations.nautilus.recovery import NativeRecoverySession
from lib.attribution import AttributionBlocked


NOW_MS = '1794151853000'
CREDENTIALS = dict(api_key='fixture_key', api_secret='fixture_secret', passphrase='fixture_passphrase')


class HTTP404(RuntimeError):
    status = 404


def fake_exchange(tamper=None):
    exchange = SimpleNamespace(http_json=None)
    def make(venue, prefix, host):
        class Client:
            def __init__(self, *, api_key, **kwargs):
                self.api_key = api_key

            def _private(self, method, path, *, query=None, payload=None):
                headers = dict.fromkeys(AUTH[venue], 'fixture-auth')
                headers['Content-Type'] = 'application/json'
                items = sorted(query.items()) if venue == 'bitget' and query else query
                url = 'https://' + host + prefix + path + ('?' + urlencode(items) if items else '')
                body = json.dumps(payload, separators=(',', ':')).encode() if payload is not None else None
                if tamper:
                    url, body, headers = tamper(url, body, headers)
                raw = exchange.http_json(method, url, headers=headers, body_bytes=body)
                return raw['data'] if venue == 'bitget' else raw
        return Client
    exchange.BitgetClient = make('bitget', '', 'api.bitget.com')
    exchange.GateClient = make('gate', '/api/v4', 'api.gateio.ws')
    return exchange


def native_order(venue, *, cid='O-fixture-123', qty='0.0100', px='770.00'):
    return TestExecStubs.limit_order(instrument=SimpleNamespace(id=SYMBOLS[venue]),
        order_side=OrderSide.SELL, price=Price.from_str(px), quantity=Quantity.from_str(qty),
        time_in_force=TimeInForce.IOC, client_order_id=ClientOrderId(cid))


def bridge(venue, replies, exchange=None):
    auth = CREDENTIALS if venue == 'bitget' else {k: CREDENTIALS[k] for k in ('api_key','api_secret')}
    wire = CaptureWire(replies)
    return SignedSpotBridge(venue, exchange or fake_exchange(), auth, capture=wire), wire


def gate_order(order, *, fill='0.0030', left='0.0070'):
    return dict(id='456789', currency_pair='OPENAI_USDT', account='unified', status='closed',
                finish_as='ioc', text=client_text('gate', order), side='sell', type='limit',
                amount=str(order.quantity), price=str(order.price), left=left, filled_amount=fill,
                time_in_force='ioc', create_time_ms=NOW_MS, update_time_ms=NOW_MS)


def gate_fill(*, amount='0.0030', price='770.10', fee='0.01'):
    return dict(id='2025', order_id='456789', currency_pair='OPENAI_USDT', side='sell', role='taker',
                price=price, amount=amount, fee=fee, fee_currency='USDT', create_time_ms=NOW_MS)


def complete(coroutine):
    with closing(coroutine):
        try:
            coroutine.send(None)
        except StopIteration as done:
            return done.value
    raise AssertionError('fixture coroutine unexpectedly suspended')


class WireTests(unittest.TestCase):
    def test_exact_signed_intents_cancel_scope_and_attribution(self):
        for venue, identifier in (('bitget', '123456'), ('gate', '456789')):
            order = native_order(venue)
            token = client_text(venue, order)
            ack = ({'code': '00000', 'data': {'clientOid': token, 'orderId': identifier}} if venue == 'bitget'
                   else {'text': token, 'id': identifier})
            fixture, wire = bridge(venue, [ack, {'code':'00000','data':{}} if venue=='bitget' else {}])
            self.assertEqual(fixture.submit(order), identifier)
            fixture.cancel(identifier)
            method, _, data = wire.requests[0]
            self.assertEqual(method, 'POST')
            body = json.loads(data)
            self.assertEqual(body['clientOid' if venue=='bitget' else 'text'], token)
            self.assertEqual(body['timeInForce' if venue=='bitget' else 'time_in_force'], 'ioc')
            self.assertNotEqual(client_text(venue, native_order(venue, cid='another')), token)
            self.assertEqual(wire.requests[1][0], 'POST' if venue=='bitget' else 'DELETE')
            self.assertNotIn(b'fixture_secret', data)

    def test_finish_during_balance_signing_stops_the_final_wire(self):
        from experiments.openai_arbitrage.once_run import _account_snapshot
        from experiments.openai_arbitrage.strategy_lifecycle import FinishReadStopped, check_wallet_read

        for venue, balance_path, replies in (
            ('bitget', '/api/v3/account/assets', [
                {'data': {'userId': '123', 'permType': 'read-write', 'permissions': ['uta_mgt', 'uta_trade']}},
                {'data': {'takerFeeRate': '0.001'}},
            ]),
            ('gate', '/spot/accounts', [{'user_id': '123', 'taker_fee': '0.001'}]),
        ):
            with self.subTest(venue=venue):
                engine = SimpleNamespace(finished_exposure=None)

                def finish_during_signature(url, body, headers):
                    if balance_path in url:
                        engine.finished_exposure = ('current-strategy', 'finish-command')
                    return url, body, headers

                fixture, wire = bridge(venue, replies, fake_exchange(finish_during_signature))
                fixture.production = True
                check_wallet_read(engine)
                with self.assertRaisesRegex(FinishReadStopped, 'PRODUCTION_CONTROL_STATE_CHANGED'):
                    _account_snapshot(fixture, before_balance=lambda: check_wallet_read(engine))
                self.assertIsNotNone(engine.finished_exposure)
                self.assertEqual(len(wire.requests), len(replies))
                self.assertFalse(any(balance_path in url for _, url, _ in wire.requests))

    def test_forbidden_request_mutation_and_bad_limits_stop_before_capture(self):
        def tamper(url, body, headers):
            return url, body[:-1] + b',"brokerId":"forbidden"}', headers
        fixture, wire = bridge('bitget', [], fake_exchange(tamper))
        with self.assertRaises(ExecutionBlocked):
            fixture.submit(native_order('bitget'))
        with self.assertRaisesRegex(ExecutionBlocked, 'ORDER_SIZE_OR_PRECISION_REFUSED'):
            fixture.submit(native_order('bitget', qty='0.9000'))
        self.assertEqual(wire.requests, [])
        with self.assertRaises(AttributionBlocked):
            SignedSpotBridge('bitget', None, {})

    def test_gate_unknown_ack_uses_finished_then_exchange_id_without_submit(self):
        order = native_order('gate')
        report = gate_order(order)
        fixture, wire = bridge('gate', [HTTP404(), [report], report])
        self.assertEqual(fixture.order(order, None), report)
        self.assertEqual([request[0] for request in wire.requests], ['GET'] * 3)
        self.assertIn('status=finished', wire.requests[1][1])
        self.assertIn('/spot/orders/456789?', wire.requests[2][1])
        missing, trace = bridge('gate', [HTTP404(), []])
        with self.assertRaisesRegex(ExecutionBlocked, 'ORIGINAL_ORDER_UNVERIFIED'):
            missing.order(order, None)
        self.assertEqual([request[0] for request in trace.requests], ['GET'] * 2)
        conflict, trace = bridge('gate', [HTTP404(), [report], dict(report, id='456790')])
        with self.assertRaisesRegex(ExecutionBlocked, 'QUERY_VENUE_ID_MISMATCH'):
            conflict.order(order, None)
        self.assertEqual([request[0] for request in trace.requests], ['GET'] * 3)

    def test_bitget_original_fill_pages_allow_explicit_terminal_null(self):
        fill = {'execId': '6622'}
        client, wire = bridge('bitget', [
            {'data': {'list': [fill], 'cursor': '6622'}},
            {'data': {'list': None, 'cursor': ''}},
        ])
        self.assertEqual(client.fills('5502'), [fill])
        self.assertEqual([request[0] for request in wire.requests], ['GET', 'GET'])
        self.assertIn('cursor=6622', wire.requests[1][1])
        for envelope in ({'list':None,'cursor':'6622'}, {'cursor':''}):
            invalid, _ = bridge('bitget', [{'data':envelope}])
            with self.subTest(envelope=envelope), self.assertRaisesRegex(ExecutionBlocked,'FILL_PAGE_UNVERIFIED'):
                invalid.fills('5502')

    def test_gate_key_permissions_use_only_the_exact_signed_get(self):
        verified = dict(key='fixture_****', user_id=456, state=1, currency_pairs=['OPENAI_USDT'],
                        ip_whitelist=['1.1.1.1'],perms=[dict(name='spot',read_only=False),
                                                        dict(name='account',read_only=True)])
        for key in ('fixture_****', CREDENTIALS['api_key']):
            with self.subTest(key_format='masked' if '*' in key else 'full'):
                good, wire = bridge('gate', [[dict(verified, key=key)]])
                good.verify_gate_trade_key('456')
                self.assertEqual(wire.requests, [('GET','https://api.gateio.ws/api/v4/account/main_keys',b'')])
        for route in (Route('POST','/account/main_keys'), Route('GET','/account/main_keys',{'x':'y'}),
                      Route('GET','/wallet/withdrawals')):
            self.assertFalse(_live_route_allowed('gate', route, 'read'))
        for change, reason in (
            (dict(key=CREDENTIALS['api_key'] + '_other'), 'GATE_ACTIVE_KEY_IDENTITY_UNVERIFIED'),
            (dict(key='fixture_密钥'), 'GATE_ACTIVE_KEY_IDENTITY_UNVERIFIED'),
            (dict(user_id=789), 'GATE_ACTIVE_KEY_IDENTITY_UNVERIFIED'),
            (dict(state=2), 'GATE_ACTIVE_KEY_IDENTITY_UNVERIFIED'),
            (dict(perms=[dict(name='withdrawal',read_only=False)]), 'GATE_KEY_PERMISSIONS_UNVERIFIED'),
            (dict(perms=[dict(name='spot',read_only=True)]), 'GATE_KEY_PERMISSIONS_UNVERIFIED'),
            (dict(key=CREDENTIALS['api_key'], perms=[dict(name='spot',read_only=False),
                                                     dict(name='account',read_only=False)]),
             'GATE_KEY_PERMISSIONS_UNVERIFIED'),
            (dict(currency_pairs=['BTC_USDT']), 'GATE_KEY_PAIR_ALLOWLIST_UNVERIFIED'),
            (dict(ip_whitelist=[]), 'GATE_KEY_IP_ALLOWLIST_UNVERIFIED'),
        ):
            bad, _ = bridge('gate', [[dict(verified, **change)]])
            with self.subTest(reason=reason), self.assertRaisesRegex(ExecutionBlocked, reason):
                bad.verify_gate_trade_key('456')

        ambiguous, _ = bridge('gate', [[verified, dict(verified, key=CREDENTIALS['api_key'])]])
        with self.assertRaisesRegex(ExecutionBlocked, 'GATE_ACTIVE_KEY_IDENTITY_UNVERIFIED'):
            ambiguous.verify_gate_trade_key('456')

    def test_actual_legacy_signers_with_dummy_credentials_on_m4(self):
        if sys.platform != 'darwin':
            self.skipTest('requires the pinned M4 legacy source')
        sealed = Path(__file__).resolve().parents[2] / 'sealed_legacy'
        for venue in SYMBOLS:
            if sealed.is_dir():
                exchange, _ = _load_pinned_sources(sealed, owner=sealed.stat().st_uid)
            else:
                exchange, _ = _load_legacy(Path.home() / LEGACY_PATH)
            order = native_order(venue)
            token = client_text(venue, order)
            ack = ({'code':'00000','data':dict(clientOid=token,orderId='123456')} if venue=='bitget'
                   else dict(text=token,id='456789'))
            fixture, wire = bridge(venue, [ack], exchange)
            self.assertTrue(fixture.submit(order).isdigit())
            self.assertEqual(len(wire.requests), 1)


class NativeReportsTest(unittest.TestCase):
    def test_cancel_timeout_queries_the_original_without_waiting_for_fees_or_resending(self):
        order = native_order('gate')
        terminal = gate_order(order)
        working = dict(terminal, status='open', finish_as='open')
        fixture, wire = bridge('gate', [working, TimeoutError(), working, terminal, terminal, [gate_fill()]])
        with TemporaryDirectory() as tmp, closing(BaseEventLoop()) as loop, \
                closing(DurableNativeStore(Path(tmp) / 'native.sqlite3', initialize=True)) as store:
            coord = RecoveryCoordinator(store, None)
            coord.cache = store.restore_cache()
            store.record_intent(order, 'fixture')
            store.mark_dispatch_attempt(str(order.client_order_id))
            store.add('openai:ack:' + str(order.client_order_id), b'456789')
            client = self._client(fixture, coord, AccountId('GATE-001'), loop)
            def command(trader):
                return CancelOrder(trader, order.strategy_id, order.instrument_id, order.client_order_id,
                                   VenueOrderId('456789'), UUID4(), 0)

            coord.gate.allow_mock()
            with self.assertRaisesRegex(ExecutionBlocked, 'CANCEL_ORIGINAL_IDENTITY_MISMATCH'):
                complete(client._cancel_order(command(TraderId('OTHER-001'))))
            self.assertFalse(wire.requests)
            cancel = command(order.trader_id)
            with self.assertRaisesRegex(ExecutionBlocked, 'VENUE_REQUEST_UNCONFIRMED'):
                complete(client._cancel_order(cancel))
            self.assertEqual(store.intentions()[0]['cancel_attempted'], 1)
            coord.gate.allow_mock()
            with self.assertRaisesRegex(PersistenceError, 'dispatch_already_attempted_query_required'):
                complete(client._cancel_order(cancel))
            self.assertFalse(complete(client._cancel_order(cancel)))
            report, fills = client._bundle(order)
            self.assertEqual((report.order_status, report.filled_qty.as_decimal()), (OrderStatus.CANCELED, Decimal('.003')))
            self.assertEqual([fill.last_qty.as_decimal() for fill in fills], [Decimal('.003')])
            self.assertEqual([m for m, _, _ in wire.requests], ['GET', 'DELETE', 'GET', 'GET', 'GET', 'GET'])
            self.assertIn('/spot/my_trades?', wire.requests[-1][1])

    def test_gate_partial_cancel_and_fills_have_exact_original_identity(self):
        order = native_order('gate')
        native = _native_order('gate', gate_order(order), order, AccountId('GATE-001'), int(NOW_MS)*1_000_000)
        self.assertEqual(native.order_status, OrderStatus.CANCELED)
        self.assertEqual(native.filled_qty.as_decimal(), Decimal('0.003'))
        self.assertEqual(len(_native_fills('gate', [gate_fill(),gate_fill()], native, 0)), 1)
        for rows in ([], [gate_fill(price='760')], [gate_fill(amount='0.002')], [gate_fill(),gate_fill(fee='0.02')]):
            with self.subTest(rows=rows), self.assertRaises(ExecutionBlocked):
                _native_fills('gate', rows, native, 0)

    def test_bitget_native_fees_preserve_direction_and_order_status(self):
        order = native_order('bitget')
        row = dict(orderId='123456',clientOid=client_text('bitget',order),symbol='PREOPAIUSDT',
                   category='SPOT',orderStatus='filled',qty=str(order.quantity),cumExecQty=str(order.quantity),
                   price=str(order.price),timeInForce='ioc',orderType='limit',side='sell',
                   createdTime=NOW_MS,updatedTime=NOW_MS)
        report = _native_order('bitget',row,order,AccountId('BITGET-001'),0)
        row = dict(orderId='123456',category='SPOT',symbol='PREOPAIUSDT',execId='2025',execQty='0.0100',
                   execPrice='771',createdTime=NOW_MS,tradeScope='taker',side='sell',feeDetail=[dict(feeCoin='USDT',fee='-0.01')])
        fills = _native_fills('bitget',[row],report,0)
        self.assertEqual(report.order_status,OrderStatus.FILLED)
        self.assertEqual(fills[0].commission.as_decimal(),Decimal('-0.01'))

    def test_restart_restores_intent_and_queries_without_resending(self):
        order = native_order('gate')
        account = AccountId('GATE-001')
        with TemporaryDirectory() as temp, closing(BaseEventLoop()) as loop:
            path = Path(temp) / 'native.sqlite3'
            lost, first_wire = bridge('gate',[TimeoutError()])
            with closing(DurableNativeStore(path,initialize=True)) as store:
                base, quote = Currency.from_str('OPENAI'), Currency.from_str('USDT')
                instrument = CurrencyPair(SYMBOLS['gate'], Symbol('OPENAI_USDT'), base, quote,
                    1, 4, Price.from_str('0.1'), Quantity.from_str('0.0001'), 0, 0)
                store.add_instrument(instrument)
                balances = [AccountBalance(Money('1', base), Money('0', base), Money('1', base)),
                            AccountBalance(Money('50', quote), Money('0', quote), Money('50', quote))]
                store.add_account(CashAccount(AccountState(account, AccountType.CASH, None, True,
                                                           balances, [], {}, UUID4(), 0, 0)))
                coord = RecoveryCoordinator(store, None)
                coord.cache = store.restore_cache()
                coord.gate.allow_mock()
                client = self._client(lost,coord,account,loop)
                command=SubmitOrder(order.trader_id,order.strategy_id,order,UUID4(),0,params={'group_id':'fixture'})
                with self.assertRaises(ExecutionBlocked):
                    complete(client._submit_order(command))
                self.assertEqual(store.intentions()[0]['dispatch_attempted'],1)
                self.assertEqual([row[0] for row in first_wire.requests],['POST'])
            resolved, second_wire = bridge('gate',[HTTP404(),[gate_order(order)],gate_order(order),[gate_fill()]])
            with closing(DurableNativeStore(path)) as store:
                coord = RecoveryCoordinator(store, None)
                coord.cache = store.restore_cache()
                client = self._client(resolved,coord,account,loop)
                mass = complete(client.generate_mass_status())
                self.assertEqual(next(iter(mass.order_reports.values())).order_status,OrderStatus.CANCELED)
                self.assertEqual([row[0] for row in second_wire.requests],['GET']*4)
                session = NativeRecoverySession(coord.cache)
                try:
                    with store.transaction():
                        self.assertTrue(session.engine._reconcile_execution_mass_status(mass))
                    persisted = store.load_order(order.client_order_id)
                    self.assertEqual(persisted.status, OrderStatus.CANCELED)
                    self.assertEqual(persisted.filled_qty.as_decimal(), Decimal('0.003'))
                    self.assertEqual(session.summary()['commands_sent'], 0)
                finally:
                    session.close()
                coord.gate.allow_mock()
                with self.assertRaises(PersistenceError):
                    complete(client._submit_order(command))
                self.assertEqual([row[0] for row in second_wire.requests],['GET']*4)

    @staticmethod
    def _client(fixture,coord,account,loop):
        clock=LiveClock()
        bus=MessageBus(TraderId('TESTER-001'),clock)
        bus.register('ExecEngine.process', lambda _: None)
        return OpenAIExecutionClient(fixture,coord,account,loop=loop,instrument_provider=InstrumentProvider(),
                                     msgbus=bus,clock=clock)


if __name__ == '__main__':
    unittest.main()
