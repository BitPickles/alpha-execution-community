"""Unauthenticated public Gate WebSocket and the fixed REST bootstrap."""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPSConnection
from importlib.metadata import version
import json
import socket
from threading import Event, RLock, Thread, Timer
from time import monotonic, time_ns

from lib.attribution import FinalWire, RequestSchema, Scope, inspect_final
from websockets.frames import Frame, Opcode
from websockets.protocol import State
from websockets.streams import StreamReader
from websockets.sync.client import ClientConnection, connect

from .gate_book import (BookUnavailable, DEPTH, GateBook, MAX_DELAY_MS, PAIR, PONG_TIMEOUT_S, _require)

_HOST = 'api.gateio.ws'
_PATH = '/ws/v4/'
_ORIGIN = 'wss://' + _HOST
_URL = _ORIGIN + _PATH
_CHANNEL = 'spot.order_book_update'
_PAYLOAD = [PAIR, '100ms']
_BOOTSTRAP = f'/api/v4/spot/order_book?currency_pair={PAIR}&limit={DEPTH}&with_id=true'
_SCOPE = Scope('gate', 'spot', 'PUBLIC', 'openai-market-data')
_HEADERS = frozenset({'host', 'upgrade', 'connection', 'sec-websocket-key', 'sec-websocket-version'})
_FIELDS = frozenset({'time', 'channel', 'event', 'payload', 'payload[]'})
_HANDSHAKE = RequestSchema(_SCOPE, 'WS', 'WS', _ORIGIN, _PATH, header_fields=_HEADERS, required_header_fields=_HEADERS)
_SUBSCRIPTION = RequestSchema(_SCOPE, 'WS', 'WS', _ORIGIN, _PATH, body_paths=_FIELDS, required_body_paths=_FIELDS)
_HEARTBEAT_INTERVAL_S = 0.75
_BASELINE_RETRY_S = 0.75
_MAX_BYTES = 256 * 1024


def _wall():
    return time_ns() // 1_000_000


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), 'GATE_DUPLICATE_JSON_FIELD')
    return result


def _parse(raw):
    def reject_number(_):
        raise BookUnavailable('GATE_INVALID_JSON_NUMBER')
    obj = json.loads(raw, object_pairs_hook=_unique, parse_constant=reject_number)
    _require(type(obj) is dict, 'GATE_INVALID_PUBLIC_RESPONSE')
    return obj


class _PublicConnection(ClientConnection):
    def __init__(self, *args, **kwargs):
        self.receipts = deque()
        self.receipt_lock = RLock()
        super().__init__(*args, **kwargs)

    def process_event(self, event):
        if isinstance(event, Frame) and event.fin and event.opcode in (Opcode.TEXT, Opcode.BINARY, Opcode.CONT):
            with self.receipt_lock:
                self.receipts.append((_wall(), monotonic()))
        super().process_event(event)

    def send_data(self):
        # Inspect the actual bytes that the pinned client sends over TLS.
        for data in self.protocol.data_to_send():
            if not data:
                try:
                    self.socket.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                continue
            if data.startswith(b'GET '):
                lines = data.decode('ascii').split('\r\n')
                _require(lines[0] == f'GET {_PATH} HTTP/1.1' and lines[-2:] == ['', ''], 'GATE_WS_REQUEST_LINE')
                headers = tuple(tuple(line.split(': ', 1)) for line in lines[1:-2])
                inspect_final(FinalWire.snapshot(_SCOPE, 'WS', 'WS', _URL, headers), _HANDSHAKE)
                values = {key.lower(): value for key, value in headers}
                _require(values['host'] == _HOST and values['upgrade'].lower() == 'websocket'
                         and values['connection'].lower() == 'upgrade' and values['sec-websocket-version'] == '13',
                         'GATE_WS_HANDSHAKE_UNVERIFIED')
            else:
                stream = StreamReader()
                stream.feed_data(data)
                stream.feed_eof()
                parser = Frame.parse(stream.read_exact, mask=True, max_size=4096)
                try:
                    next(parser)
                except StopIteration as done:
                    frame = done.value
                else:
                    raise BookUnavailable('GATE_OUTBOUND_FRAME_TRUNCATED')
                _require(frame.fin and not stream.buffer, 'GATE_OUTBOUND_FRAME_INVALID')
                if frame.opcode is Opcode.TEXT:
                    body = bytes(frame.data)
                    inspect_final(FinalWire.snapshot(_SCOPE, 'WS', 'WS', _URL, (), body), _SUBSCRIPTION)
                    fields = _parse(body)
                    _require(fields['channel'] == _CHANNEL and fields['event'] == 'subscribe'
                             and fields['payload'] == _PAYLOAD and type(fields['time']) is int,
                             'GATE_OUTBOUND_SUBSCRIPTION_SCOPE')
                else:
                    _require(frame.opcode in (Opcode.PING, Opcode.PONG, Opcode.CLOSE),
                             'GATE_OUTBOUND_FRAME_SCOPE')
            if self.close_deadline is not None:
                self.socket.settimeout(self.close_deadline.timeout())
            self.socket.sendall(data)


