"""Bounded JSON requests for the local monitoring service and cloud watchdog."""
from http.server import ThreadingHTTPServer
import os
import socket
from urllib.parse import parse_qs, urlsplit

from .contracts import Problem, dump, load


class LocalHTTPServer(ThreadingHTTPServer):
    # Windows SO_REUSEADDR permits overlapping listeners. Preserve one owner per local port.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def target_for(path):
    target = urlsplit(path)
    if target.scheme or target.netloc or target.fragment or not target.path.startswith("/"):
        raise Problem("请求路径无效", 400)
    return target


def body_bytes(handler, maximum=32768):
    headers = handler.headers
    values = headers.get_all("Content-Length") or []
    if (len(values) != 1 or len(values[0]) > 8 or not values[0].isascii() or not values[0].isdigit()
            or headers.get("Transfer-Encoding") or headers.get_content_type() != "application/json"):
        raise Problem("需要有界 JSON 请求", 400)
    size = int(values[0])
    if not 0 < size <= maximum:
        raise Problem("请求体大小超出限制", 413)
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise Problem("请求体不完整", 400)
    return raw


def body_json(handler):
    return load(body_bytes(handler).decode("utf-8"))


def parameters(target):
    params = parse_qs(target.query, keep_blank_values=True, max_num_fields=20)
    if any(len(values) != 1 or len(values[0]) > 220 for values in params.values()):
        raise Problem("查询参数无效", 400)
    return {key: values[0] for key, values in params.items()}


def required_header(handler, name):
    values = handler.headers.get_all(name) or []
    if len(values) != 1:
        raise Problem(f"需要单一 {name} 请求头", 400)
    return values[0]


def json_bytes(body):
    return dump(body).encode("utf-8")
