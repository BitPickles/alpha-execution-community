"""Continuous strategy, scoped signed execution and native order reconciliation."""
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext
from hashlib import sha256
import json
from random import randrange
import re
from threading import Lock
import time
from uuid import uuid4

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import CancelOrder, SubmitOrder
from nautilus_trader.model.enums import AccountType, OrderSide, OrderStatus, TimeInForce
from nautilus_trader.model.events import AccountState, OrderFilled, OrderRejected, OrderSubmitted
from nautilus_trader.model.identifiers import AccountId, ClientOrderId
from integrations.nautilus.cash_balances import cash_event_balances, exchange_cash_balances
from nautilus_trader.model.orders import OrderUnpacker

from integrations.nautilus.recovery import NativeRecoverySession
from lib.fee_cost import PLATFORM_TOKENS, QUOTE_ASSET, estimated_fee_rate

from .mac_readonly import ASSETS, BALANCE_FIELDS, OPTIONAL_OPENING_ASSETS
from .gate_book import BookUnavailable
from .market import MAX_SNAPSHOT_SKEW_MS, capture_fee_mark, capture_hedge_price_band, recent_bitget_receipt
from .opening import _native_seed, _native_currencies
from .once_authority import OnceBlocked
from .once_run import (BASE, FEE_COMPONENTS_KEY, FOK_REJECTION_KEY, FOK_REJECTION_REASON, FinalCommit,
                       _account_snapshot, _complete, _install_instruments, _order, _position_recheck,
                       _read_timed_books, _verified_fok_rejection)
from .production_authority import ProductionAuthority, historical_gate_trade, is_production_authority
from .production_controls import (BALANCE_ACTIONS, COMMAND, GROUP_ACTIONS, PAIR_HALTS, READ_RETRY, RECOVERY_RETRY_MS, START_ACTIONS,
                                  OperatorControls, approval_proposal, canonical, group_alias, order_alias,
                                  read_control, recovery_plan, require_current_remainder_consent, strategy_scope, strategy_settings)
from .production_cover import cover_originals, is_cover
from . import owner_exposure, production_remainder
from .production_alerts import WriteAlert
from .production_hedge import first_leg_selection, hedge_price
from .production_journal import (ACCOUNT_LEDGER_HALT, ACTIVE, BITGET_MANUAL_ASSETS, BITGET_MANUAL_QUOTE_DELTA,
                                 ENDED_HEDGE_HALT, HEDGE_TERMS_FAILURE, HEDGE_TERMS_HALT,
                                 COMPLETED, LEASE_TIMEOUT, OWNER_CHECK_HALTS, PROFIT_SHORTFALL_HALT, PROFIT_SHORTFALL_LIMIT, ProductionJournal)
from .production_policy import (BP, DIRECTIONS, MAX_LEG, MAX_QUANTITY, MIN_LEG, ONE, QUANTITY_GRID, ZERO, Fee, Inventory,
                                allocated_quote, declared_rules, observed_terms, production_terms)
from .production_risk import (ApprovedLimits, DEPTH_FIRST_HEDGE, HEDGE_REPRICE_WAIT_MS,
                              ProductionBlocked, hedge_floor_bp, optional_total, require, smaller_cap, within_cap)
from .venue_execution import (ExecutionBlocked, GatePermissionUnavailable, GateSubmitError,
                              OpenAIExecutionClient, SignedSpotBridge, VenueRequestUnconfirmed)


TERMINAL = {OrderStatus.FILLED,OrderStatus.CANCELED,OrderStatus.REJECTED,OrderStatus.EXPIRED}
ACCOUNT_REFRESH_MS = 15_000
OWNER_BALANCE = 'openai:production:owner-balance:'
ACCOUNT_LEASE_MS = 30_000
ACCOUNT_READ_INTERVAL_S = 1.0
REPORTING_DAY_MS = 24 * 3_600_000
BEIJING_OFFSET_MS = 8 * 3_600_000
RETRY_BASE_MS = 2_000
RETRY_MAX_MS = 60_000
FEE_MARK = 'openai:production:fee-mark:'
NATIVE_FILL_HALT = 'PRODUCTION_NATIVE_FILL_MISMATCH'
ABANDON_UNSENT_ENTRY = ('PRODUCTION_FINAL_OPPORTUNITY_CHANGED','PRODUCTION_FINAL_BOOK_RECHECK_EXHAUSTED')
MARKET_LEASE_FAILURES = {'LIVE_BOOK_TIMING_UNVERIFIED','LIVE_BOOK_LEASE_EXPIRED','PAIR_UNSYNCHRONIZED',
    'PRODUCTION_FINAL_BOOK_EXPIRED','BITGET_TIMING_UNVERIFIED','BITGET_LOCAL_CLOCK_INCONSISTENT',
    'BITGET_RESPONSE_OUTSIDE_REQUEST_WINDOW','BITGET_SNAPSHOT_TOO_OLD'}
FEE_VALUATION_PENDING = {'FEE_MARK_UNAVAILABLE', 'FEE_MARK_EXPIRED', 'FEE_MARK_DEPTH_UNAVAILABLE',
                         'FEE_MARK_DEPTH_UNVERIFIED'}
ORIGINAL_PENDING = {'PRODUCTION_ORIGINAL_ORDER_OPEN','ORIGINAL_ORDER_UNVERIFIED',
                    'GATE_ORDER_NOT_FOUND_UNVERIFIED','GATE_FINISHED_HISTORY_UNVERIFIED',
                    'FILL_HISTORY_INCOMPLETE'} | FEE_VALUATION_PENDING


class MarketPause(RuntimeError):
    """Temporary evidence failure within the reviewed public market path."""


def _market_reason(snapshot):
    reasons = (snapshot.get('execution_samples') or ({},))[-1].get('execution_blockers',())
    return next((reason for reason in reasons if reason!='PAIR_UNSYNCHRONIZED'),
                next(iter(reasons),'LIVE_BOOK_TIMING_UNVERIFIED'))


def _opening(accounts):
    return {venue: dict(account_id=row['account_id'],observed_at_ms=row['at_ms'],balances={
        asset:dict(zip(BALANCE_FIELDS,map(str,balance),strict=True)) for asset,balance in row['balances'].items()})
        for venue,row in accounts.items()}


def _fees(accounts):
    fees = {}
    for venue,row in accounts.items():
        token = row['platform_fee']
        require(token is None or row['balances'][token][1]>ZERO, 'PRODUCTION_FEE_ASSET_UNAVAILABLE')
        rate = estimated_fee_rate(row['taker_rate'],platform_deduction=token is not None)*BP
        fees[venue] = {'buy':Fee(rate,'third' if token else 'base'),
                       'sell':Fee(rate,'third' if token else 'quote')}
    return fees


def _estimated_net_profit(terms):
    with localcontext() as context:
        context.prec = 80
        proceeds,cost=terms.comparable_cash()
        return proceeds-cost


def _fill_facts(fill):
    return (fill.last_qty,fill.last_px,fill.commission,fill.ts_event,fill.liquidity_side)


def _filled_notional(order):
    return sum((fill.last_qty.as_decimal()*fill.last_px.as_decimal()
                for fill in order.events if isinstance(fill,OrderFilled)),ZERO)


def _verify_native_order(order, report, fills):
    require(order is not None and order.status==report.order_status and order.filled_qty==report.filled_qty
            and order.venue_order_id==report.venue_order_id, 'PRODUCTION_NATIVE_ORDER_MISMATCH')
    events = [e for e in order.events if isinstance(e,OrderFilled)]
    expected = {f.trade_id:_fill_facts(f) for f in fills}
    observed = {e.trade_id:_fill_facts(e) for e in events}
    require(len(expected)==len(fills)==len(events)==len(observed) and expected==observed,NATIVE_FILL_HALT)


