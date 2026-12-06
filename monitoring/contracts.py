"""Version 1 input contracts. No execution or account mutation concepts."""
from decimal import Decimal, InvalidOperation
import json
import re
import time

VERSION = 1
SECOND = 1000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
DAY = 24 * HOUR
VENUES = ("binance", "bitget", "gate", "hyperliquid", "aster")
MODES = {"LIVE", "READONLY", "LIVE DISABLED", "DEMO", "UNKNOWN"}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,119}", re.ASCII)
DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,2})?", re.ASCII)


class Problem(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def now_ms():
    return time.time_ns() // 1_000_000


def dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def load(raw):
    def reject(value):
        raise Problem("JSON 不允许非有限数值")

    def pairs(items):
        data = {}
        for key, value in items:
            if key in data:
                raise Problem("JSON 不允许重复字段")
            data[key] = value
        return data

    return json.loads(raw, parse_constant=reject, object_pairs_hook=pairs)


def fields(value, required=(), optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise Problem("对象字段不符合 v1 契约")
    return value


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise Problem("标识格式无效")
    return value


def text_value(value, limit=240, *, empty=False):
    if (not isinstance(value, str) or len(value) > limit or not (empty or value.strip())
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise Problem("文本字段无效或超过长度")
    return value.strip()


def choice(value, options):
    if not isinstance(value, str) or value not in options:
        raise Problem("枚举值无效")
    return value


def integer(value, minimum=0, maximum=9_007_199_254_740_991):
    if type(value) is not int or not minimum <= value <= maximum:
        raise Problem("整数超出范围")
    return value


def flag(value):
    if type(value) is not bool:
        raise Problem("需要布尔值")
    return value


def decimal(value):
    """Accept bounded wire decimals without binary floating-point conversion."""
    if not isinstance(value, str) or len(value) > 48 or not DECIMAL.fullmatch(value):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() and -30 <= number.adjusted() <= 24 else None


def amount(value, *, signed=False):
    if value is None:
        return None
    number = decimal(value)
    if number is None or (not signed and number < 0):
        raise Problem("金额需要有限十进制字符串或 null")
    return value


def validate_event(event, now):
    fields(event, ("schema_version", "event_id", "kind", "observed_at", "payload"))
    integer(event["schema_version"], VERSION, VERSION)
    identifier(event["event_id"])
    observed = integer(event["observed_at"], 1)
    if observed > now + 15 * SECOND:
        raise Problem("来源时间超出允许时钟偏差")
    kind = choice(event["kind"], {"incident", "platform", "ledger", "candidate_receipt"})
    data = event["payload"]
    if kind == "incident":
        fields(data, ("incident_id", "type", "phase", "protection", "quality", "evidence"),
               ("amount_usdt", "scope", "strategy_count", "intervention", "change_id", "service", "last_heartbeat"))
        identifier(data["incident_id"])
        choice(data["type"], {"EXPOSURE", "ORDER_UNKNOWN", "CORE_UNAVAILABLE", "PROTECTION", "DATA_DEGRADED", "CONTROLLED"})
        phase = choice(data["phase"], {"OPEN", "WORSENED", "RECOVERED"})
        choice(data["protection"], {"ACTIVE", "FAILED", "UNKNOWN"})
        choice(data["quality"], {"VERIFIED", "UNKNOWN", "STALE"})
        identifier(data["evidence"])
        if phase == "WORSENED":
            identifier(data.get("change_id"))
        elif "change_id" in data:
            raise Problem("只有实质恶化使用 change_id")
        if phase == "RECOVERED" and data["quality"] != "VERIFIED":
            raise Problem("恢复需要可信证据")
        if data["type"] == "EXPOSURE":
            if data.get("scope") != "PLATFORM":
                raise Problem("未配平需要量化侧的全平台权威合计")
            if "amount_usdt" not in data:
                raise Problem("金额未知时提供显式 null")
            if (amount(data["amount_usdt"]) is not None) != (data["quality"] == "VERIFIED"):
                raise Problem("金额与可信度矛盾")
            integer(data.get("strategy_count"), 0, 10000)
            if phase == "RECOVERED" and (decimal(data["amount_usdt"]) > Decimal("200") or data["protection"] != "ACTIVE"):
                raise Problem("恢复需确认敞口与保护已回到正常范围")
        elif data.keys() & {"amount_usdt", "scope", "strategy_count"}:
            raise Problem("其他事件不提供全局金额")
        if data.keys() & {"service", "last_heartbeat"}:
            if data["type"] != "CORE_UNAVAILABLE":
                raise Problem("心跳事实只用于核心服务事件")
            if "service" in data:
                identifier(data["service"])
            if data.get("last_heartbeat") is not None:
                integer(data["last_heartbeat"], 1, observed)
        if "intervention" in data:
            flag(data["intervention"])
    elif kind == "platform":
        fields(data, ("mode", "execution_verified", "write_enabled", "reason", "evidence", "strategies"))
        choice(data["mode"], MODES)
        flag(data["execution_verified"])
        flag(data["write_enabled"])
        identifier(data["reason"])
        identifier(data["evidence"])
        if not isinstance(data["strategies"], list) or len(data["strategies"]) > 200:
            raise Problem("策略列表超出范围")
        seen = set()
        for row in data["strategies"]:
            fields(row, ("id", "mode", "reason"))
            key = identifier(row["id"])
            if key in seen:
                raise Problem("策略状态 ID 重复")
            seen.add(key)
            choice(row["mode"], MODES)
            identifier(row["reason"])
    elif kind == "ledger":
        fields(data, ("from", "to", "evidence", "attempts", "orders", "fills", "paired",
                      "net_usdt", "fees_usdt", "fee_basis"))
        if integer(data["to"], 1) - integer(data["from"], 1) != DAY or data["to"] > observed:
            raise Problem("账本报告区间必须是已经结束的 24 小时")
        identifier(data["evidence"])
        for key in ("attempts", "orders", "fills", "paired"):
            if data[key] is not None:
                integer(data[key])
        amount(data["net_usdt"], signed=True)
        amount(data["fees_usdt"], signed=True)
        if data["fee_basis"] is not None:
            identifier(data["fee_basis"])
    else:
        fields(data, ("candidate_id", "disposition", "evidence"))
        identifier(data["candidate_id"])
        choice(data["disposition"], {"RECEIVED", "WATCHING", "DECLINED", "REVIEW_REQUIRED"})
        identifier(data["evidence"])
    return event


def display_platform(event, now, simulated):
    if not event or not 0 <= now - event["observed_at"] <= 3 * MINUTE:
        return {"mode": "UNKNOWN", "quality": "STALE" if event else "UNKNOWN",
                "observed_at": event["observed_at"] if event else None, "strategies": None}
    data = event["payload"]
    mode = data["mode"]
    verified_live = mode == "LIVE" and data["execution_verified"] and data["write_enabled"] and not simulated
    if mode == "LIVE" and not verified_live:
        mode = "LIVE DISABLED"
    strategies = [dict(row, mode="LIVE DISABLED") if row["mode"] == "LIVE" and not verified_live else row
                  for row in data["strategies"]]
    return {"mode": mode, "quality": "SIMULATED" if simulated else "AUTHORITATIVE",
            "observed_at": event["observed_at"], "reason": data["reason"], "evidence": data["evidence"],
            "strategies": strategies}
