"""One reviewed OpenAI round. Reopening a consumed run is query-only."""
from contextlib import ExitStack, closing
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, localcontext
import json
import os
import re
import stat
import sys
import time

from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.model.enums import AccountType, OrderSide, OrderStatus, TimeInForce
from nautilus_trader.model.events import AccountState, OrderFilled, OrderRejected, OrderSubmitted
from nautilus_trader.model.identifiers import AccountId, ClientOrderId, StrategyId, Symbol, TraderId
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import Currency, Price, Quantity
from integrations.nautilus.cash_balances import cash_event_balances, exchange_cash_balances
from nautilus_trader.model.orders import LimitOrder

from experiments.two_leg.market import Book, quote
from integrations.nautilus.phase2.persistence import DurableNativeStore, digest
from integrations.nautilus.recovery import NativeRecoverySession

from .mac_readonly import (ASSETS, BITGET_ALL_OPEN, GATE_ALL_OPEN, INSTRUMENTS, _all_open_zero,
                           _asset_facts, _load_pinned_sources, _uid)
from lib.fee_cost import PLATFORM_FEE_QUANTUM, PLATFORM_TOKENS, QUOTE_ASSET, estimated_fee_rate, rounded_platform_fee
from .gate_book import BookUnavailable
from .gate_feed import GateFeed
from .market import MAX_SNAPSHOT_SKEW_MS, _execution_timing, capture_execution_books, verified_gate_view
from .once_authority import OnceAuthority, OnceBlocked, _need, _no_acl
from .opening import _native_checkpoint, _native_currencies, _opening_asset_scope
from .venue_execution import (
    ExecutionBlocked, GateSubmitError, OpenAIExecutionClient, Route, SYMBOLS, SignedSpotBridge, _amount, _strict_order,
)


LEG_LIMIT = Decimal(20)
LOSS_LIMIT = Decimal(5)
# Size the validation round so even a complete loss of the estimated value of
# one unhedged leg remains within the approved estimate.
UNHEDGED_VALUE_LIMIT = LOSS_LIMIT
TERMINAL = {OrderStatus.FILLED, OrderStatus.CANCELED}
BASE = {'bitget': 'PREOPAI', 'gate': 'OPENAI'}
ZERO = Decimal(0)
PLAN_KEY = 'openai:once:plan'
FEE_COMPONENTS_KEY = 'openai:once:fee-components:'
FOK_REJECTION_KEY = 'openai:once:gate-fok-rejected:'
FOK_REJECTION_REASON = 'GATE_FOK_NOT_FILL'


@dataclass(frozen=True, repr=False)
class FinalCommit:
    authority: OnceAuthority
    action: str
    venue: str
    apply: object
    recheck: object
    record_failure: object = None


def _account_snapshot(bridge, *, verify_fee_scope=False, assets=None, expected_account=None, expected_open_id=None,
                      on_uta_scope=None, fee_status=None, before_balance=None):
    venue = bridge.venue
    assets = ASSETS[venue] if assets is None else tuple(assets)
    _need(_opening_asset_scope(venue, assets), 'OPENING_BALANCE_SCOPE_UNVERIFIED')
    balance_guard = {'before_send': before_balance} if before_balance is not None else {}
    platform_fee = None
    now_ms = time.time_ns() // 1_000_000
    if venue == 'bitget':
        info = bridge._call(Route('GET', '/api/v3/account/info'))
        permission = info.get('permissions')
        mode = info.get('permType')
        identity = _uid(info.get('userId'))
        trading = (mode in ('read_and_write', 'read-and-write', 'read-write') and type(permission) is list
                   and all(type(value) is str for value in permission) and set(permission) == {'uta_mgt', 'uta_trade'})
        workspace = bool(getattr(getattr(bridge, 'authority', None), 'workspace_install', None))
        if workspace:
            mode = mode.lower().replace('_','-') if isinstance(mode,str) else None
            names = permission if isinstance(permission, list) and all(isinstance(p,str) for p in permission) else []
            writable = mode in ('read_and_write', 'read-and-write', 'read-write')
            trading = writable and 'uta_trade' in names
            published = {'uta_mgt','uta_trade','withdraw','copy_futures_position','copy_futures_order'}
            if writable and names and set(names) <= published and not trading:
                raise OnceBlocked('BITGET_API_KEY_READ_ONLY')
        if on_uta_scope is not None:
            outcome = 'VERIFIED' if trading else 'READ_ONLY' if mode in ('readonly', 'read-only') else 'UNVERIFIED'
            on_uta_scope(identity, outcome, now_ms)
        _need(mode not in ('readonly', 'read-only'), 'BITGET_API_KEY_READ_ONLY')
        _need(workspace or trading, 'BITGET_TRADE_SCOPE_UNVERIFIED')
        fee = bridge._call(Route('GET', '/api/v3/account/fee-rate', dict(category='SPOT', symbol=bridge.symbol)))
        rate = _amount(fee.get('takerFeeRate'))
        maker_rate = fee.get('makerFeeRate')
        balance = bridge._call(Route('GET', '/api/v3/account/assets'), **balance_guard)
        if verify_fee_scope:
            def read_deduction():
                return bridge._call(Route('GET', '/api/v3/account/deduct-info'))
            deduction = fee_status(identity,read_deduction) if fee_status else read_deduction()
            mode = deduction.get('deduct')
            _need(mode in ('on', 'off'), 'BITGET_BGB_FEE_SCOPE_UNVERIFIED')
            if mode == 'on':
                platform_fee = PLATFORM_TOKENS[venue]
        for key in ('unrealisedPnl', 'usdtUnrealisedPnl', 'btcUnrealizedPnl'):
            _need(_amount(balance.get(key), signed=True) == 0, 'BITGET_SHARED_MARGIN_EXPOSURE')
        rows = _asset_facts(balance, venue, assets)
        _need(all(_amount(row.get('debt')) == 0 for row in rows.values()), 'BITGET_DEBT_UNVERIFIED')
        opened = bridge._call(Route('GET', '/api/v3/trade/unfilled-orders', BITGET_ALL_OPEN))
    else:
        fee = bridge._call(Route('GET', '/spot/fee', dict(currency_pair=bridge.symbol)))
        identity = _uid(fee.get('user_id'))
        _need(fee.get('currency_pair', bridge.symbol) == bridge.symbol, 'GATE_FEE_PRODUCT_UNVERIFIED')
        rate = _amount(fee.get('taker_fee'))
        maker_rate = fee.get('maker_fee')
        if verify_fee_scope:
            discount = fee.get('gt_discount')
            debit = fee.get('debit_fee', 0)
            _need(type(discount) is bool and type(debit) in (int, str)
                  and str(debit) in ('0', '1', '3')
                  and (str(debit) != '1' or discount) and (str(debit) != '3' or not discount),
                  'GATE_PLATFORM_FEE_SCOPE_UNVERIFIED')
            if discount:
                platform_fee = PLATFORM_TOKENS[venue]
        rows = {}
        for asset in assets:
            data = bridge._call(Route('GET', '/spot/accounts', {'currency': asset}), **balance_guard)
            rows.update(_asset_facts(data, venue, (asset,)))
        opened = bridge._call(Route('GET', '/spot/open_orders', GATE_ALL_OPEN))
    if not bridge.production:
        expected_account = bridge.authority.grant['accounts'][venue]
    _need(identity is not None and (identity==expected_account or expected_account is None
          and bridge.production and bridge.authority is not None and not bridge.authority.live)
          and set(rows) == set(assets)
          and 0 <= rate < 1, 'LIVE_ACCOUNT_OR_FEE_UNVERIFIED')
    _need(platform_fee is None or platform_fee in rows, 'PLATFORM_FEE_OPENING_BALANCE_REQUIRED')
    balances = {}
    for asset, row in rows.items():
        total, available, locked = (_amount(row.get(k)) for k in ('total', 'available', 'locked'))
        _need(total == available + locked, 'LIVE_BALANCE_COMPONENT_CONFLICT')
        balances[asset] = (total, available, locked)
    result = dict(balances=balances,no_open_orders=_all_open_zero(opened,venue),taker_rate=rate,
                  platform_fee=platform_fee,at_ms=now_ms)
    if bridge.production:
        result['account_id'] = identity
        result['maker_rate'] = maker_rate
        from .portfolio_accounts import open_quantities
        result['open_quantities'] = open_quantities(venue, opened)
        if expected_open_id is not None:
            if venue == 'bitget':
                confirmed = (opened.get('cursor') in (None, '') and len(opened['list']) == 1
                             and _uid(opened['list'][0].get('orderId')) == expected_open_id)
            else:
                confirmed = (sum(row['total'] for row in opened) == 1
                             and all(len(row['orders']) == row['total'] for row in opened)
                             and any(row['orders'] and _uid(row['orders'][0].get('id')) == expected_open_id for row in opened))
            result['only_expected_open'] = confirmed
        if venue=='gate' and verify_fee_scope:
            result['gate_fee_scope'] = dict(gtDiscount=discount,debitFee=str(debit),
                                           gtTakerRate=fee.get('gt_taker_fee'))
    return result


