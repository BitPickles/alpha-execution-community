"""Keyless native-event recovery proof, with no custom OMS or live connector.

The JSON envelope is a thin durable transport for Nautilus' own serialized
events. Nautilus Order.apply, Position.apply and LiveExecutionEngine own all
state transitions and fill reconciliation. This is a Phase-1 local snapshot
proof, not a production Redis/Postgres cache backend or an exchange simulator.
"""
from __future__ import annotations

import asyncio
import base64
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path

import msgspec
import nautilus_trader
from nautilus_trader.accounting.factory import AccountFactory
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import FillReport, OrderStatusReport
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.enums import LiquiditySide, OmsType, OrderStatus
from nautilus_trader.model.events import OrderInitialized, OrderFilled
from nautilus_trader.model.identifiers import ClientOrderId, TradeId, TraderId, VenueOrderId
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.orders import OrderUnpacker
from nautilus_trader.model.position import Position
from nautilus_trader.serialization.serializer import MsgSpecSerializer

PINNED_VERSION = '1.231.0'


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _serializer():
    return MsgSpecSerializer(msgspec.msgpack)


def save_native_snapshot(cache: Cache, destination: Path) -> dict:
    """Atomically save native event histories, never a hand-authored order status."""
    if nautilus_trader.__version__ != PINNED_VERSION:
        raise ValueError('unreviewed_engine_version')
    serializer = _serializer()
    pack = lambda obj: base64.b64encode(serializer.serialize(obj)).decode('ascii')
    payload = dict(schema_version=1, engine_version=PINNED_VERSION, mode='paper',
        instruments=[pack(value) for value in cache.instruments()],
        accounts=[[pack(event) for event in account.events] for account in cache.accounts()],
        orders=[[pack(event) for event in order.events] for order in cache.orders()],
        positions=[[pack(event) for event in position.events] for position in cache.positions()])
    # Include a digest of the complete native-event envelope; do not use pickle.
    envelope = dict(payload=payload, sha256=hashlib.sha256(_canonical(payload)).hexdigest())
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name+'.pending')
    with temporary.open('wb') as stream:
        stream.write(_canonical(envelope))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, destination)
    return dict(sha256=envelope['sha256'], orders=len(payload['orders']),
                positions=len(payload['positions']), engine_version=PINNED_VERSION)


def load_native_snapshot(source: Path) -> Cache:
    """Rebuild native objects with native transitions; reject duplicate/corrupt history."""
    envelope = json.loads(Path(source).read_text(encoding='utf-8'))
    payload = envelope['payload']
    if envelope.get('sha256') != hashlib.sha256(_canonical(payload)).hexdigest():
        raise ValueError('native_snapshot_digest_mismatch')
    if (payload.get('schema_version') != 1 or payload.get('mode') != 'paper' or
        payload.get('engine_version') != PINNED_VERSION or nautilus_trader.__version__ != PINNED_VERSION):
        raise ValueError('unsupported_native_snapshot')
    serializer = _serializer()
    unpack = lambda value: serializer.deserialize(base64.b64decode(value, validate=True))
    def history(values):
        events = [unpack(value) for value in values]
        ids = [str(event.id) for event in events]
        if not events or len(ids) != len(set(ids)):
            raise ValueError('duplicate_or_empty_native_history')
        return events
    cache = Cache()
    for value in payload['instruments']:
        cache.add_instrument(unpack(value))
    for values in payload['accounts']:
        events = history(values)
        account = AccountFactory.create(events[0])
        for event in events[1:]:
            account.apply(event)
        cache.add_account(account)
    for values in payload['orders']:
        events = history(values)
        if not isinstance(events[0], OrderInitialized):
            raise ValueError('order_initialization_required')
        order = OrderUnpacker.from_init(events[0])
        for event in events[1:]:
            order.apply(event)
        cache.add_order(order, position_id=order.position_id)
        if order.venue_order_id is not None:
            cache.add_venue_order_id(order.client_order_id, order.venue_order_id)
    for values in payload['positions']:
        events = history(values)
        if not isinstance(events[0], OrderFilled):
            raise ValueError('position_fill_required')
        instrument = cache.instrument(events[0].instrument_id)
        position = Position(instrument, events[0])
        for event in events[1:]:
            position.apply(event)
        cache.add_position(position, OmsType.NETTING)
    return cache


class NativeRecoverySession:
    """Recovery-only native execution engine; deliberately has no execution client.

    Reports are supplied by a controlled fixture, never pulled from a real
    account. The absence of submit/resubmit methods is a conservative Phase-1
    boundary, not a replacement for a production reconciliation gateway.
    """
    def __init__(self, cache: Cache):
        self.cache = cache
        self.clock = LiveClock()
        orders = cache.orders()
        trader_id = orders[0].trader_id if orders else TraderId('TESTER-000')
        self.msgbus = MessageBus(trader_id, self.clock)
        # Reconciliation below is synchronous. BaseEventLoop supplies native
        # queue/task bookkeeping without Windows' loopback socketpair used by
        # ProactorEventLoop. It is never run as a live I/O loop.
        self.loop = asyncio.BaseEventLoop()
        self.engine = LiveExecutionEngine(self.loop, self.msgbus, cache, self.clock)

    def reconcile(self, report) -> bool:
        return self.engine.reconcile_execution_report(report)

    def close(self):
        # dispose() does not submit cancels or flatten positions.
        self.engine.dispose()
        self.loop.close()

    def summary(self) -> dict:
        return dict(engine_version=nautilus_trader.__version__, mode='paper',
            commands_sent=int(self.engine.command_count),
            accounts=[dict(account_id=str(account.id), event_count=account.event_count,
                           balances={str(currency): str(balance) for currency,balance in account.balances_total().items()})
                      for account in self.cache.accounts()],
            orders=[dict(client_order_id=str(order.client_order_id), status=order.status.name,
                         filled_qty=str(order.filled_qty), leaves_qty=str(order.leaves_qty),
                         event_count=order.event_count,
                         commissions={str(value.currency): str(value) for value in order.commissions()})
                    for order in self.cache.orders()],
            positions=[dict(position_id=str(position.id), quantity=str(position.quantity),
                            event_count=position.event_count,
                            commissions={str(value.currency): str(value) for value in position.commissions()})
                       for position in self.cache.positions()])


