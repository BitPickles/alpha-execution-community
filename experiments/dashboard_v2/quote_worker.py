"""Standalone Windows-friendly public quote reader. GET on BTC/USD only."""

import argparse
from calendar import timegm
from datetime import datetime
from decimal import Decimal
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from threading import BoundedSemaphore
import time
from urllib.parse import urlencode, urlsplit

from .quote_snapshot import MAX_AGE_MS, PAIR, settlement_ms, valid_price, validate_quote


HOST = 'api.coinbase.com'
PATH = f'/api/v3/brokerage/market/products/{PAIR}/ticker'
TRADE_LIMIT = 1000
BODY_LIMIT = 512 * 1024


def _trade_ns(stamp):
    match = re.fullmatch(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z', stamp)
    if not match:
        raise ValueError('unsupported trade time')
    return timegm(datetime.fromisoformat(match[1]).timetuple()) * 1_000_000_000 + int((match[2] or '').ljust(9, '0'))


def quote_from_trades(payload, at):
    trades = payload.get('trades') if isinstance(payload, dict) else None
    if not isinstance(trades, list) or len(trades) >= TRADE_LIMIT:
        return None
    latest = None
    prices = set()
    for row in trades:
        if not isinstance(row, dict) or row.get('product_id') != PAIR or not valid_price(row.get('price')):
            return None
        try:
            stamp = _trade_ns(row.get('time'))
        except (TypeError, ValueError):
            return None
        if not (at - MAX_AGE_MS) * 1_000_000 <= stamp <= at * 1_000_000:
            continue
        if latest is None or stamp > latest:
            latest, prices = stamp, set()
        if stamp == latest:
            prices.add(Decimal(row['price']))
    if latest is None or len(prices) != 1:
        return None
    return dict(source='COINBASE_PUBLIC', pair=PAIR, settledAtMs=at, quotedAtMs=latest // 1_000_000,
                priceUsd=format(prices.pop(), 'f'))


def public_quote(at):
    params = urlencode(dict(start=(at - MAX_AGE_MS) // 1000, end=at // 1000 + 1, limit=TRADE_LIMIT))
    conn = HTTPSConnection(HOST, timeout=3)
    try:
        conn.request('GET', f'{PATH}?{params}', headers={'Accept': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            return None
        raw = response.read(BODY_LIMIT + 1)
        return quote_from_trades(json.loads(raw), at) if len(raw) <= BODY_LIMIT else None
    except (OSError, HTTPException, ValueError):
        return None
    finally:
        conn.close()


def fixture_quote(at):
    time.sleep(3)
    return dict(source='FIXTURE', pair=PAIR, settledAtMs=at, quotedAtMs=at - 1500, priceUsd='68300.25')


class QuoteHandler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, _format, *_args):
        pass

    def do_GET(self):
        if self.headers.get_all('Host') != [f'127.0.0.1:{self.server.server_port}'] or self.headers.get('Origin'):
            self.send_error(403)
            return
        target = urlsplit(self.path)
        if target.path != '/quote' or target.netloc or target.scheme or target.fragment:
            self.send_error(404)
            return
        try:
            at = settlement_ms(target.query)
        except ValueError:
            self.send_error(400)
            return
        if not self.server.quote_slots.acquire(blocking=False):
            self.send_error(503)
            return
        try:
            quote = self.server.quote_loader(at)
            body = json.dumps(validate_quote(quote, at)).encode('ascii') if quote is not None else b''
            self.send_response(200 if body else 204)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (ConnectionError, TimeoutError):
            pass
        finally:
            self.server.quote_slots.release()


def make_worker(port, quote_loader):
    server = ThreadingHTTPServer(('127.0.0.1', port), QuoteHandler)
    server.quote_loader = quote_loader
    server.quote_slots = BoundedSemaphore(4)
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8802)
    parser.add_argument('--source', choices=('fixture', 'coinbase'), default='fixture')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('端口无效')
    with make_worker(args.port, public_quote if args.source == 'coinbase' else fixture_quote) as server:
        print(f'BTC/USD quote worker at 127.0.0.1:{server.server_port} ({args.source})', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
