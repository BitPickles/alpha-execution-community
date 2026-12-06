"""Minimal evidence from an owner's independent read, shared by the paired device and scoped plan."""
import sqlite3
from threading import Lock
from time import monotonic, time_ns

from .m4_original_reads import GROUP, REQUEST_ID, REVISION, REASONS, public_result


def receipt_scope(status):
    if (not isinstance(status, dict) or type(status.get('schema')) is not int or status['schema'] != 1
            or status.get('source') != 'M4_SIGNED_SPOT_RUNTIME'):
        return None
    pending = status.get('unfinishedPair')
    operator = status.get('operator')
    plan = operator.get('recovery') if isinstance(operator, dict) else None
    if not isinstance(pending, dict) or not pending or not isinstance(plan, dict):
        return None
    group, revision = plan.get('group'), status.get('sourceRevision')
    if (isinstance(group, str) and GROUP.fullmatch(group) and isinstance(revision, str) and REVISION.fullmatch(revision)
            and (pending.get('group') is None or pending['group'] == group)):
        return group, revision
    return None


def public_read_receipt(raw, scope, *, now_ms=None):
    if not scope or not isinstance(raw, dict):
        return None
    group, revision = scope
    request, state = raw.get('id'), raw.get('status')
    start, finish = raw.get('startedAtMs'), raw.get('finishedAtMs')
    # The user's read has its own clock and can genuinely finish after the worker's last sample.
    now = time_ns() // 1_000_000 if now_ms is None else now_ms
    latest = now + 1500
    if (raw.get('group') != group or raw.get('sourceRevision') != revision or not isinstance(request, str)
            or not REQUEST_ID.fullmatch(request) or type(start) is not int or not 0 < start <= latest
            or state not in ('OBSERVED','CHECKING','INTERRUPTED','CANCELLED','UNAVAILABLE')):
        return None
    result = dict(id=request, group=group, sourceRevision=revision, status=state, startedAtMs=start)
    if state in ('CHECKING','INTERRUPTED'):
        return result if finish is None else None
    if type(finish) is not int or not start <= finish <= latest:
        return None
    result['finishedAtMs'] = finish
    if state == 'UNAVAILABLE' and isinstance(raw.get('reason'), str) and raw['reason'] in REASONS:
        result['reason'] = raw['reason']
    if state == 'OBSERVED':
        evidence = public_result(raw, revision, group, start, finish, include_order_aliases=False, now_ms=now)
        if evidence['status'] != 'OBSERVED':
            return None
        result['venues'] = evidence['venues']
    return result


class DeviceReadReceipts:
    """Use the same owner service for pending requests. The observer only performs reads."""
    def __init__(self, owner):
        self.owner = owner
        self.lock = Lock()
        self.key = None
        self.value = None
        self.until = 0

    def latest(self, status):
        scope = receipt_scope(status)
        if not scope:
            return None
        try:
            with self.lock:
                directory = self.owner.directory.lstat()
                info = (self.owner.directory / 'reads.sqlite3').lstat()
                fingerprint = (*scope, directory.st_ino, directory.st_ctime_ns, directory.st_mode,
                               info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_mode, info.st_size,
                               self.owner.active)
                now = monotonic()
                if self.key == fingerprint and now < self.until:
                    return self.value
                raw = self.owner.latest(*scope, opportunistic=True)
                self.value = public_read_receipt(raw, scope)
                self.key, self.until = fingerprint, now + 5
                return self.value
        except (OSError, ValueError, TypeError, LookupError, AttributeError, RecursionError, sqlite3.Error):
            return None
