"""Fail-closed permission to add risk; this is not an order state machine."""
from __future__ import annotations

import time
import threading
from functools import wraps

from .persistence import PersistenceError, emergency_alert


class RecoveryBlocked(RuntimeError):
    pass


def serialized_control(method):
    """One permission/intent/dispatch critical section per coordinator."""
    @wraps(method)
    def controlled(self, *args, **kwargs):
        with self._control_lock:
            return method(self, *args, **kwargs)
    return controlled


class RecoveryGate:
    def __init__(self, store, *, lease_seconds=30, control_lock=None):
        self.store = store
        self._control_lock = control_lock or threading.RLock()
        self.lease_seconds = lease_seconds
        self._ready_until = 0.0
        self.source_kind = None
        self.reason = 'startup_reconciliation_required'
        # A saved READY flag is never a permission after a restart.
        self.freeze(self.reason)

    @serialized_control
    def freeze(self, reason):
        self._ready_until = 0.0
        self.reason = reason
        self.store.set_gate(False, reason)

    @serialized_control
    def allow_mock(self):
        # There is no verified exchange read-only bridge in this phase. Even
        # an object claiming DEMO/REAL is not trusted to open this permission.
        self.source_kind = 'MOCK'
        self.reason = 'mock_reconciled'
        self.store.set_gate(True, self.reason)
        self._ready_until = time.monotonic() + self.lease_seconds

    @serialized_control
    def assert_ready_for_new_risk(self, *, environment='MOCK'):
        try:
            self.store.verify_integrity()
        except PersistenceError:
            self._ready_until = 0
            emergency_alert(self.store.path, 'database_integrity_failure')
            raise RecoveryBlocked('database_integrity_failure') from None
        if environment != 'MOCK':
            raise RecoveryBlocked('exchange_bridge_and_live_authorization_missing')
        if self.source_kind != 'MOCK' or time.monotonic() >= self._ready_until:
            self.freeze('recovery_permission_expired_or_missing')
            raise RecoveryBlocked(self.reason)