class ProductionExecution:
    """One native group at a time, with the same final-wire checks in capture tests."""

    def __init__(self, store, bridges, read_book, *, authority=None, accounts=None, limits=None, clock=None, funnel=None,
                 account_read_wait=None):
        require(set(bridges)==set(BASE) and all(type(b) is SignedSpotBridge and b.production and b.venue==venue
                and b.authority is authority for venue,b in bridges.items()), 'PRODUCTION_SCOPED_BRIDGES_REQUIRED')
        self.fixture = all(b.capture is not None for b in bridges.values())
        require((self.fixture and authority is None and accounts is not None and type(limits) is ApprovedLimits)
                or (is_production_authority(authority) and limits is None and accounts is None
                    and all(b.capture is None for b in bridges.values())), 'PRODUCTION_AUTHORITY_SCOPE_INVALID')
        self.store, self.bridges, self.read_book, self.authority = store,bridges,read_book,authority
        self.pair_reservation_path = store.path.parent / 'pair-reservations.sqlite3' if hasattr(store,'path') else None
        self.portfolio = None
        managed = getattr(authority,'managed',False)
        self.account_observer = authority is not None and not authority.live
        self.read_only = self.account_observer or (authority is not None and
                        (authority.preflight or getattr(authority,'restart_read_only',False)))
        self.ids = accounts.copy() if self.fixture else authority.grant['accounts'].copy()
        self.limits = limits if self.fixture else authority.limits
        self.clock = clock or (lambda: time.time_ns()//1_000_000)
        self.journal = ProductionJournal(store)
        self.write_alert = WriteAlert(store)
        self.operator = OperatorControls(self) if managed else None
        self.operator_review = None
        self.owner_account_sample = None
        self.finished_exposure = None
        self.owner_retained = bool(read_control(store.load(),owner_exposure.CARRIED))
        self.selected_settings = None
        self.strategy_settings_invalid = False
        if self.operator is not None:
            authority.bind_operator(self.operator)
            try:
                self._load_strategy_settings()
            except (KeyError, TypeError, ValueError, ProductionBlocked):
                self.strategy_settings_invalid = True
        if authority is not None and authority.live:
            self.write_alert.reset_verification('PRODUCTION_FRESH_ACTIVATION_REQUIRED')
        self.gate = self
        self.session = None
        self.cache = None
        self.accounts = None
        self.arm = self.fixture
        self.gate_trade_evidence = not self.fixture and not getattr(authority,'workspace_install',None) and historical_gate_trade()
        self.gate_key_scope = 'NOT_CHECKED'
        self.gate_key_scope_evidence = None
        self.key_scope_checks = {}
        self.startup_complete = False
        self.native_startup = None
        self.state = 'STARTING'
        self.reason = None
        self.exposure = None
        self.last_pnl = None
        self.platform_fees = {}
        self.orders_uncertain = False
        self.display_original_check = False
        self.display_last_originals = None
        self.reconciled_remainder = None
        self.last_recovery_at = 0
        self.recovery_retry_at = 0
        self.account_at = 0
        self.account_retry_at = 0
        self.account_read_failures = 0
        self._account_read_wait = account_read_wait
        self._next_account_read = 0.0
        self.recovery_failures = 0
        self.resume_check_required = False
        self.fee_recovery_group = None
        self.operator_ready_market_at = None
        self.workspace_market = None
        self.last_completed_cycle_ms = None
        self.hedge_progress = None
        self.paired_balance = None
        self.entry_hedge_evidence = None
        self.verified_halt_request = None
        self.halt_review_at = 0
        self.balance_mismatch = None
        self.manual_quote_delta = Decimal(store.load().get(BITGET_MANUAL_QUOTE_DELTA, b'0').decode())
        self.gate_external_quote = Decimal(store.load().get(OWNER_BALANCE+'gate-quote', b'0').decode())
        require(self.manual_quote_delta.is_finite() and self.gate_external_quote.is_finite()
                and self.gate_external_quote >= ZERO, 'PRODUCTION_MANUAL_BALANCE_EVIDENCE_INVALID')
        self.last_request_failure = None
        self.budget_epoch = None
        self._final_check = None
        self._tick_lock = Lock()
        self.funnel = funnel
        self.funnel_mode = 'CAPTURE' if self.fixture else 'READ_ONLY' if self.read_only and not managed else 'EXECUTION'

    def _accounts(self, *, working=None):
        from .strategy_lifecycle import check_wallet_read
        wait = self._account_read_wait
        if wait is not None and wait(max(0.0, self._next_account_read - time.monotonic())):
            raise MarketPause('PRODUCTION_WORKER_STOPPING')
        check_wallet_read(self)
        started = time.monotonic()
        try:
            peers = self.portfolio.snapshot() if self.portfolio else None
            fee_status = None
            if self.portfolio and wait is not None:
                def fee_status(uid,read):
                    return self.portfolio.fee_status(self.pair_reservation_path.parent,uid,read,wait,ACCOUNT_READ_INTERVAL_S)
            venue = working.instrument_id.venue.value.lower() if working is not None else None
            rows = {v:_account_snapshot(bridge,verify_fee_scope=True,expected_account=self.ids.get(v),
                                      assets=ASSETS[v]+OPTIONAL_OPENING_ASSETS[v],
                                      on_uta_scope=self._uta_scope if v == 'bitget' else None,
                                      before_balance=lambda:check_wallet_read(self),
                                      fee_status=fee_status if v=='bitget' else None,
                                      expected_open_id=str(working.venue_order_id) if v == venue else None)
                    for v,bridge in self.bridges.items()}
        except VenueRequestUnconfirmed as error:
            if error.evidence['venue'] == 'bitget' and error.evidence['endpoint'] == '/api/v3/account/info':
                self.key_scope_checks['bitget'] = (self.ids.get('bitget'), dict(
                    state='LOOKUP_DENIED' if error.permission_denied else 'UNAVAILABLE',
                    checkedAtMs=self.clock(), httpStatus=error.evidence['httpStatus']))
            error.account_snapshot = True
            raise
        finally:
            if wait is not None:
                # Both account snapshots include Bitget's 1/sec/UID deduction-status endpoint.
                self._next_account_read = time.monotonic() + ACCOUNT_READ_INTERVAL_S
        check_wallet_read(self)
        if self.portfolio:
            self.portfolio.observe(peers, rows, working)
        require(all(row.get('only_expected_open') is True if v == venue else row['no_open_orders']
                    for v,row in rows.items()), 'PRODUCTION_OPEN_ORDERS_REMAIN')
        ids = {v:r['account_id'] for v,r in rows.items()}
        require(not self.ids or self.ids==ids, 'PRODUCTION_ACCOUNT_ID_CHANGED')
        require((time.monotonic()-started)*1000<=ACCOUNT_LEASE_MS
                and all(0<=time.time_ns()//1_000_000-row['at_ms']<=ACCOUNT_LEASE_MS for row in rows.values()),
                'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
        self.owner_account_sample = owner_exposure.totals(rows)
        return rows

    def _refresh_native(self):
        if self.session is not None:
            self.session.close()
        self.cache = self.store.restore_cache()
        self.session = NativeRecoverySession(self.cache)
        self.clients = {v:OpenAIExecutionClient(bridge,self,AccountId(v.upper()+'-'+self.ids[v]),
                           loop=self.session.loop,instrument_provider=InstrumentProvider(),
                           msgbus=self.session.msgbus,clock=self.session.clock) for v,bridge in self.bridges.items()}
        for client in self.clients.values():
            _complete(client._connect())

    def _local_opening(self):
        native = self.store.load_accounts()
        result = {}
        for venue,identifier in self.ids.items():
            account = native.get(AccountId(venue.upper()+'-'+identifier))
            require(account is not None, 'PRODUCTION_NATIVE_ACCOUNT_REQUIRED')
            result[venue] = dict(balances={asset:dict(zip(BALANCE_FIELDS,map(str,values),strict=True))
                for asset,values in exchange_cash_balances(account).items()})
        return self.portfolio.opening(self.store, result) if self.portfolio else result

    def _balance_differences(self, rows):
        current, saved = _opening(rows), self._local_opening()
        return self._balance_changes(current,saved)

    @staticmethod
    def _balance_changes(current, saved):
        differences = {}
        for venue in saved:
            live, native = current[venue]['balances'], saved[venue]['balances']
            assets = [asset for asset in sorted(live.keys() | native.keys())
                      if asset not in live or asset not in native or any(
                          Decimal(live[asset][field]) != Decimal(native[asset][field]) for field in BALANCE_FIELDS)]
            if assets:
                differences[venue] = assets
        return differences

    def _accept_accounts(self, rows):
        self.accounts, self.account_at = rows,min(row['at_ms'] for row in rows.values())
        self.account_retry_at = 0

    def _transition(self, state, reason):
        expects_writes = (self.operator.preference()=='RUN' if self.operator is not None else
                          self.authority is not None and self.authority.live and not self.authority.preflight)
        if (expects_writes or self.operator is not None and self.journal.halt_reason()) and reason and (
                state != 'WAITING' or not self.arm):
            group = self.journal.active()
            self.write_alert.stop(reason,self.clock(),replace_current=reason==PROFIT_SHORTFALL_HALT,
                                  group_id=group_alias(group['group']) if group else None)
        if (state,reason)!=(self.state,self.reason):
            self.store.audit('production_reliability_transition',dict(previous=self.state,state=state,reason=reason,
                atMs=self.clock(),writeEnabled=False if state!='WAITING' else bool(self.arm and not self.fixture)))
        self.state,self.reason = state,reason

    def _delay(self, failures):
        return min(RETRY_MAX_MS,RETRY_BASE_MS*2**min(failures-1,5)+randrange(501))

    def _reconcile_idle(self):
        fields, orders, _ = self.store.load_order_snapshot()
        require(not self.journal.active(fields=fields) and not any(order.is_open for order in orders.values()),
                'PRODUCTION_NATIVE_ORDER_REMAINS')
        rows = self._accounts()
        differences = self._observe_idle_balances(rows)
        require(not differences, ACCOUNT_LEDGER_HALT)
        self.exposure = ZERO
        self.orders_uncertain = False
        self._accept_accounts(rows)

    def _observe_idle_balances(self, rows):
        current, saved = _opening(rows), self._local_opening()
        differences = self._balance_changes(current, saved)
        if differences:
            balances = {}
            for venue, assets in differences.items():
                balances[venue] = {}
                for asset in assets:
                    ledger = saved[venue]['balances'].get(asset)
                    exchange = current[venue]['balances'].get(asset)
                    delta = None if ledger is None or exchange is None else {
                        key: str(Decimal(exchange[key]) - Decimal(ledger[key])) for key in BALANCE_FIELDS}
                    balances[venue][asset] = dict(ledger=ledger, exchange=exchange, delta=delta)
            self.balance_mismatch = dict(assetsByVenue=differences, balancesByVenue=balances,
                                         observedAtMs=min(row['at_ms'] for row in rows.values()))
            if self.portfolio and all(row['delta'] is not None for assets in balances.values() for row in assets.values()):
                self.portfolio.pending_locks(rows,{v:{a:r['delta'] for a,r in assets.items()} for v,assets in balances.items()})
        else:
            self.balance_mismatch = None
        if self.operator is not None and differences:
            self._prepare_operator_balance(rows,differences)
        elif self.operator is not None:
            self.operator_review = None
        if self.operator is not None:
            fields = self.store.load()
            dismissed = read_control(fields,OWNER_BALANCE+'dismissed')
            if dismissed:
                bound = self.operator.workspace.current(fields)
                if not bound or self.owner_balance(bound,fields)['review'] != dismissed:
                    self.store.add(OWNER_BALANCE+'dismissed',canonical(None))
        return differences

    def _uta_scope(self, identity, outcome, stamp):
        self.key_scope_checks['bitget'] = (identity, dict(state=outcome, checkedAtMs=stamp))

    def _verify_gate(self):
        if getattr(self.authority, 'workspace_install', None):
            # The selected generation is checked by the account center at signer handoff
            # and every execution lease. A signed balance/fee read verifies the native UID.
            self.gate_key_scope, self.gate_key_scope_evidence = 'ACCOUNT_CENTER', None
            self.key_scope_checks['gate'] = (self.ids['gate'], dict(state='UNVERIFIED', checkedAtMs=self.clock()))
            return
        try:
            self.bridges['gate'].verify_gate_trade_key(self.ids['gate'])
        except ExecutionBlocked as error:
            self.gate_key_scope = str(error)
            self.gate_key_scope_evidence = error.evidence if isinstance(error,GatePermissionUnavailable) else None
            http = (self.gate_key_scope_evidence or {}).get('httpStatus')
            outcome = ('LOOKUP_DENIED' if http in (401,403) else 'UNAVAILABLE' if self.gate_key_scope_evidence
                       else 'UNVERIFIED')
            self.key_scope_checks['gate'] = (self.ids['gate'], dict(state=outcome, checkedAtMs=self.clock(), httpStatus=http))
            raise
        self.gate_key_scope,self.gate_key_scope_evidence = 'VERIFIED',None
        self.key_scope_checks['gate'] = (self.ids['gate'], dict(state='VERIFIED', checkedAtMs=self.clock()))

    def _market_read(self):
        snapshot = self.read_book()
        self.workspace_market = snapshot
        if not snapshot['execution_fresh']:
            raise MarketPause(_market_reason(snapshot))
        return snapshot

    def startup(self):
        fields = self.store.load()
        opening = fields.get('openai:opening')
        if opening is None:
            require(not self.store.intentions() and not self.store.load_accounts(), 'PRODUCTION_OPENING_HISTORY_MISSING')
            if getattr(self.authority,'workspace_install',None):
                require(self.read_only and self.authority.preflight and self.authority.managed
                        and self.authority.owner_grant is None,'WORKSPACE_EMPTY_STORE_REQUIRED')
                self._verify_gate()
            else:
                require(self.authority is None or not self.authority.live or self.gate_trade_evidence,
                        'PRODUCTION_PRIOR_EXECUTION_UNRECONCILED')
            rows = self._accounts()
            previous = self._accounts()
            require(all(rows[v]['balances']==previous[v]['balances'] and rows[v]['account_id']==previous[v]['account_id']
                        for v in rows), 'PRODUCTION_OPENING_NOT_STABLE')
            self.ids = {v:r['account_id'] for v,r in rows.items()}
            with self.store.transaction():
                try:
                    _install_instruments(self.store,self._market_read())
                except OnceBlocked as error:
                    if str(error) in MARKET_LEASE_FAILURES or str(error).startswith('GATE_'):
                        raise MarketPause(str(error)) from None
                    raise
                _native_seed(self.store,_opening(rows),{'source':'CURRENT_AUTHENTICATED_GET'})
                if self.portfolio:
                    require(all(rows[v]['peer_flows']==previous[v]['peer_flows'] for v in rows),
                            'PRODUCTION_OPENING_NOT_STABLE')
                    self.portfolio.checkpoint(self.store, rows)
            self.native_startup = 'SEEDED_FROM_SIGNED_GET'
        else:
            self.arm = False
            seed = json.loads(opening)
            _native_currencies(seed['precision'])
            recovered_ids = {v:r['account_id'] for v,r in seed['opening'].items()}
            require(not self.ids or self.ids==recovered_ids, 'PRODUCTION_NATIVE_ACCOUNT_CHANGED')
            self.ids = recovered_ids
            # A retry may read the opening this engine wrote before a later check failed.
            if self.native_startup is None:
                self.native_startup = 'RESTORED_NATIVE_LEDGER'
        if self.authority is not None and not self.authority.live and not self.authority.grant['accounts']:
            self.authority.bind_observed_accounts(self.ids)
        self._refresh_native()
        fields=self.store.load()
        if self.operator is not None:
            from .strategy_lifecycle import marker
            bound=self.operator.workspace.current(fields)
            control=marker(fields,bound['decision']) if bound else None
            if control and control['mode']=='FINISH':
                plan=self.journal.active(fields=fields)
                require(not plan or plan.get('strategyVersion')==bound['decision'],'WORKSPACE_BINDING_CHANGED')
                self.finished_exposure=(bound['decision'],control['id'],None)
                self.arm,self.resume_check_required=False,True
                self.startup_complete=True
                return
        if self.journal.active():
            if self.journal.active().get('hedgePolicy') == DEPTH_FIRST_HEDGE:
                self.startup_complete = True
                return
            try:
                self._recover()
            except VenueRequestUnconfirmed as error:
                active = self.journal.active()
                if (not active or self.operator is None or not self.read_only
                        or not getattr(self.authority,'workspace_install',None)
                        or error.evidence.get('method')!='GET'
                        or error.evidence.get('group')!=group_alias(active['group'])):
                    raise
                # The writer and original identities were restored. Only exchange evidence is pending.
                self.accounts,self.exposure,self.orders_uncertain = None,None,True
                self.last_request_failure = dict(error.evidence,accountSnapshot=False,atMs=self.clock())
                self.store.audit('production_request_failure',self.last_request_failure)
                self.operator.pause('UNFINISHED_PAIR')
                self.journal.require_operator_for_unfinished()
                self.startup_complete = True
                self._transition('ORDER_RECOVERY',str(error))
                return
            if self.journal.active():
                if self.read_only and self.authority is not None and self.authority.preflight:
                    self._verify_gate()
                self.startup_complete = True
                if self.operator is not None:
                    self.operator.pause('UNFINISHED_PAIR')
                self.freeze('PRODUCTION_ORIGINAL_EXPOSURE_REMAINS')
                return
        self._reconcile_idle()
        halt = self.journal.halt_reason()
        if not halt:
            self.journal.confirm_startup(balances_match=True,no_open_orders=True)
            if self.fixture:
                self.budget_epoch = self.journal.bind_budget_epoch(self.limits)
        if self.authority is not None and self.authority.live and (not halt or self.read_only):
            # A key-management GET is a separate least-privilege check.
            # A protected preflight can run this check while the halt stays latched.
            try:
                self._verify_gate()
            except ExecutionBlocked as error:
                # Keep existing protected read-only evidence visible if the
                # key-management API is unavailable. It cannot arm anything.
                if not self.read_only or isinstance(error,GatePermissionUnavailable) and error.retryable_read:
                    raise
                self.reason = 'PRODUCTION_GATE_MINIMUM_SCOPE_UNVERIFIED'
            else:
                if self.read_only:
                    self.reason = halt or ('PRODUCTION_PROTECTED_PREFLIGHT_ONLY' if self.operator is None else None)
                else:
                    try:
                        if self.limits.replace_unused_budget:
                            self._arm_with_updated_budget()
                        else:
                            self.budget_epoch = self.journal.bind_budget_epoch(self.limits)
                            self.arm = self.authority.arm_once()
                    except MarketPause:
                        raise
                    except (OSError,RuntimeError) as error:
                        self.arm = False
                        if str(error)=='PRODUCTION_WRITE_AUTHORIZATION_EXPIRED':
                            raise
                        if str(error) in ('PRODUCTION_BUDGET_CHANGE_UNVERIFIED','PRODUCTION_CAPITAL_LIMIT',
                                          'PRODUCTION_LOSS_LIMIT','PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED'):
                            raise
                        raise ProductionBlocked('PRODUCTION_WRITE_AUTHORIZATION_REVOKED') from error
                    if not self.arm:
                        self.reason = 'PRODUCTION_FRESH_ACTIVATION_REQUIRED'
        if halt:
            self.account_read_failures = 0
            self.arm = False
        self.startup_complete = True
        self._transition('FROZEN' if halt else 'WAITING',halt or self.reason)

    def _arm_with_updated_budget(self):
        inventory = self._strategy_inventory(observation=True)
        def verify(snapshot, _):
            require(0<=self.clock()-self.account_at<=ACCOUNT_LEASE_MS,'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
            self.limits.check_resume(allocated_capital=self._allocated(snapshot,inventory),exposure=self.exposure,
                                     realized_daily_loss=self.journal.daily_losses(self.clock()))
        self._final_market(verify)
        if self.authority.arm_once():
            self._require_submit()
            self.budget_epoch = self.journal.bind_budget_epoch(self.limits,
                reconciled_quote={venue:row.quote for venue,row in inventory.items()})
            self.arm = True

    def freeze(self, reason, *, account_read_venue=None):
        code = str(reason).upper()
        if not re.fullmatch('[A-Z][A-Z0-9_]{1,95}',code):
            code = 'PRODUCTION_EXECUTION_UNVERIFIED'
        self.fee_recovery_group = None
        self.arm = False
        if self.journal.active() and code not in ('PRODUCTION_ORIGINAL_EXPOSURE_REMAINS',
                    'PRODUCTION_FIRST_LEG_EXPOSURE_UNVERIFIED','PRODUCTION_SECOND_LEG_EXPOSURE_REMAINS',
                    'PRODUCTION_HEDGE_EXACT_QUANTITY_UNAVAILABLE','PRODUCTION_HEDGE_TERMS_REJECTED', ENDED_HEDGE_HALT):
            self.exposure = None
            self.orders_uncertain = True
        if code in ('PRODUCTION_OPEN_ORDERS_REMAIN','PRODUCTION_NATIVE_ORDER_REMAINS',
                    ACCOUNT_LEDGER_HALT,'PRODUCTION_ACCOUNT_ID_CHANGED',
                    'LIVE_ACCOUNT_OR_FEE_UNVERIFIED','LIVE_BALANCE_COMPONENT_CONFLICT'):
            self.accounts = None
            self.exposure = None
            self.orders_uncertain = True
        self.journal.freeze(code,account_read_venue=account_read_venue)
        if self.operator is not None:
            self.journal.require_operator_for_unfinished()
            self.operator.pause(code)
        self._transition('FROZEN',self.journal.halt_reason())

    def close(self):
        self.arm = False
        if self.authority is not None:
            self.authority.close()
        if self.session is not None:
            self.session.close()
            self.session = None

    def _handle_fok_rejection(self, order, reply):
        proof = reply.evidence()
        cid = str(order.client_order_id)
        require(_verified_fok_rejection(proof) and order.status==OrderStatus.INITIALIZED
                and any(o.client_order_id==order.client_order_id for o in self.journal.recovery_orders()),
                'PRODUCTION_GATE_FOK_REJECTION_UNVERIFIED')
        now = time.time_ns()
        account = AccountId('GATE-'+self.ids['gate'])
        identity = (order.trader_id,order.strategy_id,order.instrument_id,order.client_order_id,account)
        with self.store.transaction():
            order.apply(OrderSubmitted(*identity,UUID4(),now,now))
            order.apply(OrderRejected(*identity,FOK_REJECTION_REASON,UUID4(),now,now))
            self.store.update_order(order)
            self.store.add(FOK_REJECTION_KEY+cid,json.dumps(proof).encode())

    def guarded_submit(self, order, send, *, group_id):
        fields = self.store.load()
        first_venue_close = self.journal.is_first_venue_close(order, fields=fields)
        owner_finish = self.journal.is_owner_finish(order,fields=fields)
        bounded = first_venue_close or owner_finish or self.journal.is_bounded_hedge(order, fields=fields)
        if first_venue_close:
            require(self.limits.close_at_first_venue,'PRODUCTION_FIRST_VENUE_CLOSE_AUTHORIZATION_REQUIRED')
        def permitted():
            if owner_finish:
                return self.operator is not None and self.operator.preference()=='RUN'
            return self._bounded_running() if bounded else self.arm and self.state=='WAITING'
        allowed = permitted()
        plan = self.journal.active(fields=fields)
        require(allowed and self._final_check is not None and plan is not None and plan['group']==group_id,
                'PRODUCTION_FINAL_RISK_CHECK_REQUIRED')
        workspace = self.operator.workspace if self.operator is not None else None
        binding = workspace.current(fields) if workspace is not None else None
        first_leg = str(order.client_order_id) == plan['ids'][0]
        settings = self.operator.configured(fields=fields) if workspace is not None and first_leg else None
        venue = order.instrument_id.venue.value.lower()
        depth_first_entry = plan.get('hedgePolicy') == DEPTH_FIRST_HEDGE and not bounded
        oldest = selection = None
        def recheck():
            nonlocal oldest, selection
            if depth_first_entry:
                oldest, selection = self._final_check()
            else:
                oldest = self._final_check()
        def freshness():
            if oldest is None or not 0<=time.time_ns()//1_000_000-oldest<=MAX_SNAPSHOT_SKEW_MS:
                raise MarketPause('PRODUCTION_FINAL_BOOK_EXPIRED')
            if plan.get('hedgePolicy') == DEPTH_FIRST_HEDGE:
                require(0 <= self.clock()-self.account_at <= ACCOUNT_LEASE_MS, 'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
        def check_binding(current):
            require(workspace.current(current)==binding, 'WORKSPACE_BINDING_CHANGED')
            if first_leg:
                require(self.operator.configured(fields=current)==settings, 'PRODUCTION_STRATEGY_SETTINGS_CHANGED')
        def validate_workspace():
            # Called inside the transaction that marks this original as attempted.
            current = self.store.load()
            active = self.journal.active(fields=current)
            require(active and active['group']==group_id and active.get('strategyVersion')==plan.get('strategyVersion'),
                    'WORKSPACE_BINDING_CHANGED')
            check_binding(current)
            workspace.check_outbound(active, order, current)
        def commit(wire):
            require(wire.scope.exchange==venue and wire.method=='POST'
                    and permitted(),
                    'PRODUCTION_FINAL_WIRE_SCOPE_INVALID')
            options = {'first_leg_selection': selection} if depth_first_entry else {}
            if workspace is not None:
                self.authority.require('submit')
                options.update(require_running=True,validate_entry=validate_workspace)
            freshness()
            self.journal.record_wire_attempt(order,**options)
            if workspace is not None and first_leg:
                current = self.store.load()
                check_binding(current)
                require(workspace.entry_allowed(current), 'WORKSPACE_LEASE_EXPIRED')
            freshness()
        def failed(phase,error):
            details = {'phase':phase,'errorType':type(error).__name__}
            if phase=='before_transport' and not bounded and str(order.client_order_id)==plan['ids'][0] and self.funnel is not None:
                active = self.journal.active()
                self.funnel.sign_result(active['buy'],active['sell'],str(error))
            if isinstance(error,GateSubmitError):
                details.update(error.reply.evidence())
                curl_evidence = getattr(error,'curl_evidence',None)
                if curl_evidence is not None:
                    details['curlTransport'] = curl_evidence
            self.store.audit('production_wire_failure',details)
        try:
            send(order,FinalCommit(self.authority,'submit',venue,commit,recheck,failed))
        except GateSubmitError as error:
            if venue!='gate' or str(error)!=FOK_REJECTION_REASON:
                raise
            self._handle_fok_rejection(order,error.reply)

    def _dispatch(self, order, check):
        self._final_check = check
        try:
            command = SubmitOrder(order.trader_id,order.strategy_id,order,UUID4(),time.time_ns(),
                                  params={'group_id':self.journal.active()['group']})
            _complete(self.clients[order.instrument_id.venue.value.lower()]._submit_order(command))
        finally:
            self._final_check = None

    def _original_reports(self, *, selected=None, allow_open=False):
        orders, fees = [],{}
        fields = self.store.load()
        active = self.journal.active(fields=fields)
        attempted = self.journal.recovery_orders()
        stopped = self.journal.stopped_remainder(active,attempted,fields=fields)
        for original in (attempted[:2] if stopped else attempted):
            resting = self.journal.is_bounded_hedge(original)
            venue = original.instrument_id.venue.value.lower()
            cid = str(original.client_order_id)
            if selected is not None and cid not in selected:
                continue
            proof = fields.get(FOK_REJECTION_KEY+cid)
            if proof is not None:
                require(venue=='gate' and original.status==OrderStatus.REJECTED and original.filled_qty.as_decimal()==ZERO
                        and _verified_fok_rejection(json.loads(proof)), 'PRODUCTION_GATE_FOK_REJECTION_UNVERIFIED')
                if self.portfolio:
                    from .portfolio_accounts import record_original
                    record_original(self.store, active['group'], venue, self.ids[venue], original, {})
                orders.append((venue,original))
                continue
            client, components = self.clients[venue],{}
            if self.cache.order(original.client_order_id) is None:
                self.cache.add_order(original)
            try:
                report,fills = client._bundle(original,fee_components=components)
            except VenueRequestUnconfirmed as error:
                if (active and cid in active['ids'] and error.evidence['method']=='GET' and
                        (venue, error.evidence['endpoint']) in (('bitget','/api/v3/trade/order-info'),
                                                              ('gate','/api/v4/spot/orders/{order_id}'))):
                    error.evidence['group'] = group_alias(active['group'])
                raise
            if active and cid==active['ids'][0]:
                from .paired_sizing import check_fill_progress
                observations=active.get('grossDispatch',{}).values()
                value=(sum((f.last_qty.as_decimal()*f.last_px.as_decimal() for f in fills),ZERO)
                       if any(o.get('value') is not None for o in observations) else None)
                for observation in observations:
                    seen=Decimal(observation['filled'])
                    require(str(report.venue_order_id)==observation['venueOrder']
                            and str(report.account_id)==observation['account'],
                            'PRODUCTION_FIRST_LEG_RECONCILIATION_CHANGED')
                    check_fill_progress(original,observation,report.filled_qty.as_decimal(),value)
                    if observation['status'] in ('FILLED','CANCELED','EXPIRED'):
                        require(report.order_status.name==observation['status'] and report.filled_qty.as_decimal()==seen,
                                'PRODUCTION_FIRST_LEG_RECONCILIATION_CHANGED')
            key = FEE_COMPONENTS_KEY+cid
            stored = json.dumps({t:[[a,str(n)] for a,n in row] for t,row in components.items()},sort_keys=True).encode()
            if key in fields:
                prior = {trade:tuple((asset,Decimal(amount)) for asset,amount in rows)
                         for trade,rows in json.loads(fields[key]).items()}
                extends = (resting or allow_open) and original.status not in TERMINAL and all(
                    components.get(trade) == amounts for trade, amounts in prior.items())
                require(prior==components or extends, 'PRODUCTION_ORIGINAL_FEE_CONFLICT')
            require(report.order_status in TERMINAL or (resting or allow_open) and report.order_status in (
                    OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED), 'PRODUCTION_ORIGINAL_ORDER_OPEN')
            require(not (resting or allow_open) or not original.is_closed or original.status == report.order_status,
                    'PRODUCTION_NATIVE_ORDER_MISMATCH')
            # Nautilus skips fills older than the first reconciliation event.
            # Exchange responses can list the newest trade first.
            fills.sort(key=lambda f:f.ts_event)

            try:
                with self.store.transaction():
                    require(self.session.engine._reconcile_execution_mass_status(client._mass([(report,fills)])),
                            'PRODUCTION_NATIVE_RECONCILIATION_FAILED')
                    order = self.store.load_pending_order(original.client_order_id)
                    _verify_native_order(order,report,fills)
                    self.store.add(key,stored)
                    if self.portfolio:
                        from .portfolio_accounts import record_original
                        record_original(self.store, active['group'], venue, self.ids[venue], order, components)
                    if order.is_open:
                        self.journal.record_hedge_accepted(order,self.clock())
            except Exception:
                # The rollback restores SQLite, but not the engine's in-memory orders or positions.
                self._refresh_native()
                raise
            existing = fees.setdefault(venue,{})
            require(not existing.keys() & components.keys(), 'PRODUCTION_DUPLICATE_VENUE_FILL')
            existing.update(components)
            orders.append((venue,order))
        return orders,fees

    def repair_frozen_fill(self):
        """One incident shape: a filled Gate buy with one inferred negative-price event."""
        require(self.read_only and not self.arm and self.authority is not None and self.authority.preflight,
                'PRODUCTION_PROTECTED_PREFLIGHT_ONLY')
        self.authority.require('read')
        fields = self.store.load()
        seed = json.loads(fields['openai:opening'])
        _native_currencies(seed['precision'])
        plan = self.journal.active()
        originals = self.journal.recovery_orders()
        require(self.journal.halt_reason()==NATIVE_FILL_HALT and plan is not None and len(originals)==2
                and [o.instrument_id.venue.value for o in originals]==['BITGET','GATE']
                and [o.side for o in originals]==[OrderSide.SELL,OrderSide.BUY]
                and all(o.status==OrderStatus.FILLED for o in originals)
                and len(self.store.load_orders())==2, 'PRODUCTION_FILL_REPAIR_SCOPE_MISMATCH')
        require(self.ids=={v:r['account_id'] for v,r in seed['opening'].items()}, 'PRODUCTION_NATIVE_ACCOUNT_CHANGED')
        self._refresh_native()
        self._verify_gate()
        fees, bundles = {}, {}
        for venue,original in zip(('bitget','gate'),originals,strict=True):
            cid = str(original.client_order_id)
            ack = fields.get('openai:ack:'+cid)
            require(ack is not None and ack.decode('ascii')==str(original.venue_order_id),
                    'PRODUCTION_FILL_REPAIR_ORIGINAL_ID_UNVERIFIED')
            components = {}
            bundles[venue] = self.clients[venue]._bundle(original,original.venue_order_id,fee_components=components)
            prior = json.loads(fields[FEE_COMPONENTS_KEY+cid])
            require(components=={t:tuple((a,Decimal(n)) for a,n in fee) for t,fee in prior.items()},
                    'PRODUCTION_ORIGINAL_FEE_CONFLICT')
            fees[venue] = components
        bitget,gate = originals
        _verify_native_order(bitget,*bundles['bitget'])
        report,fills = bundles['gate']
        fills.sort(key=lambda f:f.ts_event)
        original_events = gate.events
        old_fills = [e for e in original_events if isinstance(e,OrderFilled)]
        require(len(old_fills)==len(fills)==2 and old_fills[1].last_px.as_decimal()<ZERO
                and old_fills[1].trade_id not in {f.trade_id for f in fills}
                and old_fills[0].trade_id==fills[1].trade_id and _fill_facts(old_fills[0])==_fill_facts(fills[1])
                and fills[0].ts_event<fills[1].ts_event
                and report.order_status==gate.status and report.filled_qty==gate.filled_qty,
                'PRODUCTION_FILL_REPAIR_PATTERN_UNVERIFIED')
        old_position = self.store.load_positions().get(gate.position_id)
        require(old_position is not None and self.store.load_index_order_position().get(gate.client_order_id)==gate.position_id
                and [(e.id,e.trade_id) for e in old_position.events]==[(e.id,e.trade_id) for e in old_fills],
                'PRODUCTION_FILL_REPAIR_POSITION_UNVERIFIED')
        clean_cache = Cache()
        clean_cache.add_instrument(self.store.load_instrument(gate.instrument_id))
        clean_cache.add_account(self.store.load_account(report.account_id))
        clean = OrderUnpacker.from_init(original_events[0])
        for event in original_events[1:]:
            if isinstance(event,OrderFilled):
                break
            clean.apply(event)
        clean_cache.add_order(clean)
        scratch = NativeRecoverySession(clean_cache)
        try:
            require(scratch.engine._reconcile_execution_mass_status(self.clients['gate']._mass([(report,fills)])),
                    'PRODUCTION_NATIVE_RECONCILIATION_FAILED')
            corrected = clean_cache.order(gate.client_order_id)
            _verify_native_order(corrected,report,fills)
            position = clean_cache.position(corrected.position_id)
            require(position is not None and position.id==old_position.id
                    and [(e.id,e.trade_id) for e in position.events]==
                    [(e.id,e.trade_id) for e in corrected.events if isinstance(e,OrderFilled)],
                    'PRODUCTION_FILL_REPAIR_POSITION_UNVERIFIED')
        finally:
            scratch.close()
        rows = self._accounts()
        match,notionals,net,_,_ = _position_recheck(self._local_opening(),[('bitget',bitget),('gate',corrected)],rows,fees)
        base_fee = sum((amount for venue,components in fees.items() for parts in components.values()
                        for asset,amount in parts if asset==BASE[venue]),ZERO)
        require(all(all(row.values()) for row in match.values()), 'PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
        require(all(amount<=MAX_LEG for amount in notionals.values()) and net==base_fee,
                'PRODUCTION_OPEN_EXPOSURE_REMAINS')
        with self.store.transaction():
            self.store.supersede_native_fill_projection(corrected,position)
            self.store.audit('production_native_fill_corrected',dict(group=plan['group'],originalOrder=str(gate.client_order_id),
                             replacedTrade=str(old_fills[1].trade_id),verifiedTrades=[str(f.trade_id) for f in fills],
                             reconciled=True,writeEnabled=False))
        self._refresh_native()
        self._recover()
        require(not self.journal.active() and self.exposure==ZERO and self.journal.halt_reason()==NATIVE_FILL_HALT
                and self.last_pnl is not None and not self.arm, 'PRODUCTION_FILL_REPAIR_SETTLEMENT_UNVERIFIED')
        return dict(status='ORIGINAL_PAIR_RECONCILED',writeEnabled=False,openOrders=0,exposureQuantity='0',
                    fillsByVenue={v:len(trades) for v,(_,trades) in bundles.items()},realizedPnlUsdt=str(self.last_pnl))

    def _recover(self, confirmed=None, *, finish_decision=None, check_finish_funds=False):
        self.display_original_check = True
        try:
            if finish_decision is None:
                return self._reconcile_original_group(confirmed)
            return self._reconcile_original_group(confirmed,finish_decision,check_finish_funds)
        except Exception:
            self.display_last_originals = None
            raise
        finally:
            self.display_original_check = False

    def _reconcile_original_group(self, confirmed, finish_decision=None, check_finish_funds=False):
        self.last_recovery_at = self.clock()
        fields = self.store.load()
        plan = self.journal.active(fields=fields)
        if self.reconciled_remainder is not None or plan and 'pairedSizing' in plan:
            self.exposure,self.orders_uncertain = None,True
            self.paired_balance=None
        self.reconciled_remainder = None
        orders, fees = self._original_reports() if confirmed is None else confirmed
        if plan and (plan.get('recoveryBuy') or {}).get('dispatchBlocked') and len(orders)>2:
            self.exposure,self.orders_uncertain = None,True
            raise ProductionBlocked('PRODUCTION_LOCAL_DISPATCH_CONFLICT')
        bounded = plan and plan.get('hedgePolicy') == DEPTH_FIRST_HEDGE
        working = [order for _,order in orders if order.is_open]
        require(not working or bounded and len(working) == 1 and working[0] == orders[-1][1],
                'PRODUCTION_ORIGINAL_ORDER_OPEN')
        if finish_decision is not None:
            from .strategy_lifecycle import marker
            control=marker(fields,finish_decision)
            bound=self.operator.workspace.current(fields)
            require(bound and bound['decision']==finish_decision and control and control['mode']=='FINISH'
                    and plan and plan.get('strategyVersion')==finish_decision and not working,
                    'WORKSPACE_BINDING_CHANGED')
            finished_flows=owner_exposure.original_quote_flows(orders,fees)
        if finish_decision is not None and not check_finish_funds:
            with localcontext() as precision:
                precision.prec=80
                notionals={v:sum((_filled_notional(o) for venue,o in orders if venue==v),ZERO) for v in BASE}
                net=sum((o.filled_qty.as_decimal()*(ONE if o.side==OrderSide.BUY else -ONE) for _,o in orders),ZERO)
                quote_flow=sum(finished_flows.values(),ZERO)
        else:
            rows = self._accounts(working=working[0]) if working else self._accounts()
            opening = self._local_opening()
            locks = self._bounded_locks(working[0], rows, opening) if working else None
            match,notionals,net,quote_flow,deltas = (_position_recheck(opening,orders,rows,fees,order_locks=locks)
                                                if working else _position_recheck(opening,orders,rows,fees))
            if self.portfolio:
                unmatched={v:{a:deltas[v][a] for a,ok in assets.items() if not ok} for v,assets in match.items()}
                self.portfolio.pending_locks(rows,{v:assets for v,assets in unmatched.items() if assets})
            require(all(all(row.values()) for row in match.values()), 'PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
            if self.portfolio and working:
                from .portfolio_accounts import confirm_lock
                confirm_lock(self.store,working[0],locks)
        if plan is not None and plan.get('coverBuy') is not None:
            cover_originals(self.store,plan)
            amounts = [_filled_notional(order) for _,order in orders]
        elif bounded and orders:
            amounts = (_filled_notional(orders[0][1]),sum((_filled_notional(order) for _,order in orders[1:]),ZERO))
        else:
            amounts = notionals.values()
        require(all(amount<=MAX_LEG for amount in amounts), 'PRODUCTION_ACTUAL_NOTIONAL_EXCEEDED')
        if finish_decision is None or check_finish_funds:
            self._accept_accounts(rows)
        self.platform_fees = {v:sum((amount for values in components.values() for asset,amount in values
                            if asset==PLATFORM_TOKENS[v]),ZERO) for v,components in fees.items()}
        # Original fills, base-asset fees and account balances establish quantities even if a
        # platform token cannot yet be priced. Valuation is still required before settling or quoting.
        self.paired_balance=None
        if orders and plan and 'pairedSizing' in plan:
            from .paired_sizing import lot_balance
            self.paired_balance=lot_balance(plan,orders,fees)
            self.exposure=self.paired_balance['exposure']
        elif plan and plan.get('hedgeSizingBasis')=='GROSS_FILL' and (bounded or net==ZERO):
            # A matched gross pair settles its fees as expenses. When a FOK pair
            # is incomplete, manual recovery still requires the exact net exposure.
            self.exposure=net
        else:
            self.exposure=net-sum((amount for venue,components in fees.items() for row in components.values()
                                   for asset,amount in row if asset==BASE[venue]),ZERO)
        self.orders_uncertain=False
        by_venue_cash=dict.fromkeys(BASE,ZERO) if plan and 'pairedSizing' in plan else None
        with localcontext() as context:
            context.prec=80
            quote_flow,buy_cost = self._realized_after_platform_fees(orders,fees,quote_flow,by_venue_cash)
            if by_venue_cash is not None:
                require(sum(by_venue_cash.values(),ZERO)==quote_flow,'PAIRED_CASH_UNVERIFIED')
            if self.paired_balance is not None:
                from .paired_sizing import first_unit_cash
                self.paired_balance['cashByVenue']=by_venue_cash
                self.paired_balance['firstUnitCash']=first_unit_cash(plan,self.paired_balance,quote_flow,buy_cost)
        if (plan and confirmed is None and getattr(self.authority,'workspace_install',None)
                and production_remainder.original_pair(plan,[order for _,order in orders])):
            record = plan.get('recoveryBuy') or {}
            base_fees = {venue:sum((amount for parts in fees[venue].values() for asset,amount in parts
                                     if asset==BASE[venue]),ZERO) for venue,order in orders}
            self.reconciled_remainder = (plan['group'],record.get('requestId') if record.get('dispatchBlocked') else None,
                                         base_fees)
        if not orders:
            self.journal.close_unsent(reconciled=True,at_ms=self.clock())
        elif len(orders)==1 and orders[0][1].filled_qty.as_decimal()==ZERO:
            self.journal.close_zero_fill(reconciled=True,at_ms=self.clock())
        elif not working and (len(orders)==2 or (bounded or plan.get('ownerFinishOrders')) and len(orders)>2
                              or len(orders)==3 and (plan.get('recoveryBuy') or {}).get('review')) and self.exposure==ZERO:
            with self.store.transaction():
                if finish_decision is None:
                    from .strategy_lifecycle import check_wallet_read
                    check_wallet_read(self)
                else:
                    latest=marker(self.store.load(),finish_decision)
                    require(latest and latest['mode']=='FINISH' and latest['id']==control['id'],
                            'PRODUCTION_CONTROL_STATE_CHANGED')
                if self.operator is not None and self.journal.active().get('operatorContinuation'):
                    self.operator.set_preference('PAUSED','UNFINISHED_PAIR')
                movement = notionals_by_venue = None
                if 'pairedAction' in plan:
                    from .paired_workflow import settled_notional
                    movement = {venue:ZERO for venue in (plan['buy'],plan['sell'])}
                    for venue,order in orders:
                        movement[venue] += order.filled_qty.as_decimal() * (ONE if order.side==OrderSide.BUY else -ONE)
                    for venue,components in fees.items():
                        movement[venue] -= sum((amount for parts in components.values() for asset,amount in parts
                                               if asset==BASE[venue]),ZERO)
                    notionals_by_venue=settled_notional(orders,movement)
                accounting=None
                if self.paired_balance is not None:
                    from .paired_sizing import settled_pnl
                    from .paired_workflow import owned
                    history=owned(self.store.load(),plan['strategyVersion'])
                    prior=next((r['inventoryCost'] for r in reversed(history) if 'inventoryCost' in r),{})
                    require(movement==self.paired_balance['movements'],'PAIRED_OWNERSHIP_UNVERIFIED')
                    quote_flow,carried=settled_pnl(plan,movement,by_venue_cash,quote_flow,prior,self.paired_balance['firstUnitCash'])
                    accounting=dict(inventoryCost=carried,roundingQuantity=str(self.paired_balance['rounding']))
                self.journal.complete(reconciled=True,exposure=self.exposure,realized_pnl=quote_flow,
                                      at_ms=self.clock(),paired_movements=movement,paired_notional=notionals_by_venue,
                                      paired_accounting=accounting)
                if finish_decision is None:
                    self._commit_accounts(rows)
                else:
                    owner_exposure.remember_finish_flows(self.store,finish_decision,plan['group'],finished_flows)
            self._refresh_native()
            self.last_pnl = quote_flow
            if finish_decision is None:
                self.write_alert.reconciled(self.clock())
            if self.journal.halt_reason():
                self.freeze(self.journal.halt_reason())
            elif self.clock()<self.journal.loss_pause_until():
                self.resume_check_required = True
                self._transition('LOSS_PAUSED','PRODUCTION_REALIZED_LOSS_PAUSE')
        self.display_last_originals = None
        if self.operator and plan and working:
            from .paired_workflow import original_observation
            try:
                bound = self.operator.workspace.current(fields)
                if bound and bound['decision']==plan.get('strategyVersion'):
                    self.display_last_originals = original_observation(self,bound,plan,orders,fees)
            except (ArithmeticError,AttributeError,KeyError,TypeError,ValueError):
                # A missing display fact cannot change reconciliation or execution.
                pass
        return orders,fees,quote_flow,buy_cost

    def _realized_after_platform_fees(self, orders, fees, quote_flow, by_venue=None):
        buy_cost = ZERO
        active=self.journal.active() or {}
        expense_base=active.get('hedgeSizingBasis')=='GROSS_FILL' and 'pairedSizing' not in active
        for venue,order in orders:
            components = [fee for event in order.events if isinstance(event,OrderFilled)
                          for fee in fees[venue][str(event.trade_id)]]
            buy = order.side==OrderSide.BUY
            # Gross-matched strategies without separate inventory-basis accounting
            # expense a base-asset fee at its own execution price.
            if expense_base:
                base_fee_value=sum((amount*event.last_px.as_decimal() for event in order.events
                    if isinstance(event,OrderFilled) for asset,amount in fees[venue][str(event.trade_id)]
                    if asset==BASE[venue]),ZERO)
                quote_flow-=base_fee_value
                if buy:
                    buy_cost+=base_fee_value
            if by_venue is not None:
                by_venue[venue]+=_filled_notional(order)*(-ONE if buy else ONE)
                by_venue[venue]-=sum((cost for asset,cost in components if asset==QUOTE_ASSET),ZERO)
            if buy:
                buy_cost += _filled_notional(order) + sum((amount for asset,amount in components if asset==QUOTE_ASSET),ZERO)
            amount = sum((fee for asset,fee in components if asset==PLATFORM_TOKENS[venue]),ZERO)
            if amount:
                key = FEE_MARK+str(order.client_order_id)
                stored = self.store.load().get(key)
                mark = json.loads(stored) if stored is not None else dict(capture_fee_mark(venue,amount),amount=str(amount))
                require(Decimal(mark['amount'])==amount and Decimal(mark['price']).is_finite()
                        and Decimal(mark['price'])>ZERO and type(mark['observedAtMs']) is int,
                        'PRODUCTION_PLATFORM_FEE_MARK_CONFLICT')
                if stored is None and not order.is_open:
                    self.store.add(key,json.dumps(mark).encode())
                with localcontext() as context:
                    context.prec = 80
                    value = amount*Decimal(mark['price'])
                    quote_flow -= value
                    if by_venue is not None:
                        by_venue[venue]-=value
                    if buy:
                        buy_cost += value
        return quote_flow,buy_cost

    def fok_remainder(self, plan, orders, *, fields=None):
        installation = getattr(self.authority,'workspace_install',None)
        if (not installation or not callable(getattr(self.authority,'remainder_transport_diagnostics',None))
                or self.operator is None or self.authority.owner_grant is None or self.accounts is None
                or self.orders_uncertain or not 0 <= self.clock()-self.account_at <= ACCOUNT_LEASE_MS):
            return None
        fields = self.store.load() if fields is None else fields
        binding = self.operator.workspace.current(fields)
        if (not binding or binding['phase'] != 'ACTIVE' or binding['decision'] != plan.get('strategyVersion')
                or binding['spec'].get('templateId')=='custom-two-leg' or plan.get('pairedAction')=='CLOSE'
                or plan['buy'] not in binding['spec']['settings']['buyOn']):
            return None
        stopped = None
        if (plan.get('recoveryBuy') or {}).get('dispatchBlocked'):
            stopped = self.journal.stopped_remainder(plan,self.journal.recovery_orders(),fields=fields)
            if not stopped:
                return None
        if not self.reconciled_remainder or self.reconciled_remainder[:2]!=(plan['group'],stopped['requestId'] if stopped else None):
            return None
        try:
            factor = _fees(self.accounts)[plan['buy']]['buy'].factor('buy')
        except ProductionBlocked:
            return None
        return production_remainder.review(plan, orders, self.exposure, factor, revision=self.authority.revision,
                                           installation=installation['scopeDigest'],base_fees=self.reconciled_remainder[2],
                                           stopped=stopped)

    def recover_gate_buy_once(self, approval, *, preflight):
        require(self.read_only and not self.arm and self.authority is not None and self.authority.preflight,
                'PRODUCTION_RECOVERY_BUY_PREFLIGHT_REQUIRED')
        self._restore_recovery_currencies()
        plan = self.journal.active()
        group,venue = approval['group'],approval.get('venue','gate')
        halt = approval.get('halt',HEDGE_TERMS_HALT)
        cover = is_cover(approval)
        incident = 'originalAtMs' in approval
        require(not incident, 'LEGACY_RECOVERY_UNAVAILABLE')
        remainder = approval.get('review')
        first_id,original_id = group+'-'+approval.get('sell','bitget'),group+'-'+venue
        recovery_id = approval['orderPrefix']+'-'+venue
        prior = None if plan is None else plan.get('coverBuy' if cover else 'recoveryBuy')
        ids = [first_id]
        if cover:
            ids,original = cover_originals(self.store,plan)
            original_id = ids[1]
        elif plan is not None and original_id in plan['ids']:
            ids.append(original_id)
        expected = dict(approval=approval['id'],orderId=recovery_id,
                        unsentOrderId=original_id if len(ids)>=2 else None)
        if remainder:
            expected = dict(approval=approval['id'], orderId=recovery_id, review=remainder,
                            originalOrderId=original_id, quantity=approval['quantity'], limit=approval['limit'], halt=halt)
        attempted = self.journal.recovery_orders()
        stopped = self.journal.stopped_remainder(plan,attempted) if remainder else None
        bound_stop = (stopped and stopped['requestId']==approval.get('previousRequest')!=approval['requestId']
                      and all(stopped.get(key)==value for key,value in expected.items() if key!='review'))
        require(plan is not None and self.journal.halt_reason()==halt
                and plan['group']==group and plan['sell']==approval.get('sell','bitget')
                and plan['buy']==('gate' if cover else venue)
                and approval['groupAlias']==group_alias(group)
                and (prior is None and plan['ids']==ids or (prior==expected or bound_stop) and plan['ids']==[*ids,recovery_id]),
                'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
        self.store.verify_integrity()
        if not cover:
            original = self.store.load_order(ClientOrderId(original_id)) if len(ids)==2 else None
        if bound_stop:
            attempted = attempted[:2]
        require(bool(remainder and production_remainder.original_pair(plan, attempted))
                or not remainder and len(attempted)==1 and attempted[0].side==OrderSide.SELL
                and (cover or len(ids)==1 or original is not None and original.status==OrderStatus.INITIALIZED
                     and original.venue_order_id is None and original.side==OrderSide.BUY
                     and original.instrument_id.venue.value.lower()==venue
                     and 'openai:ack:'+original_id not in self.store.load()),
                'PRODUCTION_RECOVERY_BUY_ORIGINALS_UNVERIFIED')
        cap,limit = Decimal(approval['quantity']),Decimal(approval['limit'])
        require(self.operator is not None, 'PRODUCTION_RECOVERY_BUY_APPROVED_TERMS')
        if not remainder:
            require(plan.get('hedgeEnvelope') is not None
                    and cap==Decimal(plan['hedgeEnvelope']['quantity'])
                    and limit==Decimal(plan['hedgeEnvelope']['limit']),
                    'PRODUCTION_RECOVERY_BUY_APPROVED_TERMS')
        self._refresh_native()
        self._verify_gate()
        reports,_,proceeds,spent = self._recover()
        originals = [order for _,order in reports]
        if remainder:
            current = self.fok_remainder(plan, originals)
            require(current and current.get('review')==remainder and Decimal(current['quantity'])==cap
                    and Decimal(current['limit'])==limit, 'PRODUCTION_HEDGE_REVIEW_CHANGED')
        else:
            require(len(reports)==1,'PRODUCTION_RECOVERY_BUY_ORIGINALS_UNVERIFIED')
        first = reports[0][1]
        require(first.status in TERMINAL and first.venue_order_id is not None
                and first.filled_qty.as_decimal()>ZERO and self.exposure is not None and self.exposure<ZERO
                and not self.orders_uncertain and (not (incident or cover) or self.exposure==-cap),
                'PRODUCTION_RECOVERY_BUY_ORIGINALS_UNVERIFIED')
        self.limits = ApprovedLimits.parse(approval['limits'])
        self.budget_epoch = self.journal.bind_budget_epoch(self.limits,create=False)
        account = self.accounts[venue]
        if incident:
            require(account['platform_fee']=='GT','PRODUCTION_RECOVERY_BUY_GT_FEE_UNVERIFIED')
        if cover:
            require(account['platform_fee']=='BGB','PRODUCTION_BITGET_COVER_BGB_FEE_UNVERIFIED')
        fee = _fees(self.accounts)[venue]['buy']
        factor = fee.factor('buy')
        qty = -self.exposure/factor
        require(ZERO<qty<=cap and qty%QUANTITY_GRID==ZERO and qty*factor==-self.exposure
                and (not (incident or cover) or qty==cap), 'PRODUCTION_HEDGE_EXACT_QUANTITY_UNAVAILABLE')
        qty = qty.quantize(QUANTITY_GRID)
        approval = dict(approval,quantity=str(qty))
        mark = None
        evidence = {}

        def require_fresh_account(now):
            age = now-self.account_at
            if not 0<=age<=ACCOUNT_LEASE_MS:
                self.store.audit('production_recovery_snapshot_expired',dict(venue=venue,source='account',ageMs=age))
                raise ProductionBlocked('PRODUCTION_RECOVERY_BUY_ACCOUNT_EXPIRED')

        def require_fresh_fee_mark(now):
            if mark is not None:
                age = now-mark['observedAtMs']
                if not 0<=age<=MAX_SNAPSHOT_SKEW_MS:
                    self.store.audit('production_recovery_snapshot_expired',
                                     dict(venue=venue,source='fee_mark',ageMs=age))
                    raise MarketPause('FEE_MARK_EXPIRED')

        def check(snap,books):
            book = books[venue]
            depth = sum((Decimal(q) for p,q in book.asks if Decimal(p)<=limit),ZERO)
            require(depth>=qty,'PRODUCTION_RECOVERY_BUY_DEPTH_INSUFFICIENT')
            require(snap['markets'][venue]['buyable'] is True and qty>=book.min_qty
                    and qty*limit>=book.min_notional and self.exposure==-qty*factor,
                    'PRODUCTION_RECOVERY_BUY_MARKET_TERMS')
            now = self.clock()
            require_fresh_account(now)
            require_fresh_fee_mark(now)
            settings = self.operator.workspace.current(self.store.load())['spec']['settings'] if remainder else None
            inventory = (self._budget_inventory(self.accounts,self.budget_epoch,settings)
                         if remainder else self._strategy_inventory(recovery=True))
            sell_notional = sum((e.last_qty.as_decimal()*e.last_px.as_decimal()
                                 for e in first.events if isinstance(e,OrderFilled)),ZERO)
            cost = qty*limit*(ONE+account['taker_rate'])
            require(cost<=inventory[venue].quote,'PRODUCTION_RECOVERY_BUY_QUOTE_INSUFFICIENT')
            buy_notional, quote_needed = qty*limit, cost
            if remainder:
                require(qty*limit>=MIN_LEG,'PRODUCTION_LEG_NOTIONAL_OUTSIDE_5_200')
                buy_notional += _filled_notional(originals[1])
                quote_needed += spent
                require(within_cap(self._allocated(snap,inventory),optional_total(settings['totalCapitalUsdt']))
                        and max(buy_notional,sell_notional)<=Decimal(settings['maxLegUsdt'])
                        and within_cap(quote_needed,optional_total(settings['quoteByVenue'][venue])), 'PRODUCTION_STRATEGY_CAPITAL_LIMIT')
            if cover:
                raise ProductionBlocked('LEGACY_RECOVERY_UNAVAILABLE')
            self.limits.check(buy_venue=venue,buy_notional=buy_notional,sell_notional=sell_notional,
                quote_needed=quote_needed,allocated_capital=self._allocated(snap,inventory),current_exposure=ZERO,
                resulting_exposure=max(sell_notional,buy_notional),projected_loss=max(ZERO,cost-proceeds),
                realized_daily_loss=self.journal.daily_losses(self.clock()))
            evidence.update(depth=str(depth),priceLimit=str(limit),quantity=str(qty),
                            maxNotionalUsdt=str(qty*limit))

        if preflight:
            mark,evidence = self._recovery_fee_reserve(venue,qty*limit,account,incident=incident)
            self._final_market(check)
            return dict(status='RECOVERY_BUY_PREFLIGHT_PASS',writeEnabled=False,**evidence)

        self.authority.authorize_recovery_buy(approval)
        order = (_order(venue,OrderSide.BUY,qty,limit,approval['orderPrefix'],production=True)
                 if prior is None else self.store.load_order(ClientOrderId(recovery_id)))

        def recheck():
            nonlocal oldest,mark,evidence
            require_fresh_account(self.clock())
            mark,evidence = self._recovery_fee_reserve(venue,qty*limit,account,incident=incident)
            oldest = self._final_market(check)

        def commit(wire):
            self.authority.verify_recovery_buy_wire(wire)
            now = self.clock()
            if remainder:
                require_current_remainder_consent(approval['acceptedAtMs'],now)
            require_fresh_account(now)
            require_fresh_fee_mark(now)
            require(oldest is not None and 0<=now-oldest<=MAX_SNAPSHOT_SKEW_MS,'PRODUCTION_FINAL_BOOK_EXPIRED')
            with self.store.transaction():
                if self.operator is not None:
                    self.authority._require_recovery_buy()
                self.journal.record_recovery_buy_attempt(order,approval,wire,dispatch_checks=evidence)
            now = self.clock()
            try:
                if remainder:
                    require_current_remainder_consent(approval['acceptedAtMs'],now)
                require_fresh_account(now)
                require_fresh_fee_mark(now)
                require(0<=now-oldest<=MAX_SNAPSHOT_SKEW_MS,'PRODUCTION_FINAL_BOOK_EXPIRED')
            except (ProductionBlocked,MarketPause) as error:
                if not remainder:
                    raise
                self.journal.block_remainder_dispatch(approval,str(error))
                raise ProductionBlocked('PRODUCTION_REMAINDER_DISPATCH_STOPPED') from None
            if remainder:
                deadlines = [oldest+MAX_SNAPSHOT_SKEW_MS,self.account_at+ACCOUNT_LEASE_MS]
                if mark is not None:
                    deadlines.append(mark['observedAtMs']+MAX_SNAPSHOT_SKEW_MS)
                approval['dispatchWindow'] = (now,min(deadlines))

        def failure(phase,error):
            details = error.reply.evidence() if isinstance(error,GateSubmitError) else {}
            code = str(error)
            reason = code if re.fullmatch('[A-Z][A-Z0-9_]{1,95}',code) else 'PRODUCTION_RECOVERY_BUY_UNVERIFIED'
            self.store.audit('production_recovery_buy_failure',dict(phase=phase,reason=reason,**details))

        oldest = None
        try:
            if prior is None:
                self.journal.prepare_recovery_buy(order,group=group,original=original,exposure=self.exposure,
                                                  approval=approval)
            else:
                require(order is not None and order.status==OrderStatus.INITIALIZED
                        and order.venue_order_id is None and order.price.as_decimal()==limit
                        and order.quantity.as_decimal()==qty and 'openai:ack:'+recovery_id not in self.store.load(),
                        'PRODUCTION_RECOVERY_BUY_INTENT_UNVERIFIED')
            self.clients[venue]._send_bound_order(order,FinalCommit(self.authority,'submit',venue,commit,recheck,failure))
        except GateSubmitError as error:
            if venue=='gate' and str(error)==FOK_REJECTION_REASON:
                self._handle_fok_rejection(order,error.reply)
            else:
                raise
        finally:
            self.authority.recovery_buy = None

        return self.finish_gate_buy_recovery(approval) | evidence

    def _recovery_fee_reserve(self,venue,notional,account,*,incident,fee_rate=None):
        token = account['platform_fee']
        rate = account['taker_rate']
        evidence = dict(feeCurrency=token or BASE[venue],takerRate=str(rate))
        if token is None:
            require(not incident,'PRODUCTION_RECOVERY_BUY_GT_FEE_UNVERIFIED')
            return None,evidence
        if venue=='gate':
            scoped = account['gate_fee_scope']
            require(scoped['gtDiscount'] is True and scoped['debitFee']=='1' and type(scoped['gtTakerRate']) is str,
                    'PRODUCTION_RECOVERY_BUY_GT_FEE_UNVERIFIED')
            discount = Decimal(scoped['gtTakerRate'])
            require(discount.is_finite() and ZERO<discount<=rate<ONE,'PRODUCTION_RECOVERY_BUY_GT_FEE_UNVERIFIED')
            evidence['gtTakerRate'] = str(discount)
        available = account['balances'][token][1]
        for attempt in range(3):
            try:
                mark = capture_fee_mark(venue,Decimal('-0.01'))
                break
            except ValueError as error:
                if attempt==2 or str(error) not in ('FEE_MARK_EXPIRED','FEE_MARK_UNAVAILABLE'):
                    raise
        bid = Decimal(mark['price'])
        require(bid>ZERO and available>Decimal('0.01')+2*notional*(rate if fee_rate is None else fee_rate)/bid,
                'PRODUCTION_RECOVERY_BUY_FEE_RESERVE_UNVERIFIED')
        return mark,evidence

    def finish_gate_buy_recovery(self, approval):
        require(self.read_only and not self.arm and self.authority is not None and self.authority.preflight,
                'PRODUCTION_RECOVERY_BUY_PREFLIGHT_REQUIRED')
        self._restore_recovery_currencies()
        cover = is_cover(approval)
        key = 'coverBuy' if cover else 'recoveryBuy'
        plan = self.journal.active()
        if plan is not None:
            require(plan['group']==approval['group'] and plan.get(key,{}).get('approval')==approval['id']
                    and len(self.journal.recovery_orders())==(3 if plan[key].get('review') else 2),
                    'PRODUCTION_RECOVERY_BUY_ATTEMPT_UNVERIFIED')
            self.store.verify_integrity()
            self._refresh_native()
            self._recover()
        closed = json.loads(self.store.load().get(COMPLETED+approval['group'],b'null'))
        require(not self.journal.active() and closed is not None and closed['outcome']==('BITGET_COVERED' if cover else 'PAIRED')
                and closed.get(key,{}).get('approval')==approval['id'],
                'PRODUCTION_RECOVERY_BUY_EXPOSURE_REMAINS')
        self._refresh_native()
        self._reconcile_idle()
        self._verify_gate()
        self.limits = ApprovedLimits.parse(approval['limits'])
        self.budget_epoch = self.journal.bind_budget_epoch(self.limits,create=False)
        require(self.journal.loss_pause_until()<=self.clock()
                and self.journal.last_round_loss()<=self.limits.max_round_loss,
                'PRODUCTION_RECOVERY_BUY_RISK_PAUSE')
        self._final_market(lambda snap,_: self._check_resume_risk(snap))
        halt = self.journal.halt_reason()
        if halt==approval.get('halt',HEDGE_TERMS_HALT):
            self.journal.release_halt_read_only(reason=halt,request_id=approval['id'],at_ms=self.clock())
        require(self.journal.halt_reason() is None,'PRODUCTION_RECOVERY_BUY_RISK_HALT')
        self._transition('WAITING',None)
        result = dict(status='RECOVERY_BUY_RECONCILED',writeEnabled=False,openOrders=0,exposureQuantity='0',
                      realizedPnlUsdt=closed['realizedPnlUsdt'])
        record = closed[key]
        if record.get('review'):
            result.update(originalSecondFilled=record['originalSecondFilled'],quantity=record['quantity'],
                          priceLimit=record['limit'],pairPending=False)
        return result

    def _restore_recovery_currencies(self):
        seed = json.loads(self.store.load().get('openai:opening',b'null'))
        require(seed is not None and self.ids=={v:r['account_id'] for v,r in seed['opening'].items()},
                'PRODUCTION_NATIVE_ACCOUNT_CHANGED')
        _native_currencies(seed['precision'])

    def operator_hedge_mode(self, active, *, fields=None):
        if not active or self.authority.owner_grant is None or not self._depth_first_enabled():
            return None
        if active.get('hedgePolicy') == DEPTH_FIRST_HEDGE:
            halt = self.journal.halt_reason(fields=fields)
            if (halt == ENDED_HEDGE_HALT and (self.hedge_progress or {}).get('endedOrder')
                    and not self.orders_uncertain and self.accounts is not None
                    and 0 <= self.clock() - self.account_at <= ACCOUNT_LEASE_MS):
                return 'ended'
            return None if halt else 'bounded'
        return 'legacy' if self.journal.legacy_gate_limit(fields=fields) is not None else None

    def operator_blocker(self,request):
        action = request['action']
        from . import strategy_lifecycle as lifecycle
        if action=='finish-hedge':
            return None if lifecycle.current_offer(self,request) else 'PRODUCTION_FINAL_OPPORTUNITY_CHANGED'
        if action in GROUP_ACTIONS | START_ACTIONS:
            fields=self.store.load()
            bound=self.operator.workspace.current(fields)
            current=lifecycle.marker(fields,(bound or {}).get('decision'))
            if current:
                from .paired_workflow import RESUME, completed_round
                if (action!='continue' or request.get('strategyVersion')!=bound['decision'] or not completed_round(current)):
                    return 'PRODUCTION_OPERATOR_PAUSED'
                if current['mode']=='FINISH' and read_control(fields,RESUME+request['id'])!=dict(decision=bound['decision'],pause=current):
                    return 'PRODUCTION_CONTROL_STATE_CHANGED'
        if action=='retain-exposure':
            fields=self.store.load()
            bound=self.operator.workspace.current(fields)
            if not bound or bound['phase']!='ACTIVE' or (bound['spec']['id'],bound['spec']['revision'])!=(request['strategy'],request['revision']):
                return 'WORKSPACE_BINDING_CHANGED'
            case=owner_exposure.remaining(self,bound,fields)
            return None if case and case['review']==request['review'] else 'PRODUCTION_BALANCE_REVIEW_CHANGED'
        if action in BALANCE_ACTIONS:
            return self._owner_balance_blocker(request)
        if action=='pause':
            return None
        if action=='accept-balance':
            return (None if self.operator_review and self.operator_review['id']==request['review']
                    else 'PRODUCTION_BALANCE_REVIEW_CHANGED')
        active = self.journal.active()
        if action in START_ACTIONS | {'configure-strategy'}:
            bound = self.operator.workspace.current(self.store.load())
            if bound or getattr(self.authority, 'workspace_install', None):
                if not (bound and bound['phase']=='ACTIVE' and action=='continue'
                        and request.get('strategyVersion')==bound['decision']):
                    return 'WORKSPACE_BOUND_SETTINGS_REQUIRED'
        if action == 'configure-strategy':
            if active or self.operator.preference() != 'PAUSED':
                return 'PRODUCTION_STRATEGY_SETTINGS_BUSY'
            return None
        if action in GROUP_ACTIONS:
            if not active or group_alias(active['group']) != request['group']:
                return 'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED'
            if action in ('check-original', 'take-over'):
                if action=='take-over':
                    pending = recovery_plan(self,active)
                    if pending.get('remainderAttempted') or pending.get('reason') in production_remainder.READ_ONLY_REASONS:
                        return pending.get('reason') or 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED'
                return None
            if action == 'cancel-hedge':
                pending = recovery_plan(self, active)
                return (None if pending.get('cancelOrder') == request['order']
                        else 'PRODUCTION_HEDGE_CANCEL_UNVERIFIED')
            if action == 'resume-hedge':
                if self.authority.owner_grant is None:
                    return 'PRODUCTION_MANAGED_GRANT_UNVERIFIED'
                pending = recovery_plan(self, active)
                if request.get('order') != pending.get('endedOrder'):
                    return 'PRODUCTION_HEDGE_REVIEW_CHANGED'
                return None if pending['canResumeHedge'] else 'PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED'
            pending = recovery_plan(self, active)
            if pending['action'] in ('AUTOMATIC', 'REVIEW_ENDED_HEDGE'):
                return 'PRODUCTION_HEDGE_AUTOMATIC'
            if pending['action']=='ATTEMPT_CONSUMED':
                return 'PRODUCTION_RECOVERY_BUY_ALREADY_ATTEMPTED'
            if pending.get('reason') in production_remainder.READ_ONLY_REASONS:
                return pending['reason']
            if pending.get('remainderAttempted') and pending['action']=='QUERY_ONLY':
                return 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED'
            if request.get('review') != pending.get('review'):
                return 'PRODUCTION_HEDGE_REVIEW_CHANGED'
            if self.authority.owner_grant is None:
                return 'PRODUCTION_MANAGED_GRANT_UNVERIFIED'
            return None
        test = self.operator.test_run()
        if test and test['status']=='PROCESSING' and not active:
            return 'PRODUCTION_STRATEGY_TEST_PENDING'
        configured = self.operator.configured()
        if request.get('strategyVersion') != (configured or {}).get('version'):
            return 'PRODUCTION_STRATEGY_SETTINGS_CHANGED'
        if 'strategyVersion' in request and self.operator.preference()!='PAUSED':
            return 'PRODUCTION_CONTROL_STATE_CHANGED'
        if self.authority.owner_grant is None and (action=='test-strategy' or 'strategyVersion' not in request):
            return 'PRODUCTION_MANAGED_GRANT_UNVERIFIED'
        if self.journal.halt_reason() in OWNER_CHECK_HALTS:
            from .paired_workflow import checked_halt_resume
            return None if checked_halt_resume(self,self.store.load(),request) else 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED'
        if self.journal.halt_reason()==ACCOUNT_LEDGER_HALT:
            from .paired_workflow import starts_ended_round
            if starts_ended_round(self,self.store.load(),request):
                return None
        if active or self.journal.halt_reason() and not self.can_review_settlement():
            return 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED'
        return None

    def can_review_settlement(self, *, fields=None):
        fields = self.store.load() if fields is None else fields
        if self.journal.active(fields=fields) or self.journal.halt_reason(fields=fields) not in PAIR_HALTS:
            return False
        last = self._last_closed_group(fields=fields)
        return last is not None and last[1]['outcome'] in ('PAIRED','BITGET_COVERED','FIRST_VENUE_CLOSED')

    def _last_closed_group(self, *, fields=None):
        fields = self.store.load() if fields is None else fields
        settled = [(key.removeprefix(COMPLETED),json.loads(raw)) for key,raw in fields.items()
                   if key.startswith(COMPLETED)]
        return max(settled,key=lambda item:item[1]['atMs'],default=None)

    def operator_retry(self,job,error,code):
        if job['action']=='recover' and job.get('review'):
            recovery = (self.journal.active() or {}).get('recoveryBuy') or {}
            if recovery.get('requestId')==job['id']:
                if recovery.get('dispatchBlocked'):
                    self.recovery_retry_at = 0
                    return False
                # The wire attempt is recorded. Every subsequent tick only queries these original orders.
                if (isinstance(error,GateSubmitError) or code in ORIGINAL_PENDING or code in READ_RETRY
                        or isinstance(error,VenueRequestUnconfirmed) and not error.permission_denied):
                    return True
        if job['action'] in BALANCE_ACTIONS | {'accept-balance','retain-exposure','finish-hedge'} or self.clock()-job['createdAtMs']>=RECOVERY_RETRY_MS:
            return False
        if job['action'] in ('workspace-bind','paired-bind','continue') and code in ('WORKSPACE_LEASE_EXPIRED','WORKSPACE_AWAITING_OWNER_GRANT'):
            return True
        return (isinstance(error,(BookUnavailable,MarketPause)) or code in READ_RETRY or code in ORIGINAL_PENDING
                or isinstance(error,VenueRequestUnconfirmed) and not error.permission_denied
                or isinstance(error,GatePermissionUnavailable) and error.retryable_read)

    def operator_action(self,job):
        action = job['action']
        if action in ('workspace-bind','paired-bind'):
            return self.operator.workspace.run(job)
        if action == 'configure-strategy':
            settings = strategy_settings(job['settings'],self.authority.operating_limits)
            scope = strategy_scope(self.authority.grant)
            self.authority.check_managed_build(require_grant=False)
            with self.operator.lock,self.store.transaction():
                fields = self.store.load()
                require(read_control(fields,COMMAND)['id']==job['id']
                        and self.operator.preference(fields=fields)=='PAUSED'
                        and not self.journal.active(fields=fields), 'PRODUCTION_STRATEGY_SETTINGS_BUSY')
                current = self.operator.configured(fields=fields)
                if current != dict(version=job['id'],scope=scope,settings=settings):
                    require(job['version']==(current or {}).get('version'), 'PRODUCTION_STRATEGY_SETTINGS_CHANGED')
                    self.operator.save_settings(job['id'],scope,settings)
                    self.store.audit('production_strategy_settings_saved',dict(version=job['id'],scope=scope,settings=settings))
                self.selected_settings, self.strategy_settings_invalid = settings,False
            return dict(status='STRATEGY_SETTINGS_SAVED',strategyVersion=job['id'])
        if action in START_ACTIONS or action=='resume-hedge':
            round_balances=None
            resume_hedge = action == 'resume-hedge'
            legacy = False
            if resume_hedge:
                active = self.journal.active()
                require(active is not None and group_alias(active['group']) == job['group'],
                        'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
                job['nativeGroup'] = active['group']
                mode = self.operator_hedge_mode(active)
                ended_order = job.get('order')
                if ended_order is not None:
                    # A queued decision may resume on a fresh process before its first hedge snapshot.
                    require(self.journal.halt_reason() == ENDED_HEDGE_HALT
                            and active.get('hedgePolicy') == DEPTH_FIRST_HEDGE, 'PRODUCTION_HEDGE_REVIEW_CHANGED')
                else:
                    require(mode in ('bounded', 'legacy'), 'PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED')
                self.authority.require_bounded_hedge()
                legacy = mode == 'legacy'
                if ended_order is not None or legacy or self.operator.manual_group()==job['group']:
                    self._restore_recovery_currencies()
                    self._refresh_native()
                    self._recover()
                    if not self.journal.active():
                        with self.operator.lock,self.store.transaction():
                            require(read_control(self.store.load(),COMMAND)['id']==job['id'],
                                    'PRODUCTION_OPERATOR_PAUSED')
                            self.operator.release_group()
                        return dict(pairPending=False, runPreference=self.operator.preference())
                    self._verify_gate()
            else:
                require(job.get('idleStart') is True, 'PRODUCTION_START_REQUEST_REVIEW_CHANGED')
                require(0<=self.clock()-job['createdAtMs']<RECOVERY_RETRY_MS, 'PRODUCTION_START_REQUEST_EXPIRED')
                if 'strategyVersion' in job:
                    self._load_strategy_settings(expected_version=job['strategyVersion'])
                    if self.authority.owner_grant is None:
                        require(action=='continue', 'PRODUCTION_MANAGED_GRANT_UNVERIFIED')
                        self.authority.load_managed_grant()
                from .paired_workflow import RESUME, starts_ended_round
                checking=action=='continue' and (read_control(self.store.load(),RESUME+job['id']) or {}).get('halt') in OWNER_CHECK_HALTS
                if checking:
                    self._revalidate_operator_start(halt_check=job)
                elif starts_ended_round(self,self.store.load(),job):
                    round_balances=self._revalidate_operator_start(round_job=job)
                else:
                    if self.can_review_settlement():
                        self._finish_reconciled_original(self._last_closed_group()[0],job['id'])
                    self._revalidate_operator_start()
            with self.operator.lock,self.store.transaction():
                fields = self.store.load()
                require(read_control(fields,COMMAND)['id']==job['id'],'PRODUCTION_OPERATOR_PAUSED')
                if not resume_hedge:
                    require(0<=self.clock()-job['createdAtMs']<RECOVERY_RETRY_MS, 'PRODUCTION_START_REQUEST_EXPIRED')
                    configured = self.operator.configured(fields=fields)
                    require(job.get('strategyVersion')==(configured or {}).get('version'),
                            'PRODUCTION_STRATEGY_SETTINGS_CHANGED')
                    if self.operator.workspace.current(fields):
                        require(self.operator.workspace.entry_allowed(fields),'WORKSPACE_LEASE_EXPIRED')
                        self.operator.workspace.require_current_permissions()
                    test = self.operator.test_run(fields=fields)
                    require(not test or test['status']!='PROCESSING', 'PRODUCTION_STRATEGY_TEST_PENDING')
                    if action=='continue' and self.operator.workspace.current(fields):
                        from .paired_workflow import RESUME, finish_resume
                        finish_resume(self,fields,job,self.operator.workspace.current(fields))
                        if round_balances is None and 'pause' in (read_control(fields,RESUME+job['id']) or {}):
                            self.record_round_opening(job,job['strategyVersion'],self.accounts)
                    if round_balances is not None:
                        finished=self.finished_exposure
                        quote=self._commit_round_start(job,round_balances)
                if legacy:
                    self.journal.adopt_legacy_gate_hedge(group=active['group'],exposure=self.exposure,
                                                        limits=self.limits,request_id=job['id'])
                    self.recovery_retry_at = 0
                if resume_hedge and ended_order is not None:
                    self.journal.continue_ended_hedge(group=active['group'], order=ended_order,
                                                      exposure=self.exposure, request_id=job['id'])
                    self.recovery_retry_at = 0
                self.operator.release_group()
                if action == 'test-strategy':
                    self.operator.begin_test(job)
                self.operator.set_preference('RUN', 'DASHBOARD_RESUME_HEDGE' if resume_hedge else 'DASHBOARD_CONTINUE')
                evidence = dict(runPreference='RUN', checkingOriginal=True) if resume_hedge else dict(runPreference='RUN')
                self.operator._record(dict(job,status='DONE',reason=None,nextAtMs=None,evidence=evidence))
                self.arm, self.resume_check_required = not resume_hedge, resume_hedge
            if round_balances is not None:
                with self.operator.lock:
                    if self.finished_exposure is finished:
                        self.finished_exposure=None
                self.manual_quote_delta,self.gate_external_quote=quote
                self.balance_mismatch,self.operator_review=None,None
            self._transition('ORDER_RECOVERY' if resume_hedge else 'WAITING', None)
            return evidence
        if action in ('check-original', 'take-over', 'cancel-hedge'):
            active = self.journal.active()
            require(active is not None and group_alias(active['group']) == job['group'],
                    'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
            if action == 'take-over':
                with self.operator.lock,self.store.transaction():
                    require(read_control(self.store.load(),COMMAND)['id']==job['id'],'PRODUCTION_OPERATOR_PAUSED')
                    self.operator.take_over(job['group'])
                self._transition('ORDER_RECOVERY', None)
                return dict(controlledBy='USER')
            if action == 'cancel-hedge':
                require(self.operator.manual_group()==job['group'] and self.operator_hedge_mode(active)=='bounded',
                        'PRODUCTION_HEDGE_CANCEL_UNVERIFIED')
                original = next(reversed(self.journal.recovery_orders()),None)
                require(original is not None and self.journal.is_bounded_hedge(original)
                        and order_alias(original)==job['order'],
                        'PRODUCTION_HEDGE_CANCEL_UNVERIFIED')
            self._restore_recovery_currencies()
            self._refresh_native()
            orders, _, _, _ = self._recover()
            if action == 'cancel-hedge':
                order = orders[-1][1] if orders else None
                require(order is not None and order.client_order_id==original.client_order_id,
                        'PRODUCTION_HEDGE_CANCEL_UNVERIFIED')
                if order.is_open:
                    require(read_control(self.store.load(),COMMAND)['id']==job['id'],'PRODUCTION_OPERATOR_PAUSED')
                    if self._cancel_bounded_hedge(order):
                        return dict(status='CANCEL_REQUESTED', order=job['order'])
                    self._recover()
                else:
                    require(order.is_closed,'PRODUCTION_HEDGE_CANCEL_UNVERIFIED')
                    if self.hedge_progress is not None:
                        self.hedge_progress.pop('orderId', None)
                        self.hedge_progress.update(state='CHECKING')
                return dict(status='ORIGINAL_CHANGED', order=job['order'],pairPending=self.journal.active() is not None)
            return dict(status='ORIGINAL_CHECKED', pairPending=self.journal.active() is not None,
                        openOrders=sum(order.is_open for _, order in orders), exposureQuantity=str(self.exposure))
        if action=='finish-hedge':
            from .strategy_lifecycle import execute_offer
            return execute_offer(self,job)
        if action=='retain-exposure':
            return owner_exposure.handle(self,job)
        if action in BALANCE_ACTIONS:
            return self._handle_owner_balance(job)
        if action=='accept-balance':
            return self._accept_operator_balance(job)
        return self._operator_recover(job)

    def _operator_recover(self,job):
        self._restore_recovery_currencies()
        active = self.journal.active()
        if active is None:
            # A restart can occur after paired settlement but before the job receipt.
            for key,raw in self.store.load().items():
                if key.startswith(COMPLETED) and group_alias(key.removeprefix(COMPLETED))==job['group']:
                    closed = json.loads(raw)
                    cover = closed.get('coverBuy')
                    recovery = cover or closed.get('recoveryBuy')
                    require(closed['outcome'] in ('PAIRED','BITGET_COVERED','FIRST_VENUE_CLOSED'),
                            'PRODUCTION_RECOVERY_BUY_EXPOSURE_REMAINS')
                    if recovery is not None:
                        require(not cover, 'LEGACY_RECOVERY_UNAVAILABLE')
                        scope = {}
                        return self.finish_gate_buy_recovery(dict(scope,group=key.removeprefix(COMPLETED),
                            limits=self.authority.operating_limits, id=recovery['approval'],
                            halt=recovery.get('halt',HEDGE_TERMS_HALT)))
                    return self._finish_reconciled_original(key.removeprefix(COMPLETED),job['id'])
            raise ProductionBlocked('PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
        group = active['group']
        require(group_alias(group)==job['group'],'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
        attempted = self.journal.recovery_orders()
        stopped = self.journal.stopped_remainder(active,attempted)
        if (active.get('recoveryBuy') or {}).get('dispatchBlocked') and job.get('review'):
            require(stopped and stopped['requestId']!=job['id'],'PRODUCTION_REMAINDER_DISPATCH_STOPPED')
            attempted = attempted[:2]
        self._refresh_native()
        if job.get('review') and len(attempted)==2:
            halt = self.journal.halt_reason()
            require(halt in PAIR_HALTS,'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
            require_current_remainder_consent(job.get('createdAtMs'),self.clock())
            # Reconcile signed original orders, fills, fees, balances and outstanding orders after a restart.
            reports,_,_,_ = self._recover()
            terms = self.fok_remainder(active,[order for _,order in reports])
            require(terms and terms.get('review')==job['review'],'PRODUCTION_HEDGE_REVIEW_CHANGED')
            identifier = sha256(('remainder:'+group).encode()).hexdigest()[:32]
            permit = dict(id=identifier,orderPrefix=identifier,requestId=job['id'],group=group,groupAlias=job['group'],
                          halt=halt,sell=active['sell'],venue=active['buy'],limits=self.authority.operating_limits,
                          acceptedAtMs=job['createdAtMs'],**terms)
            if stopped:
                permit['previousRequest'] = stopped['requestId']
            return self.recover_gate_buy_once(permit,preflight=False)
        if len(attempted)!=1:
            self._recover()
            require(not self.journal.active(),'PRODUCTION_RECOVERY_BUY_EXPOSURE_REMAINS')
            return self._operator_recover(job)
        require(not job.get('review'),'PRODUCTION_HEDGE_REVIEW_CHANGED')
        halt = self.journal.halt_reason()
        require(halt in PAIR_HALTS,'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
        envelope = active.get('hedgeEnvelope')
        require(envelope is not None,'PRODUCTION_RECOVERY_BUY_ORIGINAL_LIMIT_REQUIRED')
        bounds = dict(groupAlias=job['group'],id=sha256(('recovery:'+group).encode()).hexdigest()[:32],
                      **envelope)
        permit = dict(bounds,group=group,orderPrefix=bounds['id'],requestId=job['id'],halt=halt,
                      sell=active['sell'],venue=bounds.get('venue',active['buy']),limits=self.authority.operating_limits)
        return self.recover_gate_buy_once(permit,preflight=False)

    def _finish_reconciled_original(self,group,request_id):
        halt = self.journal.halt_reason()
        require(self._last_closed_group()[0]==group,'PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
        self._reconcile_idle()
        self._verify_gate()
        self.limits = ApprovedLimits.parse(self.authority.operating_limits)
        self.budget_epoch = self.journal.bind_budget_epoch(self.limits,create=False)
        self._final_market(lambda fresh,_:self._check_resume_risk(fresh))
        require(self.journal.loss_pause_until()<=self.clock(),'PRODUCTION_RECOVERY_BUY_RISK_PAUSE')
        if halt in PAIR_HALTS:
            loss = self.journal.last_round_loss()
            require(loss<=self.limits.max_round_loss,'PRODUCTION_REALIZED_ROUND_LIMIT')
            self.journal.release_halt_read_only(reason=halt,request_id=request_id,at_ms=self.clock())
        require(not self.journal.halt_reason(),'PRODUCTION_RECOVERY_BUY_RISK_HALT')
        self._transition('WAITING',None)
        return dict(status='ORIGINAL_RECONCILED',writeEnabled=False,openOrders=0,exposureQuantity='0')

    def _revalidate_operator_start(self,*,halt_check=None,round_job=None):
        # Account and scope reads also run on the first read-only boot of a new
        # release. The broker must see those facts before it can seal that build.
        fields=self.store.load()
        halt=self.journal.halt_reason(fields=fields)
        if halt_check is not None:
            from .paired_workflow import checked_halt_resume
            from .workspace_lease_recovery import verify_originals
            require(checked_halt_resume(self,fields,halt_check),'PAIRED_CHECK_RESUME_UNAVAILABLE')
            verify_originals(self)
        require((halt_check is not None or halt is None or round_job is not None and halt==ACCOUNT_LEDGER_HALT)
                and not self.journal.active(fields=fields)
                and self.journal.loss_pause_until()<=self.clock(),'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
        self._load_strategy_settings()
        rows=None
        if round_job is None:
            self._reconcile_idle()
        else:
            from .paired_workflow import starts_ended_round, verify_originals
            require(starts_ended_round(self,fields,round_job),'PRODUCTION_CONTROL_STATE_CHANGED')
            verify_originals(self)
            from .strategy_lifecycle import owner_wallet_read
            with owner_wallet_read(self):
                first=self._accounts()
                rows=self._accounts()
            self._require_stable_manual_accounts(first,rows)
            require(all(first[v].get('peer_flows')==rows[v].get('peer_flows') for v in rows),
                    'PRODUCTION_MANUAL_BALANCE_NOT_STABLE')
            _fees(rows)
            self._accept_accounts(rows)
            self.exposure,self.orders_uncertain=ZERO,False
        self._verify_gate()
        self.authority.check_managed_build(require_grant=True)
        self.limits = self.authority.limits
        self.budget_epoch = self.journal.bind_budget_epoch(self.limits)
        self.operator_ready_market_at = self._final_market(lambda fresh,_:self._check_resume_risk(fresh))
        if halt_check is None and round_job is None:
            self.journal.confirm_startup(balances_match=True,no_open_orders=True)
        return rows

    def record_round_opening(self, job, decision, rows):
        balances={v:dict(balances=row['balances'],observed_at_ms=row['observed_at_ms']) for v,row in _opening(rows).items()}
        opening=dict(command=job['id'],decision=decision,opening=balances)
        self.store.add(owner_exposure.ROUND_OPENING,canonical(opening))
        self.store.audit('production_strategy_round_started',opening)

    def _commit_round_start(self,job,rows):
        # Called in the same transaction that checks the FINISH receipt and sets RUN.
        require(0<=self.clock()-min(row['at_ms'] for row in rows.values())<=ACCOUNT_LEASE_MS,
                'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
        halt=self.journal.halt_reason()
        require(halt in (None,ACCOUNT_LEDGER_HALT) and not self.journal.active(),'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
        old=self._local_opening()
        fields=self.store.load()
        finish=read_control(fields,owner_exposure.FINISH_FLOWS)
        flows=dict.fromkeys(BASE,ZERO)
        if finish is not None:
            closed=read_control(fields,COMPLETED+finish['group'])
            require(closed and closed.get('strategyVersion')==finish['decision']==job['strategyVersion'],
                    'PAIRED_OWNERSHIP_UNVERIFIED')
            flows={v:Decimal(finish['quote'][v]) for v in BASE}
        external=[]
        for v,previous in (('bitget',self.manual_quote_delta),('gate',self.gate_external_quote)):
            transfer=rows[v]['balances'][QUOTE_ASSET][0]-Decimal(old[v]['balances'][QUOTE_ASSET]['total'])-flows[v]
            # A withdrawal may exhaust existing outside cash. It never increases the strategy's allowance.
            external.append(previous+max(-max(ZERO,previous),transfer))
        self._commit_accounts(rows)
        self.record_round_opening(job,job['strategyVersion'],rows)
        if finish is not None:
            self.store.add(owner_exposure.FINISH_FLOWS,b'null')
        self.store.add(BITGET_MANUAL_QUOTE_DELTA,str(external[0]).encode())
        self.store.add(OWNER_BALANCE+'gate-quote',str(external[1]).encode())
        if halt:
            self.journal.release_halt_read_only(reason=halt,request_id=job['id'],at_ms=self.clock())
            self.write_alert.balance_reviewed(self.clock())
        self.journal.confirm_startup(balances_match=True,no_open_orders=True)
        return external

    def _load_strategy_settings(self, *, expected_version=None):
        configured = self.operator.configured()
        if expected_version is not None:
            require(configured is not None and configured['version']==expected_version,
                    'PRODUCTION_STRATEGY_SETTINGS_CHANGED')
        if configured is None:
            self.selected_settings, self.strategy_settings_invalid = None,False
            return
        require(configured['scope']==strategy_scope(self.authority.grant), 'PRODUCTION_STRATEGY_SETTINGS_CHANGED')
        self.selected_settings = strategy_settings(configured['settings'],self.authority.operating_limits)
        self.strategy_settings_invalid = False

    def _commit_accounts(self, rows, *, reported=True):
        if self.portfolio:
            self.portfolio.checkpoint(self.store, rows)
        for venue,row in rows.items():
            identifier = AccountId(venue.upper()+'-'+self.ids[venue])
            balances, info = cash_event_balances(row['balances'])
            ts = row['at_ms']*1_000_000
            self.store.append_account_state(AccountState(identifier,AccountType.CASH,None,reported,balances,[],info,UUID4(),ts,ts))

    def _strategy_inventory(self, *, observation=False, recovery=False):
        require(self.budget_epoch is not None or observation, 'PRODUCTION_BUDGET_EPOCH_REQUIRED')
        require(observation or recovery or not self.strategy_settings_invalid, 'PRODUCTION_STRATEGY_SETTINGS_CHANGED')
        return self._budget_inventory(self.accounts, self.budget_epoch, None if recovery else self.selected_settings)

    def _budget_inventory(self, accounts, epoch, settings):
        inventory = {}
        for venue,row in accounts.items():
            quote = row['balances'][QUOTE_ASSET][1]
            if epoch is not None:
                opening,caps = epoch
                opening_quote = Decimal(opening[venue]['balances'][QUOTE_ASSET]['available'])
                manual_delta = self.manual_quote_delta if venue=='bitget' else self.gate_external_quote
                cap = caps[venue]
                if settings is not None:
                    cap = smaller_cap(cap, optional_total(settings['quoteByVenue'][venue]))
                _,quote = allocated_quote(opening_quote,quote,cap,manual_delta)
            elif settings is not None:
                quote = smaller_cap(quote, optional_total(settings['quoteByVenue'][venue]))
            owned,available,_ = row['balances'][BASE[venue]]
            inventory[venue] = Inventory(available,quote,owned_base=owned)
        return inventory

    def _allocated(self, snapshot, inventory, accounts=None):
        paired=self._paired_policy() if self.operator is not None else None
        if paired and paired['spec']['templateId']=='custom-two-leg':
            return paired['capital']
        accounts = self.accounts if accounts is None else accounts
        return sum((inv.quote+accounts[v]['balances'][QUOTE_ASSET][2]
                    +inv.owned_base*Decimal(snapshot['markets'][v]['asks'][0][0])
                    for v,inv in inventory.items()),ZERO)

    def review_workspace_capital(self, settings, limits, *, spec=None):
        ceiling = optional_total(settings['totalCapitalUsdt'])
        if ceiling is None and limits.total_capital is None:
            return
        accounts, snapshot = self.accounts, self.workspace_market
        require(accounts and snapshot and not self.balance_mismatch and
                0 <= self.clock()-min(row['at_ms'] for row in accounts.values()) <= ACCOUNT_LEASE_MS,
                'WORKSPACE_CAPITAL_VALUATION_UNAVAILABLE')
        epoch = self.journal.bind_budget_epoch(limits, create=False)
        inventory = self._budget_inventory(accounts, epoch, settings)
        allocated = None
        def check(market, _):
            nonlocal allocated
            if spec and spec['templateId']=='custom-two-leg':
                bound=self.operator.workspace.current(self.store.load())
                allocated=self._paired_policy()['capital'] if bound and bound['spec']==spec else ZERO
            else:
                allocated = self._allocated(market, inventory, accounts)
        try:
            self._final_market(check, snapshot=snapshot)
        except (MarketPause, BookUnavailable, OnceBlocked, ArithmeticError, ValueError, KeyError, TypeError):
            raise ProductionBlocked('WORKSPACE_CAPITAL_VALUATION_UNAVAILABLE') from None
        require(allocated is not None, 'WORKSPACE_CAPITAL_VALUATION_UNAVAILABLE')
        require(within_cap(allocated, ceiling), 'PRODUCTION_STRATEGY_CAPITAL_LIMIT')
        require(within_cap(allocated, limits.total_capital), 'PRODUCTION_CAPITAL_LIMIT')

    def _check_resume_risk(self, snapshot):
        require(self.journal.remaining_profit_shortfall()>ZERO,PROFIT_SHORTFALL_HALT)
        require(0<=self.clock()-self.account_at<=ACCOUNT_LEASE_MS, 'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
        allocated = self._allocated(snapshot,self._strategy_inventory())
        self._check_strategy_capital(allocated)
        self.limits.check_resume(allocated_capital=allocated,
                                 exposure=self.exposure,realized_daily_loss=self.journal.daily_losses(self.clock()))

    def _check_strategy_capital(self, allocated):
        if self.selected_settings is not None:
            require(within_cap(allocated, optional_total(self.selected_settings['totalCapitalUsdt'])),
                    'PRODUCTION_STRATEGY_CAPITAL_LIMIT')

    def _require_stable_manual_accounts(self, first, second):
        require(all(first[v]['balances']==second[v]['balances']
                    and first[v]['platform_fee']==second[v]['platform_fee']
                    and first[v]['taker_rate']==second[v]['taker_rate'] for v in self.ids),
                'PRODUCTION_MANUAL_BALANCE_NOT_STABLE')

    def owner_balance(self, bound, fields):
        from .paired_workflow import ended_round
        ended=ended_round(self,fields)
        mismatch = self.balance_mismatch
        halt = self.journal.halt_reason(fields=fields)
        review = None
        if not ended and halt == ACCOUNT_LEDGER_HALT and mismatch:
            signature = [bound['decision'], (self.write_alert.record or {}).get('id'), mismatch['balancesByVenue']]
            review = sha256(canonical(signature)).hexdigest()
        job = read_control(fields, COMMAND) or {}
        receipt = self.operator._result(job) if (job.get('action') in BALANCE_ACTIONS | {'retain-exposure','finish-hedge'} and
            (job.get('strategy'),job.get('revision')) == (bound['spec']['id'],bound['spec']['revision'])) else None
        if ended:
            saved=self.finished_exposure
            net=saved[2] if saved and saved[:2]==(bound['decision'],ended['id']) else None
            return dict(halted=False,review=None,mismatch=None,dismissed=False,job=receipt,netExposure=net,handoff=None)
        handoff=owner_exposure.remaining(self,bound,fields)
        net=owner_exposure.view(self,fields)
        if net and handoff and net['atMs']<=handoff['fillAtMs']:
            net=None
        return dict(halted=halt == ACCOUNT_LEDGER_HALT, review=review, mismatch=mismatch if review else None,
                    dismissed=bool(review and read_control(fields,OWNER_BALANCE+'dismissed') == review),
                    job=receipt,netExposure=net,handoff=handoff)

    def _owner_balance_blocker(self, request):
        fields = self.store.load()
        bound = self.operator.workspace.current(fields)
        if (not bound or bound['phase'] != 'ACTIVE' or
                (request['strategy'],request['revision']) != (bound['spec']['id'],bound['spec']['revision'])):
            return 'WORKSPACE_BINDING_CHANGED'
        from .paired_workflow import ended_round
        if ended_round(self,fields):
            return 'PAIRED_ROUND_ALREADY_ENDED'
        if (self.arm or self.operator.preference(fields=fields) != 'PAUSED' or
                self.journal.halt_reason(fields=fields) != ACCOUNT_LEDGER_HALT):
            return 'PRODUCTION_MANUAL_BALANCE_REVIEW_UNAVAILABLE'
        if self.journal.active(fields=fields) or any(o.is_open for o in self.store.load_orders().values()):
            return 'PRODUCTION_NATIVE_ORDER_REMAINS'
        if request['action'] != 'inspect-balance' and self.owner_balance(bound,fields)['review'] != request['review']:
            return 'PRODUCTION_BALANCE_REVIEW_CHANGED'
        return None

    def _handle_owner_balance(self, job):
        key = OWNER_BALANCE+'receipt:'+job['id']
        prior = read_control(self.store.load(),key)
        if prior:
            return prior
        reason = self._owner_balance_blocker(job)
        require(reason is None, reason)
        rows = self._accounts()
        fresh = self._accounts()
        changed = self._observe_idle_balances(fresh)
        self._require_stable_manual_accounts(rows,fresh)
        require(all(rows[v].get('peer_flows') == fresh[v].get('peer_flows') for v in rows),
                'PRODUCTION_MANUAL_BALANCE_NOT_STABLE')
        reason = self._owner_balance_blocker(job)
        require(reason is None, reason)
        action = job['action']
        result = dict(status='DIFFERENCE_REVIEWED')
        if changed and action == 'inspect-balance':
            return result
        if action == 'dismiss-balance':
            with self.store.transaction():
                self.store.add(OWNER_BALANCE+'dismissed', canonical(job['review']))
                self.store.audit('production_owner_balance_dismissed',dict(requestId=job['id'],review=job['review'],
                    strategy=job['strategy'],revision=job['revision']))
                self.store.add(key,canonical(result))
            return result
        balances = (self.balance_mismatch or {}).get('balancesByVenue',{})
        quote = dict(bitget=self.manual_quote_delta,gate=self.gate_external_quote)
        if changed:
            # A missing asset is unknown. A locked balance can still belong to a working order.
            require(all(r['exchange'] is not None and r['ledger'] is not None and
                        Decimal(r['ledger']['locked']) == ZERO for assets in balances.values() for r in assets.values())
                    and all(locked == ZERO for row in fresh.values() for _,_,locked in row['balances'].values()),
                    'PRODUCTION_MANUAL_BALANCE_SCOPE_INVALID')
            _fees(fresh)
            for venue, assets in balances.items():
                if QUOTE_ASSET in assets:
                    quote[venue] += max(ZERO,Decimal(assets[QUOTE_ASSET]['delta']['total']))
        result = dict(status='BALANCE_RECONCILED')
        with self.store.transaction():
            if changed:
                self._commit_accounts(fresh)
                self.store.add(BITGET_MANUAL_QUOTE_DELTA,str(quote['bitget']).encode())
                self.store.add(OWNER_BALANCE+'gate-quote',str(quote['gate']).encode())
            self.store.audit('production_owner_balance_reconciled',dict(requestId=job['id'],strategy=job['strategy'],
                revision=job['revision'],review=job.get('review'),balances=balances,
                observedAtMs=min(r['at_ms'] for r in fresh.values())))
            self.journal.release_halt_read_only(reason=ACCOUNT_LEDGER_HALT,request_id=job['id'],at_ms=self.clock())
            self.store.add(key,canonical(result))
            self.write_alert.balance_reviewed(self.clock())
        self.manual_quote_delta,self.gate_external_quote = quote['bitget'],quote['gate']
        self.balance_mismatch,self.operator_review = None,None
        self._accept_accounts(fresh)
        self.exposure,self.orders_uncertain = ZERO,False
        self._transition('WAITING',None)
        return result

    def _prepare_operator_balance(self,rows,differences):
        self.operator_review = None
        if (set(differences)!={'bitget'} or not set(differences['bitget'])<=BITGET_MANUAL_ASSETS
                or any(locked!=ZERO for row in rows.values() for _,_,locked in row['balances'].values())):
            return
        saved = self._local_opening()['bitget']['balances']
        changes = {}
        for asset in differences['bitget']:
            if asset not in saved or asset not in rows['bitget']['balances'] or Decimal(saved[asset]['locked'])!=ZERO:
                return
            before = Decimal(saved[asset]['total'])
            after = rows['bitget']['balances'][asset][0]
            changes[asset] = dict(before=str(before),after=str(after),difference=str(after-before))
        self.operator_review = dict(id=sha256(canonical(changes)).hexdigest(),venue='bitget',assets=changes,
                                    observedAtMs=rows['bitget']['at_ms'])

    def _accept_operator_balance(self,job):
        from .production_controls import read_control
        prior = read_control(self.store.load(),'openai:production:operator-balance:'+job['id'])
        if prior is not None:
            return prior
        require(self.operator.preference()=='PAUSED' and self.journal.halt_reason()==ACCOUNT_LEDGER_HALT
                and self.operator_review is not None and self.operator_review['id']==job['review'],
                'PRODUCTION_BALANCE_REVIEW_CHANGED')
        expected = self.operator_review
        rows,deltas = self._read_manual_bitget_change()
        self._prepare_operator_balance(rows,self._balance_differences(rows))
        require(self.operator_review is not None and self.operator_review['id']==job['review']
                and set(deltas)==expected['assets'].keys(),'PRODUCTION_BALANCE_REVIEW_CHANGED')
        saved = self._local_opening()['bitget']['balances']
        account = self.store.load_account(AccountId('BITGET-'+self.ids['bitget']))
        start = account.last_event.ts_event//1_000_000
        end = rows['bitget']['at_ms']
        evidence = self._bitget_transfer_evidence(saved,rows,start,end)
        fresh = self._accounts()
        self._require_stable_manual_accounts(rows,fresh)
        require(evidence==self._bitget_transfer_evidence(saved,fresh,start,fresh['bitget']['at_ms']),
                'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_CHANGED')
        quote_delta = self.manual_quote_delta+max(ZERO,deltas.get('USDT',ZERO))
        result = dict(status='BALANCE_ACCEPTED',venue='bitget',assets=list(deltas))
        with self.store.transaction():
            self._commit_accounts({'bitget':fresh['bitget']})
            self.store.add(BITGET_MANUAL_QUOTE_DELTA,str(quote_delta).encode())
            self.journal.release_halt_read_only(reason=ACCOUNT_LEDGER_HALT,request_id=job['id'],at_ms=self.clock())
            self.store.audit('production_manual_bitget_balance_recorded',
                dict(requestId=job['id'],observedAtMs=fresh['bitget']['at_ms'],assets=expected['assets'],transfers=evidence))
            self.store.add('openai:production:operator-balance:'+job['id'],canonical(result))
            self.write_alert.balance_reviewed(self.clock())
        self.manual_quote_delta = quote_delta
        self.balance_mismatch,self.operator_review = None,None
        self._accept_accounts(fresh)
        self.exposure,self.orders_uncertain = ZERO,False
        self._transition('WAITING',None)
        return result

    def _bitget_transfer_evidence(self,saved,rows,start,end):
        from .venue_execution import Route, _amount, _uid

        require(type(start) is int and 1_000_000_000_000<=start<end
                and end-start<=30*86_400_000,'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED')
        evidence = {}
        for asset in sorted(saved):
            records = self.bridges['bitget']._call(Route('GET','/api/v3/account/financial-records',{
                'category':'SPOT','coin':asset,'startTime':str(start),'endTime':str(end),'limit':'100'}))
            require(type(records) is dict and type(records.get('list')) is list and len(records['list'])<100,
                    'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED')
            transfers = []
            for row in records['list']:
                require(type(row) is dict and _uid(row.get('id')) and type(row.get('ts')) is str
                        and re.fullmatch('[0-9]{13}',row['ts']) and start<int(row['ts'])<=end
                        and type(row.get('category')) is str and row['category'].upper()=='SPOT'
                        and row.get('coin')==asset and asset in BITGET_MANUAL_ASSETS
                        and row.get('type') in ('TRANSFER_IN','TRANSFER_OUT'),
                        'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED')
                amount = _amount(row.get('amount'),signed=True)
                require(amount!=ZERO and (amount>ZERO)==(row['type']=='TRANSFER_IN')
                        and _amount(row.get('fee','0'),signed=True)==ZERO,
                        'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED')
                transfers.append((int(row['ts']),int(row['id']),amount,_amount(row.get('balance'))))
            require(len({record[1] for record in transfers})==len(transfers),
                    'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED')
            balance = Decimal(saved[asset]['total'])
            for _,_,amount,reported in sorted(transfers):
                balance += amount
                require(balance==reported,'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED')
            require(balance==rows['bitget']['balances'][asset][0],
                    'PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED')
            evidence[asset] = [str(record[1]) for record in sorted(transfers)]
        return evidence

    def _read_manual_bitget_change(self):
        require(self.journal.halt_reason()==ACCOUNT_LEDGER_HALT and not self.journal.active()
                and not any(order.is_open for order in self.store.load_orders().values()),
                'PRODUCTION_MANUAL_BALANCE_REVIEW_UNAVAILABLE')
        saved = self._local_opening()
        before = self._accounts()
        after = self._accounts()
        self._require_stable_manual_accounts(before,after)
        observed = _opening(after)
        require(all(observed[v]['balances'].keys()==saved[v]['balances'].keys() for v in self.ids),
                'PRODUCTION_MANUAL_BALANCE_SCOPE_INVALID')
        changed = self._balance_changes(observed,saved)
        require(set(changed)<={'bitget'} and set(changed.get('bitget', ()))<=BITGET_MANUAL_ASSETS
                and all(locked==ZERO for row in after.values() for _,_,locked in row['balances'].values())
                and all(Decimal(row['locked'])==ZERO for venue in saved.values() for row in venue['balances'].values()),
                'PRODUCTION_MANUAL_BALANCE_SCOPE_INVALID')
        _fees(after)
        deltas = {asset:Decimal(observed['bitget']['balances'][asset]['total'])
                  -Decimal(saved['bitget']['balances'][asset]['total']) for asset in changed.get('bitget', ())}
        return after,deltas

    def _review_halt_release(self):
        if self.authority is None or not self.authority.preflight or self.clock()<self.halt_review_at:
            return
        reviewed = None
        try:
            reviewed = self.authority.read_recovery_request()
            if reviewed is None:
                return
            request,limits = reviewed
            require(not self.arm and self.journal.halt_reason()==request['halt']
                    and not self.journal.active(), 'PRODUCTION_RECOVERY_HALT_CHANGED')
            manual = request.get('acceptBitgetBalanceChange') is True
            if manual:
                rows,deltas = self._read_manual_bitget_change()
                self._accept_accounts(rows)
                self.exposure, self.orders_uncertain = ZERO, False
            else:
                self._reconcile_idle()
            prior = self.limits,self.budget_epoch,self.manual_quote_delta
            try:
                if manual:
                    self.manual_quote_delta += deltas.get(QUOTE_ASSET,ZERO)
                self._verify_gate()
                require(self.journal.last_round_loss()<=limits.max_round_loss,'PRODUCTION_REALIZED_ROUND_LIMIT')
                self.limits = limits
                self.budget_epoch = self.journal.bind_budget_epoch(limits,create=False)
                self._final_market(lambda fresh,_:self._check_resume_risk(fresh))
                if manual:
                    fresh_accounts = self._accounts()
                    self._require_stable_manual_accounts(rows,fresh_accounts)
                    rows = fresh_accounts
                    self._accept_accounts(rows)
                require(self.authority.read_recovery_request()==reviewed, 'PRODUCTION_RECOVERY_REQUEST_CHANGED')
                require(0<=self.clock()-self.account_at<=ACCOUNT_LEASE_MS,'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
                with self.store.transaction():
                    self.journal.release_halt_read_only(reason=request['halt'],request_id=request['id'],at_ms=self.clock())
                    if manual and deltas:
                        self._commit_accounts({'bitget':rows['bitget']})
                        self.store.add(BITGET_MANUAL_QUOTE_DELTA,str(self.manual_quote_delta).encode())
                        self.store.audit('production_manual_bitget_balance_recorded',
                                         dict(requestId=request['id'], observedAtMs=rows['bitget']['at_ms'],
                                              assetDeltas={asset:str(delta) for asset,delta in deltas.items()}))
                quote_delta = self.manual_quote_delta
            finally:
                self.limits,self.budget_epoch,self.manual_quote_delta = prior
            self.manual_quote_delta = quote_delta
        except (OSError,RuntimeError,ValueError) as error:
            self.halt_review_at = self.clock()+15_000
            if reviewed is not None and reviewed[0].get('acceptBitgetBalanceChange') is True:
                self.accounts, self.exposure, self.orders_uncertain = None, None, True
            reason = str(error) if re.fullmatch('[A-Z][A-Z0-9_]{1,95}',str(error)) else 'PRODUCTION_RECOVERY_UNVERIFIED'
            result = dict(id=None if reviewed is None else reviewed[0]['id'],outcome='BLOCKED',reason=reason)
            if result!=self.verified_halt_request:
                self.store.audit('production_halt_release_blocked',result)
            self.verified_halt_request = result
            return
        self.verified_halt_request = dict(id=request['id'],outcome='RELEASED_READ_ONLY',reason=request['halt'])
        if manual:
            self.balance_mismatch = None
            self.write_alert.reconciled(self.clock())
        self._transition('WAITING','PRODUCTION_FRESH_ACTIVATION_REQUIRED')

    def _review_manual_balance_mismatch(self, snapshot):
        halt = self.journal.halt_reason()
        if (self.authority is not None and self.authority.preflight and snapshot['execution_fresh']
                and halt==ACCOUNT_LEDGER_HALT):
            self._review_halt_release()
            if self.journal.halt_reason() is None:
                self.account_read_failures = 0
                self.account_retry_at = 0
                return True
        return False

    def _sizing_reason(self, diagnostic, buy):
        reason = diagnostic.get('reason','NO_MATCHED_LOT')
        if reason=='QUOTE_INSUFFICIENT':
            available = self.accounts[buy]['balances'][QUOTE_ASSET][1]
            return 'USDT_INSUFFICIENT' if diagnostic['required_quote']>available else 'QUOTE_POOL_LIMIT'
        return reason

    def _risk_reason(self, error, risk):
        reason = str(error)
        if reason=='PRODUCTION_CAPITAL_LIMIT':
            if not within_cap(risk['allocated_capital'], self.limits.total_capital):
                return 'TOTAL_CAPITAL_LIMIT'
            cap = self.limits.bitget_quote if risk['buy_venue']=='bitget' else self.limits.gate_quote
            if not within_cap(risk['quote_needed'], cap):
                return 'QUOTE_POOL_LIMIT'
        if reason=='PRODUCTION_LOSS_LIMIT':
            return 'ROUND_LOSS_LIMIT' if risk['projected_loss']>self.limits.max_round_loss else 'DAILY_LOSS_LIMIT'
        return reason

    def _entry_scope(self, settings=None):
        if settings is None:
            settings = self.selected_settings
        cap = min(MAX_LEG, self.limits.max_exposure) if self.limits else MAX_LEG
        if settings is None:
            return DIRECTIONS, cap
        directions = tuple(pair for pair in DIRECTIONS if pair[0] in settings['buyOn'])
        return directions, min(cap, Decimal(settings['maxLegUsdt']))

    def _paired_policy(self, fields=None):
        if self.operator is None:
            return None
        fields = self.store.load() if fields is None else fields
        bound = self.operator.workspace.current(fields)
        if not bound:
            return None
        from .paired_workflow import CLOSE, CONTROL, policy
        if (bound['spec'].get('templateId')!='custom-two-leg' and not read_control(fields,CLOSE+bound['decision'])
                and not read_control(fields,CONTROL+bound['decision'])):
            return None
        return policy(self.operator.workspace,fields,bound)

    def _opportunities(self, snapshot, *, fixed=None, phase='candidate', fields=None):
        fees = _fees(self.accounts)
        inventory = self._strategy_inventory()
        choices = []
        directions, max_leg = self._entry_scope()
        paired = self._paired_policy(fields)
        terms_options = {}
        if paired:
            if not paired['canEnter']:
                return []
            if phase=='candidate' and (getattr(self,'paired_funds_warning',None) or {}).get('code') in (
                    'INSUFFICIENT_AVAILABLE_FUNDS','PRODUCTION_CAPITAL_LIMIT','PRODUCTION_STRATEGY_CAPITAL_LIMIT','PRODUCTION_EXPOSURE_LIMIT'):
                self.paired_funds_warning=None
            directions = [(paired['buy'],paired['sell'])]
            from .paired_workflow import required_bp
            terms_options = dict(entry_bp=required_bp(paired))
            if paired['spec'].get('templateId')=='custom-two-leg':
                terms_options['pair_rule']=paired
            else:
                terms_options['fixed_quantity']=paired['quantity']
        for buy,sell in directions:
            if fixed is not None and (buy,sell) != fixed[:2]:
                continue
            diagnostic = {} if self.funnel is not None or paired else None
            terms = production_terms(snapshot,fees,inventory,buy,sell,
                                     fixed_terms=None if fixed is None else fixed[2],diagnostic=diagnostic,max_leg=max_leg,
                                     **terms_options)
            if paired and not terms and diagnostic.get('reason') in ('INVENTORY_INSUFFICIENT','QUOTE_INSUFFICIENT'):
                venue=buy if diagnostic['reason']=='QUOTE_INSUFFICIENT' else sell
                self.paired_funds_warning=dict(code='INSUFFICIENT_AVAILABLE_FUNDS',venue=venue)
            if terms is not None:
                if paired and any(paired['legCaps'][venue] is not None and value>paired['legCaps'][venue]
                                  for venue,value in ((buy,terms.buy_notional),(sell,terms.sell_notional))):
                    continue
                # Locked assets still carry risk, although they cannot fund an order.
                allocated = self._allocated(snapshot,inventory)
                if paired and paired['spec']['templateId']=='custom-two-leg':
                    allocated=(allocated+terms.estimated_quote_cost+terms.sell_notional if paired['action']=='OPEN'
                               else max(terms.estimated_quote_cost,allocated))
                risk = dict(buy_venue=buy,buy_notional=terms.buy_notional,sell_notional=terms.sell_notional,
                            quote_needed=terms.estimated_quote_cost,allocated_capital=allocated,current_exposure=ZERO,
                            resulting_exposure=max(terms.sell_quantity*Decimal(snapshot['markets'][sell]['bids'][0][0]),
                                                   terms.buy_notional),
                            projected_loss=max(ZERO,-_estimated_net_profit(terms)),
                            realized_daily_loss=self.journal.daily_losses(self.clock()))
                try:
                    if self.owner_retained:
                        quantity=owner_exposure.net_quantity(self.owner_account_sample,self.budget_epoch[0])
                        marked=owner_exposure.valuation(quantity,snapshot)
                        require(marked is not None and marked+risk['resulting_exposure']<=self.limits.max_exposure,
                                'PRODUCTION_EXPOSURE_LIMIT')
                    self._check_strategy_capital(allocated)
                    self.limits.check(**risk)
                except ProductionBlocked as error:
                    if paired and self.owner_retained and str(error)=='PRODUCTION_EXPOSURE_LIMIT':
                        self.paired_funds_warning=dict(code=str(error),used=str(marked) if marked is not None else None,total=str(self.limits.max_exposure))
                    if paired and str(error) in ('PRODUCTION_CAPITAL_LIMIT','PRODUCTION_STRATEGY_CAPITAL_LIMIT'):
                        self.paired_funds_warning=dict(code=str(error),used=str(paired['capital']),
                                                       total=paired['spec']['settings'].get('limits',{}).get('totalUsdt'))
                    if self.funnel is not None:
                        self.funnel.observe(buy,sell,phase=phase,terms=terms,reason=self._risk_reason(error,risk))
                    continue
                choices.append((buy,sell,terms,risk))
                if self.funnel is not None:
                    self.funnel.observe(buy,sell,phase=phase,terms=terms,risk_passed=True)
            elif self.funnel is not None:
                try:
                    observed = None
                    if fixed is None:
                        diagnostic.clear()
                        observed = observed_terms(snapshot,fees,inventory,buy,sell,diagnostic=diagnostic,
                                                  try_profitable=False,max_leg=max_leg)
                    reason = ('DYNAMIC_BP_NOT_MET' if observed is not None and not observed.passes_profit
                              else self._sizing_reason(diagnostic,buy))
                    self.funnel.observe(buy,sell,phase=phase,terms=observed,reason=reason)
                except (ValueError,ArithmeticError,RuntimeError):
                    # A diagnostic-only sizing pass cannot block the other direction.
                    self.funnel.observe(buy,sell,phase=phase,reason='DIAGNOSTIC_UNAVAILABLE')
        return sorted(choices,key=lambda item:_estimated_net_profit(item[2]),reverse=True)

    def _final_market(self, check, *, snapshot=None):
        snap = self._market_read() if snapshot is None else snapshot
        deadline = time.monotonic()+0.150
        for _ in range(3):
            try:
                books,view = _read_timed_books(snap,latest_gate=True)
                row = dict(snap['markets']['gate'],bids=view.bids,asks=view.asks,book_id=view.sequence,
                           source_at_ms=view.event_at_ms,received_at_ms=view.receive_at_ms)
                updated = dict(snap,markets=dict(snap['markets'],gate=row))
                check(updated,books)
                snap['gate_feed'].verify(view)
            except (BookUnavailable,OnceBlocked) as error:
                if str(error) not in ('GATE_BOOK_SEQUENCE_CHANGED','GATE_WS_UPDATE_PENDING'):
                    if isinstance(error,BookUnavailable) or str(error) in MARKET_LEASE_FAILURES or str(error).startswith('GATE_'):
                        raise MarketPause(str(error)) from None
                    raise
                if time.monotonic()>=deadline:
                    break
                continue
            bitget = snap['markets']['bitget']
            oldest = min(snap['received_at_ms'],bitget['source_at_ms'],bitget['response_generated_at_ms'])
            if not 0<=time.time_ns()//1_000_000-oldest<=MAX_SNAPSHOT_SKEW_MS:
                raise MarketPause('PRODUCTION_FINAL_BOOK_EXPIRED')
            if time.monotonic()>deadline:
                raise MarketPause('PRODUCTION_FINAL_BOOK_RECHECK_EXHAUSTED')
            return oldest
        raise MarketPause('PRODUCTION_FINAL_BOOK_RECHECK_EXHAUSTED')

    def _first_check(self, buy, sell, terms, first_venue=None, hedge_evidence=None):
        mark = band = selection = first_mark = None
        if first_venue is not None:
            if hedge_evidence is not None:
                first_mark = self._bounded_fee_mark(first_venue,self.accounts[first_venue]['taker_rate'])
            hedge_venue = sell if first_venue==buy else buy
            side = OrderSide.SELL if first_venue==buy else OrderSide.BUY
            mark = self._bounded_fee_mark(hedge_venue,self._bounded_rate(hedge_venue,side))
            band = self._read_hedge_band(hedge_venue)
        def check(snap,books):
            nonlocal selection
            require(0<=self.clock()-self.account_at<=ACCOUNT_LEASE_MS, 'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
            choices = self._opportunities(snap, fixed=(buy,sell,terms), phase='sign')
            require(bool(choices), 'PRODUCTION_FINAL_OPPORTUNITY_CHANGED')
            if first_venue is not None:
                self._confirm_bounded_fee(first_mark)
                self._confirm_bounded_fee(mark)
                _, _, _, risk = choices[0]
                selection = self._bounded_entry(books,buy,sell,terms,risk,band=band,mark=mark)
                require(selection['venue'] == first_venue, 'PRODUCTION_FINAL_OPPORTUNITY_CHANGED')
                if hedge_evidence is not None:
                    first_buy=first_venue==buy
                    first_rate=self.accounts[first_venue]['taker_rate'] if first_mark is None else first_mark['feeRate']
                    first_qty=terms.buy_quantity if first_buy else terms.sell_quantity
                    principal=(terms.buy_notional*(ONE+first_rate) if first_buy else terms.sell_notional*(ONE-first_rate))
                    unit=principal/(first_qty if terms.sizing else terms.canonical_quantity)
                    rate=self._bounded_rate(hedge_venue,side) if mark is None else mark['feeRate']
                    hedge_evidence.update(snapshot=snap,books=books,unitCash=unit,rate=rate)
        try:
            oldest = self._final_market(check)
            if band is None:
                return oldest
            oldest = self._oldest_hedge_evidence(oldest,band,mark)
            if first_mark is not None:
                oldest = min(oldest,first_mark['observedAtMs'])
            if hedge_evidence is not None:
                hedge_evidence.update(at=oldest,band=band,mark=mark,firstMark=first_mark)
            return oldest,selection
        except (MarketPause,BookUnavailable,ProductionBlocked) as error:
            if self.funnel is not None:
                self.funnel.sign_result(buy,sell,str(error))
            raise

    def _depth_first_enabled(self):
        return (self.limits is not None and self.limits.hedge_policy == DEPTH_FIRST_HEDGE
                and (self.fixture or self.operator is not None))

    def _bounded_running(self):
        return self._depth_first_enabled() and (self.fixture or self.operator.preference()=='RUN')

    def _bounded_rate(self, venue, side):
        account = self.accounts[venue]
        try:
            maker = Decimal(account['maker_rate'])
        except (KeyError, TypeError, InvalidOperation):
            raise ProductionBlocked('PRODUCTION_HEDGE_FEE_UNVERIFIED') from None
        require(maker.is_finite() and -ONE < maker < ONE, 'PRODUCTION_HEDGE_FEE_UNVERIFIED')
        rate = max(account['taker_rate'],maker)
        require(side != OrderSide.BUY or not rate or account['platform_fee'] is not None,
                'PRODUCTION_HEDGE_NET_QUANTITY_UNVERIFIED')
        return rate

    def _bounded_locks(self, order, rows, opening):
        venue = order.instrument_id.venue.value.lower()
        buy = order.side == OrderSide.BUY
        asset = QUOTE_ASSET if buy else BASE[venue]
        principal = order.leaves_qty.as_decimal() * (order.price.as_decimal() if buy else ONE)
        locked = rows[venue]['balances'][asset][2] - Decimal(opening[venue]['balances'][asset]['locked'])
        if self.portfolio and locked!=principal and asset in rows[venue]['peer_locks_pending']:
            raise MarketPause('WORKSPACE_PEER_RECONCILIATION_PENDING')
        # Only the exact native order may explain a change in locked funds.
        require(principal <= locked <= principal * (ONE + rows[venue]['taker_rate']),
                'PRODUCTION_HEDGE_LOCK_UNVERIFIED')
        return {(venue,asset):locked}

    def _bounded_entry(self, books, buy, sell, terms, risk, *, band=None, mark=None):
        selection = first_leg_selection(books,buy,sell,terms)
        paired = self._paired_policy()
        if paired:
            require(paired['canEnter'] and (buy,sell)==(paired['buy'],paired['sell']),
                    'WORKSPACE_BINDING_CHANGED')
            selection = dict(selection,venue=paired['first'],reason='OWNER_ORDERED_LEGS')
        first = selection['venue']
        first_buy = first == buy
        venue, side = (sell,OrderSide.SELL) if first_buy else (buy,OrderSide.BUY)
        rate = self._bounded_rate(venue,side) if mark is None else mark['feeRate']
        entry_fee = self.accounts[first]['taker_rate']
        cash = (-terms.buy_notional * (ONE+entry_fee) if first_buy else terms.sell_notional * (ONE-entry_fee))
        quantity=terms.canonical_quantity
        if terms.sizing:
            quantity=Decimal(terms.sizing['secondGross'])
            principal=terms.estimated_quote_cost if first_buy else terms.estimated_quote_proceeds
            first_net=Decimal(terms.sizing['firstGross'])*Decimal(terms.sizing['firstFactor'])
            cash=(-ONE if first_buy else ONE)*principal*quantity/first_net
        daily = risk['realized_daily_loss']
        inventory = self._strategy_inventory()
        bound = hedge_price(venue=venue,side=side,quantity=quantity,cash_flow=cash,
                            minimum_pnl=ZERO,fee_rate=rate,inventory=inventory[venue],book=books[venue],
                            remaining_notional=self._entry_scope()[1],
                            return_rate=Decimal(hedge_floor_bp(self.selected_settings))/BP,buy_cost=-cash if first_buy else ZERO,
                            venue_bound=self._venue_limit(side,band))
        self.limits.check_resume(allocated_capital=risk['allocated_capital'],exposure=ZERO,realized_daily_loss=daily)
        require(bound is not None, 'PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE')
        return selection

    def _read_hedge_band(self, venue):
        try:
            return capture_hedge_price_band(venue)
        except ValueError as error:
            raise MarketPause(str(error)) from None

    def _venue_limit(self, side, band):
        if band is None:
            return None
        lower,upper,observed = band
        if not 0<=self.clock()-observed<=MAX_SNAPSHOT_SKEW_MS:
            raise MarketPause('PRODUCTION_HEDGE_PRICE_BAND_EXPIRED')
        return upper if side==OrderSide.BUY else lower

    @staticmethod
    def _oldest_hedge_evidence(book_at, band, mark):
        return min(book_at,band[2]) if mark is None else min(book_at,band[2],mark['observedAtMs'])

    def _bounded_fee_mark(self, venue, rate):
        if self.accounts[venue]['platform_fee'] is None or not rate:
            return None
        bid,_ = self._recovery_fee_reserve(venue,MAX_LEG,self.accounts[venue],incident=False,fee_rate=rate)
        with localcontext() as context:
            context.prec = 80
            fee_tokens = (MAX_LEG*rate/Decimal(bid['price'])).quantize(Decimal('0.00000001'), rounding=ROUND_CEILING)
            ask = capture_fee_mark(venue,fee_tokens)
            effective = max(rate,rate*Decimal(ask['price'])/Decimal(bid['price']))
        return dict(feeRate=effective,observedAtMs=min(bid['observedAtMs'],ask['observedAtMs']),
                    debitPrice=Decimal(ask['price']),debitQuantity=fee_tokens)

    def _confirm_bounded_fee(self, mark):
        if mark is not None and not 0 <= self.clock()-mark['observedAtMs'] <= MAX_SNAPSHOT_SKEW_MS:
            raise MarketPause('FEE_MARK_EXPIRED')

    def _bounded_quote(self, snap, books, plan, orders, cash, working, *, close_at_first_venue=False,
                       band=None, mark=None, buy_cost=ZERO, fixed_limit=None, owner_loss=None):
        side = OrderSide.SELL if plan['firstSide']=='BUY' else OrderSide.BUY
        venue = plan['sell'] if side == OrderSide.SELL else plan['buy']
        if close_at_first_venue:
            venue = plan['firstVenue']
        quantity = self.exposure if side == OrderSide.SELL else -self.exposure
        if 'pairedSizing' in plan:
            balance=self.paired_balance
            require(balance and balance.get('group')==plan['group'] and balance.get('firstUnitCash') is not None,
                    'PAIRED_FIRST_CASH_UNVERIFIED')
            quantity=balance['firstRemaining' if close_at_first_venue else 'secondRemaining']
            if quantity<=0:
                return None
            cash=balance['firstUnitCash']*quantity*(ONE if side==OrderSide.BUY else -ONE)
            buy_cost=-cash if side==OrderSide.SELL else ZERO
        require(0 <= self.clock()-self.account_at <= ACCOUNT_LEASE_MS, 'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
        require(snap['markets'][venue]['sellable' if side==OrderSide.SELL else 'buyable'] is True,
                'PRODUCTION_HEDGE_MARKET_UNAVAILABLE')
        inventory = self._strategy_inventory(recovery=True)
        daily = self.journal.daily_losses(self.clock())
        self.limits.check_resume(allocated_capital=self._allocated(snap,inventory),exposure=ZERO,realized_daily_loss=daily)
        floor_bp = plan.get('plannedHedge',{}).get('floorBp','0')
        return_rate = ZERO if close_at_first_venue or owner_loss is not None else Decimal(floor_bp) / BP
        planned_cap = Decimal(plan.get('plannedHedge',{}).get('maxLegUsdt',MAX_LEG))
        previous=orders[1:]
        spent_usdt=sum((_filled_notional(order) for _,order in previous),ZERO)
        remaining_notional=min(planned_cap,MAX_LEG,self.limits.max_exposure)-spent_usdt
        quantity_limit=MAX_QUANTITY
        sizing=plan.get('pairedSizing')
        if sizing is not None:
            previous=[(v,order) for v,order in previous if v==venue]
            cap=sizing['firstCap' if close_at_first_venue else 'secondCap']
            if cap is not None:
                venue_spend=sum((_filled_notional(order) for _,order in previous),ZERO)
                remaining_notional=min(remaining_notional,Decimal(cap)-venue_spend)
            quantity_limit=min(quantity_limit,Decimal(sizing['firstGross' if close_at_first_venue else 'secondGross']))
        spent_quantity=sum((order.filled_qty.as_decimal() for _,order in previous),ZERO)
        if spent_quantity + quantity > quantity_limit:
            return None
        funds = inventory[venue]
        if working is not None:
            asset = QUOTE_ASSET if side==OrderSide.BUY else BASE[venue]
            locked = self.accounts[venue]['balances'][asset][2] - Decimal(self._local_opening()[venue]['balances'][asset]['locked'])
            funds = Inventory(funds.base + (locked if side == OrderSide.SELL else ZERO),
                              min(self.budget_epoch[1][venue],funds.quote+locked) if side==OrderSide.BUY else funds.quote,
                              owned_base=funds.owned_base)
        if owner_loss is not None:
            cash += owner_loss
        ceiling = plan.get('legacyGateLimit') if not close_at_first_venue else None
        return hedge_price(venue=venue,side=side,quantity=quantity,cash_flow=cash,minimum_pnl=ZERO,
                           return_rate=return_rate,buy_cost=buy_cost,
                           fee_rate=self._bounded_rate(venue,side) if mark is None else mark['feeRate'],
                           inventory=funds,remaining_notional=remaining_notional,book=books[venue],
                           working=working is not None,buy_ceiling=Decimal(ceiling) if ceiling is not None else None,
                           venue_bound=self._venue_limit(side,band),fixed_limit=fixed_limit)

    def cancel_known(self, order, report, bridge):
        native = self.journal._native(str(order.client_order_id))
        def commit(wire):
            require(wire.scope.exchange==bridge.venue and wire.method==('POST' if bridge.venue=='bitget' else 'DELETE'),
                    'PRODUCTION_FINAL_WIRE_SCOPE_INVALID')
            with self.store.transaction():
                if self.operator is not None:
                    fields = self.store.load()
                    self.operator.workspace.check_outbound(self.journal.active(fields=fields), native, fields, cancel=True)
                self.journal.record_bounded_cancel(native,report)
        from .strategy_lifecycle import cancel_scope
        with cancel_scope(self.authority,native):
            bridge.cancel(str(report.venue_order_id),commit=FinalCommit(self.authority,'cancel',bridge.venue,commit,lambda:None))

    def _try_first_venue_close(self, plan, orders, cash, working):
        venue = plan['firstVenue']
        side = OrderSide.SELL if plan['firstSide']=='BUY' else OrderSide.BUY
        qty = self.exposure if side==OrderSide.SELL else -self.exposure
        if 'pairedSizing' in plan:
            qty=self.paired_balance['firstRemaining']
        # A confirmed empty FOK falls back to the resting hedge while the book changes.
        for _,order in reversed(orders[1:]):
            if self.journal.is_first_venue_close(order) and not order.filled_qty.as_decimal():
                if 0<=self.clock()-order.ts_last//1_000_000<ACCOUNT_REFRESH_MS:
                    return False
                break
        mark = None
        bound = None

        def check(snap,books,price=None):
            nonlocal bound
            bound = None
            self._confirm_bounded_fee(mark)
            candidate = self._bounded_quote(snap,books,plan,orders,cash,None,close_at_first_venue=True,band=band,mark=mark)
            if candidate is None:
                return
            limit = candidate.limit if price is None else price
            book = books[venue]
            levels = book.asks if side==OrderSide.BUY else book.bids
            depth = sum((Decimal(size) for px,size in levels if
                         (Decimal(px)<=limit if side==OrderSide.BUY else Decimal(px)>=limit)),ZERO)
            if candidate.minimum<=limit<=candidate.maximum and depth>=qty:
                bound = candidate

        try:
            mark = self._bounded_fee_mark(venue,self._bounded_rate(venue,side))
            band = self._read_hedge_band(venue)
            self._final_market(check)
            if bound is None:
                return False
            price = bound.limit
        except (BookUnavailable,MarketPause,ProductionBlocked,ValueError):
            return False
        if bound is None:
            return False
        if working is not None:
            self.store.audit('production_first_venue_close_waiting_for_cancel',
                             dict(group=plan['group'],venue=venue,remainingQty=str(qty),limitPrice=str(price)))
            self._cancel_bounded_hedge(working)
            return True
        previous = self.journal._native(plan['ids'][-1])
        if (self.journal.is_first_venue_close(previous) and previous.status==OrderStatus.INITIALIZED
                and previous.client_order_id!=orders[-1][1].client_order_id
                and previous.price.as_decimal()==price and previous.quantity.as_decimal()==qty):
            order = previous
        else:
            order = _order(venue,side,qty.quantize(QUANTITY_GRID),price,f"{plan['group']}.{len(plan['ids'])}",production=True)
            self.journal.prepare_bounded_hedge(order,group=plan['group'],exposure=qty if side==OrderSide.SELL else -qty,bound=bound,
                                               close_at_first_venue=True)

        def recheck(snap,books):
            check(snap,books,order.price.as_decimal())
            require(bound is not None,'PRODUCTION_FIRST_VENUE_CLOSE_PRICE_CHANGED')

        def final_check():
            oldest = self._final_market(recheck)
            return self._oldest_hedge_evidence(oldest,band,mark)

        self._dispatch(order,final_check)
        self.hedge_progress.update(state='CHECKING',venue=venue,limitPrice=str(price))
        self._transition('HEDGE_CHECKING',None)
        return True

    def _confirmed_fill_hedge(self, plan, evidence):
        """Submit the uncovered gross fill from an authenticated A report before fee reconciliation."""
        if (not evidence or evidence.get('group')!=plan['group'] or not self._bounded_running()
                or self.journal.halt_reason() or self.accounts is None
                or self.operator and self.operator.manual_group()==group_alias(plan['group'])):
            return False
        orders=self.journal.recovery_orders()
        if not orders or len(orders)!=len(plan['ids']):
            return False
        if any(self.journal.ended_hedge_needs_decision(plan, order) for order in orders[1:]):
            return False
        fields=self.store.load()
        first=orders[0]
        prior=plan.get('grossDispatch',{})
        if len(prior)!=len(orders)-1 or any('openai:ack:'+str(o.client_order_id) not in fields for o in orders):
            return False
        if any(v['status'] in ('FILLED','CANCELED','EXPIRED') for v in prior.values()):
            return False
        first_venue=plan['firstVenue']
        sizing=plan.get('pairedSizing',{})
        report,value,received_ns=self.clients[first_venue].confirmed_quantity(first,need_value=sizing.get('mode')=='EQUAL_NOTIONAL')
        filled=report.filled_qty.as_decimal()
        from .paired_sizing import check_fill_progress, gross_hedge_target
        for observation in prior.values():
            check_fill_progress(first,observation,filled,value)
        if not filled:
            if report.order_status not in TERMINAL:
                self._transition('ORDER_RECOVERY','PRODUCTION_ORIGINAL_ORDER_OPEN')
                return True
            return False
        if report.order_status not in (TERMINAL | {OrderStatus.PARTIALLY_FILLED}) or report.order_status==OrderStatus.REJECTED:
            raise ProductionBlocked('PRODUCTION_FIRST_LEG_RECONCILIATION_CHANGED')
        covered=sum((o.quantity.as_decimal() for o in orders[1:]),ZERO)
        target=gross_hedge_target(plan,filled,value)
        if target<covered:
            raise ProductionBlocked('PRODUCTION_FIRST_LEG_RECONCILIATION_CHANGED')
        quantity=target-covered
        if not quantity:
            if report.order_status not in TERMINAL:
                self._transition('HEDGE_CHECKING',None)
                return True
            return False
        side=OrderSide.SELL if first.side==OrderSide.BUY else OrderSide.BUY
        venue=plan['sell'] if side==OrderSide.SELL else plan['buy']
        limit=Decimal(plan['plannedHedge']['limit'])
        if target>Decimal(plan['plannedHedge']['quantity']):
            return False
        unit=evidence['unitCash']
        cash=unit*quantity*(ONE if side==OrderSide.BUY else -ONE)
        def quote(snap, books, band):
            require(0<=self.clock()-self.account_at<=ACCOUNT_LEASE_MS,'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
            require(snap['markets'][venue]['sellable' if side==OrderSide.SELL else 'buyable'] is True,
                    'PRODUCTION_HEDGE_MARKET_UNAVAILABLE')
            inventory=self._strategy_inventory(recovery=True)
            self.limits.check_resume(allocated_capital=self._allocated(snap,inventory),exposure=ZERO,
                                     realized_daily_loss=self.journal.daily_losses(self.clock()))
            cap=min(Decimal(plan['plannedHedge'].get('maxLegUsdt',MAX_LEG)),MAX_LEG,self.limits.max_exposure)
            if sizing.get('secondCap') is not None:
                cap=min(cap,Decimal(sizing['secondCap']))
            if side==OrderSide.SELL:
                require(target<=inventory[venue].base,'PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE')
            elif target*limit*(ONE+evidence['rate'])>inventory[venue].quote:
                return None
            spent=covered*max(limit,Decimal(books[venue].bids[0][0])) if covered and side==OrderSide.SELL else covered*limit
            return hedge_price(venue=venue,side=side,quantity=quantity,cash_flow=cash,minimum_pnl=ZERO,
                               return_rate=Decimal(plan['plannedHedge']['floorBp'])/BP,buy_cost=-min(cash,ZERO),
                               fee_rate=evidence['rate'],inventory=inventory[venue],remaining_notional=cap-spent,
                               book=books[venue],venue_bound=self._venue_limit(side,band),fixed_limit=limit)
        def current_quote():
            if 0<=self.clock()-evidence['at']<=MAX_SNAPSHOT_SKEW_MS:
                return quote(evidence['snapshot'],evidence['books'],evidence['band']),evidence['at']
            band=self._read_hedge_band(venue)
            result=[]
            at=self._final_market(lambda snap,books:result.append(quote(snap,books,band)))
            return result[-1],min(at,band[2])
        bound,_=current_quote()
        if bound is None:
            if report.order_status not in TERMINAL:
                self._transition('HEDGE_CHECKING','PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE')
                return True
            return False
        def final_check():
            checked,at=current_quote()
            require(checked is not None and checked.quantity==quantity and checked.limit==limit,
                    'PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE')
            return at
        proof=self._fill_proof(report,received_ns,value)
        self.exposure=quantity if side==OrderSide.SELL else -quantity
        self.hedge_progress=dict(venue=venue,side=side.name,remainingQty=str(quantity),confirmedFirstFill=str(filled))
        self._send_resting_hedge(plan,orders[-1],venue,side,bound,final_check,fill_proof=proof)
        return True

    @staticmethod
    def _fill_proof(report, received_ns, value=None):
        return dict(client=str(report.client_order_id),venueOrder=str(report.venue_order_id),
                    account=str(report.account_id),status=report.order_status.name,filled=str(report.filled_qty),
                    value=None if value is None else str(value),receivedMonoNs=received_ns)

    def _send_resting_hedge(self, plan, last, venue, side, bound, final_check, *, fill_proof=None):
        previous = self.journal._native(plan['ids'][-1])
        if (self.journal.is_bounded_hedge(previous) and previous.status==OrderStatus.INITIALIZED
                and previous.client_order_id!=last.client_order_id
                and previous.price.as_decimal()==bound.limit and previous.quantity.as_decimal()==bound.quantity):
            order = previous
        else:
            order = _order(venue,side,bound.quantity.quantize(QUANTITY_GRID),bound.limit,
                           f"{plan['group']}.{len(plan['ids'])}",production=True,time_in_force=TimeInForce.GTC)
            self.journal.prepare_bounded_hedge(order,group=plan['group'],exposure=self.exposure,bound=bound,fill_proof=fill_proof)
        self._dispatch(order,final_check)
        self.hedge_progress.update(state='CHECKING',limitPrice=str(order.price))
        if 'plannedHedge' in plan:
            accepted = self.journal.hedge_accepted_at(order)
            if accepted is not None:
                self.hedge_progress['reevaluateAtMs'] = accepted + HEDGE_REPRICE_WAIT_MS
        self._transition('HEDGE_CHECKING',None)

    def _step_bounded_hedge(self, plan, confirmed=None):
        self.arm = False
        self.resume_check_required = True
        if self.clock() < self.recovery_retry_at:
            return
        if confirmed is None and self._confirmed_fill_hedge(plan,self.entry_hedge_evidence):
            return
        # IOC increments may have placed independent resting orders. Merge an older open
        # quote back into the normal single-order manager after its reprice window.
        slices=plan.get('grossDispatch',{})
        if len(slices)>1:
            attempted=self.journal.recovery_orders()
            for older in attempted[1:-1]:
                cid=str(older.client_order_id)
                if cid not in slices or older.status in TERMINAL:
                    continue
                checked,_=self._original_reports(selected={cid})
                live=checked[0][1]
                if live.is_open:
                    accepted=self.journal.hedge_accepted_at(live)
                    pending=any(row['client_order_id']==cid and row['cancel_attempted'] for row in self.store.intentions())
                    if not pending and accepted is not None and self.clock()>=accepted+HEDGE_REPRICE_WAIT_MS:
                        self._cancel_bounded_hedge(live)
                    return
        self.hedge_progress = {'state':'CHECKING'}
        orders,_,cash,buy_cost = self._recover(confirmed)
        self.recovery_failures = self.recovery_retry_at = 0
        if not self.journal.active():
            self.hedge_progress = None
            if self.fixture and not self.journal.halt_reason():
                self.arm = True
            return
        hedge_venue = plan['sell'] if plan['firstSide']=='BUY' else plan['buy']
        side = OrderSide.SELL if plan['firstSide']=='BUY' else OrderSide.BUY
        last = orders[-1][1]
        working = last if last.is_open else None
        cancel_attempted = self.journal.is_bounded_hedge(last) and next(
            row['cancel_attempted'] for row in self.store.intentions() if row['client_order_id']==str(last.client_order_id))
        self.hedge_progress.update(venue=hedge_venue, side=side.name,
                                   remainingQty=str(abs(self.exposure)),
                                   shortfallRemainingUsdt=str(self.journal.remaining_profit_shortfall()),
                                   confirmedFirstFill=str(orders[0][1].filled_qty),
                                   confirmedHedgeFill=str(sum((order.filled_qty.as_decimal() for v,order in orders[1:]
                                                               if 'pairedSizing' not in plan or v==hedge_venue), ZERO)))
        planned = plan.get('plannedHedge')
        if working:
            self.hedge_progress.update(state='CANCEL_PENDING' if cancel_attempted else 'WORKING',
                                       limitPrice=str(working.price), orderRemainingQty=str(working.leaves_qty))
            if not cancel_attempted:
                self.hedge_progress['orderId'] = order_alias(working)
            self._transition('ORDER_RECOVERY' if cancel_attempted else 'HEDGE_WORKING',
                             'PRODUCTION_HEDGE_CANCEL_PENDING' if cancel_attempted else None)
            if cancel_attempted:
                return
        halt = self.journal.halt_reason()
        ended = next((order for _, order in orders[1:] if self.journal.ended_hedge_needs_decision(plan, order)), None)
        if ended is not None and working:
            # Leave its already acknowledged sibling available for fills or owner cancellation.
            return
        # An unexplained terminal response still blocks trading when it cannot support owner review.
        last_id = str(last.client_order_id)
        unexplained = (not working and self.journal.is_bounded_hedge(last) and last.status != OrderStatus.FILLED
                       and not cancel_attempted and last_id != plan.get('reviewedEndedHedge')
                       and last_id not in plan.get('reviewedEndedHedges', ()))
        if (ended is not None or unexplained) and halt in (None, ENDED_HEDGE_HALT):
            self.hedge_progress.update(state='REVIEW_REQUIRED')
            if ended is not None:
                self.hedge_progress.update(endedOrder=order_alias(ended), endedStatus=ended.status.name)
            if halt is None:
                self.freeze(ENDED_HEDGE_HALT)
            else:
                self._transition('FROZEN', halt)
            return
        if self.operator is not None and self.operator.manual_group() == group_alias(plan['group']):
            if not working:
                self.hedge_progress.update(state='PAUSED')
                self._transition('ORDER_RECOVERY', None)
            return
        if halt or not self._depth_first_enabled():
            self._transition('FROZEN',halt or 'PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED')
            return
        if self.authority is not None:
            self.authority.require_bounded_hedge()
        if not self._bounded_running():
            if working is not None:
                self._cancel_bounded_hedge(working)
            else:
                self.hedge_progress.update(state='PAUSED')
                self._transition('ORDER_RECOVERY',None)
            return
        if working is not None and planned is not None:
            accepted = self.journal.hedge_accepted_at(working)
            require(accepted is not None, 'PRODUCTION_HEDGE_ACCEPTANCE_UNVERIFIED')
            self.hedge_progress['reevaluateAtMs'] = accepted + HEDGE_REPRICE_WAIT_MS
            if self.clock()<accepted + HEDGE_REPRICE_WAIT_MS:
                return
        if self.budget_epoch is None:
            self.budget_epoch = self.journal.bind_budget_epoch(self.limits,create=False)
        if self.authority is not None:
            self._verify_gate()
        if planned is None and self.limits.close_at_first_venue and self._try_first_venue_close(plan,orders,cash,working):
            return
        try:
            rate = self._bounded_rate(hedge_venue,side)
            mark = self._bounded_fee_mark(hedge_venue,rate)
            band = self._read_hedge_band(hedge_venue)
        except ProductionBlocked:
            if working is None:
                raise
            self._cancel_bounded_hedge(working)
            return
        bound = None
        can_replace = False
        last_hedge = None
        if planned is not None:
            last_hedge = next(
                (order for _, order in reversed(orders[1:]) if self.journal.is_bounded_hedge(order)),
                None,
            )
        initial = planned is not None and last_hedge is None

        def check(snap, books):
            nonlocal bound, can_replace
            self._confirm_bounded_fee(mark)
            fixed = Decimal(planned['limit']) if initial else None
            bound = self._bounded_quote(snap,books,plan,orders,cash,working,band=band,mark=mark,
                                        buy_cost=buy_cost,fixed_limit=fixed)
            if initial and bound is None:
                candidate = self._bounded_quote(snap,books,plan,orders,cash,None,band=band,mark=mark,buy_cost=buy_cost)
                bound = candidate if candidate is not None and candidate.executable else None
            if last_hedge is not None and working is None and (bound is None or not bound.executable):
                # Depth can vanish during cancellation. Restore the previous safe price.
                bound = self._bounded_quote(snap,books,plan,orders,cash,None,band=band,mark=mark,
                                            buy_cost=buy_cost,fixed_limit=last_hedge.price.as_decimal())
            if planned is not None and working is not None and bound is not None:
                book = books[hedge_venue]
                can_replace = (bound.quantity>=book.min_qty
                               and bound.quantity*bound.limit>=max(MIN_LEG,book.min_notional))
        try:
            self._final_market(check)
        except ProductionBlocked as error:
            if working is None or str(error) not in ('PRODUCTION_CAPITAL_LIMIT','PRODUCTION_LOSS_LIMIT'):
                raise
        # Send a valid planned GTC first. Later, prefer a fill within the hedge floor.
        if (planned is not None and self.limits.close_at_first_venue
                and (bound is None or (not initial and not bound.executable))
                and self._try_first_venue_close(plan, orders, cash, working)):
            return
        if working is not None:
            price = working.price.as_decimal()
            better_execution = bound is not None and bound.executable and (
                bound.limit > price if side==OrderSide.BUY else bound.limit < price)
            if planned is not None:
                if (bound is None or not bound.minimum<=price<=bound.maximum
                        or bound.quantity!=working.leaves_qty.as_decimal() or can_replace and better_execution):
                    self._cancel_bounded_hedge(working)
            elif (bound is None or bound.quantity!=working.leaves_qty.as_decimal()
                    or not bound.minimum<=price<=bound.maximum or better_execution):
                self._cancel_bounded_hedge(working)
            return
        if bound is None:
            self.hedge_progress.update(state='WAITING_TERMS')
            self._transition('ORDER_RECOVERY','PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE')
            return
        chosen = bound

        def recheck(snap, books):
            check(snap,books)
            require(bound is not None and chosen.quantity==bound.quantity
                    and bound.minimum<=chosen.limit<=bound.maximum
                    and (planned is None or not chosen.executable or bound.executable and
                         (chosen.limit>=bound.limit if side==OrderSide.BUY else chosen.limit<=bound.limit)),
                    'PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE')

        def final_check():
            oldest = self._final_market(recheck)
            return self._oldest_hedge_evidence(oldest,band,mark)
        self._send_resting_hedge(plan,last,hedge_venue,side,chosen,final_check)

    def _cancel_bounded_hedge(self, order):
        venue = order.instrument_id.venue.value.lower()
        command = CancelOrder(order.trader_id,order.strategy_id,order.instrument_id,order.client_order_id,
                              order.venue_order_id,UUID4(),time.time_ns())
        sent = _complete(self.clients[venue]._cancel_order(command))
        if self.hedge_progress is not None:
            self.hedge_progress.pop('orderId', None)
            self.hedge_progress.update(state='CANCEL_PENDING' if sent else 'CHECKING')
        self._transition('ORDER_RECOVERY','PRODUCTION_HEDGE_CANCEL_PENDING' if sent else None)
        return sent

    def _hedge_check(self, order, venue, opening_terms, proceeds, *, gross=False):
        def check(snap,books):
            fee = _fees(self.accounts)[venue]['buy']
            qty,price = order.quantity.as_decimal(),order.price.as_decimal()
            available = self._strategy_inventory(recovery=True)[venue].quote
            cost = qty*price*(ONE+fee.quote_bps/BP)
            book = books[venue]
            depth = sum((Decimal(q) for p,q in book.asks if Decimal(p)<=price),ZERO)
            checks = (
                ('ACCOUNT_EXPIRED',0<=self.clock()-self.account_at<=ACCOUNT_LEASE_MS),
                ('MARKET_UNAVAILABLE',snap['markets'][venue]['buyable'] is True),
                ('VENUE_MINIMUM',qty>=book.min_qty and qty*price>=book.min_notional),
                ('DEPTH_INSUFFICIENT',depth>=qty),
                ('ORIGINAL_PRICE_LIMIT',price<=opening_terms.buy_price),
                ('ORIGINAL_QUANTITY_LIMIT',qty<=opening_terms.buy_quantity),
                ('QUOTE_INSUFFICIENT',cost<=available),
                ('ORIGINAL_COST_LIMIT',ZERO<cost<=opening_terms.estimated_quote_cost),
                ('MINIMUM_NET_PROFIT',proceeds-cost>=ZERO),
                ('NET_QUANTITY_MISMATCH',self.exposure is not None and (qty if gross else qty*fee.factor('buy'))==-self.exposure),
            )
            failures = [reason for reason,passed in checks if not passed]
            if failures:
                details = dict(group=group_alias(self.journal.active()['group']),venue=venue,checks=failures)
                self.store.audit('production_hedge_terms_rejected',details)
                self.store.add(HEDGE_TERMS_FAILURE,canonical(details))
                raise ProductionBlocked(HEDGE_TERMS_HALT)
            self.limits.check_loss(max(ZERO,cost-proceeds),self.journal.daily_losses(self.clock()))
        return self._final_market(check)

    def _require_submit(self):
        if self.authority is not None:
            try:
                self.authority.require('submit')
            except (OSError,RuntimeError) as error:
                if str(error) in ('PRODUCTION_WRITE_AUTHORIZATION_EXPIRED','PRODUCTION_OPERATOR_PAUSED',
                                  'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED'):
                    raise
                raise ProductionBlocked('PRODUCTION_WRITE_AUTHORIZATION_REVOKED') from error

    def _resume_after_fee_recovery(self, *, already_reconciled):
        closed = json.loads(self.store.load().get(COMPLETED + self.fee_recovery_group, b'null'))
        require(closed is not None and closed['outcome'] == 'PAIRED' and self.exposure == ZERO
                and not self.orders_uncertain and not self.journal.halt_reason(), 'PRODUCTION_SETTLEMENT_UNVERIFIED')
        if not already_reconciled:
            self._reconcile_idle()
        self._require_submit()
        self._verify_gate()
        self.budget_epoch = self.journal.bind_budget_epoch(self.limits, create=False)
        self._final_market(lambda fresh, _: self._check_resume_risk(fresh))
        self._require_submit()
        require(0<=self.clock()-self.account_at<=ACCOUNT_LEASE_MS, 'PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED')
        self.journal.confirm_startup(balances_match=True, no_open_orders=True)
        self.arm = True
        self.fee_recovery_group = None

    def step(self, snapshot):
        if self.operator is not None:
            if not self.startup_complete:
                from .paired_workflow import apply_pending_controls
                apply_pending_controls(self,self.store.load())
                if self.clock()<max(self.account_retry_at,self.recovery_retry_at):
                    return
                try:
                    self.startup()
                except ProductionBlocked as error:
                    if str(error)!=ACCOUNT_LEDGER_HALT:
                        raise
                    self.freeze(ACCOUNT_LEDGER_HALT)
                    self.startup_complete = True
            if self.operator.tick():
                return
            fields = self.store.load()
            if self._step_operator(snapshot,fields):
                return
            if not self.arm or self.state!='WAITING' or self.resume_check_required:
                return
            alert = self.write_alert.record
            if alert and alert['resolvedAtMs'] is None:
                # Verify the restored channel before new orders can use up the market lease.
                return
            # Opening new orders is shared with the original authenticated execution path.
            self._trade(snapshot,fields=fields)
            return
        if not self.startup_complete:
            if self.clock()<max(self.account_retry_at,self.recovery_retry_at):
                return
            try:
                self.startup()
            except ProductionBlocked as error:
                if str(error)==ACCOUNT_LEDGER_HALT and self._review_manual_balance_mismatch(snapshot):
                    return
                raise
        if self.arm:
            self._require_submit()
        halt,active = self.journal.halt_reason(),self.journal.active()
        if active:
            if active.get('hedgePolicy') == DEPTH_FIRST_HEDGE:
                self._step_bounded_hedge(active)
                return
            if self.clock()>=max(self.account_retry_at,self.recovery_retry_at):
                self._recover()
                if self.journal.active():
                    self.freeze('PRODUCTION_ORIGINAL_EXPOSURE_REMAINS')
                    self.recovery_retry_at = self.clock()+RETRY_MAX_MS
                    return
                self.recovery_failures = self.recovery_retry_at = 0
                self.resume_check_required = True
            else:
                return
        if self.clock()<self.account_retry_at:
            return
        reconciled = self.accounts is None or self.clock()-self.account_at>=ACCOUNT_REFRESH_MS
        if reconciled:
            try:
                self._reconcile_idle()
            except ProductionBlocked as error:
                if str(error)==ACCOUNT_LEDGER_HALT and self._review_manual_balance_mismatch(snapshot):
                    return
                raise
        halt = self.journal.halt_reason()
        if halt:
            self._transition('FROZEN',halt)
            if snapshot['execution_fresh'] and self.read_only:
                self._review_halt_release()
            return
        if not snapshot['execution_fresh']:
            self.account_read_failures = 0
            self.resume_check_required = True
            self._transition('MARKET_PAUSED',_market_reason(snapshot))
            return
        if self.clock()<self.journal.loss_pause_until():
            self.resume_check_required = True
            self._transition('LOSS_PAUSED','PRODUCTION_REALIZED_LOSS_PAUSE')
            return
        if self.fee_recovery_group is not None:
            self._resume_after_fee_recovery(already_reconciled=reconciled)
            self.resume_check_required = False
            self.account_read_failures = 0
            self._transition('WAITING', None)
            return
        if self.resume_check_required:
            if not reconciled:
                self._reconcile_idle()
            if self.arm:
                self._require_submit()
                if self.authority is not None:
                    self._verify_gate()
                self._final_market(lambda fresh,_:self._check_resume_risk(fresh))
                self._require_submit()
            self.resume_check_required = False
        self.account_read_failures = 0
        expects_writes = self.authority is not None and self.authority.live and not self.authority.preflight
        self._transition('WAITING',('PRODUCTION_GATE_MINIMUM_SCOPE_UNVERIFIED' if self.authority is not None
                                    and self.authority.live and self.gate_key_scope not in ('VERIFIED','ACCOUNT_CENTER')
                                    else 'PRODUCTION_FRESH_ACTIVATION_REQUIRED' if expects_writes and not self.arm
                                    else None))
        if not self.arm:
            return
        self._trade(snapshot)

    def _step_operator(self,snapshot,fields):
        from .strategy_lifecycle import tick
        if tick(self,fields):
            return True
        active = self.journal.active(fields=fields)
        test = self.operator.test_run(fields=fields)
        if not active and test and test['status']=='PROCESSING':
            self.operator.finish_test(test,read_control(fields,COMPLETED+test['group']))
            halted = self.journal.halt_reason(fields=fields)
            self._transition('FROZEN' if halted else 'WAITING',halted)
            return True
        if active:
            if active.get('hedgePolicy') == DEPTH_FIRST_HEDGE:
                self._step_bounded_hedge(active)
                return True
            if self.clock()>=max(self.account_retry_at,self.recovery_retry_at):
                self._recover()
                self.recovery_failures = self.recovery_retry_at = 0
                if self.journal.active():
                    self.recovery_retry_at = self.clock()+RETRY_MAX_MS
                    self.freeze('PRODUCTION_ORIGINAL_EXPOSURE_REMAINS')
            return
        if self.operator.has_job(fields=fields) or self.clock()<self.account_retry_at:
            return
        halt = self.journal.halt_reason(fields=fields)
        if halt:
            if self.clock()-self.account_at>=ACCOUNT_REFRESH_MS and self.clock()>=self.account_retry_at:
                try:
                    self.account_retry_at = self.clock()+15_000
                    self._reconcile_idle()
                except ProductionBlocked as error:
                    if str(error)!=ACCOUNT_LEDGER_HALT:
                        raise
            self._transition('FROZEN',halt)
            return
        if not snapshot['execution_fresh']:
            self.arm = False
            self.resume_check_required = True
            self._transition('MARKET_PAUSED',_market_reason(snapshot))
            return
        if self.clock()<self.journal.loss_pause_until(fields=fields):
            self.arm = False
            self.resume_check_required = True
            self._transition('LOSS_PAUSED','PRODUCTION_REALIZED_LOSS_PAUSE')
            return
        if self.operator.preference(fields=fields)!='RUN':
            self.arm = False
            if self.accounts is None or self.clock()-self.account_at>=ACCOUNT_REFRESH_MS:
                self._reconcile_idle()
            self._transition('WAITING',None)
            return
        if not self.operator.workspace.entry_allowed(fields):
            self.arm, self.resume_check_required = False, True
            self._transition('ACCOUNT_PAUSED', 'WORKSPACE_LEASE_EXPIRED')
            return
        if not self.arm or self.resume_check_required:
            try:
                self._revalidate_operator_start()
            except ProductionBlocked as error:
                if str(error)!='PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED':
                    raise
                self._transition('ACCOUNT_PAUSED',str(error))
                return
            with self.operator.lock:
                if self.operator.preference()!='RUN':
                    return
                self.arm,self.resume_check_required = True,False
            self._transition('WAITING',None)
        elif self.clock()-self.account_at>=ACCOUNT_REFRESH_MS:
            self._reconcile_idle()
            alert = self.write_alert.record
            if alert and alert['resolvedAtMs'] is None:
                self.operator_ready_market_at = self._final_market(lambda fresh,_:self._check_resume_risk(fresh))

    def _trade(self,snapshot,*,fields=None):
        if snapshot.get('bitget_cached') and not recent_bitget_receipt(snapshot, self.clock()):
            return
        # The candidate can share this tick's controls. Recheck with current state before reserving or sending.
        choices = self._opportunities(snapshot,fields=fields)
        if not choices:
            return
        if self._account_read_wait is not None and self.journal.cooldown_active(self.clock()):
            if self.funnel is not None:
                buy, sell, terms, _ = choices[0]
                self.funnel.observe(buy, sell, phase='pre_intent', terms=terms, reason='PRODUCTION_COOLDOWN_ACTIVE')
            return
        self._reconcile_idle()
        snapshot = self._market_read()
        choices = self._opportunities(snapshot,phase='recheck')
        if not choices:
            return
        buy,sell,terms,risk = choices[0]
        first_venue = None
        if self._depth_first_enabled():
            try:
                books,_ = _read_timed_books(snapshot,latest_gate=True)
                first_venue = self._bounded_entry(books,buy,sell,terms,risk)['venue']
            except ProductionBlocked as error:
                if self.funnel is not None:
                    self.funnel.sign_result(buy,sell,str(error))
                return
        group = uuid4().hex
        first_buy = first_venue == buy
        policy = TimeInForce.IOC if first_venue is not None else TimeInForce.FOK
        first = (_order(buy,OrderSide.BUY,terms.buy_quantity,terms.buy_price,group,production=True,time_in_force=policy)
                 if first_buy else _order(sell,OrderSide.SELL,terms.sell_quantity,terms.sell_price,group,
                                          production=True,time_in_force=policy))
        try:
            at_ms = self.clock()
            with self.store.transaction():
                configured = None
                paired = None
                if self.operator is not None:
                    fields = self.store.load()
                    require(self.operator.workspace.entry_allowed(fields), 'WORKSPACE_LEASE_EXPIRED')
                    configured = self.operator.configured(fields=fields)
                    paired = self._paired_policy(fields)
                    if paired:
                        from .paired_sizing import authorized_first
                        allowed=(authorized_first(paired,terms.sizing,first_venue,first.quantity.as_decimal(),first.price.as_decimal())
                                 if terms.sizing is not None else first.quantity.as_decimal()==paired['quantity'])
                        require(paired['canEnter'] and allowed and (first_venue,buy,sell)==
                                (paired['first'],paired['buy'],paired['sell']),
                                'WORKSPACE_BINDING_CHANGED')
                    self.operator.bind_test_group(group,(configured or {}).get('version'))
                self.journal.prepare_first(group,first,sell_venue=sell,buy_venue=buy,limits=self.limits,risk=risk,at_ms=at_ms,
                                           funnel=None if self.funnel is None else self.funnel.tag(buy,sell,at_ms),
                                           hedge_terms=terms,first_venue=first_venue,expected_profit=_estimated_net_profit(terms),
                                           strategy_version=(configured or {}).get('version'),max_leg=self._entry_scope()[1],
                                           strategy_settings=self.selected_settings)
                if paired:
                    from .paired_workflow import tag_plan
                    tag_plan(self,paired,group)
                elif self.portfolio:
                    from .workspace_binding import canonical
                    plan = self.journal.active()
                    self.store.add(ACTIVE, canonical(dict(plan, sharedWalletReservation=True)))
        except ProductionBlocked as error:
            if str(error) == 'WORKSPACE_LEASE_EXPIRED':
                self.arm, self.resume_check_required = False, True
                self._transition('ACCOUNT_PAUSED',str(error))
                return
            if str(error)=='PRODUCTION_COOLDOWN_ACTIVE':
                if self.funnel is not None:
                    self.funnel.observe(buy,sell,phase='pre_intent',terms=terms,reason=str(error))
                return
            raise
        hedge_evidence = {'group':group}
        try:
            if paired or self.portfolio:
                from .paired_workflow import reserve
                binding = paired or self.operator.workspace.current(self.store.load())
                require(binding is not None, 'WORKSPACE_BINDING_CHANGED')
                reserve(self,binding['spec'],group,buy,sell,terms)
            self._dispatch(first,lambda:self._first_check(buy,sell,terms,first_venue,hedge_evidence)
                           if first_venue is not None else self._first_check(buy,sell,terms))
        except (MarketPause,BookUnavailable,ProductionBlocked) as error:
            from .paired_workflow import FUNDS_WAIT
            if (isinstance(error,(MarketPause,BookUnavailable)) or str(error) in ABANDON_UNSENT_ENTRY
                    or str(error) == 'WORKSPACE_LEASE_EXPIRED' or str(error) in FUNDS_WAIT
                    or first_venue is not None) and not self.journal.recovery_orders():
                self._recover()
                if str(error) == 'WORKSPACE_LEASE_EXPIRED':
                    self.arm, self.resume_check_required = False, True
                    self._transition('ACCOUNT_PAUSED',str(error))
                    return
                if str(error) in FUNDS_WAIT:
                    return
                if first_venue is not None and str(error) in (
                        'PRODUCTION_FINAL_OPPORTUNITY_CHANGED','PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE'):
                    return
            raise
        if first_venue is not None:
            plan = self.journal.active()
            self.entry_hedge_evidence=hedge_evidence
            if not self._confirmed_fill_hedge(plan,hedge_evidence):
                self._step_bounded_hedge(plan,self._original_reports())
            return
        if self.store.load().get(FOK_REJECTION_KEY+str(first.client_order_id)) is not None:
            self._recover()
            return
        report,_,received_ns=self.clients[sell].confirmed_quantity(first)
        require(report.order_status in TERMINAL,'PRODUCTION_ORIGINAL_ORDER_OPEN')
        needed=report.filled_qty.as_decimal()
        if not needed:
            self._recover()
            return
        self.exposure=-needed
        proceeds=terms.estimated_quote_proceeds*needed/first.quantity.as_decimal()
        require(needed % QUANTITY_GRID==ZERO, 'PRODUCTION_HEDGE_EXACT_QUANTITY_UNAVAILABLE')
        # Keep native price precision even when the modeled fee produced extra decimal places.
        hedge = _order(buy,OrderSide.BUY,needed.quantize(QUANTITY_GRID),terms.buy_price,group,production=True)
        self.journal.prepare_hedge(hedge,canonical_first_fill=needed,fill_proof=self._fill_proof(report,received_ns))
        self._dispatch(hedge,lambda:self._hedge_check(hedge,buy,terms,proceeds,gross=True))
        self._recover()
        require(not self.journal.active(), 'PRODUCTION_SECOND_LEG_EXPOSURE_REMAINS')

    def tick(self,snapshot):
        """Serialize scheduler invocations, including retries on duplicate callbacks."""
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            self.workspace_market = snapshot
            self.operator_ready_market_at = None
            if self.funnel is not None:
                self.funnel.begin(snapshot,self.clock(),self.funnel_mode,
                                  None if snapshot['execution_fresh'] else _market_reason(snapshot))
            self._tick(snapshot)
            self.last_completed_cycle_ms = self.clock()
            alert = self.write_alert.record
            if alert and alert['resolvedAtMs'] is None:
                received_at = (self.operator_ready_market_at if self.operator_ready_market_at is not None
                               else snapshot.get('received_at_ms'))
                now = self.clock()
                ready = (not self.fixture and self.arm and self.state == 'WAITING' and not self.reason
                         and (snapshot['execution_fresh'] or self.operator_ready_market_at is not None)
                         and type(received_at) is int
                         and 0 <= now - received_at <= MAX_SNAPSHOT_SKEW_MS
                         and self.accounts is not None and 0 <= now - self.account_at <= ACCOUNT_LEASE_MS
                         and self.exposure == ZERO and not self.journal.active() and not self.journal.halt_reason())
                if ready and (not snapshot.get('bitget_cached') or self.operator_ready_market_at is not None):
                    self.write_alert.verify_writes(received_at, now)
                elif not ready:
                    self.write_alert.reset_verification(self.reason or 'ORDER_CHANNEL_STATUS_UNAVAILABLE')
            if self.funnel is not None and self.read_only:
                try:
                    self.observed_opportunities(snapshot,trace=True)
                except (ValueError,ArithmeticError,RuntimeError):
                    pass
        finally:
            try:
                if self.funnel is not None:
                    self.funnel.finish(self.reason or ('PRODUCTION_WRITE_DISABLED' if not self.arm else None))
            finally:
                self._tick_lock.release()

    def _tick(self,snapshot):
        """Keep the service available for original-order reads after a fault."""
        try:
            self.step(snapshot)
        except Exception as error:
            from .strategy_lifecycle import FinishReadStopped
            if isinstance(error,FinishReadStopped):
                self.arm,self.resume_check_required=False,True
                return
            code = str(error) if re.fullmatch('[A-Z][A-Z0-9_]{1,95}',str(error)) else 'PRODUCTION_STEP_UNVERIFIED'
            if isinstance(error, VenueRequestUnconfirmed):
                self.last_request_failure = dict(error.evidence, accountSnapshot=error.account_snapshot,
                                                 atMs=self.clock())
                self.store.audit('production_request_failure', self.last_request_failure)
                if error.account_snapshot:
                    self.accounts = None
                if error.permission_denied:
                    code = 'PRODUCTION_VENUE_PERMISSION_DENIED'
            active = self.journal.active()
            protected_timeout=code==LEASE_TIMEOUT and self.operator is not None and bool(getattr(self.authority,'workspace_install',None))
            try:
                attempted = self.journal.recovery_orders() if active else ()
            except (RuntimeError,ValueError,KeyError):
                self.freeze('PRODUCTION_DURABLE_DISPATCH_UNVERIFIED')
                self.recovery_retry_at = self.clock()+RETRY_MAX_MS
                return
            if active and active.get('hedgePolicy') == DEPTH_FIRST_HEDGE:
                self.arm = False
                self.resume_check_required = True
                self.recovery_failures += 1
                self.recovery_retry_at = self.clock()+self._delay(self.recovery_failures)
                self.orders_uncertain = True
                self.accounts = None
                self.hedge_progress = {'state':'UNKNOWN'}
                if (protected_timeout or isinstance(error,(BookUnavailable,MarketPause,VenueRequestUnconfirmed,GatePermissionUnavailable,GateSubmitError))
                        or (active.get('hedgeSizingBasis')=='GROSS_FILL' and code=='FEE_DETAILS_PENDING')
                        or code in ORIGINAL_PENDING or code in READ_RETRY or code in {
                            'ORDER_ACK_ID_UNCONFIRMED','PRODUCTION_OPEN_ORDERS_REMAIN','PRODUCTION_HEDGE_LOCK_UNVERIFIED',
                            'PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE','PRODUCTION_HEDGE_CANCEL_UNVERIFIED',
                            'PRODUCTION_OPERATOR_PAUSED','PRODUCTION_HEDGE_FEE_UNVERIFIED','WORKSPACE_CREDENTIAL_SIGNING_REQUIRED',
                            'PRODUCTION_RECOVERY_BUY_FEE_RESERVE_UNVERIFIED','PRODUCTION_RECOVERY_BUY_GT_FEE_UNVERIFIED',
                            'PRODUCTION_FIRST_VENUE_CLOSE_PRICE_CHANGED',
                            'PRODUCTION_HEDGE_NET_QUANTITY_UNVERIFIED','PRODUCTION_HEDGE_MARKET_UNAVAILABLE'}):
                    self._transition('ORDER_RECOVERY',code)
                else:
                    self.freeze(code)
                return
            account_pause = (protected_timeout or isinstance(error,VenueRequestUnconfirmed) and error.account_snapshot and error.retryable_read
                             or isinstance(error,GatePermissionUnavailable) and error.retryable_read
                             or code in ('PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED','WORKSPACE_CREDENTIAL_SIGNING_REQUIRED'))
            market_pause = isinstance(error,(MarketPause,BookUnavailable)) or code in ABANDON_UNSENT_ENTRY
            if self.operator is not None:
                self.arm = False
                self.resume_check_required = True
                if code=='PRODUCTION_OPERATOR_PAUSED':
                    self.journal.suspend_original(code,require_operator=bool(active))
                    self._transition('ORDER_RECOVERY' if active else 'WAITING',None)
                    return
            if attempted and (account_pause or market_pause or code in ORIGINAL_PENDING or isinstance(error,GateSubmitError)
                              or (active.get('hedgeSizingBasis')=='GROSS_FILL' and code=='FEE_DETAILS_PENDING')
                              or isinstance(error,VenueRequestUnconfirmed) and not error.permission_denied
                              or code=='ORDER_ACK_ID_UNCONFIRMED'):
                fee_only = (code in FEE_VALUATION_PENDING and len(attempted) == len(active['ids']) == 2
                            and all(order.status in TERMINAL and order.filled_qty.as_decimal() > ZERO
                                    and order.venue_order_id is not None
                                    for order in attempted)
                            and self.exposure == ZERO and not self.orders_uncertain)
                if fee_only and self.arm and self.authority is not None and self.authority.claimed and not self.read_only:
                    self.fee_recovery_group = active['group']
                elif not fee_only and not account_pause and not market_pause:
                    self.fee_recovery_group = None
                self.arm = False
                require_operator = (self.operator is not None and not fee_only and not account_pause
                                    and not market_pause and code not in FEE_VALUATION_PENDING)
                self.journal.suspend_original(code,require_operator=require_operator)
                if require_operator:
                    self.operator.pause('ORDER_STATUS_UNVERIFIED')
                known_pre_hedge = (market_pause and len(active['ids'])==2 and len(attempted)==1
                                   and self.exposure is not None)
                if not known_pre_hedge and code not in FEE_VALUATION_PENDING:
                    self.exposure = None
                    self.orders_uncertain = True
                self.accounts = None
                self.recovery_failures += 1
                self.recovery_retry_at = self.clock()+self._delay(self.recovery_failures)
                halt = self.journal.halt_reason()
                self._transition('FROZEN' if halt else 'ORDER_RECOVERY',halt or code)
            elif account_pause or market_pause:
                self.resume_check_required = True
                self.accounts = None
                if account_pause or active:
                    self.account_read_failures += 1
                    self.account_retry_at = self.clock()+self._delay(self.account_read_failures)
                halt = self.journal.halt_reason()
                self._transition('FROZEN' if halt else 'ACCOUNT_PAUSED' if account_pause else 'MARKET_PAUSED',halt or code)
            else:
                if active:
                    self.recovery_failures += 1
                    self.recovery_retry_at = self.clock()+self._delay(self.recovery_failures)
                account_read=(error.evidence['venue'] if isinstance(error,VenueRequestUnconfirmed) and error.account_snapshot
                              and error.evidence.get('method')=='GET' and not error.permission_denied else None)
                self.freeze(code,account_read_venue=account_read)
                if self.operator is not None and code==ACCOUNT_LEDGER_HALT:
                    self.account_retry_at = self.clock()+15_000
                if (code==ACCOUNT_LEDGER_HALT and self.authority is not None
                        and self.authority.preflight):
                    if self.journal.halt_reason()==code:
                        self.write_alert.stop(code, self.clock())
                    if not active and self.balance_mismatch:
                        self.account_read_failures += 1
                        self.account_retry_at = self.clock()+self._delay(self.account_read_failures)

    def observed_opportunities(self,snapshot, *, trace=False, settings=None):
        accounts = self.accounts
        if ((settings is None and self.state!='WAITING') or accounts is None or self.exposure!=ZERO
                or not snapshot or self.balance_mismatch
                or not snapshot['execution_fresh'] or not 0<=self.clock()-self.account_at<=ACCOUNT_LEASE_MS
                or not 0<=self.clock()-snapshot['received_at_ms']<=MAX_SNAPSHOT_SKEW_MS):
            return None
        inventory = self._budget_inventory(accounts,self.budget_epoch,self.selected_settings if settings is None else settings)
        fees = _fees(accounts)
        rows = []
        directions, max_leg = self._entry_scope(settings)
        for buy,sell in directions:
            diagnostic = {} if trace else None
            terms = observed_terms(snapshot,fees,inventory,buy,sell,diagnostic=diagnostic,max_leg=max_leg)
            if trace:
                reason = (self._sizing_reason(diagnostic,buy) if terms is None else
                          'PRODUCTION_WRITE_DISABLED' if terms.passes_profit else 'DYNAMIC_BP_NOT_MET')
                self.funnel.observe(buy,sell,phase='candidate',terms=terms,reason=reason)
            rows.append(dict(buy_venue=buy,sell_venue=sell,estimateSource='RECONCILED_ACCOUNT_PROJECTION',
                             fundingBasis='APPROVED_POOL' if self.budget_epoch is not None else 'ACCOUNT_OBSERVATION',
                             executable=False, inventoryThresholdBp=None if terms is None else str(terms.inventory_threshold_bp),
                             canonicalQuantity=None if terms is None else str(terms.canonical_quantity),
                             netEdgeBp=None if terms is None else str(terms.net_edge_bp),
                             passesDynamicBp=None if terms is None else terms.passes_profit))
        return rows if accounts is self.accounts else None

    def reported_channel(self, fields, active, halt, heartbeat, operator):
        """Report the worker's current new-order channel without querying an exchange."""
        live = self.arm and not self.fixture
        can_write = live and self.state=='WAITING' and not active and not halt
        reason = self.reason
        if operator is not None:
            can_write = can_write and heartbeat and operator['preference']=='RUN' and not self.resume_check_required
            if can_write and not self.operator.workspace.entry_allowed(fields):
                can_write, reason = False, 'WORKSPACE_LEASE_EXPIRED'
            live = can_write
        return live, can_write, reason

    def projection(self, snapshot=None):
        """Keep order IDs and account IDs in the native store."""
        accounts, account_at = self.accounts, self.account_at
        heartbeat = accounts is not None and 0<=self.clock()-account_at<=ACCOUNT_LEASE_MS
        if heartbeat:
            fields, native_orders, intentions = self.store.load_order_snapshot()
        else:
            fields = self.store.load()
        active = self.journal.active(fields=fields)
        halt = self.journal.halt_reason(fields=fields)
        operator = self.operator.status(fields=fields) if self.operator is not None else None
        # A failed venue read can invalidate the account snapshot during the ledger read.
        heartbeat = heartbeat and accounts is self.accounts
        live, can_write, reason = self.reported_channel(fields,active,halt,heartbeat,operator)
        result = dict(executionState=self.state,executionReason=reason,hedgeInProgress=False,
                      liveEnabled=live,writeEnabled=can_write,
                      orderChannel='ARMED' if can_write else 'DISABLED',
                      accounts=None,inventory=None,orders=None,fills=None,fees=None,
                      balances=None,unfinishedPair=None,
                      exposureQuantity=None,exposureUsdt=None,realizedPnlUsdt=None,todayPnlUsdt=None,
                      todayPnlTimezone='UTC+08:00',
                      hedgeProfitShortfallLimitUsdt=str(PROFIT_SHORTFALL_LIMIT),
                      hedgeProfitShortfallRemainingUsdt=str(self.journal.remaining_profit_shortfall(fields=fields)),
                      gateHistoricalTrade=self.gate_trade_evidence,gateKeyScope=self.gate_key_scope,
                      gateKeyScopeEvidence=self.gate_key_scope_evidence,
                      keyScopeChecks=dict(source='ISOLATED_CAPTURE' if self.fixture else 'M4_SIGNED_READ',
                          venues={venue:check for venue,(identity,check) in self.key_scope_checks.items()
                                  if identity is not None and identity == self.ids.get(venue)}),
                      lastRequestFailure=self.last_request_failure,
                      nativeStartup=self.native_startup,
                      durableHalt=halt,
                      balanceMismatch=self.balance_mismatch,
                      recoveryRequest=self.verified_halt_request,
                      orderChannelAlert=self.write_alert.record,
                      orderChannelAlertHistory=self.write_alert.recent,
                      nextReadRetryAtMs=max(self.account_retry_at,self.recovery_retry_at) or None,
                      accountObservedAtMs=account_at if heartbeat else None)
        if operator is not None:
            try:
                self.authority.check_managed_build(require_grant=False)
            except (OSError,RuntimeError,ValueError):
                technical = False
            else:
                technical = True
            result.update(operator=operator | {'technicalReady':technical},
                          authorization=dict(state='ACTIVE' if self.authority.owner_grant else 'REVIEW',
                                             review=approval_proposal(self.authority.grant,self.authority.operating_limits)),
                          balanceReview=self.operator_review,executionExpected=operator['preference']=='RUN',
                          mode='PROTECTED_EXECUTION' if can_write else 'PROTECTED_READ_ONLY')
        if self.funnel is not None and not heartbeat:
            result['opportunityFunnel'] = self.funnel.projection(self.funnel_mode)
        pause_until = self.journal.loss_pause_until(fields=fields)
        if pause_until>self.clock():
            result['lossPauseUntilMs'] = pause_until
        if self.limits is not None and not self.fixture:
            result.update(approvedCapitalUsdt='' if self.limits.total_capital is None else str(self.limits.total_capital),
                          approvedDailyLossUsdt=str(self.limits.max_daily_loss),
                          approvedExposureUsdt=str(self.limits.max_exposure),
                          approvedRoundLossUsdt=str(self.limits.max_round_loss),
                          approvedQuoteByVenue={v:'' if cap is None else str(cap) for v,cap in
                                                [('bitget',self.limits.bitget_quote),('gate',self.limits.gate_quote)]})
            if self._depth_first_enabled():
                floor = (active or {}).get('plannedHedge',{}).get('floorBp',hedge_floor_bp(self.selected_settings))
                result['rules'] = declared_rules() | dict(orderType='首腿限价 IOC / 补腿限价 GTC',
                                                          hedgeFloorBp=floor,hedgeRepriceWaitMs=HEDGE_REPRICE_WAIT_MS)
        if self.selected_settings is not None:
            result['rules'] = (result.get('rules') or declared_rules()) | {
                'maxLegUsdt': self.selected_settings['maxLegUsdt'],
                'buyOn': self.selected_settings['buyOn']}
        if active:
            result['unfinishedPair'] = dict(sell=active['sell'],buy=active['buy'],
                  group=group_alias(active['group']),
                state='ORIGINAL_ORDER_UNKNOWN' if self.orders_uncertain else 'RECOVERY_REQUIRED',
                confirmedFirstFill=active['firstFilled'])
            if active.get('hedgePolicy') == DEPTH_FIRST_HEDGE:
                hedge = self.hedge_progress or {'state':'CHECKING'}
                result['unfinishedPair'].update(firstVenue=active['firstVenue'],firstSide=active['firstSide'],
                    confirmedFirstFill=hedge.get('confirmedFirstFill') or active['firstFilled'],
                    hedge={key:value for key,value in hedge.items() if key!='confirmedFirstFill'})
                result['hedgeInProgress'] = (not self.orders_uncertain and not result['durableHalt']
                    and (self.state,hedge['state']) in (('HEDGE_WORKING','WORKING'),('HEDGE_CHECKING','CHECKING')))
            if halt==HEDGE_TERMS_HALT:
                detail = json.loads(fields.get(HEDGE_TERMS_FAILURE,b'null'))
                if detail is not None and detail['group']==group_alias(active['group']):
                    result['unfinishedPair']['failedChecks'] = detail['checks']
            result['exposureQuantity'] = None if self.exposure is None or self.orders_uncertain else str(self.exposure)
        if not heartbeat:
            return result
        result['accounts'] = {v:'已核对' if row['no_open_orders'] else '有挂单' for v,row in accounts.items()}
        result['inventory'] = {v:f"{row['balances'][BASE[v]][1]} {BASE[v]} 可用"
                               for v,row in accounts.items()}
        result['balances'] = {v:{asset:dict(zip(BALANCE_FIELDS,map(str,amounts),strict=True))
                                 for asset,amounts in row['balances'].items()} for v,row in accounts.items()}
        result['exposureQuantity'] = None if self.exposure is None or self.orders_uncertain else str(self.exposure)
        result['exposureUsdt'] = '0' if self.exposure==ZERO and not self.orders_uncertain else None
        if self.exposure and not self.orders_uncertain and active and snapshot is not None and snapshot['execution_fresh']:
            prices = [Decimal(row['asks'][0][0]) for row in snapshot['markets'].values() if row['asks']]
            if len(prices)==2:
                result['exposureUsdt'] = str(abs(self.exposure)*max(prices))
        orders = native_orders.values()
        result['orders'] = None if self.orders_uncertain else sum(order.is_open for order in orders)
        fills = sorted((e for order in orders for e in order.events if isinstance(e,OrderFilled)),
                       key=lambda e:e.ts_event,reverse=True)
        result['fills'] = len(fills)
        result['recentFills'] = [dict(venue=e.instrument_id.venue.value,side=e.order_side.name,atMs=e.ts_event//1_000_000,
                                     quantity=str(e.last_qty),price=str(e.last_px)) for e in fills[:8]]
        if self.funnel is not None:
            result['opportunityFunnel'] = self.funnel.projection(
                self.funnel_mode,fields=fields,native_orders=orders,intentions=intentions)
        fees_by_venue = {}
        for key,raw in fields.items():
            if key.startswith(FEE_COMPONENTS_KEY):
                order_id = key.removeprefix(FEE_COMPONENTS_KEY)
                venue = order_id.rsplit('-',1)[1]
                venue_fees = fees_by_venue.setdefault(venue,{})
                for components in json.loads(raw).values():
                    for asset,amount in components:
                        venue_fees[asset] = venue_fees.get(asset,ZERO)+Decimal(amount)
        result['fees'] = {v:' / '.join(f'{amount} {asset}' for asset,amount in assets.items())
                          for v,assets in fees_by_venue.items()}
        closed = [json.loads(raw) for key,raw in fields.items() if key.startswith(COMPLETED)]
        pnl = sum((Decimal(row['realizedPnlUsdt']) for row in closed),ZERO)
        today = (self.clock() + BEIJING_OFFSET_MS) // REPORTING_DAY_MS
        today_pnl = sum((Decimal(row['realizedPnlUsdt']) for row in closed
                         if (row['atMs'] + BEIJING_OFFSET_MS) // REPORTING_DAY_MS == today), ZERO)
        result['realizedPnlUsdt'],result['todayPnlUsdt'] = str(pnl),str(today_pnl)
        return result
