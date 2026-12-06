"""Serve the local Dashboard V2 and its opt-in simulation terminal."""

import argparse
from contextlib import nullcontext
import json
import logging
import os
import sqlite3
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
from socketserver import TCPServer
from threading import BoundedSemaphore
import time
from urllib.parse import parse_qs, urlsplit

from account_center import api as account_api
from account_center.runtime import args_for as account_args, from_args as account_runtime
from experiments.strategy_platform.contracts import ContractError, MAX_PAYLOAD_BYTES
from experiments.two_leg import api as terminal_api
from experiments.two_leg.model import PlanError
from experiments.two_leg.runtime import args_for as terminal_args, from_args as terminal_runtime
from monitoring import api as monitor_api
from monitoring.auth import Auth
from monitoring.contracts import Problem, fields, load
from monitoring.http_io import LocalHTTPServer, body_bytes
from monitoring.runtime import args_for as monitor_args, from_args as monitor_runtime

from .access import DashboardAccess, parse_https_origin
from . import operations_api
from .adapter import ReplayUnavailable, project_order_evidence, read_replay
from .demo_stream import ALERT_AFTER_MS, DISCONNECT_AT_MS, RECONNECT_AT_MS, rehearsal
from .fixtures import EXAMPLES, SCENARIOS, fixture_snapshot, package_report, sample_package
from .quote_snapshot import read_local_quote, settlement_ms
from .strategy_catalogue import strategy_catalogue
from .version import DASHBOARD_VERSION


_LOG = logging.getLogger(__name__)
DASHBOARD_ACCESS = "/api/dashboard/v1/"
PREVIEW_READS = {"/api/snapshot", "/api/demo-stream", "/api/sample-package", "/api/demo-fill-quote"}

STATIC = Path(__file__).resolve().with_name('static')
STATIC_PATH = re.compile(r'(?:[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)*\.(?:mjs|css)|venues/[a-z0-9]+\.png)')
MIME_TYPES = {'.mjs': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
              '.html': 'text/html; charset=utf-8', '.png': 'image/png'}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; form-action 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'")


