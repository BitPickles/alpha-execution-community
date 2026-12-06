"""Dashboard browser sessions and request checks for a loopback listener."""

import argparse
from collections import deque
from dataclasses import dataclass, field
from getpass import getpass
from hashlib import scrypt, sha256
from hmac import compare_digest
from ipaddress import ip_address
import logging
import re
from secrets import token_hex, token_urlsafe
import sys
from threading import BoundedSemaphore, Lock
from time import monotonic
from urllib.parse import urlsplit

from monitoring.auth import Principal
from monitoring.contracts import Problem


BROWSER_HEADER = "X-Dashboard-Request"
CSRF_HEADER = "X-Dashboard-CSRF"
CONFIRM_HEADER = "X-Dashboard-Confirm"
SESSION_SECONDS = 8 * 60 * 60
CONFIRM_SECONDS = 60
MAX_SESSIONS = 128
MAX_CONFIRMATIONS = 256
LOGIN_WINDOW_SECONDS = 60
MAX_LOGIN_ATTEMPTS = 8
MAX_PASSWORD_BYTES = 512
MIN_PASSWORD_CHARS = 12

_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"scrypt-v1\$([0-9a-f]{32})\$([0-9a-f]{64})")
_PRINCIPALS = {"owner": Principal("3D", "owner"), "mobile": Principal("mobile", "mobile")}
_PROXY_HEADERS = {"forwarded", "via", "x-real-ip", "cf-connecting-ip", "true-client-ip"}
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Identity:
    principal: Principal
    _binding: tuple[str, str] = field(repr=False)


@dataclass(frozen=True, repr=False)
class _Session:
    identity: Identity
    csrf: str
    expires_at: float


@dataclass(frozen=True, repr=False)
class _Confirmation:
    binding: tuple[str, str]
    path: str
    expires_at: float


def _denied(event, message, status=403):
    _LOG.warning(event)
    return Problem(message, status)


def _header(handler, name, *, event="dashboard_request_header_rejected"):
    values = handler.headers.get_all(name) or []
    if len(values) > 1:
        raise _denied(event, "Dashboard 请求头重复")
    return values[0] if values else None


def _password_bytes(password):
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_BYTES:
        return None
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return encoded if len(encoded) <= MAX_PASSWORD_BYTES else None


def _derive(password, salt):
    return scrypt(password, salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024 * 1024, dklen=32)


def password_hash(password):
    """Make a versioned password verifier for the optional remote browser login."""
    encoded = _password_bytes(password)
    if encoded is None or len(password) < MIN_PASSWORD_CHARS:
        raise ValueError("密码至少 12 个字符，最多 512 个 UTF-8 字节")
    salt = token_hex(16)
    digest = _derive(encoded, bytes.fromhex(salt)).hex()
    return f"scrypt-v1${salt}${digest}"


def _read_verifiers(password_hashes):
    if password_hashes is not None and not isinstance(password_hashes, dict):
        raise ValueError("Dashboard 远程密码验证器配置无效")
    verifiers = {}
    for role, value in (password_hashes or {}).items():
        match = _VERIFIER.fullmatch(value) if isinstance(value, str) else None
        if role not in _PRINCIPALS or match is None:
            raise ValueError("Dashboard 远程密码验证器配置无效")
        verifiers[role] = (bytes.fromhex(match[1]), bytes.fromhex(match[2]))
    if len(verifiers) == 2 and verifiers["owner"] == verifiers["mobile"]:
        raise ValueError("Dashboard 所有者和移动端应使用不同密码")
    return verifiers


def parse_https_origin(origin):
    """Normalize an HTTPS browser origin and its accepted Host values."""
    if not isinstance(origin, str) or any(char.isspace() or ord(char) < 32 for char in origin):
        raise ValueError("Dashboard 远程来源需要一个明确的 HTTPS 地址")
    parsed = urlsplit(origin)
    hostname, port = parsed.hostname, parsed.port
    if (parsed.scheme != "https" or not hostname or parsed.username is not None
            or parsed.path not in {"", "/"} or "?" in origin or "#" in origin
            or re.fullmatch(r"[a-z0-9.:-]+", hostname) is None or port == 0):
        raise ValueError("Dashboard 远程来源需要一个明确的 HTTPS 地址")
    hostname = f"[{hostname}]" if ":" in hostname else hostname
    host = f"{hostname}:{port}" if port not in {None, 443} else hostname
    hosts = {host, f"{host}:443"} if port in {None, 443} else {host}
    return f"https://{host}", hosts