def recovery_fixture(stage='submitted') -> NativeRecoverySession:
    """Construct native paper facts with the framework's own test-kit events."""
    from nautilus_trader.accounting.accounts.cash import CashAccount
    from nautilus_trader.model.currencies import BTC, USDT
    from nautilus_trader.model.enums import AccountType
    from nautilus_trader.model.events import AccountState
    from nautilus_trader.model.identifiers import AccountId
    from nautilus_trader.model.objects import AccountBalance
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.test_kit.stubs.events import TestEventStubs
    from nautilus_trader.test_kit.stubs.execution import TestExecStubs
    if stage not in {'submitted', 'partial', 'filled'}:
        raise ValueError('invalid_fixture_stage')
    instrument = TestInstrumentProvider.btcusdt_binance()
    account_id = AccountId('BINANCE-001')
    cache = Cache()
    cache.add_instrument(instrument)
    state = AccountState(account_id, AccountType.CASH, None, True,
        [AccountBalance(Money(10000, USDT), Money(0, USDT), Money(10000, USDT)),
         AccountBalance(Money(0, BTC), Money(0, BTC), Money(0, BTC))], [], {}, UUID4(), 0, 0)
    cache.add_account(CashAccount(state))
    order = TestExecStubs.market_order(instrument=instrument,
        quantity=Quantity.from_str('0.100000'), client_order_id=ClientOrderId('native-recovery-1'))
    order.apply(TestEventStubs.order_submitted(order, account_id=account_id, ts_event=1))
    cache.add_order(order)
    session = NativeRecoverySession(cache)
    if stage != 'submitted':
        session.reconcile(accepted_report(session))
        session.reconcile(fill_report(session, 'first', '0.040000', 3))
        if stage == 'filled':
            session.reconcile(fill_report(session, 'second', '0.060000', 4))
    return session


def accepted_report(session):
    order = session.cache.orders()[0]
    return OrderStatusReport(account_id=order.account_id, instrument_id=order.instrument_id,
        venue_order_id=VenueOrderId('PAPER-V1'), client_order_id=order.client_order_id,
        order_side=order.side, order_type=order.order_type, time_in_force=order.time_in_force,
        order_status=OrderStatus.ACCEPTED, quantity=order.quantity,
        filled_qty=Quantity.from_str('0.000000'), report_id=UUID4(), ts_accepted=2, ts_last=2, ts_init=2)


def fill_report(session, trade_id, quantity, timestamp):
    order = session.cache.orders()[0]
    currency = session.cache.instrument(order.instrument_id).quote_currency
    return FillReport(account_id=order.account_id, instrument_id=order.instrument_id,
        venue_order_id=VenueOrderId('PAPER-V1'), client_order_id=order.client_order_id,
        trade_id=TradeId(trade_id), order_side=order.side,
        last_qty=Quantity.from_str(quantity), last_px=Price.from_str('50000.00'),
        commission=Money('1', currency), liquidity_side=LiquiditySide.TAKER,
        report_id=UUID4(), ts_event=timestamp, ts_init=timestamp)


def run_recovery_proof(output_dir: Path) -> dict:
    """Reproduce submitted/partial/filled native recovery without sending a command."""
    output_dir = Path(output_dir)
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError('recovery_output_must_be_empty')
    output_dir.mkdir(parents=True, exist_ok=True)
    cases = []
    for stage in ('submitted', 'partial', 'filled'):
        original = recovery_fixture(stage)
        path = output_dir / (stage+'.native.json')
        try:
            before = original.summary()
            save_native_snapshot(original.cache, path)
        finally:
            original.close()
        restored = NativeRecoverySession(load_native_snapshot(path))
        try:
            loaded = restored.summary()
            if any(loaded[key] != before[key] for key in ('orders','positions','accounts')):
                raise AssertionError('native_snapshot_restore_mismatch')
            if stage == 'submitted':
                assert restored.reconcile(accepted_report(restored))
                assert restored.reconcile(fill_report(restored, 'first', '0.040000', 3))
            if stage != 'filled':
                assert restored.reconcile(fill_report(restored, 'second', '0.060000', 4))
            duplicate = fill_report(restored, 'second', '0.060000', 4)
            # For the already-filled fixture this matches the original second trade;
            # for newly completed orders it is the same immutable fill fact.
            assert restored.reconcile(duplicate)
            final = restored.summary()
            assert final['orders'][0]['status'] == 'FILLED'
            assert Decimal(final['orders'][0]['filled_qty']) == Decimal('.1')
            assert Decimal(final['positions'][0]['quantity']) == Decimal('.1')
            assert final['commands_sent'] == 0
            cases.append(dict(stage=stage, before=before, loaded=loaded, final=final))
        finally:
            restored.close()
    report = dict(passed=True, engine_version=PINNED_VERSION, cases=cases,
        scope='native event snapshot + native LiveExecutionEngine report reconciliation; no live client',
        limitations=['Not a production cache database backend', 'Not a real exchange reconnect',
                     'Recovery is query/report only; no automatic working-order resubmission',
                     'Fixture balances are reported starting balances, not reconstructed exchange cash history'])
    (output_dir/'recovery-report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    return report