class PreviewHandler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, _format, *_args):
        pass

    def _same_origin(self):
        port = self.server.server_port
        hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
        host, origins = self.headers.get_all('Host') or [], self.headers.get_all('Origin') or []
        if len(host) != 1 or host[0] not in hosts:
            return False
        allowed = ([], [f'http://{host[0]}'])
        monitor_origin = getattr(self.server, 'monitor_origin', None)
        if monitor_origin:
            allowed += ([monitor_origin],)
        return origins in allowed

    def _dashboard_session(self, target):
        access = self.server.dashboard_access
        action = target.path[len(DASHBOARD_ACCESS):]
        if target.query:
            raise Problem("会话接口只接受固定路径", 400)
        cookie = None
        if self.command == "GET" and action == "launch-identity" and access.mode == "local":
            result = getattr(self.server, 'windows_identity', None)
            if result is None:
                raise Problem("当前服务没有 Windows 工作台启动身份。", 404)
        elif self.command == "GET" and action == "session":
            result, cookie = access.status(self)
            if access.mode == "local" and result.get("role") == "owner" and self.server.operations is not None:
                result["agent_access"] = True
                result["workspace_startup"] = getattr(self.server.windows_startup, "profile", None) is not None
        elif self.command == "POST" and action in {"login", "logout", "confirm"}:
            body = load(body_bytes(self, maximum=4096).decode("utf-8"))
            if action == "login":
                result, cookie = access.login(self, fields(body, ("password",))["password"])
            elif action == "logout":
                fields(body)
                result, cookie = access.logout(self)
            else:
                path = fields(body, ("path",), ("revision", "intent"))["path"]
                if terminal_api.sensitive_path(path):
                    confirmation = terminal_api.issue_confirmation(self, self.server.trade_terminal, access, body)
                else:
                    fields(body, ("path",))
                    runtime = self.server.account_center
                    if runtime is None or not account_api.sensitive_path(path):
                        raise Problem("此路径没有需要确认的操作", 404)
                    identity = access.authorize(self, runtime.auth)
                    account_api.require_local_credential_input(access, path)
                    confirmation = access.issue_confirmation(identity, path)
                result = {"confirmation": confirmation}
        else:
            raise Problem("此路径不提供该操作", 404)
        self._json(200, result, headers=(("Set-Cookie", cookie),) if cookie else ())

    def _require_remote_view(self):
        access = self.server.dashboard_access
        if access.mode == "remote":
            identity = access.authorize(self, self.server.dashboard_auth)
            if identity.principal.role not in {"owner", "mobile"}:
                _LOG.warning('dashboard_view_permission_rejected')
                raise Problem("此身份不能浏览 Dashboard", 403)

    def _monitoring(self, target, *, principal=None):
        try:
            access = getattr(self.server, 'dashboard_access', None)
            self._json(200, monitor_api.dispatch(self, self.server.monitoring, target,
                                                 access=access, principal=principal))
        except Problem as error:
            self._json(error.status, {'error': str(error)})
        except sqlite3.Error:
            self._json(503, {'error': '监控存储暂不可用'})
        except (ValueError, UnicodeError):
            self._json(400, {'error': '请求格式无效'})

    def _account_center(self, target):
        try:
            result = account_api.dispatch(self, self.server.account_center, target,
                                          access=self.server.dashboard_access)
        except Problem as error:
            body = {'error': str(error)}
            if getattr(error, 'code', None):
                body['code'] = error.code
            self._json(error.status, body)
        except (ValueError, RecursionError):
            self._json(400, {'error': '账户中心请求格式无效'})
        except Exception:
            _LOG.warning('dashboard_account_request_failed')
            self._json(503, {'error': '账户中心暂不可用，请稍后重试'})
        else:
            self._json(200, result)

    def _trade_terminal(self, target):
        try:
            result = terminal_api.dispatch(self, self.server.trade_terminal, target,
                                           access=self.server.dashboard_access)
        except Problem as error:
            self._json(error.status, {'error': str(error)})
        except PlanError as error:
            self._json(422, {'error': str(error)})
        except (ValueError, TypeError, RecursionError):
            self._json(400, {'error': '交易终端请求格式无效'})
        except sqlite3.Error:
            _LOG.warning('dashboard_trade_terminal_storage_unavailable')
            self._json(503, {'error': '交易计划存储暂不可用'})
        else:
            self._json(200, result)

    def _reply(self, status, payload, mime='application/json; charset=utf-8', *, headers=()):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', CSP)
        if getattr(self.server, 'dashboard_access', None) is not None:
            self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _operations(self, target):
        try:
            result = operations_api.dispatch(self, target)
        except (Problem, ContractError) as error:
            self._json(getattr(error, 'status', 422), {'error': str(error)})
        except (UnicodeError, ValueError, RecursionError):
            self._json(400, {'error': '工作台请求内容无效。'})
        except (OSError, RuntimeError, sqlite3.Error):
            _LOG.warning('dashboard_operations_unavailable')
            self._json(503, {'error': '工作台暂不可用，请重新读取当前状态。'})
        else:
            self._json(200, result)

    def _json(self, status, body, *, headers=()):
        self._reply(status, json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8'), headers=headers)

    def _target(self):
        target = urlsplit(self.path)
        if target.scheme or target.netloc or target.fragment or not target.path.startswith('/'):
            raise ValueError('预览只接受本机相对路径')
        return target

    def _snapshot(self, query):
        params = parse_qs(query, keep_blank_values=True, max_num_fields=4)
        if params == {'mode': ['replay']}:
            try:
                snapshot = self.server.replay_loader()
            except ReplayUnavailable as error:
                self._json(503, {'error': str(error), 'mode': 'REPLAY', 'liveEnabled': False})
                return
        elif not params or (params.keys() == {'scenario'} and len(params['scenario']) == 1):
            scenario = params.get('scenario', ['unpaired'])[0]
            if scenario == 'error':
                self._json(503, {'error': '离线演示：快照暂不可用', 'mode': 'FIXTURE', 'liveEnabled': False})
                return
            if scenario not in SCENARIOS:
                raise ValueError('未识别的离线演示场景')
            snapshot = fixture_snapshot(scenario)
        else:
            raise ValueError('预览仅接受单个已知场景或本机回放')
        try:
            catalogue = strategy_catalogue()
        except (OSError, ValueError, KeyError, TypeError, SyntaxError, StopIteration):
            catalogue = None
        self._json(200, dict(snapshot, strategyCatalogue=catalogue,
                             orders=project_order_evidence(snapshot['orders'], snapshot['fills'])))

    def _sample(self, query):
        params = parse_qs(query, keep_blank_values=True, max_num_fields=2)
        if params.keys() != {'kind'} or len(params['kind']) != 1 or params['kind'][0] not in EXAMPLES:
            raise ValueError('仅提供三个固定的本机 SDK 示例包')
        self._reply(200, sample_package(params['kind'][0]))

    def _demo_stream(self, query):
        match = re.fullmatch(r'start=([0-9]{13})(&fault=disconnect)?', query)
        now_ms = time.time_ns() // 1_000_000
        if not match or not now_ms - 86_400_000 <= int(match[1]) <= now_ms + 2000:
            raise ValueError('需要有效的本机模拟会话时间')
        if not self.server.demo_connections.acquire(blocking=False):
            self._json(503, {'error': '本机模拟连接已满'})
            return
        start = int(match[1])
        fault = bool(match[2])
        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', CSP)
            self.end_headers()
            self.wfile.write(b'retry: 750\n\n')
            last_tick = last_alert = None
            while True:
                now_ms = time.time_ns() // 1_000_000
                elapsed = max(0, now_ms - start)
                if elapsed >= 86_400_000 or (fault and DISCONNECT_AT_MS <= elapsed < RECONNECT_AT_MS):
                    break
                alert, tick = rehearsal(start, now_ms=now_ms)
                if alert and alert != last_alert:
                    self.wfile.write(alert)
                    last_alert = alert
                if tick != last_tick:
                    self.wfile.write(tick)
                    last_tick = tick
                self.wfile.flush()
                next_tick = 1000 - elapsed % 1000
                delay = min(next_tick, ALERT_AFTER_MS - elapsed) if alert is None else next_tick
                if fault and elapsed < DISCONNECT_AT_MS:
                    delay = min(delay, DISCONNECT_AT_MS - elapsed)
                time.sleep(max(.001, delay / 1000))
        finally:
            self.server.demo_connections.release()

    def _asset(self, path):
        relative = 'index.html' if path == '/' else path[1:]
        if path != '/' and not STATIC_PATH.fullmatch(relative):
            self._json(404, {'error': '此预览无该路径'})
            return
        candidate = (STATIC / relative).resolve()
        if not candidate.is_relative_to(STATIC) or not candidate.is_file():
            self._json(404, {'error': '此预览无该路径'})
            return
        self._reply(200, candidate.read_bytes(), MIME_TYPES[candidate.suffix])

    def do_GET(self):
        try:
            target = self._target()
            self.server.dashboard_access.check(self, target)
            if target.path in PREVIEW_READS:
                self._require_remote_view()
            if target.path.startswith(DASHBOARD_ACCESS):
                self._dashboard_session(target)
            elif target.path.startswith(operations_api.PREFIX):
                self._operations(target)
            elif target.path.startswith(monitor_api.PREFIX):
                self._monitoring(target)
            elif target.path.startswith(account_api.PREFIX):
                self._account_center(target)
            elif target.path.startswith(terminal_api.PREFIX):
                self._trade_terminal(target)
            elif target.path == '/api/snapshot':
                self._snapshot(target.query)
            elif target.path == '/api/demo-stream':
                self._demo_stream(target.query)
            elif target.path == '/api/sample-package':
                self._sample(target.query)
            elif target.path == '/api/demo-fill-quote':
                quote = read_local_quote(self.server.quote_port, settlement_ms(target.query))
                if quote is None:
                    self._reply(204, b'')
                else:
                    self._json(200, quote)
            elif target.path == '/favicon.ico':
                self._reply(204, b'')
            else:
                self._asset(target.path)
        except Problem as error:
            self._json(error.status, {'error': str(error)})
        except ValueError as error:
            self._json(400, {'error': str(error)})
        except (ConnectionError, TimeoutError):
            pass

    def do_POST(self):
        try:
            target = self._target()
            self.server.dashboard_access.check(self, target)
            if target.path.startswith(DASHBOARD_ACCESS):
                self._dashboard_session(target)
                return
            if target.path.startswith(operations_api.PREFIX):
                self._operations(target)
                return
            if target.path.startswith(monitor_api.PREFIX):
                self._monitoring(target)
                return
            if target.path.startswith(account_api.PREFIX):
                self._account_center(target)
                return
            if target.path.startswith(terminal_api.PREFIX):
                self._trade_terminal(target)
                return
            if target.path != '/api/validate-package' or target.query:
                self._json(404, {'error': '此预览没有可写操作'})
                return
            sizes = self.headers.get_all('Content-Length') or []
            if (len(sizes) != 1 or not sizes[0].isascii() or not sizes[0].isdigit()
                    or len(sizes[0]) > 6 or self.headers.get('Transfer-Encoding')
                    or self.headers.get_content_type() != 'application/json'):
                raise ValueError('请提交有限大小的原始 JSON 策略包')
            size = int(sizes[0])
            if not 1 <= size <= MAX_PAYLOAD_BYTES:
                self._json(413, {'error': '策略包超出本机校验限制'})
                return
            raw = self.rfile.read(size)
            self._require_remote_view()
            self._json(200, package_report(raw))
        except Problem as error:
            self._json(error.status, {'error': str(error)})
        except (UnicodeError, RecursionError):
            self._json(400, {'error': '请求格式无效'})
        except ValueError as error:
            self._json(422, {'status': 'FAIL', 'error': str(error)})
        except (ConnectionError, TimeoutError):
            pass


class LoopbackPreviewServer(ThreadingHTTPServer):
    def server_bind(self):
        # The preview has a fixed numeric loopback address. Reverse DNS is
        # unnecessary and can delay startup before the server starts listening.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class LocalDashboardServer(LocalHTTPServer):
    # Cold browser tabs open several asset connections before Python can accept them.
    request_queue_size = 64


def _access_settings(mode, remote_origin, monitor_url):
    url = urlsplit(monitor_url) if monitor_url else None
    monitor_origin = parse_https_origin(f"https://{url.netloc}")[0] if url and url.scheme == "https" else None
    dashboard_origin = parse_https_origin(remote_origin)[0] if remote_origin is not None else None
    if monitor_origin and dashboard_origin and monitor_origin != dashboard_origin:
        raise ValueError("监控外部地址和 Dashboard 跨设备来源必须一致")
    origin = dashboard_origin or monitor_origin
    mode = mode or ("remote" if origin else "local")
    if mode == "local" and origin:
        raise ValueError("可信本机入口不能配置为跨设备转发")
    return mode, origin


def make_server(port=8798, *, replay_loader=read_replay, quote_port=None, monitoring=None, account_center=None,
                access_mode=None, remote_origin=None, password_hashes=None, trade_terminal=None, operations=None):
    mode, origin = _access_settings(access_mode, remote_origin, monitoring.base if monitoring else None)
    if trade_terminal is not None and mode != "local":
        raise ValueError("交易终端仅可启动在可信本机 Dashboard")
    if operations is not None and mode != "local":
        raise ValueError("策略与 Agent 工作台仅可启动在可信本机 Dashboard")
    server_type = LocalDashboardServer if any(
        component is not None for component in (monitoring, account_center, trade_terminal, operations)
    ) else LoopbackPreviewServer
    server = server_type(('127.0.0.1', port), PreviewHandler)
    try:
        server.dashboard_access = DashboardAccess(mode, server.server_port, remote_origin=origin,
                                                 password_hashes=password_hashes)
    except (TypeError, ValueError):
        server.server_close()
        raise
    authority = monitoring if monitoring is not None else account_center
    server.dashboard_auth = authority.auth if authority is not None else Auth(())
    server.replay_loader = replay_loader
    server.quote_port = quote_port
    server.demo_connections = BoundedSemaphore(8)
    server.monitoring = monitoring
    server.account_center = account_center
    server.trade_terminal = trade_terminal
    server.operations = operations
    if operations is not None:
        from .live_strategy_driver import UnavailableLiveDriver
        from .paired_driver import PairedStrategyDriver
        server.live_strategy_driver = UnavailableLiveDriver()
        server.paired_strategy_driver = PairedStrategyDriver(account_center,server.live_strategy_driver)
    server.windows_startup = None
    server.windows_menu = None
    return server


def account_strategy_choices():
    try:
        return [{"id": row["id"], "name": row["name"]} for row in strategy_catalogue()]
    except (OSError, ValueError, KeyError, TypeError, SyntaxError, StopIteration):
        return []


def argument_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=f'Alpha Execution Dashboard {DASHBOARD_VERSION}')
    parser.add_argument('--port', type=int, default=8798)
    parser.add_argument('--demo-quote-port', type=int)
    parser.add_argument('--dashboard-access', choices=('local', 'remote'))
    parser.add_argument('--dashboard-remote-origin', help='已批准 HTTPS 反向代理的来源')
    parser.add_argument('--operations-dir', type=Path, help='本机策略和 Agent 连接的独立持久目录')
    parser.add_argument('--windows-background', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--operations-m4-status-file', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--operations-m4-dashboard-url', help=argparse.SUPPRESS)
    monitor_args(parser)
    account_args(parser)
    terminal_args(parser)
    return parser