def _connect():
    _require(version('websockets') == '17.4', 'GATE_UNREVIEWED_WS_VERSION')
    # Providing an exact preconnected socket prohibits redirects in this pinned client.
    sock = socket.create_connection((_HOST, 443), timeout=3)
    try:
        return connect(_URL, sock=sock, proxy=None, compression=None, user_agent_header=None,
                       ping_interval=None, open_timeout=3, close_timeout=1, max_size=_MAX_BYTES,
                       max_queue=64, create_connection=_PublicConnection)
    except BaseException:
        sock.close()
        raise


def _abort_socket(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _bootstrap():
    connection = HTTPSConnection(_HOST, timeout=3)
    timeout = None
    try:
        connection.connect()
        timeout = Timer(3, _abort_socket, args=(connection.sock,))
        timeout.daemon = True
        timeout.start()
        sent = _wall()
        started = monotonic()
        connection.request('GET', _BOOTSTRAP, headers={'Accept': 'application/json', 'Cache-Control': 'no-cache, no-store'})
        response = connection.getresponse()
        data = response.read(_MAX_BYTES + 1)
        received, ended = _wall(), monotonic()
        _require(response.status == 200 and 0 < len(data) <= _MAX_BYTES
                 and (response.getheader('Content-Type') or '').split(';')[0] == 'application/json',
                 'GATE_BOOTSTRAP_HTTP_UNVERIFIED')
        return _parse(data), sent, received, ended, round((ended - started)*1000)
    finally:
        if timeout is not None:
            timeout.cancel()
        connection.close()


class GateFeed:
    def __init__(self, connector=_connect, bootstrap=_bootstrap):
        self.book = GateBook()
        self._connector = connector
        self._bootstrap = bootstrap
        self._stop = Event()
        self._updated = Event()
        self._conn = None
        self.failures = Counter()
        self._worker = Thread(target=self._run, name='openai-gate-market-feed', daemon=True)

    def __enter__(self):
        self._worker.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self.book.invalidate('GATE_FEED_STOPPED')
        self._worker.join(timeout=8)
        _require(not self._worker.is_alive(), 'GATE_FEED_SHUTDOWN_UNVERIFIED')

    @contextmanager
    def _read_book(self):
        conn = self._conn
        if self._stop.is_set() or conn is None or conn.state is not State.OPEN:
            raise BookUnavailable(self.book.failure('GATE_WS_DISCONNECTED'))
        with conn.receipt_lock:
            _require(conn is self._conn and conn.state is State.OPEN, 'GATE_WS_DISCONNECTED')
            _require(not conn.receipts, 'GATE_WS_UPDATE_PENDING')
            yield

    def view(self):
        with self._read_book():
            return self.book.view(_wall(), monotonic())

    def verify(self, view):
        with self._read_book():
            self.book.verify(view, _wall(), monotonic())

    def wait_ready(self, timeout=15):
        deadline = monotonic() + timeout
        while True:
            try:
                return self.view()
            except BookUnavailable:
                if monotonic() >= deadline or self._stop.wait(0.05):
                    raise BookUnavailable('GATE_WS_SYNC_TIMEOUT') from None

    def clear_updates(self):
        """A consumer is about to read the latest book, including earlier updates."""
        self._updated.clear()

    def wait_update(self, stop, timeout, *, not_before=0.0):
        """Wait for a verified update, merging changes until the next allowed decision."""
        deadline = monotonic() + timeout
        while not stop.is_set():
            now = monotonic()
            if now >= deadline:
                break
            if now < not_before:
                stop.wait(min(deadline, not_before) - now)
            elif self._updated.wait(min(deadline - now, 0.1)):
                return not stop.is_set()
        return False

    def _apply_update(self, raw, receive_ms, receive_mono):
        if self.book.update(raw, receive_ms, receive_mono):
            self._updated.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                with self._connector() as conn:
                    self.book.begin()
                    self._conn = conn
                    self._session(conn)
            except BookUnavailable as error:
                self.failures[str(error)] += 1
                self.book.invalidate(str(error))
            except Exception:
                self.failures['GATE_WS_TRANSPORT_UNVERIFIED'] += 1
                self.book.invalidate('GATE_WS_TRANSPORT_UNVERIFIED')
            finally:
                self._conn = None
            self._stop.wait(0.35)

    def _session(self, conn):
        subscription = dict(time=_wall()//1000, channel=_CHANNEL, event='subscribe', payload=_PAYLOAD)
        conn.send(json.dumps(subscription, separators=(',', ':')))
        ping, ping_at, next_ping = None, 0.0, monotonic()
        subscribed = False
        subscribe_at = monotonic()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='gate-book-bootstrap') as bootstrap:
            future = next_baseline = None
            try:
                while not self._stop.is_set():
                    now = monotonic()
                    _require(conn.state is State.OPEN, 'GATE_WS_DISCONNECTED')
                    _require(subscribed or now-subscribe_at <= 3, 'GATE_SUBSCRIPTION_TIMEOUT')
                    if ping is not None:
                        if ping.is_set():
                            self.book.pong(ping_at, ping_at+conn.latency)
                            ping = None
                        else:
                            _require(now-ping_at <= PONG_TIMEOUT_S, 'GATE_PONG_TIMEOUT')
                    if ping is None and now >= next_ping:
                        ping_at = monotonic()
                        self.book.ping(ping_at)
                        ping = conn.ping()
                        next_ping = ping_at + _HEARTBEAT_INTERVAL_S
                    if future is not None and future.done():
                        try:
                            if self.book.seed(*future.result()):
                                self._updated.set()
                        except BookUnavailable as error:
                            if str(error) != 'GATE_STALE_BASELINE':
                                raise
                            self.failures[str(error)] += 1
                            next_baseline = now + _BASELINE_RETRY_S
                        future = None
                    if next_baseline is not None and now >= next_baseline:
                        future = bootstrap.submit(self._bootstrap)
                        next_baseline = None
                    try:
                        raw = conn.recv(timeout=0.05)
                    except TimeoutError:
                        continue
                    with conn.receipt_lock:
                        _require(bool(conn.receipts), 'GATE_RECEIVE_TIME_UNVERIFIED')
                        receive_ms, receive_mono = conn.receipts[0]
                        try:
                            _require(type(raw) is str and 0 <= monotonic()-receive_mono <= MAX_DELAY_MS/1000,
                                     'GATE_LOCAL_RECEIVE_BACKLOG')
                            row = _parse(raw)
                            if row.get('channel') == 'spot.system':
                                raise BookUnavailable('GATE_SERVICE_NOTIFICATION')
                            _require(row.get('channel') == _CHANNEL and row.get('error') is None,
                                     'GATE_UNEXPECTED_PUBLIC_MESSAGE')
                            if row.get('event') == 'subscribe':
                                _require(not subscribed and row.get('result', {}).get('status') == 'success',
                                         'GATE_SUBSCRIPTION_REJECTED')
                                subscribed = True
                                next_baseline = monotonic()
                            else:
                                _require(row.get('event') == 'update' and type(row.get('result')) is dict,
                                         'GATE_UPDATE_SHAPE_UNVERIFIED')
                                self._apply_update(row['result'], receive_ms, receive_mono)
                        finally:
                            conn.receipts.popleft()
            except BookUnavailable as error:
                self.book.invalidate(str(error))
                raise
            except Exception:
                self.book.invalidate('GATE_WS_TRANSPORT_UNVERIFIED')
                raise
