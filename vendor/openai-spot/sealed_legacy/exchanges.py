from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import platform
import re
import secrets as stdlib_secrets
import socket
import ssl
import subprocess
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .core import Book, Level, dec


class ExchangeError(RuntimeError):
    pass


class ExchangeHTTPError(ExchangeError):
    """A non-retryable HTTP response with only safe structured details."""

    def __init__(self, status: int, *, label: str | None = None, context: str | None = None, code: str | None = None) -> None:
        self.status = int(status)
        self.label = label
        self.code = code
        suffix = f" (label={label})" if label else ""
        if code:
            suffix += f" (code={code})"
        self.context = context
        location = f" [{context}]" if context else ""
        super().__init__(f"HTTP {self.status} from exchange{suffix}{location}")


class ExchangeTransportError(ExchangeError):
    """A request failed before a usable exchange response was received."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)


class ExchangeMarketDataError(ExchangeError):
    """A public market-data snapshot is unusable but safe to fetch again."""


# Bitget documents these as "try again" failures. They are safe to repeat only
# on reads made before any order exists. 40018 is "Invalid IP" and stays fatal.
_RETRYABLE_READ_BUSINESS_CODES = frozenset({"40008", "40010", "40015"})


def is_transient_read_rejection(error: ExchangeHTTPError) -> bool:
    """Gateway and documented retryable read failures may be retried by read callers.

    Authentication, IP-whitelist (40018), parameter, and other business codes
    stay fatal. This helper must never be used to retry an order submission.
    """

    if error.label:
        return False
    if error.code in _RETRYABLE_READ_BUSINESS_CODES:
        return True
    return error.status in {400, 409} and error.code is None


def _retryable_transport_error(error: BaseException) -> bool:
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        return False
    if isinstance(reason, socket.gaierror):
        return reason.errno == socket.EAI_AGAIN
    text = str(reason).lower()
    if "certificate_verify_failed" in text or "hostname mismatch" in text:
        return False
    return True


_CURL_PATH = "/usr/bin/curl"
_CURL_RETRYABLE_EXIT_CODES = frozenset({6, 7, 28, 35, 52, 55, 56})
_MAX_HTTP_ERROR_BODY_BYTES = 64 * 1024
_GATE_ORDER_URL = "https://api.gateio.ws/api/v4/spot/orders"
_GATE_ORDER_LABELS = frozenset({
    "FOK_NOT_FILL", "FORBIDDEN", "IP_FORBIDDEN", "INVALID_KEY", "INVALID_SIGNATURE",
    "INVALID_CREDENTIALS", "READ_ONLY", "MISSING_REQUIRED_HEADER", "REQUEST_EXPIRED",
    "ACCOUNT_LOCKED", "INVALID_PARAM_VALUE", "INVALID_ARGUMENT", "INVALID_PRECISION",
    "INVALID_CLIENT_ORDER_ID", "INVALID_CURRENCY_PAIR", "INVALID_CURRENCY",
    "BALANCE_NOT_ENOUGH", "AMOUNT_TOO_LITTLE", "AMOUNT_TOO_MUCH", "QUANTITY_NOT_ENOUGH",
    "ORDER_BOOK_NOT_FOUND", "ORDER_EXISTS", "DUPLICATE_REQUEST", "TRADE_RESTRICTED",
    "FAILED_RETRIEVE_ASSETS", "TOO_MANY_REQUESTS", "SERVER_TIMEOUT", "SERVER_ERROR",
})
_GATE_AMBIGUOUS_STATUS = frozenset({408, 425, 429})
_GATE_AMBIGUOUS_LABELS = frozenset({"ORDER_EXISTS", "DUPLICATE_REQUEST", "SERVER_TIMEOUT"})


@dataclass(frozen=True, repr=False)
class GateOrderReply:
    outcome: str
    curl_exit: int | None
    http_status: int | None
    label: str | None = None
    trace_id: str | None = None
    payload: Any = None

    def evidence(self) -> dict:
        return dict(outcome=self.outcome, curl_exit=self.curl_exit, http_status=self.http_status,
                    exchange_label=self.label, trace_id=self.trace_id)


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate exchange JSON field")
        result[key] = value
    return result


def _gate_order_reply(stdout: bytes, marker: bytes, curl_exit: int | None, *, failure=None,
                      redact=()) -> GateOrderReply:
    body, found, suffix = stdout.rpartition(marker)
    status_bytes, separator, trace = suffix.partition(b":")
    status = None
    if found and separator and len(status_bytes) == 3 and status_bytes.isdigit():
        candidate = int(status_bytes)
        status = candidate if 100 <= candidate <= 599 else None
    trace_id = None
    if (status is not None and re.fullmatch(rb"[A-Za-z0-9][A-Za-z0-9_-]{7,95}", trace)
            and not any(value and value in trace for value in redact)):
        trace_id = trace.decode("ascii")
    payload = None
    parsed = False
    if status is not None and (200 <= status < 300 or len(body) <= _MAX_HTTP_ERROR_BODY_BYTES):
        try:
            payload = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_json_object)
            parsed = True
        except (ValueError, RecursionError):
            pass
    label = None
    if status is not None and status >= 400 and isinstance(payload, dict):
        candidate = payload.get("label")
        if isinstance(candidate, str) and candidate in _GATE_ORDER_LABELS:
            label = candidate
    if failure or curl_exit != 0:
        return GateOrderReply(failure or "network", curl_exit, status, label, trace_id)
    if status is None:
        return GateOrderReply("missing_status", curl_exit, status)
    if 200 <= status < 300:
        return GateOrderReply("success" if parsed else "invalid_json", curl_exit, status,
                              trace_id=trace_id, payload=payload)
    # An ID on a purported error response makes its meaning ambiguous.
    rejected = (400 <= status < 500 and status not in _GATE_AMBIGUOUS_STATUS
                and label and label not in _GATE_AMBIGUOUS_LABELS
                and not {"id", "order_id", "orderId"}.intersection(payload))
    if label == "FOK_NOT_FILL" and (set(payload) - {"label", "message"}
                                    or not isinstance(payload.get("message", ""), str)):
        rejected = False
    return GateOrderReply("rejected" if rejected else "http_error", curl_exit, status, label, trace_id)


def _structured_http_error(status: int, body: bytes) -> ExchangeHTTPError:
    """Keep a Gate-style error label without exposing arbitrary response text."""

    label: str | None = None
    code: str | None = None
    if 400 <= status < 500 and len(body) <= _MAX_HTTP_ERROR_BODY_BYTES:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("label"), str):
            candidate = payload["label"].strip()
            if (
                0 < len(candidate) <= 64
                and all(char.isascii() and (char.isalnum() or char in "_.:-") for char in candidate)
            ):
                label = candidate
        if isinstance(payload, dict):
            candidate = str(payload.get("code", ""))
            if 0 < len(candidate) <= 16 and candidate.isascii() and candidate.isdigit():
                code = candidate
    return ExchangeHTTPError(status, label=label, code=code)


def _macos_securetransport_curl_available() -> bool:
    return (
        platform.system().lower() == "darwin"
        and os.path.isfile(_CURL_PATH)
        and os.access(_CURL_PATH, os.X_OK)
    )


def _reject_control_characters(value: str, field: str) -> None:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ExchangeError(f"{field} contains a forbidden control character")


def _curl_config_quote(value: str, field: str) -> str:
    _reject_control_characters(value, field)
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _validated_https_url(url: str) -> None:
    _reject_control_characters(url, "URL")
    parsed = urlsplit(url)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ExchangeError("Exchange URL must be HTTPS without userinfo or fragment")


def _exchange_timestamp_ms(value: Any, field: str) -> int:
    """Parse a documented millisecond epoch without accepting unit mistakes."""

    if isinstance(value, bool):
        raise ExchangeError(f"{field} timestamp is malformed")
    text = str(value).strip()
    if not text.isdigit():
        raise ExchangeError(f"{field} timestamp is malformed")
    timestamp = int(text)
    # 1e12 is 2001-09-09; 1e13 is 2286-11-20. Values outside this
    # interval are not plausible modern millisecond epochs and commonly
    # indicate seconds/microseconds unit mistakes.
    if timestamp < 1_000_000_000_000 or timestamp >= 10_000_000_000_000:
        raise ExchangeError(f"{field} timestamp is outside the millisecond epoch range")
    return timestamp


def _curl_json_once(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
    runner=None,
    gate_order: bool = False,
) -> Any:
    """Perform exactly one macOS SecureTransport request.

    Authentication headers and request bytes are passed only through an
    anonymous stdin pipe. They never appear in argv, environment variables,
    temporary files, stderr, or raised error messages.
    """

    request_method = str(method).upper()
    _reject_control_characters(request_method, "HTTP method")
    if not request_method.isalpha():
        raise ExchangeError("HTTP method is invalid")
    _validated_https_url(url)
    if gate_order and (request_method != "POST" or url != _GATE_ORDER_URL or body is None):
        raise ExchangeError("Gate order receipt requires the exact submit route")
    timeout_seconds = max(1.0, float(timeout))
    connect_timeout = min(3.0, timeout_seconds)
    sentinel = f"__OPENAI_ARB_HTTP_{stdlib_secrets.token_hex(16)}__"
    lines = [
        "silent",
        "http1.1",
        "globoff",
        "path-as-is",
        "disallow-username-in-url",
        f"proto = {_curl_config_quote('=https', 'protocol')}",
        f"proto-redir = {_curl_config_quote('=https', 'redirect protocol')}",
        f"noproxy = {_curl_config_quote('*', 'no-proxy rule')}",
        f"request = {_curl_config_quote(request_method, 'HTTP method')}",
        f"url = {_curl_config_quote(url, 'URL')}",
        f"connect-timeout = {_curl_config_quote(format(connect_timeout, 'g'), 'connect timeout')}",
        f"max-time = {_curl_config_quote(format(timeout_seconds, 'g'), 'request timeout')}",
    ]
    for name, raw_value in headers.items():
        header_name = str(name)
        header_value = str(raw_value)
        _reject_control_characters(header_name, "HTTP header name")
        _reject_control_characters(header_value, "HTTP header value")
        if not header_name or ":" in header_name:
            raise ExchangeError("HTTP header name is invalid")
        lines.append(
            f"header = {_curl_config_quote(f'{header_name}: {header_value}', 'HTTP header')}"
        )
    if body is not None:
        try:
            body_text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExchangeError("HTTP JSON body must be UTF-8") from exc
        # data-raw preserves the JSON bytes without data-binary's special
        # ``@filename`` interpretation.  Compact object payloads do not need
        # curl's form-style newline processing.
        lines.append(f"data-raw = {_curl_config_quote(body_text, 'HTTP body')}")
    write_out = sentinel + "%{http_code}"
    redact = ()
    if gate_order:
        write_out += ":%header{x-gate-trace-id}"
        redact = tuple(value.encode("utf-8") for name, value in headers.items() if name.lower() in ("key", "sign"))
    lines.append(f"write-out = {_curl_config_quote(write_out, 'write-out marker')}")
    config_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    argv = [_CURL_PATH, "--disable", "--config", "-"]
    isolated_env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LC_ALL": "C",
        "CURL_SSL_BACKEND": "secure-transport",
    }
    invoke = runner or subprocess.run
    try:
        completed = invoke(
            argv,
            input=config_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout_seconds + 3,
            check=False,
            shell=False,
            env=isolated_env,
        )
    except subprocess.TimeoutExpired as exc:
        if gate_order:
            return _gate_order_reply(exc.stdout or b"", sentinel.encode("ascii"), None,
                                     failure="process_timeout", redact=redact)
        raise ExchangeTransportError(
            "Exchange HTTPS transport timed out",
            retryable=True,
        ) from exc
    except OSError as exc:
        # Once curl was selected, never fall back and risk resending a POST.
        if gate_order:
            return GateOrderReply("process_start_failed", None, None)
        raise ExchangeTransportError(
            "Exchange HTTPS transport could not start",
            retryable=False,
        ) from exc
    return_code = int(getattr(completed, "returncode", -1))
    if gate_order:
        return _gate_order_reply(bytes(completed.stdout or b""), sentinel.encode("ascii"), return_code, redact=redact)
    if return_code != 0:
        raise ExchangeTransportError(
            "Exchange HTTPS transport failed",
            retryable=return_code in _CURL_RETRYABLE_EXIT_CODES,
        )
    stdout = bytes(getattr(completed, "stdout", b"") or b"")
    marker = sentinel.encode("ascii")
    body_bytes, found, status_bytes = stdout.rpartition(marker)
    if not found or len(status_bytes) != 3 or not status_bytes.isdigit():
        raise ExchangeError("Exchange HTTPS response status is missing")
    status = int(status_bytes)
    if status < 200 or status >= 300:
        if status in {408, 425, 429, 500, 502, 503, 504}:
            raise ExchangeTransportError(
                f"Temporary HTTP {status} from exchange",
                retryable=True,
            )
        raise _structured_http_error(status, body_bytes)
    try:
        decoded = body_bytes.decode("utf-8")
        return json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ExchangeError("Exchange returned malformed JSON") from None


class _NoRedirectHandler(HTTPRedirectHandler):
    """Turn every redirect response into an HTTPError without a second request."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


