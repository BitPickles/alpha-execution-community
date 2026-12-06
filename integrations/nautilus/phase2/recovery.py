"""Native reconciliation with durable facts and a fail-closed risk gate.

No execution client, HTTP request, key loader, retry submission or bespoke OMS
exists here. Reports go through pinned Nautilus LiveExecutionEngine. The only
currently accepted source is explicitly MOCK; Demo/production remain blocked.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
import time
import threading
from typing import Protocol

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import ExecutionMassStatus, FillReport, OrderStatusReport
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientId, ClientOrderId

from integrations.nautilus.recovery import NativeRecoverySession
from .persistence import PersistenceError, digest, canonical, emergency_alert
from .recovery_gate import RecoveryBlocked, RecoveryGate, serialized_control

REQUIRED_COVERAGE = frozenset({'orders_by_client_id', 'all_open_orders',
    'fills_full_history', 'positions', 'balances', 'stable_snapshot'})


@dataclass
class RecoveryEvidence:
    """Read-only source contract. Completeness is asserted by the source.

    A future exchange bridge must establish these assertions from paginated,
    bounded venue queries and an event-stream watermark. A boolean supplied by
    an arbitrary source is not exchange evidence, hence MOCK-only permission.
    Balances include total/free/locked for every currency of every account.
    """
    source_kind: str
    orders: dict[str, OrderStatusReport | None]
    fills: list[FillReport]
    positions: dict[str, dict[str, Decimal]]
    balances: dict[str, dict[str, dict[str, Decimal]]]
    coverage: set[str] = field(default_factory=set)
    observed_ns: int = field(default_factory=time.time_ns)
    evidence_id: str = 'MOCK'


class QuerySource(Protocol):
    def collect(self, client_order_ids: tuple[str, ...]) -> RecoveryEvidence: ...


def native_positions(cache):
    result = {str(a.id): {} for a in cache.accounts()}
    for position in cache.positions():
        values = result.setdefault(str(position.account_id), {})
        key = str(position.instrument_id)
        values[key] = values.get(key, Decimal(0)) + position.signed_decimal_qty()
    return {a: {i: q for i, q in values.items() if q} for a, values in result.items()}


def native_balances(cache):
    return {str(a.id): {str(currency): {name: getattr(balance, name).as_decimal()
        for name in ('total', 'free', 'locked')}
        for currency, balance in a.balances().items()} for a in cache.accounts()}


def _fill_key(fill):
    return (str(fill.account_id), str(fill.instrument_id), str(fill.trade_id))


def _fill_fact(fill):
    # Per-delivery report IDs and receipt timestamps are not economic facts.
    return (str(fill.account_id), str(fill.instrument_id), str(fill.client_order_id),
        str(fill.venue_order_id), str(fill.trade_id), fill.last_qty.as_decimal(),
        fill.last_px.as_decimal(), fill.commission.as_decimal(),
        str(fill.commission.currency), int(fill.liquidity_side), fill.ts_event)


class RecoveryCoordinator:
    def __init__(self, store, query_source: QuerySource, *, lease_seconds=30):
        self.store = store
        self.query_source = query_source
        self._control_lock = threading.RLock()
        self.gate = RecoveryGate(store, lease_seconds=lease_seconds,
            control_lock=self._control_lock)
        self.cache = None
        self.session = None

    @serialized_control
    def close(self):
        if self.session is not None:
            self.session.close()
            self.session = None

    def _block(self, code):
        emergency_alert(self.store.path, code)
        self.gate.freeze(code)
        self.store.audit('recovery_alert', {'code': code, 'new_risk_blocked': True})
        return {'reconciled': False, 'new_risk_allowed': False,
            'live_verdict': 'NO-GO', 'reason': code, 'source_kind': 'MOCK_OR_UNVERIFIED'}

    @serialized_control
    def recover(self):
        """Restore local native state first, then collect facts; never resubmit."""
        self.close()
        try:
            self.gate.freeze('reconciliation_started')
            self.cache = self.store.restore_cache()
            self.store.audit('local_native_state_restored', {
                'orders': len(self.cache.orders()), 'positions': len(self.cache.positions()),
                'accounts': len(self.cache.accounts())})
            ids = tuple(sorted({str(o.client_order_id) for o in self.cache.orders()} |
                {i['client_order_id'] for i in self.store.intentions()}))
            self.store.audit('exchange_query_started', {'client_order_ids': list(ids)})
            try:
                evidence = self.query_source.collect(ids)
            except Exception:
                return self._block('exchange_query_failed')
            if evidence.source_kind != 'MOCK':
                return self._block('verified_exchange_bridge_not_implemented')
            if not REQUIRED_COVERAGE <= evidence.coverage:
                return self._block('exchange_query_incomplete')
            if not 0 <= time.time_ns() - evidence.observed_ns <= 30_000_000_000:
                return self._block('exchange_snapshot_stale')
            if set(evidence.orders) != set(ids):
                return self._block('order_inventory_mismatch')
            if any(report is None for report in evidence.orders.values()):
                return self._block('order_status_unknown_query_required_no_resubmit')

            fills = {}
            for fill in evidence.fills:
                key = _fill_key(fill)
                if key in fills and _fill_fact(fills[key]) != _fill_fact(fill):
                    return self._block('conflicting_duplicate_fill')
                fills[key] = fill
            grouped_fills = defaultdict(list)
            for fill in fills.values():
                cid = str(fill.client_order_id)
                report = evidence.orders.get(cid)
                if report is None or report.venue_order_id != fill.venue_order_id or report.account_id != fill.account_id or report.instrument_id != fill.instrument_id:
                    return self._block('orphan_or_mismatched_fill')
                grouped_fills[cid].append(fill)

            for cid, report in evidence.orders.items():
                local = self.cache.order(ClientOrderId(cid))
                if local is None or report.client_order_id != local.client_order_id or report.instrument_id != local.instrument_id or report.order_side != local.side or report.order_type != local.order_type or report.time_in_force != local.time_in_force or report.venue_order_id is None:
                    return self._block('order_identity_mismatch')
                if report.account_id not in {account.id for account in self.cache.accounts()} or (local.account_id is not None and local.account_id != report.account_id):
                    return self._block('order_account_scope_mismatch')
                if sum((f.last_qty.as_decimal() for f in grouped_fills[cid]), Decimal(0)) != report.filled_qty.as_decimal():
                    return self._block('fill_history_incomplete_no_inferred_fills')
                for event in local.events:
                    if isinstance(event, OrderFilled):
                        fact = fills.get(_fill_key(event))
                        if fact is None or _fill_fact(event) != _fill_fact(fact):
                            return self._block('local_exchange_fill_mismatch')

            # The framework owns acceptance, cancellation, fills and positions.
            # Full verified fills are passed alongside the final status, so the
            # native inferred-fill fallback cannot conceal omitted trade facts.
            self.session = NativeRecoverySession(self.cache)
            masses = {}
            for report in evidence.orders.values():
                key = (report.account_id, report.instrument_id.venue)
                if key not in masses:
                    masses[key] = ExecutionMassStatus(ClientId('MOCK-RECOVERY'),
                        key[0], key[1], UUID4(), time.time_ns())
                masses[key].add_order_reports([report])
            for mass in masses.values():
                mass.add_fill_reports([f for f in fills.values()
                    if f.account_id == mass.account_id and f.instrument_id.venue == mass.venue])
                # Public API has a void return. Pinning this native internal
                # bool result also lets us fail closed on a framework refusal.
                with self.store.transaction():
                    if not self.session.engine._reconcile_execution_mass_status(mass):
                        raise RecoveryBlocked('native_reconciliation_failed')
            for cid, report in evidence.orders.items():
                order = self.cache.order(ClientOrderId(cid))
                if order.status != report.order_status or order.filled_qty != report.filled_qty or order.quantity != report.quantity or order.venue_order_id != report.venue_order_id:
                    return self._block('native_order_status_mismatch')
            if native_positions(self.cache) != evidence.positions:
                return self._block('position_mismatch')
            if native_balances(self.cache) != evidence.balances:
                return self._block('balance_mismatch')
            groups = defaultdict(list)
            for intent in self.store.intentions():
                if intent['group_id']:
                    groups[intent['group_id']].append(self.cache.order(ClientOrderId(intent['client_order_id'])))
            for orders in groups.values():
                # No hedge/unwind is synthesized. An incomplete multi-leg group
                # always requires a separately authorized recovery decision.
                if any(o is None for o in orders) or len(orders) < 2 or len({o.filled_qty.as_decimal() / o.quantity.as_decimal() for o in orders}) != 1:
                    return self._block('multi_leg_unbalanced_manual_recovery_required')
            self.store.verify_integrity()
            self.store.audit('recovery_reconciled', {'source_kind': 'MOCK',
                'evidence_id_sha256': digest(canonical(evidence.evidence_id)),
                'orders': len(ids), 'unique_fills': len(fills),
                'commands_sent': self.session.summary()['commands_sent']})
            self.gate.allow_mock()
            return {'reconciled': True, 'new_risk_allowed': True,
                'live_verdict': 'NO-GO', 'source_kind': 'MOCK',
                'orders': len(ids), 'unique_fills': len(fills), 'commands_sent': 0}
        except (PersistenceError, RecoveryBlocked):
            # If the DB itself is untrustworthy, no writes/"repair" are attempted.
            # Callers must route this stable alert to the independent supervisor.
            self.gate._ready_until = 0
            try:return self._block('storage_or_native_recovery_failure')
            except PersistenceError:
                emergency_alert(self.store.path, 'database_integrity_failure')
                raise RecoveryBlocked('database_integrity_failure_independent_alert_required') from None
        except Exception:
            return self._block('recovery_failed')

    @serialized_control
    def assert_ready_for_new_risk(self, *, environment='MOCK'):
        self.gate.assert_ready_for_new_risk(environment=environment)

    @serialized_control
    def guarded_submit(self, order, send, *, group_id=None, environment='MOCK'):
        """Persist SUBMITTING intent and attempt *before* handing off a command.

        `send` is an injected MOCK transport, not a production execution client.
        A crash at any later point requires querying the original client ID.
        """
        self.assert_ready_for_new_risk(environment=environment)
        cid = self.store.record_intent(order, group_id)
        self.store.audit('SUBMITTING', {'client_order_id': cid})
        self.store.mark_dispatch_attempt(cid)
        self.gate.freeze('submit_attempt_requires_fresh_reconciliation')
        if self.cache.order(order.client_order_id) is None:
            self.cache.add_order(order)
        try:
            return send(order)
        except Exception:
            self._block('submit_delivery_unconfirmed_query_required')
            raise

    @serialized_control
    def guarded_cancel(self, client_order_id, send, *, environment='MOCK'):
        # Cancellation is allowed only after reconciliation in this harness.
        self.assert_ready_for_new_risk(environment=environment)
        self.store.mark_dispatch_attempt(str(client_order_id), cancel=True)
        self.gate.freeze('cancel_attempt_requires_fresh_reconciliation')
        try:
            return send(client_order_id)
        except Exception:
            self._block('cancel_delivery_unconfirmed_query_required')
            raise
