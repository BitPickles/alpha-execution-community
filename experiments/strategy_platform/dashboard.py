"""Serve the separate strategy platform and prototype on Windows loopback."""
import argparse
from hmac import compare_digest
from http.cookies import CookieError, SimpleCookie
from http.server import ThreadingHTTPServer
from pathlib import Path
import re
from secrets import token_urlsafe
from threading import Lock
from urllib.parse import urlsplit

from experiments.two_leg.dashboard import LabHandler

from .contracts import MAX_PAYLOAD_BYTES, load_json
from .platform import Platform

STATIC = Path(__file__).with_name('static')
ASSETS = {'/': ('index.html', 'text/html'), '/prototype.js': ('prototype.js', 'application/javascript'),
          '/app.js': ('app.js', 'application/javascript'), '/styles.css': ('styles.css', 'text/css')}
AGENT_ACTIONS = frozenset({'IMPORT', 'IMPORT_TEXT', 'SUBMIT'})


class PlatformHandler(LabHandler):
    timeout = 10

    def _operator(self):
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get('Cookie', ''))
        except CookieError:
            return False
        token = jar.get(self.server.operator_cookie)
        return bool(token and token.value.isascii() and compare_digest(token.value, self.server.operator_token))

    def _authorize_operator(self, path):
        key = path.removeprefix('/operator/')
        with self.server.operator_bootstrap_lock:
            expected = self.server.operator_bootstrap
            allowed = bool(expected and key.isascii() and compare_digest(key, expected))
            if allowed:
                self.server.operator_bootstrap = None
        if not allowed:
            self._json({'error': '本机操作员入口不可用'}, 404)
            return
        self.send_response(303)
        self.send_header('Location', '/')
        self.send_header('Set-Cookie', f'{self.server.operator_cookie}={self.server.operator_token}; '
                         'Path=/; HttpOnly; SameSite=Strict')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        if not self._host_allowed():
            self._json({'error': '只允许本机来源'}, 403)
            return
        path = urlsplit(self.path).path
        if path.startswith('/operator/'):
            self._authorize_operator(path)
        elif path == '/api/state':
            self._json(dict(self.server.platform.view(), operator_authorized=self._operator()))
        elif path in ASSETS and (STATIC / ASSETS[path][0]).is_file():
            name, mime = ASSETS[path]
            self._reply(200, (STATIC / name).read_bytes(), mime)
        else:
            self._json({'error': '路径不存在'}, 404)

    def do_POST(self):
        if not self._host_allowed():
            self._json({'error': '只允许本机来源'}, 403)
            return
        if urlsplit(self.path).path != '/api/action':
            self._json({'error': '路径不存在'}, 404)
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'application/json' or not 0 < size <= MAX_PAYLOAD_BYTES:
                raise ValueError('只接受有限大小的 JSON 请求')
            command = load_json(self.rfile.read(size))
            if type(command) is not dict or type(command.get('action')) is not str:
                raise ValueError('缺少有效操作')
            authorized = self._operator()
            if not authorized and command['action'] not in AGENT_ACTIONS:
                self._json({'error': '该操作仅限已授权的本机操作员'}, 403)
                return
            result = self.server.platform.action(command)
            self._json(dict(self.server.platform.view(), result=result, operator_authorized=authorized))
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            self._json({'error': str(exc) if isinstance(exc, ValueError) else '请求字段无效'}, 400)


def make_server(directory, port=0):
    server = ThreadingHTTPServer(('127.0.0.1', port), PlatformHandler)
    try:
        server.platform = Platform(directory)
        server.operator_cookie = f'alpha_operator_{server.server_port}'
        server.operator_token = token_urlsafe(32)
        server.operator_bootstrap = token_urlsafe(32)
        server.operator_bootstrap_lock = Lock()
    except BaseException:
        server.server_close()
        raise
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8797)
    parser.add_argument('--run-id', default='preview')
    parser.add_argument('--print-operator-link', action='store_true',
                        help='print a one-use link for the trusted local operator session')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535 or not re.fullmatch(r'[a-z0-9-]{1,50}', args.run_id):
        parser.error('端口无效或 run-id 不符合限制')
    root = Path(__file__).resolve().parents[2] / 'tmp' / 'strategy-platform'
    directory = root / args.run_id
    if root.resolve() != root or directory.resolve() != directory:
        parser.error('本机平台目录禁止符号链接或重定向')
    with make_server(directory, args.port) as server:
        print(f'http://127.0.0.1:{server.server_port}/', flush=True)
        if args.print_operator_link:
            print(f'OPERATOR_URL=http://127.0.0.1:{server.server_port}/operator/{server.operator_bootstrap}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