def _read_timed_books(snap, *, latest_gate=False, evidence=None):
    if not snap['execution_fresh']:
        blockers = (snap.get('execution_samples') or ({},))[-1].get('execution_blockers', [])
        reason = next((item for item in blockers if item != 'PAIR_UNSYNCHRONIZED'),
                      'PAIR_UNSYNCHRONIZED' if blockers else 'LIVE_BOOK_TIMING_UNVERIFIED')
        raise OnceBlocked(reason)
    now = time.time_ns() // 1_000_000
    _need(0 <= now - snap['received_at_ms'] <= MAX_SNAPSHOT_SKEW_MS, 'LIVE_BOOK_LEASE_EXPIRED')
    try:
        gate_view = verified_gate_view(snap, latest=latest_gate, evidence=evidence)
    except BookUnavailable as error:
        raise OnceBlocked(str(error)) from None
    if latest_gate:
        bitget_time = snap['markets']['bitget']['source_at_ms']
        _need(abs(gate_view.observed_at_ms - bitget_time) <= MAX_SNAPSHOT_SKEW_MS, 'PAIR_UNSYNCHRONIZED')
    books = {}
    for venue, row in snap['markets'].items():
        if venue == 'bitget':
            _need(now - row['source_at_ms'] <= MAX_SNAPSHOT_SKEW_MS
                  and now - row['response_generated_at_ms'] <= MAX_SNAPSHOT_SKEW_MS, 'LIVE_BOOK_LEASE_EXPIRED')
            bids, asks, observed_at = tuple(map(tuple, row['bids'])), tuple(map(tuple, row['asks'])), row['source_at_ms']
        else:
            bids, asks, observed_at = gate_view.bids, gate_view.asks, gate_view.observed_at_ms
        step, tick = _amount(row['quantity_step']), _amount(row['price_tick'])
        minimum = _amount(row['minimum_notional'])
        _need(step == Decimal('0.0001') and tick == Decimal('0.01' if venue == 'bitget' else '0.1'),
              'REVIEWED_PRODUCT_GRID_CHANGED')
        books[venue] = Book(bids, asks, Decimal(observed_at) / 1000, step, tick,
                            _amount(row['minimum_quantity'] or row['quantity_step']), minimum)
    return books, gate_view


def _timed_books(snap, *, latest_gate=False):
    return _read_timed_books(snap, latest_gate=latest_gate)[0]


_REVALIDATION_ATTEMPTS = 3
_REVALIDATION_SECONDS = 0.150
_REVALIDATION_RETRYABLE = {'GATE_BOOK_SEQUENCE_CHANGED', 'GATE_WS_UPDATE_PENDING'}


