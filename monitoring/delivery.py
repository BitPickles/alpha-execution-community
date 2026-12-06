"""Durable delivery attempts, with a separate worker and transport per channel."""
from dataclasses import dataclass
from http.client import HTTPException
import logging
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .contracts import MINUTE, SECOND, dump, load, now_ms
from .storage import row_data

CHANNELS = ("telegram", "bark")
PRIORITY = {"P0": 0, "P1": 1, "REPORT": 2, "OPPORTUNITY": 3}
MAX_ATTEMPTS = 4


def enqueue(db, key, topic, channel, level, at, mode, phase, title, body, link=None):
    message = {"level": level, "title": title, "body": body, "link": link}
    db.execute("""INSERT OR IGNORE INTO outbox
        (key,topic,channel,priority,created_at,due_at,state,mode,message,phase)
        VALUES (?,?,?,?,?,?,'PENDING',?,?,?)""",
               (key, topic, channel, PRIORITY[level], at, at, mode, dump(message), phase))


@dataclass(frozen=True)
class Result:
    state: str
    code: str
    reference: str | None = None
    retry_ms: int | None = None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def https_url(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query
            or url.fragment or any(ord(ch) <= 32 for ch in value)):
        raise ValueError("推送服务需要无凭据的 HTTPS 地址")
    return value.rstrip("/")


def post_json(url, payload, *, headers=None, timeout=5):
    request = Request(url, method="POST", data=dump(payload).encode("utf-8"),
                      headers={"Content-Type": "application/json", **(headers or {})})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError("response_size")
        return load(body)


class Telegram:
    def __init__(self, token, chat_id, *, post=post_json):
        if not re.fullmatch(r"[0-9]{5,}:[A-Za-z0-9_-]{15,}", token) or not re.fullmatch(r"-?[0-9]{1,24}", chat_id):
            raise ValueError("Telegram 配置格式错误")
        self._url = f"https://api.telegram.org/bot{token}/sendMessage"
        self._chat = chat_id
        self._post = post

    def __call__(self, message):
        text = f'{message["title"]}\n{message["body"]}'
        if message["link"]:
            text += "\n" + message["link"]
        data = self._post(self._url, {"chat_id": self._chat, "text": text[:3900],
                                    "disable_notification": message["level"] != "P0",
                                    "link_preview_options": {"is_disabled": True}})
        if isinstance(data, dict) and data.get("ok") is True:
            msg_id = data.get("result", {}).get("message_id")
            if type(msg_id) is int:
                return Result("ACCEPTED", "telegram_api_accepted", str(msg_id))
        if isinstance(data, dict) and data.get("ok") is False:
            if data.get("error_code") == 429:
                return Result("RETRY", "telegram_rate_limit", retry_ms=MINUTE)
            return Result("FAILED", "telegram_api_rejected")
        return Result("UNKNOWN", "telegram_receipt_unrecognized")


class Bark:
    def __init__(self, url, device_key, *, post=post_json):
        self._url = https_url(url) + "/push"
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,200}", device_key):
            raise ValueError("Bark 配置格式错误")
        self._key = device_key
        self._post = post

    def __call__(self, message):
        critical = message["level"] == "P0"
        data = {"device_key": self._key, "title": message["title"], "body": message["body"][:3500],
                "level": "critical" if critical else "passive", "group": "Alpha Monitoring"}
        if critical:
            data["volume"] = "10"
        if message["link"]:
            data["url"] = message["link"]
        receipt = self._post(self._url, data)
        if isinstance(receipt, dict) and receipt.get("code") == 200:
            return Result("ACCEPTED", "bark_api_accepted")
        if isinstance(receipt, dict) and "code" in receipt:
            return Result("FAILED", "bark_api_rejected")
        return Result("UNKNOWN", "bark_receipt_unrecognized")


