"""Loopback-only Dashboard for the Windows/offline two-leg lab."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from .accounting import summarize
from .market import decimal as d
from .model import PlanError, exact_fields
from .replay import Simulation, books_for, market_view

STATIC = Path(__file__).with_name('static')
ASSETS = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'application/javascript'),
          '/styles.css': ('styles.css', 'text/css')}


def state_view(sim):
    state = sim.engine.read()
    plan = state['plan']
    now = sim.clock()
    books = {} if plan is None else books_for(plan, now, sim.venue.data['market'] if sim.venue.data['connected'] else 'stale')
    if plan is not None:
        plan = {**plan, 'remaining_open_usdt': str(max(0, d(plan['target_usdt']) - d(plan['matched_open_usdt']))),
                'reconciled': sim.engine._fresh(plan, now),
                'orders': list(plan['orders'].values())}
    return dict(mode='OFFLINE_REPLAY', plan=plan, market=market_view(plan, books, now),
                accounting={} if plan is None else summarize(plan, books, now, exit_fee_bps={'A':'5', 'B':'5'}),
                events=list(reversed(state['events'][-100:])),
                history=[dict(id=p['id'], name=p['name'], status=p['status'], kind=p['kind'],
                              matched_open_usdt=p['matched_open_usdt']) for p in state['history']],
                connected=sim.venue.data['connected'], market_scenario=sim.venue.data['market'],
                network_trading_enabled=False)


class LabHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def _host_allowed(self):
        expected = f'127.0.0.1:{self.server.server_port}'
        origin = self.headers.get('Origin')
        return self.headers.get('Host') == expected and origin in (None, 'http://' + expected)

    def _reply(self, status, body, mime):
        self.send_response(status)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; connect-src 'self'; script-src 'self'; "
                         "style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value, status=200):
        self._reply(status, json.dumps(value, ensure_ascii=False, allow_nan=False).encode(), 'application/json')

    def do_GET(self):
        if not self._host_allowed():
            self._json({'error': '离线服务仅允许本机来源'}, 403)
            return
        path = urlsplit(self.path).path
        if path in ASSETS:
            name, mime = ASSETS[path]
            self._reply(200, (STATIC / name).read_bytes(), mime)
        elif path == '/api/state':
            self._json(state_view(self.server.simulation))
        else:
            self._json({'error': '路径不存在'}, 404)

    def _discard_post_body(self):
        # Windows may reset a rejected request before its status reaches the client if the body is still unread.
        length = self.headers.get('Content-Length', '')
        if length.isascii() and length.isdecimal() and len(length) <= 5 and 0 < int(length) <= 32768:
            self.connection.settimeout(2)
            try:
                self.rfile.read(int(length))
            except TimeoutError:
                pass

    def do_POST(self):
        if not self._host_allowed():
            self._discard_post_body()
            self._json({'error': '离线服务仅允许本机来源'}, 403)
            return
        path = urlsplit(self.path).path
        if path not in ('/api/plan', '/api/action', '/api/simulation'):
            self._discard_post_body()
            self._json({'error': '路径不存在'}, 404)
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'application/json' or not 0 < size <= 16384:
                self._discard_post_body()
                raise PlanError('需要小于 16 KB 的 JSON 请求')
            data = json.loads(self.rfile.read(size))
            sim = self.server.simulation
            if path == '/api/plan':
                sim.engine.save_draft(data)
            elif path == '/api/action':
                exact_fields(data, ('id', 'action', 'confirm'), ('closing', 'budget_usdt'))
                if data['action'] == 'RECONCILE':
                    plan = sim.engine.read()['plan']
                    if data['confirm'] is not True or plan is None or plan['id'] != data['id']:
                        raise PlanError('请确认对账计划')
                    if not sim.sync():
                        raise PlanError('模拟权威快照未完成对账')
                else:
                    sim.engine.action(data['id'], data['action'], confirm=data['confirm'], closing=data.get('closing'),
                                      budget_usdt=data.get('budget_usdt'))
                    if data['action'] == 'CONFIRM':
                        sim.sync()
            else:
                exact_fields(data, ('scenario',))
                sim.simulate(data['scenario'])
            self._json(state_view(sim))
        except (ValueError, KeyError, TypeError) as exc:
            self._json({'error': str(exc) if isinstance(exc, ValueError) else '输入字段无效'}, 400)


def make_server(directory, port=0):
    server = HTTPServer(('127.0.0.1', port), LabHandler)
    try:
        server.simulation = Simulation(directory)
    except BaseException:
        server.server_close()
        raise
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8787)
    parser.add_argument('--run-id', default='dashboard')
    args = parser.parse_args()
    if not re.fullmatch(r'[a-z0-9-]{1,50}', args.run_id) or not 0 <= args.port <= 65535:
        parser.error('run-id 仅限小写字母、数字和短横线，端口须有效')
    root = Path(__file__).resolve().parents[2] / 'tmp' / 'two-leg-lab'
    directory = root / args.run_id
    if directory.resolve() != directory or root.resolve() != root:
        parser.error('离线工作目录禁止使用符号链接或重定向')
    with make_server(directory, args.port) as server:
        print(f'http://127.0.0.1:{server.server_port}/', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