def _market_category(reason):
    if reason in ('GATE_BOOK_SEQUENCE_CHANGED', 'GATE_WS_UPDATE_PENDING'):
        return 'BOOK_SEQUENCE_CHANGED' if reason == 'GATE_BOOK_SEQUENCE_CHANGED' else 'BOOK_UPDATE_PENDING'
    if reason in ('GATE_BOOK_VIEW_EXPIRED', 'LIVE_BOOK_LEASE_EXPIRED', 'BITGET_SNAPSHOT_TOO_OLD'):
        return 'BOOK_READ_EXPIRED'
    if reason in ('GATE_DELAYED_UPDATE', 'GATE_LOCAL_RECEIVE_BACKLOG'):
        return 'MARKET_DATA_DELAYED'
    if reason in ('GATE_WS_DISCONNECTED', 'GATE_WS_TRANSPORT_UNVERIFIED',
                  'GATE_PONG_TIMEOUT', 'GATE_HEARTBEAT_UNVERIFIED', 'GATE_FEED_STOPPED'):
        return 'FEED_DISCONNECTED'
    if reason in ('GATE_BOOK_CONNECTION_CHANGED', 'GATE_BOOK_REGRESSION', 'GATE_BOOK_DEPTH_CHANGED',
                  'GATE_SEQUENCE_GAP', 'GATE_SEQUENCE_REGRESSION', 'GATE_SYNCING',
                  'GATE_CROSSED_OR_EMPTY_BOOK', 'GATE_STALE_BASELINE'):
        return 'BOOK_SYNC_INVALID'
    return reason


