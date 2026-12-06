"""Gate spot public book state for one fixed market."""
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal, localcontext
import re
from threading import RLock

PAIR = 'OPENAI_USDT'
DEPTH = 100
MAX_DELAY_MS = 2_000
FUTURE_TOLERANCE_MS = 1_000
CLOCK_TOLERANCE_MS = 100
PONG_TIMEOUT_S = 1
HEALTH_LEASE_S = 2
_MAX_PENDING = 256
_NUMBER = re.compile(r'(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,18})?\Z')


class BookUnavailable(ValueError):
    """Stable failure code without market or account payloads."""


def _require(ok, reason):
    if not ok:
        raise BookUnavailable(reason)


def _sequence(value):
    _require(type(value) is int and 0 < value <= 9_007_199_254_740_991, 'GATE_INVALID_SEQUENCE')
    return value


def _event_time(value):
    _require(type(value) is int and 10**12 <= value < 10**13, 'GATE_INVALID_EVENT_TIME')
    return value


def _delay(event, received, reason):
    _require(-FUTURE_TOLERANCE_MS <= received - event <= MAX_DELAY_MS, reason)


def _levels(rows, *, descending=None):
    _require(type(rows) is list and len(rows) <= DEPTH * 2, 'GATE_INVALID_DEPTH')
    if descending is not None:
        _require(0 < len(rows) <= DEPTH, 'GATE_INCOMPLETE_BOOK')
    parsed = {}
    last = None
    for row in rows:
        _require(type(row) is list and len(row) == 2
                 and all(type(value) is str and _NUMBER.fullmatch(value) for value in row),
                 'GATE_INVALID_LEVEL')
        price, size = map(Decimal, row)
        with localcontext() as ctx:
            ctx.prec = 48
            _require(price > 0 and price % Decimal('0.1') == 0 and size % Decimal('0.0001') == 0,
                     'GATE_OFF_GRID_LEVEL')
        _require(price not in parsed, 'GATE_DUPLICATE_PRICE')
        if descending is not None:
            _require(size > 0 and (last is None or (price < last if descending else price > last)),
                     'GATE_INVALID_SNAPSHOT_LEVEL')
        parsed[price] = size
        last = price
    return tuple(sorted(parsed.items()))


def _sides(bids, asks):
    _require(bids and asks and max(bids) < min(asks), 'GATE_CROSSED_OR_EMPTY_BOOK')
    return tuple(sorted(bids.items(), reverse=True)[:DEPTH]), tuple(sorted(asks.items())[:DEPTH])


@dataclass(frozen=True)
class _Update:
    first: int
    last: int
    event_ms: int
    receive_ms: int
    receive_mono: float
    full: bool
    bids: tuple
    asks: tuple

    def fingerprint(self):
        return self.full, self.bids, self.asks


@dataclass(frozen=True)
class GateView:
    epoch: int
    sequence: int
    event_at_ms: int
    receive_at_ms: int
    changed_at_ms: int
    observed_at_ms: int
    observed_mono: float
    pong_mono: float
    bids: tuple
    asks: tuple


