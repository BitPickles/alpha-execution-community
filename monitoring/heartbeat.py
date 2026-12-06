"""Independent M4 heartbeat publisher. Probes only explicitly configured loopback health URLs."""
import argparse
from hashlib import sha256
from hmac import new as hmac_new, compare_digest
import os
import re
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from .contracts import MINUTE, SECOND, Problem, choice, dump, fields, identifier, integer, load, now_ms
from .delivery import NoRedirect, https_url

HEARTBEAT_PATH = "/v1/heartbeat"
HEALTH_STATES = {"HEALTHY", "DEGRADED", "UNHEALTHY", "UNKNOWN"}
MAX_SKEW = MINUTE
MAX_OBSERVATION_AGE = MINUTE


def hmac_key(value):
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", value):
        raise ValueError("心跳密钥至少需 32 个 URL 安全字符")
    return value.encode("ascii")


def signature(secret, raw):
    return hmac_new(secret, b"POST\n" + HEARTBEAT_PATH.encode("ascii") + b"\n" + raw, sha256).hexdigest()


def verify(secret, raw, supplied):
    if not supplied or not re.fullmatch(r"[0-9a-f]{64}", supplied) or not compare_digest(signature(secret, raw), supplied):
        raise Problem("心跳鉴权失败", 401)


def validate_heartbeat(payload, now, expected):
    fields(payload, ("schema_version", "host_id", "sent_at", "version", "services"))
    integer(payload["schema_version"], 1, 1)
    if identifier(payload["host_id"]) != expected:
        raise Problem("心跳主机与配置不匹配", 403)
    identifier(payload["version"])
    sent = integer(payload["sent_at"], 1)
    if abs(now - sent) > MAX_SKEW:
        raise Problem("心跳时间超出允许偏差", 409)
    services = payload["services"]
    if not isinstance(services, dict) or len(services) > 20:
        raise Problem("服务清单无效")
    for id, service in services.items():
        identifier(id)
        fields(service, ("status", "observed_at", "version"))
        choice(service["status"], HEALTH_STATES)
        at = integer(service["observed_at"], 1)
        if at > sent + 5 * SECOND:
            raise Problem("服务观测时间超出心跳时间")
        if service["version"] is not None:
            identifier(service["version"])
    return payload


def probe_local(service, url, clock=now_ms):
    target = urlsplit(url)
    if (target.scheme != "http" or target.hostname not in {"127.0.0.1", "::1"}
            or target.username or target.password or target.query or target.fragment):
        raise ValueError("M4 探针只接受明确配置的本机健康地址")
    unknown = {"status": "UNKNOWN", "observed_at": clock(), "version": None}
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(Request(url, headers={"Accept": "application/json"}), timeout=2) as response:
            raw = response.read(8193)
            if len(raw) > 8192:
                return unknown
            state = load(raw)
        if state.get("service") != service:
            return unknown
        at = integer(state.get("observed_at"), 1)
        if not 0 <= clock() - at <= MAX_OBSERVATION_AGE:
            return unknown
        version = identifier(state["version"]) if state.get("version") is not None else None
        return {"status": choice(state.get("status"), HEALTH_STATES), "observed_at": at, "version": version}
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return unknown


def payload_for(host, version, probes, clock=now_ms):
    checks = {service: probe_local(service, url, clock) for service, url in probes.items()}
    return {"schema_version": 1, "host_id": host, "sent_at": clock(), "version": version, "services": checks}


def publish(base, payload, secret):
    raw = dump(payload).encode("utf-8")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(base + HEARTBEAT_PATH, data=raw, method="POST", headers={
        "Content-Type": "application/json", "X-Heartbeat-Signature": signature(secret, raw),
    })
    with opener.open(request, timeout=5) as response:
        result = load(response.read(4096))
    if result.get("accepted_at") is None:
        raise ValueError("心跳收件凭据缺失")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gorkbot-url", required=True)
    parser.add_argument("--host", default="m4")
    parser.add_argument("--version", default="monitor-v1")
    parser.add_argument("--every", default=30, type=int)
    parser.add_argument("--probe", action="append", default=[], metavar="SERVICE=URL")
    args = parser.parse_args()
    base = https_url(args.gorkbot_url)
    host, version = identifier(args.host), identifier(args.version)
    interval = integer(args.every, 10, 60)
    probes = {}
    for assignment in args.probe:
        service, url = assignment.split("=", 1)
        probes[identifier(service)] = url
    if not probes:
        parser.error("至少需要一个关键服务探针")
    secret = hmac_key(os.getenv("GORKBOT_HEARTBEAT_SECRET"))
    while True:
        start = time.monotonic()
        try:
            publish(base, payload_for(host, version, probes), secret)
        except (OSError, ValueError, AttributeError) as error:
            print("heartbeat_publish_failed " + type(error).__name__, flush=True)
        time.sleep(max(1, interval - (time.monotonic() - start)))


if __name__ == "__main__":
    main()