def main():
    parser = argument_parser()
    args = parser.parse_args()
    if not 0 <= args.port <= 65535 or (args.demo_quote_port is not None and not 1 <= args.demo_quote_port <= 65535):
        parser.error('端口无效')
    try:
        mode, origin = _access_settings(args.dashboard_access, args.dashboard_remote_origin, args.monitor_public_url)
    except ValueError as error:
        parser.error(str(error))
    if args.trade_terminal_mode and mode != "local":
        parser.error("交易终端仅可启动在可信本机 Dashboard")
    if args.windows_background:
        from .windows_startup import require_existing_stores
        try:
            require_existing_stores(args)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    password_hashes = {role: value for role in ("owner", "mobile")
                       if (value := os.getenv(f"DASHBOARD_{role.upper()}_PASSWORD_HASH"))} if mode == "remote" else None
    with (
        monitor_runtime(args) as monitoring,
        account_runtime(args, monitoring, account_strategy_choices) as account_center,
        terminal_runtime(args, monitoring, account_center) as trade_terminal,
        operations_api.runtime(args, mode) as operations,
        make_server(args.port, quote_port=args.demo_quote_port, monitoring=monitoring,
                    account_center=account_center, access_mode=mode, remote_origin=origin,
                    password_hashes=password_hashes, trade_terminal=trade_terminal, operations=operations) as server,
        trade_terminal.workers() if trade_terminal is not None else nullcontext(),
    ):
        if mode == 'local' and operations is not None:
            from .windows_startup import WindowsStartup
            server.windows_startup = WindowsStartup.for_server(server, args)
        manual = nullcontext()
        if os.name == 'nt' and getattr(server.windows_startup, 'profile', None) is not None:
            from .windows_manual import running_workbench
            manual = running_workbench(server)
        with manual, operations.live_strategies.workers(server) if operations is not None else nullcontext():
            print(f'http://127.0.0.1:{server.server_port}/', flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()


class ObserverHandler(PreviewHandler):
    """Serve private M4 observations and protected operator requests."""
    def do_GET(self):
        if not self._same_origin():
            self._json(403, {'error': '仅允许本机预览来源'})
            return
        try:
            target = self._target()
            if target.query:
                self._json(404, {'error': '无此观测路径'})
            elif target.path.startswith('/api/trade-history/'):
                from lib.workspace_trades import parse
                scope,cursor,group = parse(target.path.removeprefix('/api/trade-history/').split('/'))
                access = self.server.observer_access
                auth = self.headers.get_all('Authorization') or []
                if self.server.trade_reader is None or access is None:
                    self._json(404,{'error':'交易账本未接入。'})
                elif len(auth) != 1 or not auth[0].isascii() or not compare_digest(auth[0],'Bearer '+access):
                    self._json(401,{'error':'请从当前工作台的所有者入口打开。'})
                else:
                    try:
                        self._json(200,self.server.trade_reader(scope,cursor,group))
                    except (OSError, RuntimeError, ValueError, sqlite3.Error):
                        self._json(503,{'error':'交易账本暂时无法读取。'})
            elif match := re.fullmatch(r'/api/operator-receipts/([a-f0-9]{32})', target.path):
                reader = self.server.operator_receipt
                access = self.server.observer_access
                auth = self.headers.get_all('Authorization') or []
                if reader is None or access is None:
                    self._json(404, {'error': '无此观测路径'})
                elif len(auth) != 1 or not auth[0].isascii() or not compare_digest(auth[0], 'Bearer ' + access):
                    self._json(401, {'error': '请从当前工作台的所有者入口打开。'})
                else:
                    identifier = match[1]
                    try:
                        receipt = reader(identifier)
                    except (OSError, RuntimeError, ValueError, sqlite3.Error):
                        self._json(503, {'error': '原操作回执暂不可读'})
                    else:
                        self._json(200, {'id': identifier, 'state': 'RECORDED' if receipt else 'NOT_FOUND', 'receipt': receipt})
            elif target.path in ('/api/runtime', '/api/ledger', '/api/order-alerts'):
                access = self.server.observer_access
                auth = self.headers.get_all('Authorization') or []
                source = {'/api/runtime':self.server.observer_status, '/api/ledger':self.server.ledger_status,
                          '/api/order-alerts':self.server.alerts_status}[target.path]
                if source is None or (target.path != '/api/runtime' and access is None):
                    self._json(404, {'error': '无此观测路径'})
                elif access is not None and (len(auth)!=1 or not auth[0].isascii()
                                           or not compare_digest(auth[0],'Bearer '+access)):
                    self._json(401, {'error': '请从当前工作台的所有者入口打开。'})
                else:
                    self._json(200, source())
            elif target.path == '/':
                self._reply(200, (STATIC/'production.html').read_bytes(), MIME_TYPES['.html'])
            elif target.path in ('/production.css','/production.mjs','/styles.css','/console.css'):
                self._asset(target.path)
            elif target.path == '/favicon.ico':
                self._reply(204, b'')
            else:
                self._json(404, {'error': '无此观测路径'})
        except ValueError:
            self._json(400, {'error': '无效的本机观测请求'})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        control = self.server.operator_request
        try:
            target = self._target()
            if control is None or target.path!='/api/operator' or target.query:
                self._json(404, {'error': '观测服务无写入入口'})
                return
            if not self._same_origin() or self.headers.get_all('Origin'):
                self._json(403, {'status':'BLOCKED','reason':'LOCAL_OWNER_REQUIRED'})
                return
            access = self.server.observer_access
            auth = self.headers.get_all('Authorization') or []
            if access is None or len(auth)!=1 or not auth[0].isascii() or not compare_digest(auth[0],'Bearer '+access):
                self._json(401, {'status':'BLOCKED','reason':'LOCAL_OWNER_REQUIRED'})
                return
            size = self.headers.get_all('Content-Length') or []
            if (len(size)!=1 or not re.fullmatch('[1-9][0-9]{0,2}',size[0])
                    or self.headers.get_all('Transfer-Encoding') is not None
                    or self.headers.get_all('Content-Type')!=['application/json']):
                self._json(400,{'status':'BLOCKED','reason':'INVALID_REQUEST'})
                return
            reply,result = control(json.loads(self.rfile.read(int(size[0]))))
            self._json(reply,result)
        except (ValueError,TypeError):
            self._json(400,{'status':'BLOCKED','reason':'INVALID_REQUEST'})
        except (RuntimeError,OSError):
            self._json(503,{'status':'BLOCKED','reason':'PRODUCTION_OPERATOR_UNAVAILABLE'})


def make_observer_server(port, observer_status, *, access=None, ledger_status=None, alerts_status=None,
                         operator_request=None, operator_receipt=None, trade_reader=None):
    server = LoopbackPreviewServer(('127.0.0.1', port), ObserverHandler)
    server.observer_status = observer_status
    server.observer_access = access
    server.ledger_status = ledger_status
    server.trade_reader = trade_reader
    server.alerts_status = alerts_status
    server.operator_request = operator_request
    server.operator_receipt = operator_receipt
    return server