class GateBook:
    """Fresh REST baseline plus ordered, absolute Gate WS changes."""

    def __init__(self):
        self._lock = RLock()
        self.epoch = 0
        self._reset('GATE_DISCONNECTED')

    def _reset(self, reason):
        self.reason = reason
        self.active = reason == 'GATE_SYNCING'
        self.synced = False
        self.sequence = None
        self.event_ms = self.receive_ms = self.change_ms = self.receive_mono = self.ws_event_ms = None
        self.pong_mono = self.pending_ping = None
        self.pending = []
        self.seen = OrderedDict()
        self.bids = self.asks = ()

    def begin(self):
        with self._lock:
            self.epoch += 1
            self._reset('GATE_SYNCING')

    def invalidate(self, reason):
        with self._lock:
            self._reset(reason)

    def failure(self, fallback):
        with self._lock:
            return self.reason if not self.active and self.reason != 'GATE_DISCONNECTED' else fallback

    def ping(self, sent_mono):
        with self._lock:
            _require(self.active and self.pending_ping is None, 'GATE_HEARTBEAT_UNVERIFIED')
            self.pending_ping = sent_mono

    def pong(self, sent_mono, received_mono):
        with self._lock:
            _require(self.active, self.reason)
            if (self.pending_ping != sent_mono or not 0 <= received_mono - sent_mono <= PONG_TIMEOUT_S
                    or self.pong_mono is not None and received_mono < self.pong_mono):
                self._reset('GATE_PONG_TIMEOUT')
                raise BookUnavailable(self.reason)
            self.pong_mono = received_mono
            self.pending_ping = None

    def seed(self, raw, sent_ms, receive_ms, receive_mono, rtt_ms):
        with self._lock:
            _require(self.active and self.sequence is None, 'GATE_UNEXPECTED_BASELINE')
            try:
                event = _event_time(raw.get('current'))
                changed = _event_time(raw.get('update'))
                _require(changed <= event and 0 <= receive_ms - sent_ms
                         and abs(receive_ms - sent_ms - rtt_ms) <= CLOCK_TOLERANCE_MS,
                         'GATE_INVALID_BASELINE_CLOCK')
                _delay(event, receive_ms, 'GATE_STALE_BASELINE')
                _require(rtt_ms <= MAX_DELAY_MS, 'GATE_STALE_BASELINE')
                self.sequence = _sequence(raw.get('id'))
                self.event_ms, self.change_ms = event, changed
                self.receive_ms, self.receive_mono = receive_ms, receive_mono
                self.bids, self.asks = _sides(dict(_levels(raw.get('bids'), descending=True)),
                                              dict(_levels(raw.get('asks'), descending=False)))
                pending, self.pending = self.pending, []
                for update in pending:
                    self._apply(update)
                return self.synced
            except BookUnavailable as error:
                # Timing checks precede all book changes. Keep collecting this
                # stream until a fresh REST baseline can be bridged.
                if str(error) != 'GATE_STALE_BASELINE':
                    self._reset(str(error))
                raise

    def update(self, raw, receive_ms, receive_mono):
        with self._lock:
            _require(self.active, self.reason)
            previous = self.sequence if self.synced else None
            try:
                _require(raw.get('s') == PAIR, 'GATE_WRONG_PAIR')
                first, last = _sequence(raw.get('U')), _sequence(raw.get('u'))
                _require(first <= last, 'GATE_INVALID_SEQUENCE_RANGE')
                event = _event_time(raw.get('t'))
                _delay(event, receive_ms, 'GATE_DELAYED_UPDATE')
                full = raw.get('full', False)
                _require(type(full) is bool, 'GATE_INVALID_SNAPSHOT_FLAG')
                if full:
                    _require(raw.get('l', str(DEPTH)) == str(DEPTH), 'GATE_WRONG_SNAPSHOT_DEPTH')
                update = _Update(first, last, event, receive_ms, receive_mono, full,
                                 _levels(raw.get('b')), _levels(raw.get('a')))
                if self.sequence is None:
                    _require(len(self.pending) < _MAX_PENDING, 'GATE_BOOTSTRAP_QUEUE_LIMIT')
                    self.pending.append(update)
                else:
                    self._apply(update)
                return self.synced and self.sequence != previous
            except BookUnavailable as error:
                self._reset(str(error))
                raise

    def _apply(self, update):
        identity = update.first, update.last
        previous = self.seen.get(identity)
        if previous is not None:
            _require(previous == update.fingerprint(), 'GATE_CONFLICTING_DUPLICATE')
            return
        if not self.synced and update.last <= self.sequence:
            if update.last == self.sequence:
                if update.full:
                    bids, asks = _sides(dict((p, q) for p, q in update.bids if q),
                                         dict((p, q) for p, q in update.asks if q))
                    _require((bids, asks) == (self.bids, self.asks), 'GATE_BASELINE_CONTENT_MISMATCH')
                self.synced = True
                self.ws_event_ms = update.event_ms
                self._remember(identity, update)
            return
        _require(update.last > self.sequence, 'GATE_SEQUENCE_REGRESSION')
        _require(update.first <= self.sequence + 1, 'GATE_SEQUENCE_GAP')
        # REST generation is not the same clock event as a matching update.
        # Compare the first newer change with REST's last change, then with the prior WS event.
        last_event = self.ws_event_ms if self.ws_event_ms is not None else self.change_ms
        _require(update.event_ms >= last_event, 'GATE_EVENT_TIME_REGRESSION')
        bids, asks = ({}, {}) if update.full else (dict(self.bids), dict(self.asks))
        for side, levels in ((bids, update.bids), (asks, update.asks)):
            for price, size in levels:
                if size:
                    side[price] = size
                else:
                    side.pop(price, None)
        new_bids, new_asks = _sides(bids, asks)
        if (new_bids, new_asks) != (self.bids, self.asks):
            self.change_ms = update.event_ms
        self.bids, self.asks = new_bids, new_asks
        self.sequence, self.event_ms, self.ws_event_ms = update.last, update.event_ms, update.event_ms
        self.receive_ms, self.receive_mono = update.receive_ms, update.receive_mono
        self.synced = True
        self._remember(identity, update)

    def _remember(self, identity, update):
        self.seen[identity] = update.fingerprint()
        if len(self.seen) > _MAX_PENDING:
            self.seen.popitem(last=False)

    def _check(self, now_ms, now_mono):
        _require(self.active and self.synced, self.reason)
        _require(self.pending_ping is None or 0 <= now_mono-self.pending_ping <= PONG_TIMEOUT_S,
                 'GATE_PONG_TIMEOUT')
        _require(self.pong_mono is not None and 0 <= now_mono - self.pong_mono <= HEALTH_LEASE_S,
                 'GATE_HEARTBEAT_UNVERIFIED')
        _require(abs(now_ms - self.receive_ms - (now_mono - self.receive_mono)*1000) <= CLOCK_TOLERANCE_MS,
                 'GATE_LOCAL_CLOCK_INCONSISTENT')

    def view(self, now_ms, now_mono):
        with self._lock:
            self._check(now_ms, now_mono)
            return GateView(self.epoch, self.sequence, self.event_ms, self.receive_ms, self.change_ms,
                            now_ms, now_mono, self.pong_mono, self.bids, self.asks)

    def verify(self, view, now_ms, now_mono):
        with self._lock:
            self._check(now_ms, now_mono)
            _require(type(view) is GateView, 'GATE_BOOK_VIEW_UNVERIFIED')
            _require(view.epoch == self.epoch, 'GATE_BOOK_CONNECTION_CHANGED')
            _require(view.sequence == self.sequence, 'GATE_BOOK_SEQUENCE_CHANGED')
            _require((view.bids, view.asks) == (self.bids, self.asks), 'GATE_BOOK_DEPTH_CHANGED')
            _require(0 <= now_mono - view.observed_mono <= MAX_DELAY_MS / 1000
                     and 0 <= now_ms - view.observed_at_ms <= MAX_DELAY_MS,
                     'GATE_BOOK_VIEW_EXPIRED')