def revalidate_final_market(snap, accounts, orders, evidence, *, sold_value=None):
    """Check the fixed order terms on a current, coherent view with a short local budget."""
    started = time.monotonic()
    deadline = started + _REVALIDATION_SECONDS
    evidence['original_sequence'] = getattr(snap.get('gate_view'), 'sequence', None)
    evidence['checks'] = checks = []
    try:
        for attempt in range(_REVALIDATION_ATTEMPTS):
            check = {'attempt': attempt+1}
            checks.append(check)
            try:
                _need(time.monotonic() <= deadline, 'GATE_REVALIDATION_BUDGET_EXHAUSTED')
                read_started = time.monotonic()
                try:
                    books, view = _read_timed_books(snap, latest_gate=True, evidence=check)
                finally:
                    check['read_ms'] = round((time.monotonic()-read_started)*1000, 3)
                try:
                    _need(all(0 <= time.time_ns()//1_000_000-a['at_ms'] <= 10_000 for a in accounts.values()),
                          'LIVE_ACCOUNT_LEASE_EXPIRED')
                    if sold_value is None:
                        OnceRecovery._verify_pair(orders, snap, accounts, books)
                    else:
                        order, = orders
                        venue = order.instrument_id.venue.value.lower()
                        nominal, fee = _terms(venue, order.side.name, order.quantity.as_decimal(), books[venue],
                                              accounts[venue], order.price.as_decimal(), snap)
                        proceeds, first_fee = sold_value
                        _need(nominal + fee + first_fee - proceeds <= LOSS_LIMIT, 'LIVE_COMBINED_LOSS_LIMIT')
                except OnceBlocked:
                    check['category'] = 'REVALIDATION_RISK_REJECTED'
                    raise
                snap['gate_feed'].verify(view)
                bitget = snap['markets']['bitget']
                oldest = min(snap['received_at_ms'], bitget['source_at_ms'], bitget['response_generated_at_ms'])
                _need(time.time_ns()//1_000_000-oldest <= MAX_SNAPSHOT_SKEW_MS, 'LIVE_BOOK_LEASE_EXPIRED')
                _need(time.monotonic() <= deadline, 'GATE_REVALIDATION_BUDGET_EXHAUSTED')
            except (OnceBlocked, BookUnavailable) as error:
                reason = str(error)
                check['reason'] = reason
                check.setdefault('category', _market_category(reason))
                if reason not in _REVALIDATION_RETRYABLE:
                    raise OnceBlocked(reason) from None
                if attempt+1 == _REVALIDATION_ATTEMPTS or time.monotonic() >= deadline:
                    raise OnceBlocked('GATE_REVALIDATION_BUDGET_EXHAUSTED') from None
                time.sleep(min(0.01, max(0, deadline-time.monotonic())))
            else:
                check['category'] = 'BOOK_SEQUENCE_CHANGED' if check.get('sequence_changed') else 'BOOK_VERIFIED'
                evidence['result'] = 'PASS'
                return
    except OnceBlocked as error:
        evidence['result'] = str(error)
        raise
    except Exception:
        evidence['result'] = 'MARKET_REVALIDATION_INTERNAL_ERROR'
        raise OnceBlocked(evidence['result']) from None
    finally:
        evidence['elapsed_ms'] = round((time.monotonic()-started)*1000, 3)


def _terms(venue, side, quantity, book, account, price, snap):
    row = snap['markets'][venue]
    _need(row['buyable' if side == 'BUY' else 'sellable'] is True, 'LIVE_SIDE_UNAVAILABLE')
    sweep = quote(book, side, quantity)
    _need(sweep is not None and quantity >= book.min_qty
          and ((side == 'BUY' and sweep.limit <= price) or (side == 'SELL' and sweep.limit >= price)),
          'LIVE_DEPTH_OR_LIMIT_UNVERIFIED')
    nominal = quantity * price
    upper = nominal if side == 'BUY' else quantity * book.bids[0][0]
    standard_rate = account['taker_rate']
    token = account.get('platform_fee')
    platform_deduction = token is not None and account['balances'][token][1] > 0
    fee = upper * estimated_fee_rate(standard_rate, platform_deduction=platform_deduction)
    reserve = upper * standard_rate
    _need(book.min_notional <= nominal <= LEG_LIMIT and upper <= LEG_LIMIT
          and upper + reserve <= UNHEDGED_VALUE_LIMIT, 'LIVE_LEG_RISK_LIMIT')
    # The exchange can fall back to a regular fee when token balance is insufficient.
    _need(account['balances']['USDT'][1] >= reserve + (nominal if side == 'BUY' else ZERO)
          and (side == 'BUY' or account['balances'][BASE[venue]][1] >= quantity * (1 + account['taker_rate'])),
          'LIVE_INVENTORY_OR_FEE_RESERVE_INSUFFICIENT')
    return nominal, fee


def _choose(snap, accounts, *, bitget_first=False):
    books = _timed_books(snap)
    candidates = []
    directions = (('bitget', 'gate'),) if bitget_first else (('gate', 'bitget'), ('bitget', 'gate'))
    for sell, buy in directions:
        sb, bb = books[sell], books[buy]
        step = max(sb.step, bb.step)
        q = max(sb.min_qty, bb.min_qty, sb.min_notional / sb.bids[0][0], bb.min_notional / bb.asks[0][0])
        q = (q / step).to_integral_value(rounding=ROUND_CEILING) * step
        # Allow a few lot increments for deeper minimum-notional fills, with no
        # waiting or automatic expansion beyond either risk cap.
        for _ in range(8):
            sell_quote, buy_quote = quote(sb, 'SELL', q), quote(bb, 'BUY', q)
            if sell_quote is None or buy_quote is None:
                break
            try:
                proceeds, sf = _terms(sell, 'SELL', q, sb, accounts[sell], sell_quote.limit, snap)
                cost, bf = _terms(buy, 'BUY', q, bb, accounts[buy], buy_quote.limit, snap)
            except OnceBlocked:
                q += step
                continue
            loss = cost + sf + bf - proceeds
            if loss <= LOSS_LIMIT:
                candidates.append((loss, sell, buy, q, sell_quote.limit, buy_quote.limit))
            break
    _need(candidates, 'NO_BOUNDED_ONE_SHOT_OPPORTUNITY')
    return min(candidates)


def _position_recheck(opening, orders, fresh, fee_components=None, *, order_locks=None):
    with localcontext() as context:
        context.prec = 80
        return _project_balances(opening, orders, fresh, fee_components, order_locks)


def _fee_value(venue, fill, currency, amount):
    if currency == BASE[venue]:
        return amount * fill.last_px.as_decimal()
    if currency == QUOTE_ASSET:
        return amount
    return ZERO if not amount else None


def _project_balances(opening, orders, fresh, fee_components=None, order_locks=None):
    projected = {venue: {asset: _amount(row['total']) for asset, row in initial['balances'].items()}
                 for venue, initial in opening.items()}
    notionals, net, quote_flow = {}, ZERO, ZERO
    platform_fees = set()
    for venue, order in orders:
        value = ZERO
        for fill in (e for e in order.events if isinstance(e, OrderFilled)):
            side = 1 if fill.order_side == OrderSide.BUY else -1
            qty, px = fill.last_qty.as_decimal(), fill.last_px.as_decimal()
            projected[venue][BASE[venue]] += side * qty
            projected[venue][QUOTE_ASSET] -= side * qty * px
            value += qty * px
            net += side * qty
            quote_flow -= side * qty * px
            fees = ([(str(fill.commission.currency), fill.commission.as_decimal())] if fee_components is None
                    else fee_components[venue][str(fill.trade_id)])
            for currency, amount in fees:
                _need(currency in projected[venue], 'FEE_ASSET_NOT_IN_APPROVED_LEDGER')
                projected[venue][currency] -= amount
                if currency == PLATFORM_TOKENS[venue] and amount:
                    platform_fees.add((venue, currency))
                if currency == QUOTE_ASSET:
                    quote_flow -= amount
        notionals[venue] = notionals.get(venue, ZERO) + value
    match, differences = {}, {}
    for venue, rows in projected.items():
        match[venue], differences[venue] = {}, {}
        for asset, expected in rows.items():
            locked = _amount(opening[venue]['balances'][asset]['locked'])
            locked += (order_locks or {}).get((venue, asset), ZERO)
            total, available, actual_locked = fresh[venue]['balances'][asset]
            delta = (total - expected, available - (expected - locked), actual_locked - locked)
            if (venue, asset) in platform_fees:
                initial = _amount(opening[venue]['balances'][asset]['total'])
                expected_fee = rounded_platform_fee(initial - expected)
                match[venue][asset] = (actual_locked == locked
                    and rounded_platform_fee(initial - total) == expected_fee
                    and rounded_platform_fee(initial - locked - available) == expected_fee)
            else:
                match[venue][asset] = not any(delta)
            differences[venue][asset] = dict(zip(('total', 'available', 'locked'), map(str, delta), strict=True))
    return match, notionals, net, quote_flow, differences


class OnceRecovery:
    def __init__(self, store, authority):
        self.store, self.authority = store, authority
        self.gate = self  # OpenAIExecutionClient uses the same freeze contract.
        data = json.loads(store.load()['openai:opening'])
        self.opening = data['opening']
        _need(set(self.opening) == set(ASSETS)
              and all(self.opening[v]['account_id'] == authority.grant['accounts'][v] for v in ASSETS)
              and data['legacy']['unresolved_groups'] == data['legacy']['missing_journal_sessions'] == 0,
              'SEALED_OPENING_EVIDENCE_REQUIRED')
        _native_currencies(data['precision'])
        self.cache = store.restore_cache()
        self.session = NativeRecoverySession(self.cache)
        self.plan = None
        self.started_here = False
        self.market = self.accounts = None
        self.sold_value = None
        self.fee_components = {}
        self.acceptance_cost = None
        self.quoted_cost = None

    def fee_values(self, venue, fill):
        return [(asset, amount, _fee_value(venue, fill, asset, amount))
                for asset, amount in self.fee_components[venue][str(fill.trade_id)]]

    def freeze(self, reason):
        self.store.set_gate(False, reason)

    def load(self):
        raw = self.store.load().get(PLAN_KEY)
        if raw is not None:
            self.plan = json.loads(raw)
            _need(self.plan['run_id'] == self.authority.grant['run_id'], 'OTHER_RUN_ALREADY_CONSUMED')
        return self.plan

    def prepare(self, orders, snap, accounts, estimate):
        self.authority.require('submit')
        _need(self.plan is None and len(orders) == 2 and not self.store.intentions(), 'ONCE_RUN_ALREADY_CONSUMED')
        self._verify_pair(orders, snap, accounts, _timed_books(snap))
        self.plan = dict(run_id=self.authority.grant['run_id'], ids=[str(o.client_order_id) for o in orders],
                         initial_loss_estimate=str(estimate))
        with self.store.transaction():
            _need(PLAN_KEY not in self.store.load(), 'ONCE_RUN_ALREADY_CONSUMED')
            for order in orders:
                self.store.record_intent(order, self.plan['run_id'])
            self.store.add(PLAN_KEY, json.dumps(self.plan).encode())
            self.store.audit('openai_once_consumed', {'one_round': True, 'bp_waiver': True})
        # This process-only flag is never recovered from the database.
        self.started_here = True
        self.market, self.accounts = snap, accounts

    @staticmethod
    def _verify_pair(orders, snap, accounts, books):
        _need([o.side for o in orders] == [OrderSide.SELL, OrderSide.BUY]
              and len({o.instrument_id.venue.value for o in orders}) == 2
              and all(o.time_in_force == TimeInForce.FOK for o in orders)
              and orders[0].quantity == orders[1].quantity, 'ONCE_PAIRED_TERMS_INVALID')
        terms = []
        for order in orders:
            venue = order.instrument_id.venue.value.lower()
            _strict_order(venue, order)
            terms.append(_terms(venue, order.side.name, order.quantity.as_decimal(), books[venue],
                                accounts[venue], order.price.as_decimal(), snap))
        (proceeds, sell_fee), (cost, buy_fee) = terms
        _need(cost + sell_fee + buy_fee - proceeds <= LOSS_LIMIT, 'LIVE_COMBINED_LOSS_LIMIT')

    def guarded_submit(self, order, send, *, group_id):
        _strict_order(order.instrument_id.venue.value.lower(), order)
        self.authority.require('submit')
        cid = str(order.client_order_id)
        _need(self.started_here and self.plan and group_id == self.plan['run_id']
              and cid in self.plan['ids'], 'PERSISTED_ONCE_ORDER_REQUIRED')
        index = self.plan['ids'].index(cid)
        _need((index == 0 and order.side == OrderSide.SELL and self.sold_value is None) or
              (index == 1 and order.side == OrderSide.BUY and self.sold_value is not None), 'FIRST_LEG_NOT_RECONCILED')
        cached = self.cache.order(order.client_order_id)
        if cached is None:
            self.cache.add_order(order)

        pair = None
        market_checks = []

        def recheck():
            evidence = {'phase': 'wire' if market_checks else 'pre_dispatch'}
            market_checks.append(evidence)
            revalidate_final_market(self.market, self.accounts, (order,) if index else pair,
                                    evidence, sold_value=self.sold_value)

        def commit(wire):
            nonlocal pair
            venue = order.instrument_id.venue.value.lower()
            self.authority.require('submit')
            _need(wire.scope.exchange == venue and wire.method == 'POST', 'ONCE_FINAL_SCOPE_MISMATCH')
            self.store.verify_integrity()
            intentions = {row['client_order_id']: row for row in self.store.intentions()}
            row = intentions.get(cid)
            _need(set(intentions) == set(self.plan['ids']) and row is not None
                  and row['group_id'] == group_id and not row['dispatch_attempted']
                  and row['order_sha256'] == digest(self.store.serializer.serialize(order.events[0])),
                  'PERSISTED_ONCE_INTENT_MISMATCH')
            if index:
                _need(intentions[self.plan['ids'][0]]['dispatch_attempted'] == 1, 'FIRST_LEG_NOT_RECONCILED')
            else:
                pair = [self.store.load_order(ClientOrderId(original)) for original in self.plan['ids']]
            recheck()
            self.store.mark_dispatch_attempt(cid)
            self.freeze('openai_once_order_dispatched_query_required')

        failure_recorded = False

        def record_failure(phase, error):
            nonlocal failure_recorded
            failure_recorded = True
            reason = str(error) if isinstance(error, (OnceBlocked, ExecutionBlocked)) else type(error).__name__
            info = dict(phase=phase, reason=reason if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{1,95}', reason)
                        else 'UNVERIFIED')
            status, label = getattr(error, 'status', None), getattr(error, 'label', None)
            if type(status) is int and 100 <= status <= 599:
                info['http_status'] = status
            if type(label) is str and re.fullmatch(r'[A-Z][A-Z0-9_]{1,79}', label):
                info['exchange_label'] = label
            if isinstance(error, GateSubmitError):
                info.update(error.reply.evidence())
            self.store.audit('openai_once_submit_failure', info)

        venue = order.instrument_id.venue.value.lower()
        try:
            try:
                send(order, FinalCommit(self.authority, 'submit', venue, commit,
                                        recheck, record_failure))
            except GateSubmitError as error:
                if str(error) != FOK_REJECTION_REASON:
                    raise
                self._record_fok_rejection(order, error.reply.evidence())
        except Exception as error:
            if not failure_recorded:
                record_failure('submit', error)
            self.freeze('openai_once_delivery_unconfirmed_query_original')
            if venue == 'gate':
                # A submit with uncertain delivery can only trigger original-order reads.
                self.started_here = False
            raise OnceBlocked('ORIGINAL_ORDER_QUERY_REQUIRED') from None
        finally:
            if market_checks:
                self.store.audit('openai_once_market_revalidation', {'checks': market_checks})

    def _record_fok_rejection(self, order, evidence):
        cid = str(order.client_order_id)
        with self.store.transaction():
            fields = self.store.load()
            original = self.store.load_order(order.client_order_id)
            _need(original is not None and original.status == OrderStatus.INITIALIZED
                  and original.instrument_id == SYMBOLS['gate'] and original.time_in_force == TimeInForce.FOK
                  and 'openai:ack:' + cid not in fields and FOK_REJECTION_KEY + cid not in fields
                  and any(row['client_order_id'] == cid and row['group_id'] == self.plan['run_id']
                          and row['dispatch_attempted'] and not row['cancel_attempted']
                          for row in self.store.intentions())
                  and _verified_fok_rejection(evidence), 'GATE_FOK_REJECTION_UNVERIFIED')
            now = time.time_ns()
            account = AccountId('GATE-' + self.authority.grant['accounts']['gate'])
            identity = (original.trader_id, original.strategy_id, original.instrument_id, original.client_order_id, account)
            original.apply(OrderSubmitted(*identity, UUID4(), now, now))
            original.apply(OrderRejected(*identity, FOK_REJECTION_REASON, UUID4(), now, now))
            self.store.update_order(original)
            self.store.add(FOK_REJECTION_KEY + cid, json.dumps(evidence).encode())

    def cancel_known(self, order, report, bridge):
        self.authority.require('cancel')
        cid = str(order.client_order_id)
        _need(self.started_here and self.plan and cid in self.plan['ids'], 'CANCEL_ORIGINAL_REQUIRED')
        def commit(wire):
            self.authority.require('cancel')
            row = next((r for r in self.store.intentions() if r['client_order_id'] == cid), None)
            _need(row is not None and row['dispatch_attempted'] and row['group_id'] == self.plan['run_id']
                  and wire.scope.exchange == bridge.venue
                  and 0 <= time.time_ns() - report.ts_init <= 2_000_000_000, 'CANCEL_ORIGINAL_QUERY_EXPIRED')
            self.store.mark_dispatch_attempt(cid, cancel=True)
            self.freeze('openai_once_cancel_query_required')
        def recheck():
            _need(0 <= time.time_ns() - report.ts_init <= 2_000_000_000, 'CANCEL_ORIGINAL_QUERY_EXPIRED')
        return bridge.cancel(str(report.venue_order_id),
                             commit=FinalCommit(self.authority, 'cancel', bridge.venue, commit, recheck))

    def reconcile(self, clients, *, verify_fee_scope=False):
        self.freeze('openai_live_recovery_in_progress')
        attempted = [r for r in self.store.intentions() if r['dispatch_attempted']]
        recovered = []
        fields = self.store.load()
        self.fee_components = {}
        for row in attempted:
            cid = ClientOrderId(row['client_order_id'])
            original = self.store.load_order(cid)
            _need(original is not None and self.plan and str(cid) in self.plan['ids'], 'LIVE_ORDER_SCOPE_UNVERIFIED')
            venue = original.instrument_id.venue.value.lower()
            client = clients[venue]
            rejection = fields.get(FOK_REJECTION_KEY + str(cid))
            if rejection is not None:
                _need(venue == 'gate' and original.time_in_force == TimeInForce.FOK
                      and original.status == OrderStatus.REJECTED and original.filled_qty.as_decimal() == ZERO
                      and original.venue_order_id is None and 'openai:ack:' + str(cid) not in fields
                      and isinstance(original.last_event, OrderRejected) and original.last_event.reason == FOK_REJECTION_REASON
                      and _verified_fok_rejection(json.loads(rejection)), 'GATE_FOK_REJECTION_UNVERIFIED')
                recovered.append((venue, original))
                self.fee_components.setdefault(venue, {})
                continue
            components = {}
            report, fills = client._bundle(original, fee_components=components)
            if report.order_status not in TERMINAL and self.started_here:
                try:
                    self.cancel_known(original, report, client.bridge)
                except Exception:
                    pass
                components.clear()
                report, fills = client._bundle(original, fee_components=components)
            _need(report.order_status in TERMINAL, 'LIVE_ORDER_TERMINAL_UNCONFIRMED')
            fee_key = FEE_COMPONENTS_KEY + str(cid)
            encoded_fees = json.dumps({trade: [[asset, format(amount, 'f')] for asset, amount in fees]
                                       for trade, fees in components.items()}, sort_keys=True).encode()
            if fee_key in fields:
                stored = {trade: tuple((asset, Decimal(amount)) for asset, amount in fees)
                          for trade, fees in json.loads(fields[fee_key]).items()}
                _need(stored == components, 'LIVE_FEE_COMPONENTS_MISMATCH')
            with self.store.transaction():
                _need(self.session.engine._reconcile_execution_mass_status(client._mass([(report, fills)])),
                      'NATIVE_LIVE_RECONCILIATION_REFUSED')
                if fee_key not in fields:
                    self.store.add(fee_key, encoded_fees)
            order = self.store.load_order(cid)
            _need(order.status == report.order_status and order.filled_qty == report.filled_qty,
                  'NATIVE_LIVE_ORDER_MISMATCH')
            expected = {str(f.trade_id): (f.last_qty, f.last_px, f.commission) for f in fills}
            existing = {str(e.trade_id): (e.last_qty, e.last_px, e.commission) for e in order.events if isinstance(e, OrderFilled)}
            _need(expected == existing, 'NATIVE_LIVE_FILL_MISMATCH')
            recovered.append((venue, order))
            venue_fees = self.fee_components.setdefault(venue, {})
            _need(not (venue_fees.keys() & components.keys()), 'LIVE_DUPLICATE_TRADE_ACROSS_ORDERS')
            venue_fees.update(components)
        observations = {v: _account_snapshot(c.bridge, verify_fee_scope=verify_fee_scope,
                                             assets=self.opening[v]['balances']) for v, c in clients.items()}
        _need(all(row['no_open_orders'] for row in observations.values()), 'LIVE_OPEN_ORDERS_REMAIN')
        matches, notionals, exposure, quote_flow, differences = _position_recheck(
            self.opening, recovered, observations, self.fee_components)
        with self.store.transaction():
            fills = {}
            non_quote_fees = []
            for venue, order in recovered:
                rows = fills.setdefault(venue, [])
                for fill in (event for event in order.events if isinstance(event, OrderFilled)):
                    fees = []
                    for asset, amount, value in self.fee_values(venue, fill):
                        item = dict(amount=str(amount), asset=asset, value_usdt=None if value is None else str(value))
                        if asset == PLATFORM_TOKENS[venue]:
                            item['rounded_amount'] = str(rounded_platform_fee(amount))
                        fees.append(item)
                        if asset != QUOTE_ASSET:
                            _need(value is not None or asset == PLATFORM_TOKENS.get(venue),
                                  'FEE_CURRENCY_UNVERIFIED')
                            non_quote_fees.append(value)
                    rows.append(dict(quantity=str(fill.last_qty), price=str(fill.last_px), fee=str(fill.commission),
                                     fees=fees, trade_id=str(fill.trade_id)))
            with localcontext() as context:
                context.prec = 80
                self.quoted_cost = -quote_flow + sum((fee for fee in non_quote_fees if fee is not None), ZERO)
            self.acceptance_cost = self.quoted_cost if all(fee is not None for fee in non_quote_fees) else None
            raw = dict(matches=matches, exposure=str(exposure), observed={
                v: {a: list(map(str, b)) for a, b in row['balances'].items()} for v, row in observations.items()},
                fills=fills, exchange_minus_native=differences, platform_fee_quantum=str(PLATFORM_FEE_QUANTUM),
                quote_flow=str(quote_flow), quoted_cost_usdt=str(self.quoted_cost), acceptance_cost_only=True,
                acceptance_cost_usdt=None if self.acceptance_cost is None else str(self.acceptance_cost))
            self.store.add(f'openai:once:recovery:{time.time_ns()}', json.dumps(raw).encode())
            self.store.audit('openai_once_reconciled', {'all_balances_match': all(all(v.values()) for v in matches.values()),
                                                       'exposure_zero': exposure == 0, 'live_disabled': True})
        _need(all(all(v.values()) for v in matches.values()), 'LIVE_BALANCE_RECONCILIATION_DIFFERENCE')
        _need(all(value <= LEG_LIMIT for value in notionals.values()), 'ACTUAL_LEG_NOTIONAL_EXCEEDED')
        self._update_native_accounts(observations)
        return recovered, observations, exposure, quote_flow

    def _update_native_accounts(self, observations):
        with self.store.transaction():
            recorded = self.store.load_accounts()
            for venue, observed in observations.items():
                aid = AccountId(venue.upper() + '-' + self.authority.grant['accounts'][venue])
                account = self.cache.account(aid)
                _need(account is not None and aid in recorded, 'NATIVE_ACCOUNT_NOT_RESTORED')
                if exchange_cash_balances(recorded[aid]) == observed['balances']:
                    continue
                rows, info = cash_event_balances(observed['balances'])
                ts = observed['at_ms'] * 1_000_000
                event = AccountState(aid, AccountType.CASH, None, True, rows, [], info, UUID4(), ts, ts)
                self.store.append_account_state(event)
                account.apply(event)


def _store_path(authority):
    path = authority.state / 'native.sqlite3'
    info = path.lstat()
    _need(stat.S_ISREG(info.st_mode) and info.st_uid == authority.uid and info.st_nlink == 1
          and stat.S_IMODE(info.st_mode) == 0o600, 'APPROVED_OPENING_STORE_REQUIRED')
    paths = list(authority.state.iterdir())
    for item in paths:
        _need(item.name in {'native.sqlite3', 'native.sqlite3-wal', 'native.sqlite3-shm', 'native.sqlite3-journal',
                            'native.sqlite3.writer.lock', 'native.sqlite3.alerts.jsonl'}
              and stat.S_ISREG(item.lstat().st_mode) and item.lstat().st_uid == authority.uid
              and item.lstat().st_nlink == 1 and stat.S_IMODE(item.lstat().st_mode) == 0o600,
              'PRIVATE_STATE_ENTRY_UNVERIFIED')
    _no_acl(paths)
    return path


def _order(venue, side, qty, price, run_id, *, production=False, time_in_force=TimeInForce.FOK):
    ts = time.time_ns()
    return LimitOrder(TraderId('OPENAI-001'), StrategyId('OpenAIProduction-001' if production else 'OpenAIOnce-001'), SYMBOLS[venue],
                      ClientOrderId(run_id + '-' + venue), side, Quantity.from_str(format(qty, 'f')),
                      Price.from_str(format(price, 'f')), UUID4(), ts, time_in_force=time_in_force)


def _install_instruments(store, snap):
    books = _timed_books(snap)
    with store.transaction():
        for venue, book in books.items():
            tick, step = Price.from_str(str(book.tick)), Quantity.from_str(str(book.step))
            instrument = CurrencyPair(SYMBOLS[venue], Symbol(INSTRUMENTS[venue]), Currency.from_str(BASE[venue]),
                                      Currency.from_str('USDT'), tick.precision, step.precision, tick, step, 0, 0)
            store.add_instrument(instrument)


def _complete(coro):
    # The pinned legacy HTTPS bridge is synchronous. Avoid a listening loop or
    # task that could remain running after this one-shot program exits.
    with closing(coro):
        try:
            coro.send(None)
        except StopIteration as stop:
            return stop.value
    raise OnceBlocked('UNEXPECTED_ASYNC_EXECUTION_TASK')


def _clients(state, bridges):
    return {v: OpenAIExecutionClient(b, state, AccountId(v.upper() + '-' + state.authority.grant['accounts'][v]),
                                    loop=state.session.loop, instrument_provider=InstrumentProvider(),
                                    msgbus=state.session.msgbus, clock=state.session.clock) for v, b in bridges.items()}


def _submit(state, client, order):
    command = SubmitOrder(order.trader_id, order.strategy_id, order, UUID4(), time.time_ns(),
                          params={'group_id': state.plan['run_id']})
    _complete(client._submit_order(command))


def _execute(authority, *, bitget_first=False, preflight=False):
    exchange, _ = _load_pinned_sources(authority.package / 'sealed_legacy', owner=0)
    _need(exchange._macos_securetransport_curl_available(), 'PINNED_TLS_TRANSPORT_UNAVAILABLE')
    path = _store_path(authority)
    with closing(DurableNativeStore(path)) as store, ExitStack() as feeds:
        state = OnceRecovery(store, authority)
        try:
            already = state.load()
            if preflight:
                _need(already is None and authority.recovery, 'PREFLIGHT_REQUIRES_FRESH_STOPPED_STATE')
            if already is None:
                _need(preflight or not authority.recovery, 'RECOVERY_RUN_NOT_FOUND')
                _native_checkpoint(store, verify_seed=True)
            secrets = authority.credentials()
            bridges = {v: SignedSpotBridge(v, exchange, fields, authority=authority) for v, fields in secrets.items()}
            del secrets
            clients = _clients(state, bridges)
            if already is not None:
                # No submission or cancellation on a restarted process.
                recovered, _, residual, _ = state.reconcile(clients)
                return _result(recovered, residual, state, resumed=True)
            gate_feed = feeds.enter_context(GateFeed())
            try:
                gate_feed.wait_ready()
            except BookUnavailable as error:
                raise OnceBlocked(str(error)) from None
            accounts = {v: _account_snapshot(b, verify_fee_scope=True, assets=state.opening[v]['balances'])
                        for v, b in bridges.items()}
            _need(all(a['no_open_orders'] for a in accounts.values()), 'LIVE_OPEN_ORDERS_REMAIN')
            opening_match, _, _, _, _ = _position_recheck(state.opening, [], accounts)
            _need(all(all(v.values()) for v in opening_match.values()), 'OPENING_BALANCES_CHANGED')
            if authority.grant.get('schema') == 2:
                bridges['gate'].verify_gate_trade_key(authority.grant['accounts']['gate'])
            snap = capture_execution_books(gate_feed, before_first_order=True)
            estimated, sell, buy, qty, sell_price, buy_price = _choose(snap, accounts, bitget_first=bitget_first)
            if preflight:
                run = authority.grant['run_id']
                orders = (_order(sell, OrderSide.SELL, qty, sell_price, run),
                          _order(buy, OrderSide.BUY, qty, buy_price, run))
                revalidate_final_market(snap, accounts, orders, {})
                bitget, gate = (snap['markets'][venue] for venue in ('bitget', 'gate'))
                deadline = min(snap['received_at_ms'], bitget['source_at_ms'],
                               bitget['response_generated_at_ms'], gate['observed_at_ms']) + MAX_SNAPSHOT_SKEW_MS
                return dict(status='PREFLIGHT_PASS', live_enabled=False, deadline_ms=deadline)
            _install_instruments(store, snap)
            state.session.close()
            state.cache = store.restore_cache()
            state.session = NativeRecoverySession(state.cache)
            clients = _clients(state, bridges)
            orders = [_order(sell, OrderSide.SELL, qty, sell_price, authority.grant['run_id']),
                      _order(buy, OrderSide.BUY, qty, buy_price, authority.grant['run_id'])]
            state.prepare(orders, snap, accounts, max(estimated, ZERO))
            try:
                _submit(state, clients[sell], orders[0])
            except OnceBlocked:
                # An unknown first-leg delivery can be queried, never followed by
                # a new order, even if recovery later finds a fill.
                state.reconcile(clients)
                raise
            recovered, accounts, residual, _ = state.reconcile(clients, verify_fee_scope=True)
            if len(recovered) != 1 or recovered[0][1].status != OrderStatus.FILLED or residual != -qty:
                return _result(recovered, residual, state)
            first = recovered[0][1]
            _need(first.filled_qty == orders[1].quantity, 'FIRST_LEG_FILL_SIZE_MISMATCH')
            proceeds = sum((e.last_qty.as_decimal() * e.last_px.as_decimal()
                            for e in first.events if isinstance(e, OrderFilled)), ZERO)
            fees = []
            for fill in (event for event in first.events if isinstance(event, OrderFilled)):
                platform_debit = False
                for asset, amount, value in state.fee_values(sell, fill):
                    if value is None:
                        _need(asset == PLATFORM_TOKENS.get(sell), 'FIRST_LEG_FEE_SCOPE_UNVERIFIED')
                        platform_debit |= amount > 0
                    else:
                        fees.append(value)
                if platform_debit:
                    # This is a budget estimate for the second leg, separate from the recorded fee.
                    rate = estimated_fee_rate(state.accounts[sell]['taker_rate'], platform_deduction=True)
                    fees.append(fill.last_qty.as_decimal() * fill.last_px.as_decimal() * rate)
            state.sold_value = (proceeds, sum((max(fee, ZERO) for fee in fees), ZERO))
            refreshed = capture_execution_books(gate_feed)
            _need(not _execution_timing(refreshed, state.market['markets']['gate']), 'SECOND_LEG_BOOK_UNVERIFIED')
            state.accounts, state.market = accounts, refreshed
            try:
                _submit(state, clients[buy], orders[1])
            except OnceBlocked:
                state.reconcile(clients)
                raise
            recovered, _, residual, _ = state.reconcile(clients)
            return _result(recovered, residual, state)
        finally:
            state.freeze('openai_once_closed_live_disabled')
            state.session.close()


def _result(recovered, residual, state, *, resumed=False):
    counts = {v: 0 for v in INSTRUMENTS}
    for venue, order in recovered:
        counts[venue] = int(order.filled_qty.as_decimal() > 0)
    balanced = all(counts.values()) and residual == 0 and all(o.status == OrderStatus.FILLED for _, o in recovered)
    cost_valued = state.acceptance_cost is not None
    estimated_within_limit = _amount(state.plan['initial_loss_estimate']) <= LOSS_LIMIT
    # The limit is on the estimate. A known quoted subtotal can still disprove
    # it, while an actual debit in a platform token remains in its own currency.
    within_limit = estimated_within_limit and state.quoted_cost <= LOSS_LIMIT
    result = dict(status='PASS' if balanced and within_limit else 'NOT_READY', source='EXCHANGE_CONFIRMED',
                  filled_orders=counts, inventory_reconciled=True, exposure_zero=residual == 0,
                  fee_quote_valuation_complete=cost_valued, estimated_cost_within_limit=estimated_within_limit,
                  recovery_only=resumed, live_enabled=False)
    if any(venue == 'gate' and order.status == OrderStatus.REJECTED for venue, order in recovered):
        result['reason'] = FOK_REJECTION_REASON
    if cost_valued:
        result['cost_within_limit'] = state.acceptance_cost <= LOSS_LIMIT
    return result


def _verified_fok_rejection(evidence):
    return (isinstance(evidence, dict) and evidence.get('outcome') == 'rejected'
            and type(evidence.get('curl_exit')) is int and evidence['curl_exit'] == 0
            and evidence.get('http_status') == 400 and evidence.get('exchange_label') == 'FOK_NOT_FILL')


def main(*, bitget_first=False):
    authority = None
    outcome = dict(status='NOT_READY', reason='ONCE_AUTHORITY_REQUIRED', live_enabled=False)
    try:
        _need(len(sys.argv) == 2 and sys.argv[1] in {'--trade-once', '--recover-only', '--preflight'},
              'EXACT_MODE_REQUIRED')
        os.umask(0o077)
        preflight = sys.argv[1] == '--preflight'
        authority = OnceAuthority.open(recovery=sys.argv[1] != '--trade-once')
        outcome = _execute(authority, bitget_first=bitget_first, preflight=preflight)
    except (OnceBlocked, ExecutionBlocked) as error:
        reason = str(error)
        outcome['reason'] = (reason if re.fullmatch(r'[A-Z][A-Z0-9_]{1,95}', reason)
                             else 'OPENAI_ONCE_FROZEN_RECONCILIATION_REQUIRED')
    except Exception:
        outcome['reason'] = 'OPENAI_ONCE_FROZEN_RECONCILIATION_REQUIRED'
    finally:
        if authority is not None:
            authority.close()
    print(json.dumps(outcome))
    return 0 if outcome['status'] in ('PASS', 'PREFLIGHT_PASS') else 2


if __name__ == '__main__':
    raise SystemExit(main())