def build_transports(enabled=False, *, prefix="MONITOR_"):
    if not enabled:
        return {}
    channels = {}
    token, chat = os.getenv(prefix + "TELEGRAM_TOKEN"), os.getenv(prefix + "TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            channels["telegram"] = Telegram(token, chat)
        except ValueError:
            logging.getLogger("monitor_delivery").warning("telegram_config_invalid")
    url, device = os.getenv(prefix + "BARK_BASE_URL"), os.getenv(prefix + "BARK_DEVICE_KEY")
    if url and device:
        try:
            channels["bark"] = Bark(url, device)
        except ValueError:
            logging.getLogger("monitor_delivery").warning("bark_config_invalid")
    return channels


class Delivery:
    def __init__(self, database, transports, clock=now_ms, *, simulate=False):
        self.database = database
        self.transports = dict(transports)
        self.clock = clock
        self.simulate = simulate

    def recover(self):
        # An interrupted request can already have reached the provider. Keep its outcome unknown.
        with self.database.connect(write=True) as db:
            db.execute("""UPDATE attempts SET state='UNKNOWN',finished_at=?,detail='interrupted_after_claim'
                       WHERE state='SENDING'""", (self.clock(),))
            db.execute("UPDATE outbox SET state='UNKNOWN',result='interrupted_after_claim' WHERE state='SENDING'")

    def _claim(self, channel, at):
        with self.database.connect(write=True) as db:
            item = row_data(db.execute("""SELECT * FROM outbox
                WHERE channel=? AND state IN ('PENDING','RETRY') AND due_at<=?
                ORDER BY priority,due_at,created_at LIMIT 1""", (channel, at)).fetchone(), "message")
            if item is not None:
                number = item["attempts"] + 1
                db.execute("UPDATE outbox SET state='SENDING',attempts=? WHERE key=?", (number, item["key"]))
                db.execute("INSERT INTO attempts VALUES (?,?,?,NULL,'SENDING',NULL)", (item["key"], number, at))
                item["attempts"] = number
            return item

    def _send(self, channel, item):
        # Fixture delivery can only hit a capture stub supplied by a test.
        if item["mode"] == "FIXTURE" and not self.simulate:
            return Result("SIMULATED", "fixture_no_network")
        transport = self.transports.get(channel)
        if not transport:
            return Result("UNAVAILABLE", "channel_disabled_or_unconfigured")
        try:
            return transport(item["message"])
        except HTTPError as error:
            code = error.code
            error.close()
            if code in {408, 429, 502, 503, 504}:
                delay = None
                if code == 429:
                    raw = error.headers.get("Retry-After", "")
                    delay = int(raw) * SECOND if raw.isdigit() and len(raw) <= 4 else MINUTE
                return Result("RETRY", f"http_{code}", retry_ms=delay)
            return Result("FAILED", f"http_{code}")
        except URLError as error:
            if isinstance(error.reason, (ConnectionRefusedError, OSError)) and not isinstance(error.reason, TimeoutError):
                return Result("RETRY", "connection_error")
            return Result("UNKNOWN", "network_timeout_or_unverified")
        except (TimeoutError, HTTPException, OSError, ValueError, TypeError, AttributeError):
            return Result("UNKNOWN", "response_unverified")

    def once(self, channel):
        at = self.clock()
        item = self._claim(channel, at)
        if item is None:
            return False
        result = self._send(channel, item)
        finished = self.clock()
        retry = result.state == "RETRY" and item["attempts"] < MAX_ATTEMPTS
        due = finished + min(5 * MINUTE, max(5 * SECOND, result.retry_ms or 15 * SECOND * 2 ** (item["attempts"] - 1)))
        state = "RETRY" if retry else "FAILED" if result.state == "RETRY" else result.state
        with self.database.connect(write=True) as db:
            db.execute("UPDATE attempts SET finished_at=?,state=?,detail=? WHERE key=? AND number=?",
                       (finished, result.state, result.code, item["key"], item["attempts"]))
            # An acknowledgement or newer round can cancel a claimed reminder while the provider call is in flight.
            db.execute("UPDATE outbox SET state=?,result=?,reference=?,due_at=? WHERE key=? AND state='SENDING'",
                       (state, result.code, result.reference, due, item["key"]))
        return True
