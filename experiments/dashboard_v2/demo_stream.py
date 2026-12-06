"""Bounded, stateless SSE rehearsal sourced entirely from local fixtures."""

import json
import time


FRAMES = ('start', 'up', 'start', 'down', 'loss', 'down')
ALERT_AFTER_MS = 6350
DISCONNECT_AT_MS = 2800
RECONNECT_AT_MS = 8000


def _event(kind, payload):
    return f'event: {kind}\ndata: {json.dumps(payload, separators=(",", ":"))}\n\n'.encode('ascii')


def rehearsal(start_ms, *, now_ms=None):
    """Reconstruct the latest tick and the still-open alert after reconnect."""
    now_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    elapsed = max(0, now_ms - start_ms)
    tick = elapsed // 1000
    alert = (_event('critical', dict(id=f'rehearsal-{start_ms}', at=start_ms + ALERT_AFTER_MS))
             if elapsed >= ALERT_AFTER_MS else None)
    valuation = _event('valuation', dict(sequence=tick, at=start_ms + tick * 1000, frame=FRAMES[tick % len(FRAMES)]))
    return alert, valuation
