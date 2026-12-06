"""Durable incidents for the production order channel."""
import json
from uuid import uuid4


ALERT = 'openai:production:write-alert'
RECENT_ALERTS = 'openai:production:recent-write-alerts'
ALERT_HISTORY_LIMIT = 16


class WriteAlert:
    def __init__(self, store):
        self.store = store
        fields = store.load()
        raw = fields.get(ALERT)
        self.record = json.loads(raw) if raw else None
        self.recent = json.loads(fields.get(RECENT_ALERTS, b'[]'))

    def stop(self, reason, at_ms, *, replace_current=False, group_id=None):
        current = self.record
        previous = None
        if current and current['resolvedAtMs'] is None:
            if replace_current and current['reason'] != reason:
                previous = dict(current,blocker=None,resolvedAtMs=at_ms)
            else:
                if current['blocker'] != reason or current['recoveredSnapshotAtMs'] is not None:
                    self._save(dict(current, blocker=reason, recoveredSnapshotAtMs=None), 'production_write_alert_updated')
                return
        self._save(dict(id=uuid4().hex, openedAtMs=at_ms, reason=reason, blocker=reason,
                        reconciledAtMs=None, resolvedAtMs=None,
                        recoveredSnapshotAtMs=None, **({'groupId': group_id} if group_id else {})),
                   'production_write_alert_opened', previous=previous)

    def reconciled(self, at_ms):
        if self.record and self.record['resolvedAtMs'] is None and self.record['reconciledAtMs'] is None:
            self._save(dict(self.record, reconciledAtMs=at_ms), 'production_write_alert_reconciled')

    def balance_reviewed(self, at_ms):
        if (self.record and self.record['resolvedAtMs'] is None
                and self.record['reason']==self.record['blocker']=='PRODUCTION_ACCOUNT_LEDGER_MISMATCH'):
            # An incident that now represents a later order halt remains open.
            self._save(dict(self.record, reconciledAtMs=at_ms, blocker=None, resolvedAtMs=at_ms,
                            balanceResolved=True), 'production_balance_incident_resolved')

    def reset_verification(self, reason='ORDER_CHANNEL_STATUS_UNAVAILABLE'):
        current = self.record
        if current and current['resolvedAtMs'] is None and current['recoveredSnapshotAtMs'] is not None:
            self._save(dict(current, blocker=reason, recoveredSnapshotAtMs=None), 'production_write_alert_updated')

    def verify_writes(self, snapshot_at_ms, at_ms):
        current = self.record
        if not current or current['resolvedAtMs'] is not None:
            return
        first = current['recoveredSnapshotAtMs']
        if first is None:
            self._save(dict(current, blocker=None, recoveredSnapshotAtMs=snapshot_at_ms), 'production_write_alert_verifying')
        elif snapshot_at_ms > first:
            self._save(dict(current, blocker=None, resolvedAtMs=at_ms), 'production_write_alert_resolved')

    def _save(self, record, event, *, previous=None):
        recent = self.recent
        if previous is not None:
            recent = [previous if item['id']==previous['id'] else item for item in recent]
        recent = ([item for item in recent if item['id'] != record['id']] + [record])[-ALERT_HISTORY_LIMIT:]
        with self.store.transaction():
            self.store.add(ALERT, json.dumps(record, separators=(',', ':')).encode())
            self.store.add(RECENT_ALERTS, json.dumps(recent, separators=(',', ':')).encode())
            self.store.audit(event, record)
        self.record = record
        self.recent = recent