class DashboardAccess:
    """Hold request policy, browser sessions and short-lived operation confirmations."""

    def __init__(self, mode, port, *, remote_origin=None, password_hashes=None, clock=monotonic):
        if mode not in {"local", "remote"}:
            raise ValueError("Dashboard 访问模式无效")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Dashboard 端口无效")
        if mode == "local" and (remote_origin is not None or password_hashes):
            raise ValueError("Dashboard 远程登录配置需要启用跨设备访问模式")
        self.mode = mode
        self.cookie_name = f"alpha_dashboard_{port}"
        self._clock = clock
        self._local_hosts = {}
        for host in ("127.0.0.1", "localhost"):
            origin = f"http://{host}:{port}" if port != 80 else f"http://{host}"
            self._local_hosts[f"{host}:{port}"] = origin
            if port == 80:
                self._local_hosts[host] = origin
        self._remote_origin, self._remote_hosts = (
            parse_https_origin(remote_origin) if remote_origin is not None else (None, set())
        )
        self._verifiers = _read_verifiers(password_hashes)
        self._lock = Lock()
        self._password_slots = BoundedSemaphore(2)
        self._attempts = deque()
        self._sessions: dict[str, _Session] = {}
        self._confirmations: dict[str, _Confirmation] = {}

    def _origins(self, handler):
        host = _header(handler, "Host")
        if host is None:
            return set()
        host = host.lower()
        if host in self._remote_hosts:
            return {self._remote_origin}
        if host in self._local_hosts:
            origins = {self._local_hosts[host]}
            if self._remote_origin is not None:
                # A configured HTTPS proxy can rewrite Host to the loopback listener.
                origins.add(self._remote_origin)
            return origins
        return set()

    def check(self, handler, target):
        """Reject unapproved connections, authorities, origins and browser contexts."""
        try:
            loopback = ip_address(handler.client_address[0]).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise _denied("dashboard_source_rejected", "Dashboard 仅接受本机监听连接")
        if self.mode == "local" and any(
            name.lower() in _PROXY_HEADERS or name.lower().startswith("x-forwarded-")
            for name in handler.headers.keys()
        ):
            raise _denied("dashboard_source_rejected", "Dashboard 可信本机模式拒绝代理请求")

        origins = self._origins(handler)
        origin = _header(handler, "Origin")
        if not origins or (origin is not None and origin not in origins):
            raise _denied("dashboard_source_rejected", "Dashboard 请求来源无效")

        path = target if isinstance(target, str) else target.path
        site = _header(handler, "Sec-Fetch-Site")
        mode = _header(handler, "Sec-Fetch-Mode")
        dest = _header(handler, "Sec-Fetch-Dest")
        if site not in {None, "same-origin", "none"}:
            is_document_entry = (
                site in {"same-site", "cross-site"} and handler.command == "GET"
                and path == "/" and mode == "navigate" and dest == "document"
            )
            if not is_document_entry:
                raise _denied("dashboard_source_rejected", "Dashboard 拒绝跨站请求")
        if path.startswith("/api/") and (mode not in {None, "cors", "same-origin"}
                                         or dest not in {None, "empty"}):
            raise _denied("dashboard_source_rejected", "Dashboard API 请求方式无效")

    def _require_origin(self, handler):
        origin = _header(handler, "Origin")
        if origin is None or origin not in self._origins(handler):
            raise _denied("dashboard_source_rejected", "Dashboard 写操作需要同源请求")

    def _browser_request(self, handler, method):
        if handler.command != method:
            raise _denied("dashboard_browser_request_rejected", "Dashboard 请求方式无效", 405)
        if handler.headers.get_all("Authorization"):
            raise _denied("dashboard_browser_request_rejected", "Dashboard 浏览器会话接口不接受服务凭据")
        if _header(handler, BROWSER_HEADER) != "browser":
            raise _denied("dashboard_browser_request_rejected", "Dashboard 浏览器请求标记无效")

    def _session_key(self, handler):
        values = handler.headers.get_all("Cookie") or []
        if sum(len(value) for value in values) > 16384:
            raise _denied("dashboard_cookie_rejected", "Dashboard 会话 Cookie 无效")
        matches = []
        for value in values:
            for part in value.split(";"):
                name, sep, token = part.strip().partition("=")
                if name == self.cookie_name:
                    matches.append(token if sep else "")
        if len(matches) > 1 or (matches and not _TOKEN.fullmatch(matches[0])):
            raise _denied("dashboard_cookie_rejected", "Dashboard 会话 Cookie 无效")
        return matches[0] if matches else None

    def _session(self, handler):
        key = self._session_key(handler)
        if key is None:
            return None
        with self._lock:
            session = self._sessions.get(key)
            if session is not None and session.expires_at <= self._clock():
                del self._sessions[key]
                return None
            return session

    def _cookie(self, key, max_age):
        secure = "; Secure" if self._remote_origin else ""
        return f"{self.cookie_name}={key}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

    @staticmethod
    def _prune(entries, now, capacity):
        for key, entry in list(entries.items()):
            if entry.expires_at <= now:
                del entries[key]
        if len(entries) >= capacity:
            del entries[next(iter(entries))]

    def _new_session(self, role, previous=None):
        key = token_urlsafe(32)
        identity = Identity(_PRINCIPALS[role], ("session", key))
        now = self._clock()
        session = _Session(identity, token_urlsafe(32), now + SESSION_SECONDS)
        with self._lock:
            if previous is not None:
                self._sessions.pop(previous, None)
            self._prune(self._sessions, now, MAX_SESSIONS)
            self._sessions[key] = session
        return session, self._cookie(key, SESSION_SECONDS)

    def _status(self, session):
        return {
            "mode": self.mode,
            "authenticated": session is not None,
            "role": session.identity.principal.role if session else None,
            "csrf": session.csrf if session else None,
            "login_available": bool(self._verifiers),
        }

    def status(self, handler):
        self._browser_request(handler, "GET")
        session, cookie = self._session(handler), None
        if session is None and self.mode == "local":
            session, cookie = self._new_session("owner")
        return self._status(session), cookie

    def login(self, handler, password):
        self._browser_request(handler, "POST")
        self._require_origin(handler)
        if self.mode != "remote" or not self._verifiers:
            raise _denied("dashboard_login_unavailable", "Dashboard 密码登录未启用")
        encoded = _password_bytes(password)
        if not self._password_slots.acquire(blocking=False):
            raise _denied("dashboard_login_throttled", "Dashboard 登录请求过多，请稍后再试", 429)
        try:
            with self._lock:
                now = self._clock()
                while self._attempts and self._attempts[0] <= now - LOGIN_WINDOW_SECONDS:
                    self._attempts.popleft()
                if len(self._attempts) >= MAX_LOGIN_ATTEMPTS:
                    raise _denied("dashboard_login_throttled", "Dashboard 登录请求过多，请稍后再试", 429)
                self._attempts.append(now)
            roles = [] if encoded is None else [
                role for role, (salt, digest) in self._verifiers.items()
                if compare_digest(_derive(encoded, salt), digest)
            ]
            if len(roles) != 1:
                raise _denied("dashboard_login_rejected", "Dashboard 密码无效", 401)
        finally:
            self._password_slots.release()

        session, cookie = self._new_session(roles[0], self._session_key(handler))
        return self._status(session), cookie

    def _require_session_write(self, handler, session):
        self._require_origin(handler)
        csrf = _header(handler, CSRF_HEADER, event="dashboard_csrf_rejected")
        if not csrf or not _TOKEN.fullmatch(csrf) or not compare_digest(csrf, session.csrf):
            raise _denied("dashboard_csrf_rejected", "Dashboard 会话校验失败，请刷新页面")

    def logout(self, handler):
        self._browser_request(handler, "POST")
        session = self._session(handler)
        if session is None:
            raise Problem("Dashboard 会话已失效", 401)
        self._require_session_write(handler, session)
        with self._lock:
            self._sessions.pop(session.identity._binding[1], None)
        return self._status(None), self._cookie("", 0)

    def authorize(self, handler, auth):
        if handler.headers.get_all("Authorization"):
            if auth is None:
                raise _denied("dashboard_service_auth_rejected", "Dashboard 服务认证未配置", 401)
            try:
                principal = auth.authenticate(handler.headers)
            except Problem:
                _LOG.warning("dashboard_service_auth_rejected")
                raise
            token = handler.headers.get("Authorization")[7:]
            return Identity(principal, ("bearer", sha256(token.encode("ascii")).hexdigest()))
        session = self._session(handler)
        if session is None:
            raise Problem("Dashboard 会话已失效", 401)
        if handler.command not in {"GET", "HEAD"}:
            self._require_session_write(handler, session)
        return session.identity

    def issue_confirmation(self, identity, path):
        if identity.principal.role != "owner":
            raise _denied("dashboard_sensitive_confirmation_rejected", "此操作需要 Dashboard 所有者权限")
        token = token_urlsafe(32)
        now = self._clock()
        with self._lock:
            self._prune(self._confirmations, now, MAX_CONFIRMATIONS)
            self._confirmations[token] = _Confirmation(identity._binding, path, now + CONFIRM_SECONDS)
        return token

    def require_confirmation(self, handler, identity, path):
        event = "dashboard_sensitive_confirmation_rejected"
        token = _header(handler, CONFIRM_HEADER, event=event)
        if identity.principal.role == "owner" and token and _TOKEN.fullmatch(token):
            with self._lock:
                entry = self._confirmations.get(token)
                if entry is not None:
                    if entry.expires_at <= self._clock():
                        del self._confirmations[token]
                    elif entry.binding == identity._binding and entry.path == path:
                        del self._confirmations[token]
                        return
        raise _denied(event, "请重新确认此 Dashboard 敏感操作")


def main(argv=None):
    parser = argparse.ArgumentParser(description="生成 Dashboard 跨设备登录密码验证器")
    parser.add_argument("command", choices=["password-hash"])
    parser.parse_args(argv)
    if not sys.stdin.isatty():
        parser.error("请在交互式终端运行，密码输入不会显示")
    password = getpass("Dashboard 密码：")
    confirmation = getpass("再次输入密码：")
    if password != confirmation:
        parser.error("两次输入的密码不一致")
    try:
        verifier = password_hash(password)
    except ValueError as error:
        parser.error(str(error))
    print(verifier)


if __name__ == "__main__":
    main()