def _urllib_open_no_redirect(request: Request, *, timeout: float):
    return build_opener(_NoRedirectHandler()).open(request, timeout=timeout)


def _urllib_json_once(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> Any:
    request_method = str(method).upper()
    _reject_control_characters(request_method, "HTTP method")
    if not request_method.isalpha():
        raise ExchangeError("HTTP method is invalid")
    _validated_https_url(url)
    for name, raw_value in headers.items():
        header_name = str(name)
        header_value = str(raw_value)
        _reject_control_characters(header_name, "HTTP header name")
        _reject_control_characters(header_value, "HTTP header value")
        if not header_name or ":" in header_name:
            raise ExchangeError("HTTP header name is invalid")
    try:
        request = Request(url, data=body, method=request_method, headers=headers)
        with _urllib_open_no_redirect(request, timeout=timeout) as response:
            raw = response.read()
    except HTTPError as exc:
        if exc.code in {408, 425, 429, 500, 502, 503, 504}:
            raise ExchangeTransportError(
                f"Temporary HTTP {exc.code} from exchange",
                retryable=True,
            ) from exc
        try:
            error_body = exc.read(_MAX_HTTP_ERROR_BODY_BYTES + 1)
        except (OSError, ValueError):
            error_body = b""
        raise _structured_http_error(int(exc.code), error_body) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ExchangeTransportError(
            f"Request failed for {url}: {exc}",
            retryable=_retryable_transport_error(exc),
        ) from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ExchangeError("Exchange returned malformed JSON") from None


def _json_bytes(payload: dict[str, Any] | None) -> bytes | None:
    if payload is None:
        return None
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _string_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    if value in (None, ""):
        return []
    return [item.strip() for item in str(value).split(",") if item.strip()]


def _strict_bool(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    text = str(value).strip().lower()
    if text in {"true", "1"}:
        return True
    if text in {"false", "0"}:
        return False
    raise ExchangeError(f"{field} must be an explicit boolean")


def http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    body_bytes: bytes | None = None,
    timeout: float = 10,
    retries: int = 2,
) -> Any:
    if payload is not None and body_bytes is not None:
        raise ValueError("Provide payload or body_bytes, not both")
    body = body_bytes if body_bytes is not None else _json_bytes(payload)
    merged_headers = {
        "Accept": "application/json",
        "User-Agent": "openai-preipo-inventory-arb/0.1",
        **(headers or {}),
    }
    if body is not None:
        merged_headers.setdefault("Content-Type", "application/json")
    request_method = str(method).upper()
    total_attempts = max(1, int(retries) + 1) if request_method == "GET" else 1
    last_error: ExchangeTransportError | None = None
    use_curl = _macos_securetransport_curl_available()
    for attempt in range(total_attempts):
        try:
            if use_curl:
                return _curl_json_once(
                    request_method,
                    url,
                    headers=merged_headers,
                    body=body,
                    timeout=timeout,
                )
            return _urllib_json_once(
                request_method,
                url,
                headers=merged_headers,
                body=body,
                timeout=timeout,
            )
        except ExchangeHTTPError as exc:
            # Only fixed route names are logged: never query strings, headers,
            # request/response bodies, or dynamic order IDs.
            parsed = urlsplit(url)
            venue = {"api.bitget.com": "bitget", "api.gateio.ws": "gate"}.get(
                parsed.hostname, "exchange"
            )
            known_routes = {
                "/api/v3/account/assets", "/api/v3/account/info",
                "/api/v3/account/settings", "/api/v3/account/fee-rate",
                "/api/v2/spot/account/assets", "/api/v2/spot/market/orderbook",
                "/api/v2/spot/public/symbols", "/api/v2/spot/public/coins",
                "/api/v4/spot/accounts", "/api/v4/spot/order_book",
                "/api/v4/spot/fee",
            }
            route = parsed.path if parsed.path in known_routes else "other-route"
            verb = request_method if request_method in {"GET", "POST", "DELETE", "PUT"} else "OTHER"
            raise ExchangeHTTPError(
                exc.status, label=exc.label, code=exc.code, context=f"{venue} {verb} {route}"
            ) from exc
        except ExchangeTransportError as exc:
            last_error = exc
            if not exc.retryable or attempt + 1 >= total_attempts:
                raise
            if attempt + 1 < total_attempts:
                time.sleep(0.2 * (2**attempt))
    assert last_error is not None
    raise last_error


def _order_lookup_timeout(client_timeout: float, timeout: float | None) -> float:
    """Bound a status GET. The historical cap is 2s; callers may ask for less."""

    cap = 2.0 if timeout is None else float(timeout)
    return min(float(client_timeout), cap)


@dataclass(frozen=True)
class SymbolRules:
    venue: str
    symbol: str
    base_coin: str
    quote_coin: str
    price_decimals: int
    quantity_decimals: int
    min_quote: Decimal
    maker_fee_bps: Decimal
    taker_fee_bps: Decimal
    tradable: bool
    deposit_enabled: bool | None
    withdraw_enabled: bool | None
    fee_note: str


class BitgetClient:
    venue = "bitget"
    host = "https://api.bitget.com"

    def __init__(
        self,
        symbol: str = "PREOPAIUSDT",
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        passphrase: str | None = None,
        account_mode: str = "classic",
        timeout: float = 10,
    ) -> None:
        self.symbol = symbol
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        normalized_mode = str(account_mode).strip().lower()
        if normalized_mode not in {"classic", "uta"}:
            raise ValueError("Bitget account_mode must be classic or uta")
        self.account_mode = normalized_mode
        self.timeout = timeout

    def book(self, limit: int = 150) -> Book:
        query = urlencode({"symbol": self.symbol, "type": "step0", "limit": str(limit)})
        received = int(time.time() * 1000)
        response = http_json(
            "GET",
            f"{self.host}/api/v2/spot/market/orderbook?{query}",
            timeout=min(self.timeout, 4.0),
            retries=0,
        )
        if response.get("code") != "00000":
            raise ExchangeError(f"Bitget book error: {response}")
        data = response["data"]
        raw_exchange_ts = data.get("ts")
        if raw_exchange_ts in (None, ""):
            raw_exchange_ts = response.get("requestTime")
        if raw_exchange_ts in (None, ""):
            raise ExchangeError("Bitget order book has no exchange timestamp")
        exchange_ts = _exchange_timestamp_ms(
            raw_exchange_ts,
            "Bitget order book",
        )
        bids = tuple(Level.from_pair(row) for row in data.get("bids", []))
        asks = tuple(Level.from_pair(row) for row in data.get("asks", []))
        fingerprint = _book_fingerprint(bids, asks, exchange_ts)
        return Book(self.venue, self.symbol, bids, asks, exchange_ts, received, fingerprint)

    def rules(self) -> SymbolRules:
        symbol_response = http_json(
            "GET",
            f"{self.host}/api/v2/spot/public/symbols?{urlencode({'symbol': self.symbol})}",
            timeout=self.timeout,
        )
        if symbol_response.get("code") != "00000" or not symbol_response.get("data"):
            raise ExchangeError(f"Bitget symbol error: {symbol_response}")
        row = symbol_response["data"][0]
        coin = row["baseCoin"]
        coin_response = http_json(
            "GET",
            f"{self.host}/api/v2/spot/public/coins?{urlencode({'coin': coin})}",
            timeout=self.timeout,
        )
        chains = (coin_response.get("data") or [{}])[0].get("chains") or []
        deposit = any(str(chain.get("rechargeable")).lower() == "true" for chain in chains)
        withdraw = any(str(chain.get("withdrawable")).lower() == "true" for chain in chains)
        return SymbolRules(
            venue=self.venue,
            symbol=self.symbol,
            base_coin=row["baseCoin"],
            quote_coin=row["quoteCoin"],
            price_decimals=int(row["pricePrecision"]),
            quantity_decimals=int(row["quantityPrecision"]),
            min_quote=dec(row["minTradeUSDT"]),
            maker_fee_bps=dec(row["makerFeeRate"]) * Decimal("10000"),
            taker_fee_bps=dec(row["takerFeeRate"]) * Decimal("10000"),
            tradable=row.get("status") == "online",
            deposit_enabled=deposit,
            withdraw_enabled=withdraw,
            fee_note="Public symbol fee; the account-specific rate can override it.",
        )

    @staticmethod
    def signature(secret: str, timestamp_ms: str, method: str, path: str, query: str, body: str) -> str:
        suffix = f"?{query}" if query else ""
        message = f"{timestamp_ms}{method.upper()}{path}{suffix}{body}"
        digest = hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    def _private(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        if not self.api_key or not self.api_secret or not self.passphrase:
            raise ExchangeError("Bitget credentials are missing")
        # Bitget UTA requires private GET parameters to be signed in ascending
        # key order. Sorting is also accepted by the classic v2 endpoints.
        query_string = urlencode(sorted((query or {}).items()))
        body = _json_bytes(payload)
        body_text = body.decode("utf-8") if body else ""
        timestamp = str(int(time.time() * 1000))
        headers = {
            "ACCESS-KEY": self.api_key,
            "ACCESS-PASSPHRASE": self.passphrase,
            "ACCESS-TIMESTAMP": timestamp,
            "ACCESS-SIGN": self.signature(self.api_secret, timestamp, method, path, query_string, body_text),
            "Content-Type": "application/json",
            "locale": "en-US",
        }
        url = f"{self.host}{path}" + (f"?{query_string}" if query_string else "")
        response = http_json(
            method,
            url,
            headers=headers,
            body_bytes=body,
            timeout=self.timeout if timeout is None else timeout,
            retries=0,
        )
        if response.get("code") != "00000":
            raise ExchangeError(f"Bitget private API error: {response}")
        return response["data"]

    def place_limit(self, *, side: str, quantity: Decimal, price: Decimal, force: str, client_id: str) -> dict[str, Any]:
        if self.account_mode == "uta":
            payload = {
                "category": "SPOT",
                "symbol": self.symbol,
                "side": side,
                "orderType": "limit",
                "qty": format(quantity, "f"),
                "price": format(price, "f"),
                "timeInForce": force,
                "clientOid": client_id,
            }
            return self._private("POST", "/api/v3/trade/place-order", payload=payload)
        payload = {
            "symbol": self.symbol,
            "side": side,
            "orderType": "limit",
            "force": force,
            "price": format(price, "f"),
            "size": format(quantity, "f"),
            "clientOid": client_id,
        }
        return self._private("POST", "/api/v2/spot/trade/place-order", payload=payload)

    def order(self, order_id: str, timeout: float | None = None) -> Any:
        lookup = _order_lookup_timeout(self.timeout, timeout)
        if self.account_mode == "uta":
            return self._private(
                "GET",
                "/api/v3/trade/order-info",
                query={"orderId": order_id},
                timeout=lookup,
            )
        return self._private(
            "GET",
            "/api/v2/spot/trade/orderInfo",
            query={"orderId": order_id},
            timeout=lookup,
        )

    def find_order(self, client_id: str, timeout: float | None = None) -> Any:
        """Resolve an order by the idempotent client id after an unknown submit."""
        lookup = _order_lookup_timeout(self.timeout, timeout)
        if self.account_mode == "uta":
            return self._private(
                "GET",
                "/api/v3/trade/order-info",
                query={"clientOid": client_id},
                timeout=lookup,
            )
        return self._private(
            "GET",
            "/api/v2/spot/trade/orderInfo",
            query={"clientOid": client_id},
            timeout=lookup,
        )

    def account_info(self) -> dict[str, Any]:
        if self.account_mode != "uta":
            raise ExchangeError("Bitget account info readiness check requires UTA mode")
        payload = self._private("GET", "/api/v3/account/info")
        if not isinstance(payload, dict):
            raise ExchangeError("Bitget UTA account info response is malformed")
        return payload

    def account_settings(self) -> dict[str, Any]:
        if self.account_mode != "uta":
            raise ExchangeError("Bitget account settings readiness check requires UTA mode")
        payload = self._private("GET", "/api/v3/account/settings")
        if not isinstance(payload, dict):
            raise ExchangeError("Bitget UTA account settings response is malformed")
        return payload

    def assert_trading_ready(self, *, expected_public_ip: str | None = None) -> dict[str, Any]:
        """Fail closed unless this key and UTA account can place SPOT orders.

        This is a signed, read-only readiness probe.  It deliberately returns
        only non-secret fields and never attempts an order as a permission
        test.
        """

        if self.account_mode != "uta":
            return {"api_route_family": "classic"}
        info = self.account_info()
        settings = self.account_settings()
        raw_perm_type = str(info.get("permType") or "").strip().lower()
        perm_type = raw_perm_type.replace("_", "-")
        permissions = {
            str(value).strip().lower()
            for value in (info.get("permissions") or [])
            if str(value).strip()
        }
        missing = sorted({"uta_mgt", "uta_trade"} - permissions)
        unexpected = sorted(permissions - {"uta_mgt", "uta_trade"})
        if perm_type not in {"read-and-write", "read-write"} or missing or unexpected:
            detail = f"permType={raw_perm_type or 'missing'}, missing={','.join(missing) or 'none'}"
            if unexpected:
                detail += f", unexpected={','.join(unexpected)}"
            raise ExchangeError(f"Bitget API key is not UTA trading-ready: {detail}")
        account_mode = str(settings.get("accountMode") or "").strip().lower()
        if account_mode not in {"unified", "hybrid"}:
            raise ExchangeError(
                "Bitget UTA account mode is not stable for trading: "
                f"{account_mode or 'missing'}"
            )
        ips = _string_list(info.get("ips"))
        expected_ip = str(expected_public_ip or "").strip()
        if expected_ip and set(ips) != {expected_ip}:
            raise ExchangeError("Bitget API key IP whitelist must contain only the configured public IP")
        return {
            "api_route_family": "uta",
            "perm_type": perm_type,
            "permissions": sorted(permissions),
            "account_mode": account_mode,
            "account_level": str(settings.get("accountLevel") or ""),
            "ip_whitelist_match": bool(expected_ip) and expected_ip in ips,
            "ip_whitelist_count": len(ips),
        }

    def fee_rate(self) -> dict[str, Any]:
        if self.account_mode != "uta":
            raise ExchangeError("Bitget account fee-rate check currently requires UTA mode")
        payload = self._private(
            "GET",
            "/api/v3/account/fee-rate",
            query={"category": "SPOT", "symbol": self.symbol},
        )
        if not isinstance(payload, dict):
            raise ExchangeError("Bitget UTA fee-rate response is malformed")
        return payload

    def balances(self) -> dict[str, Decimal]:
        if self.account_mode == "uta":
            payload = self._private("GET", "/api/v3/account/assets")
            if not isinstance(payload, dict):
                raise ExchangeError("Bitget UTA assets response is malformed")
            for field in ("unrealisedPnl", "usdtUnrealisedPnl", "btcUnrealizedPnl"):
                if dec(payload.get(field) or "0") != 0:
                    raise ExchangeError(
                        f"Bitget UTA {field} is non-zero; shared-margin PnL cannot be spot inventory"
                    )
            balances: dict[str, Decimal] = {}
            for row in payload.get("assets") or []:
                if not isinstance(row, dict) or not row.get("coin"):
                    continue
                coin = str(row["coin"]).upper()
                debt = dec(row.get("debt") or "0")
                if debt != 0:
                    raise ExchangeError(
                        f"Bitget UTA debt is non-zero for {coin}; borrowed assets are not inventory"
                    )
                balance = dec(row.get("balance") or "0")
                available = dec(row.get("available") or "0")
                # UTA available can include shared-margin effects.  The lesser
                # of owned balance and available is the conservative spot
                # inventory usable by this dedicated strategy.
                balances[coin] = max(Decimal("0"), min(balance, available))
            return balances
        rows = self._private("GET", "/api/v2/spot/account/assets")
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("list") or [rows]
        return {
            str(row["coin"]).upper(): dec(row.get("available") or "0")
            for row in (rows or [])
            if isinstance(row, dict) and row.get("coin")
        }

    def fills(self, order_id: str) -> Any:
        if self.account_mode == "uta":
            rows: list[dict[str, Any]] = []
            cursor = ""
            seen_cursors: set[str] = set()
            for _ in range(100):
                query = {"category": "SPOT", "orderId": order_id, "limit": "100"}
                if cursor:
                    query["cursor"] = cursor
                payload = self._private("GET", "/api/v3/trade/fills", query=query)
                if not isinstance(payload, dict):
                    raise ExchangeError("Bitget UTA fills response is malformed")
                rows.extend(row for row in (payload.get("list") or []) if isinstance(row, dict))
                next_cursor = str(payload.get("cursor") or "")
                if not next_cursor:
                    return rows
                if next_cursor == cursor or next_cursor in seen_cursors:
                    raise ExchangeError("Bitget UTA fills cursor did not advance")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            raise ExchangeError("Bitget UTA fills pagination exceeded safety limit")
        return self._private(
            "GET",
            "/api/v2/spot/trade/fills",
            query={"symbol": self.symbol, "orderId": order_id, "limit": "100"},
        )


class GateClient:
    venue = "gate"
    host = "https://api.gateio.ws"
    prefix = "/api/v4"

    def __init__(
        self,
        symbol: str = "OPENAI_USDT",
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        timeout: float = 10,
    ) -> None:
        self.symbol = symbol
        self.api_key = api_key
        self.api_secret = api_secret
        self.timeout = timeout

    def book(self, limit: int = 100) -> Book:
        query = urlencode({"currency_pair": self.symbol, "limit": str(limit), "with_id": "true"})
        received = int(time.time() * 1000)
        data = http_json(
            "GET",
            f"{self.host}{self.prefix}/spot/order_book?{query}",
            timeout=min(self.timeout, 4.0),
            retries=0,
        )
        # Gate documents ``current`` as the time this response snapshot was
        # generated, while ``update`` is only the last time any level changed.
        # On an illiquid book, using update for transport freshness rejects a
        # newly generated, unchanged snapshot. Keep update in the version key
        # below, but use current for the live age guard.
        raw_current = data.get("current")
        raw_update = data.get("update")
        if raw_current in (None, ""):
            raise ExchangeError("Gate order book current timestamp is missing")
        if raw_update in (None, ""):
            raise ExchangeError("Gate order book update timestamp is missing")
        exchange_ts = _exchange_timestamp_ms(raw_current, "Gate order book current")
        book_update_ts = _exchange_timestamp_ms(raw_update, "Gate order book update")
        bids = tuple(Level.from_pair(row) for row in data.get("bids", []))
        asks = tuple(Level.from_pair(row) for row in data.get("asks", []))
        raw_book_id = data.get("id") or data.get("order_book_id")
        book_id_text = str(raw_book_id or "").strip()
        if not book_id_text.isdigit():
            raise ExchangeError("Gate order book ID is missing or malformed")
        book_id = int(book_id_text)
        # REST snapshots can be served by different Gate nodes whose local
        # order-book IDs are not globally monotonic. Freshness is enforced by
        # the documented ``current`` timestamp; rejecting a lower ID here can
        # otherwise lock a healthy process into an endless retry loop.
        fingerprint = f"{book_id}:{_book_fingerprint(bids, asks, book_update_ts)}"
        return Book(self.venue, self.symbol, bids, asks, exchange_ts, received, fingerprint)

    def rules(self) -> SymbolRules:
        pair = http_json("GET", f"{self.host}{self.prefix}/spot/currency_pairs/{self.symbol}", timeout=self.timeout)
        coin = http_json("GET", f"{self.host}{self.prefix}/spot/currencies/{pair['base']}", timeout=self.timeout)
        fee_bps = dec(pair["fee"]) * Decimal("100")  # Gate returns percent units, e.g. 0.2 = 20 bps.
        return SymbolRules(
            venue=self.venue,
            symbol=self.symbol,
            base_coin=pair["base"],
            quote_coin=pair["quote"],
            price_decimals=int(pair["precision"]),
            quantity_decimals=int(pair["amount_precision"]),
            min_quote=dec(pair["min_quote_amount"]),
            maker_fee_bps=fee_bps,
            taker_fee_bps=fee_bps,
            tradable=pair.get("trade_status") == "tradable" and not coin.get("trade_disabled", False),
            deposit_enabled=not bool(coin.get("deposit_disabled", True)),
            withdraw_enabled=not bool(coin.get("withdraw_disabled", True)),
            fee_note="Gate currency-pair fee is deprecated; use the authenticated account fee endpoint before live trading.",
        )

    @staticmethod
    def signature(secret: str, timestamp_s: str, method: str, path: str, query: str, body: str) -> str:
        payload_hash = hashlib.sha512(body.encode()).hexdigest()
        message = f"{method.upper()}\n{path}\n{query}\n{payload_hash}\n{timestamp_s}"
        return hmac.new(secret.encode(), message.encode(), hashlib.sha512).hexdigest()

    def _private(
        self,
        method: str,
        route: str,
        *,
        query: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        if not self.api_key or not self.api_secret:
            raise ExchangeError("Gate credentials are missing")
        path = f"{self.prefix}{route}"
        query_string = urlencode(query or {})
        body = _json_bytes(payload)
        body_text = body.decode("utf-8") if body else ""
        timestamp = str(int(time.time()))
        headers = {
            "KEY": self.api_key,
            "Timestamp": timestamp,
            "SIGN": self.signature(self.api_secret, timestamp, method, path, query_string, body_text),
            "Content-Type": "application/json",
            **(extra_headers or {}),
        }
        url = f"{self.host}{path}" + (f"?{query_string}" if query_string else "")
        return http_json(
            method,
            url,
            headers=headers,
            body_bytes=body,
            timeout=self.timeout if timeout is None else timeout,
            retries=0,
        )

    def place_limit(self, *, side: str, quantity: Decimal, price: Decimal, force: str, client_id: str) -> dict[str, Any]:
        tif_map = {"gtc": "gtc", "ioc": "ioc", "fok": "fok", "post_only": "poc"}
        payload = {
            "text": client_id if client_id.startswith("t-") else f"t-{client_id}",
            "currency_pair": self.symbol,
            "type": "limit",
            "account": "spot",
            "side": side,
            "amount": format(quantity, "f"),
            "price": format(price, "f"),
            "time_in_force": tif_map[force],
        }
        return self._private("POST", "/spot/orders", payload=payload)

    def order(self, order_id: str, timeout: float | None = None) -> Any:
        return self._private(
            "GET",
            f"/spot/orders/{order_id}",
            query={"currency_pair": self.symbol, "account": "spot"},
            timeout=_order_lookup_timeout(self.timeout, timeout),
        )

    def find_order(self, client_id: str, timeout: float | None = None) -> Any:
        """Resolve a pending or just-finished order by its exact client text."""
        expected = client_id if client_id.startswith("t-") else f"t-{client_id}"
        pending_not_found: ExchangeHTTPError | None = None
        try:
            return self.order(expected, timeout=timeout)
        except ExchangeHTTPError as pending_error:
            if pending_error.status != 404:
                raise
            pending_not_found = pending_error

        rows = self._private(
            "GET",
            "/spot/orders",
            query={
                "currency_pair": self.symbol,
                "status": "finished",
                "account": "spot",
                "limit": "100",
            },
            timeout=_order_lookup_timeout(self.timeout, timeout),
        )
        if not isinstance(rows, list):
            raise ExchangeError("Gate finished-order response is malformed")
        for row in rows:
            if not isinstance(row, dict) or str(row.get("text") or "") != expected:
                continue
            order_id = str(row.get("id") or "")
            if not order_id.isdigit():
                raise ExchangeError("Gate matched order id is malformed")
            return self.order(order_id, timeout=timeout)
        assert pending_not_found is not None
        raise pending_not_found

    def balances(self) -> dict[str, Decimal]:
        rows = self._private("GET", "/spot/accounts")
        return {
            str(row["currency"]).upper(): dec(row.get("available") or "0")
            for row in (rows or [])
            if isinstance(row, dict) and row.get("currency")
        }

    def fee_rate(self) -> dict[str, Any]:
        # /wallet/fee is the newer route but requires the broad Gate wallet
        # permission.  The spot-scoped route exposes the fields this strategy
        # needs while preserving least privilege (no wallet/withdraw scope).
        payload = self._private(
            "GET",
            "/spot/fee",
            query={"currency_pair": self.symbol},
        )
        if not isinstance(payload, dict):
            raise ExchangeError("Gate fee-rate response is malformed")
        return payload

    def main_keys(self) -> list[dict[str, Any]]:
        payload = self._private("GET", "/account/main_keys")
        if not isinstance(payload, list):
            raise ExchangeError("Gate main-keys response is malformed")
        return [row for row in payload if isinstance(row, dict)]

    def account_detail(self) -> dict[str, Any]:
        payload = self._private("GET", "/account/detail")
        if not isinstance(payload, dict):
            raise ExchangeError("Gate account-detail response is malformed")
        return payload

    def assert_key_boundaries(self, *, expected_public_ip: str | None = None) -> dict[str, Any]:
        """Verify current-key IP and pair restrictions without account permission."""

        row = self.account_detail()
        expected_ip = str(expected_public_ip or "").strip()
        ips = _string_list(row.get("ip_whitelist"))
        if expected_ip and set(ips) != {expected_ip}:
            raise ExchangeError("Gate API key IP whitelist must contain only the configured public IP")
        pairs = {value.upper() for value in _string_list(row.get("currency_pairs"))}
        if pairs != {self.symbol.upper()}:
            raise ExchangeError(
                f"Gate API key trading-pair whitelist must contain only {self.symbol}"
            )
        return {
            "currency_pair_whitelist": sorted(pairs),
            "ip_whitelist_match": bool(expected_ip) and expected_ip in ips,
            "ip_whitelist_count": len(ips),
        }

    def assert_trading_ready(self, *, expected_public_ip: str | None = None) -> dict[str, Any]:
        """Read-only verification of this Gate key's SPOT write scope.

        Gate returns masked keys.  Matching is performed only in memory and no
        key or masked prefix is included in the result or in error messages.
        """

        if not self.api_key:
            raise ExchangeError("Gate credentials are missing")
        matches: list[dict[str, Any]] = []
        for row in self.main_keys():
            masked = str(row.get("key") or "")
            prefix = masked.split("*", 1)[0]
            if len(prefix) >= 6 and self.api_key.startswith(prefix):
                matches.append(row)
        if len(matches) != 1:
            raise ExchangeError("Gate current API key could not be uniquely matched in main-keys")
        row = matches[0]
        try:
            state = int(row.get("state"))
        except (TypeError, ValueError) as exc:
            raise ExchangeError("Gate API key status is missing") from exc
        if state != 1:
            raise ExchangeError(f"Gate API key is not active: state={state}")

        permissions: dict[str, bool] = {}
        for permission in row.get("perms") or []:
            if not isinstance(permission, dict) or not permission.get("name"):
                raise ExchangeError("Gate API key permission entry is malformed")
            name = str(permission["name"]).strip().lower()
            if name in permissions:
                raise ExchangeError(f"Gate API key permission {name} is duplicated")
            read_only = _strict_bool(
                permission.get("read_only"),
                f"Gate permission {name}.read_only",
            )
            permissions[name] = read_only
        if permissions.get("spot") is not False:
            raise ExchangeError("Gate API key does not have Spot Trade read/write permission")
        prohibited_write = sorted(
            name
            for name, read_only in permissions.items()
            if name != "spot" and not read_only
        )
        if prohibited_write:
            raise ExchangeError(
                "Gate API key has prohibited non-spot write permissions: "
                + ",".join(prohibited_write)
            )

        boundaries = self.assert_key_boundaries(expected_public_ip=expected_public_ip)
        return {
            "state": "active",
            "spot_read_write": True,
            "prohibited_write_permissions": [],
            **boundaries,
        }

    def fills(self, order_id: str) -> Any:
        return self._private(
            "GET",
            "/spot/my_trades",
            query={"currency_pair": self.symbol, "order_id": order_id, "limit": "100"},
        )


def _book_fingerprint(bids: tuple[Level, ...], asks: tuple[Level, ...], exchange_ts: int) -> str:
    top = [
        *(f"b:{level.price}:{level.quantity}" for level in bids[:5]),
        *(f"a:{level.price}:{level.quantity}" for level in asks[:5]),
    ]
    digest = hashlib.sha256("|".join(top).encode()).hexdigest()[:16]
    return f"{exchange_ts}:{digest}"
