"""Bounded credential inputs and sanitized read-only provider projections."""

import re

from monitoring.contracts import MINUTE, SECOND, Problem, amount, choice, fields, integer, text_value


VENUES = {
    "binance": ("Binance", {"standard": ("标准账户", ("apiKey", "secret"))}),
    "bitget": ("Bitget", {
        "standard": ("经典账户", ("apiKey", "secret", "passphrase")),
        "unified": ("统一账户", ("apiKey", "secret", "passphrase")),
    }),
    "gate": ("Gate", {
        "standard": ("经典账户", ("apiKey", "secret")),
        "unified": ("统一账户", ("apiKey", "secret")),
    }),
    "bybit": ("Bybit", {"unified": ("统一交易账户（国际站）", ("apiKey", "secret"))}),
    "okx": ("OKX", {"standard": ("交易账户（国际站）", ("apiKey", "secret", "passphrase"))}),
    "hyperliquid": ("Hyperliquid", {"address": ("钱包地址", ("walletAddress",))}),
    "aster": ("Aster", {"standard": ("API Agent", ("walletAddress", "privateKey"))}),
}

FIXTURE_KEYS = {
    "fixture-main-a", "fixture-main-b", "fixture-sub-a", "fixture-invalid", "fixture-ip",
    "fixture-rate", "fixture-trade", "fixture-unsafe", "fixture-denied", "fixture-outage", "fixture-unknown", "fixture-unknown-id",
}
FIXTURE_ADDRESSES = {"0x" + "0" * 38 + suffix for suffix in ("a1", "b1")}
FIXTURE_PRIVATE_KEYS = {"0" * 63 + suffix for suffix in ("1", "2")}
WALLET_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}", re.ASCII)
PRIVATE_KEY = re.compile(r"(?:0x)?[0-9a-fA-F]{64}", re.ASCII)
PROVIDER_UID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:@-]{0,119}", re.ASCII)
SHORT_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}", re.ASCII)
PERMISSION_FIELDS = ("read", "trade", "transfer", "withdraw")
UNKNOWN_PERMISSIONS = dict.fromkeys(PERMISSION_FIELDS, "unknown") | {"source": None}
PERMISSION_SOURCES = {
    "binance": {"Binance /sapi/v1/account/apiRestrictions"},
    "bitget": {"Bitget /api/v3/account/info", "Bitget /api/v2/spot/account/info"},
    "gate": {"Gate /api/v4/account/main_keys"},
    "bybit": {"Bybit /v5/user/query-api"},
    "okx": {"OKX /api/v5/account/config"},
    "aster": {"Aster /fapi/v3/agent"},
    "hyperliquid": set(),
}
GATE_CHECK_STEPS = ("identity", "account_mode", "key_permissions")
GATE_CHECK_OUTCOMES = {
    "OK", "LOCAL_REQUEST_REJECTED", "AUTH_INVALID", "IP_RESTRICTED", "PERMISSION_DENIED",
    "RATE_LIMIT", "UNAVAILABLE", "UNSUPPORTED", "INVALID_RESPONSE", "ACCESS_BLOCKED", "AUTH_SCOPE_UNCONFIRMED", "CLOCK_SKEW",
}
VERIFICATION_OUTCOMES = GATE_CHECK_OUTCOMES | {
    "PARTIAL", "UNCONFIRMED", "NOT_APPLICABLE", "SETTLEMENT_NOT_OPEN", "PASSPHRASE_INVALID", "AUTH_SCOPE_UNCONFIRMED",
    "ACCOUNT_PREREQUISITE", "SIGNER_NOT_LISTED", "SIGNER_EXPIRED", "ENVIRONMENT_MISMATCH", "KEY_EXPIRED",
    "IDENTITY_MISMATCH", "IDENTITY_UNVERIFIED", "CLOCK_SKEW", "ADDRESS_IS_AGENT", "ADDRESS_NOT_FOUND",
}
VERIFICATION_WALLETS = ("spot", "unified", "funding", "perpetual", "perpetual_usdc", "perpetual_coin", "perpetual_usd1", "option")
VERIFICATION_MARKETS = ("spot", "perpetual")
GATE_CHECK_LABELS = {
    "INVALID_CREDENTIALS", "INVALID_KEY", "INVALID_SIGNATURE", "IP_FORBIDDEN", "READ_ONLY",
    "FORBIDDEN", "ACCOUNT_LOCKED", "TOO_MANY_REQUESTS", "NOT_FOUND", "USER_NOT_FOUND",
    "ACCOUNT_NOT_FOUND", "METHOD_NOT_ALLOWED", "INVALID_PARAM_VALUE", "INVALID_ARGUMENT",
    "INVALID_REQUEST", "INVALID_ACCOUNT", "MISSING_REQUIRED_HEADER", "SUB_ACCOUNT_FORBIDDEN",
    "ONLY_MAIN_ACCOUNT", "INTERNAL_ERROR", "SERVER_ERROR", "SERVICE_UNAVAILABLE", "REQUEST_TIMEOUT", "REQUEST_EXPIRED",
}
WALLET_STATES = {"ok", "partial", "unsupported", "error"}
BALANCE_FIELDS = ("total", "available", "locked", "debt", "interest", "unrealized_pnl", "equity", "margin")
MAX_ITEMS = 5000
FRESH_FOR = 5 * MINUTE


def venue_catalog():
    return [
        {"id": venue, "name": name, "profiles": [
            {"id": profile, "label": label, "fields": list(keys)}
            for profile, (label, keys) in profiles.items()
        ]}
        for venue, (name, profiles) in VENUES.items()
    ]


def validate_materials(venue, profile, materials, *, fixture):
    _, required = VENUES[venue][1][profile]
    fields(materials, required)
    parsed = {}
    for name, value in materials.items():
        if (not isinstance(value, str) or not 1 <= len(value) <= 512
                or any(not 33 <= ord(char) <= 126 for char in value)):
            raise Problem("凭据字段格式无效")
        if name == "walletAddress":
            if not WALLET_ADDRESS.fullmatch(value):
                raise Problem("请输入有效的账户钱包地址")
            value = value.lower()
        elif name == "privateKey" and not PRIVATE_KEY.fullmatch(value):
            raise Problem("请输入对应交易所的 Agent 私钥")
        parsed[name] = value
    synthetic = {
        "apiKey": FIXTURE_KEYS,
        "secret": {"fixture-secret"},
        "passphrase": {"fixture-passphrase", "fixture-wrong-passphrase"},
        "walletAddress": FIXTURE_ADDRESSES,
        "privateKey": FIXTURE_PRIVATE_KEYS,
    }
    matches = [value.removeprefix("0x") in synthetic[name] if name == "privateKey" else value in synthetic[name]
               for name, value in parsed.items()]
    if fixture and not all(matches):
        raise Problem("模拟账户只接收页面所示的测试凭据")
    if not fixture and any(matches):
        raise Problem("测试凭据不能用于真实只读连接")
    return parsed


def source_text(value):
    return text_value(value, 160)


def public_permissions(venue, data, *, fixture):
    fields(data, (*PERMISSION_FIELDS, "source"))
    source = data["source"]
    sources = PERMISSION_SOURCES[venue] | ({"FIXTURE"} if fixture else set())
    trusted = isinstance(source, str) and source in sources
    result = {key: choice(data[key], {"allowed", "denied", "unknown"}) for key in PERMISSION_FIELDS}
    if not trusted:
        # Positive restrictions are still useful. Unknown sources cannot prove
        # that sensitive scopes are absent.
        for key in PERMISSION_FIELDS[1:]:
            if result[key] == "denied":
                result[key] = "unknown"
    result["source"] = source if trusted else None
    return result


def platform_identity(data):
    fields(data, ("uid", "parent_uid", "kind"))
    result = {"kind": choice(data["kind"], {"main", "sub", "unknown"})}
    for key in ("uid", "parent_uid"):
        value = data[key]
        if value is not None and (not isinstance(value, str) or not PROVIDER_UID.fullmatch(value)):
            raise Problem("账户身份格式无效")
        result[key] = value.lower() if isinstance(value, str) and WALLET_ADDRESS.fullmatch(value) else value
    if result["parent_uid"] is not None and result["parent_uid"] == result["uid"]:
        raise Problem("账户身份关系无效")
    return result


def _source_time(value, now):
    if value is None:
        return None
    return integer(value, 1, now + 30 * SECOND)


def _balance(row):
    fields(row, ("asset",), BALANCE_FIELDS)
    return {"asset": text_value(row["asset"], 80),
            **{key: amount(row.get(key), signed=True) for key in BALANCE_FIELDS}}


def _wallet(row, now):
    fields(row, ("kind", "state", "source", "assets", "equity", "count_mode"), ("source_at", "available", "maintenance_margin"))
    kind = text_value(row["kind"], 48)
    state = choice(row["state"], WALLET_STATES)
    count_mode = choice(row["count_mode"], {"BALANCES", "EQUITY", "EXCLUDED"})
    equity = row["equity"]
    if equity is not None:
        fields(equity, ("amount", "currency"))
        equity = {"amount": amount(equity["amount"], signed=True), "currency": text_value(equity["currency"], 80)}
    return {"kind": kind, "state": state, "source": source_text(row["source"]),
            "assets": [_balance(value) for value in _items(row["assets"])],
            "equity": equity, "count_mode": count_mode, "source_at": _source_time(row.get("source_at"), now),
            "available": _money(row.get("available")), "maintenance_margin": _money(row.get("maintenance_margin"))}


def _money(row):
    if row is None:
        return None
    fields(row, ("amount", "currency"))
    return {"amount": amount(row["amount"], signed=True), "currency": text_value(row["currency"], 32)}


def _loan(row):
    fields(row, ("scope", "source", "status"), ("instrument", "debt", "collateral", "ltv_pct", "liquidation_pct", "term", "liquidation_source"))
    result = {"scope": choice(row["scope"], {"cross", "isolated", "loan", "uta_margin", "account_margin"}), "source": source_text(row["source"]),
              "status": choice(row["status"], {"observed", "unavailable", "none", "not_applicable", "partial"}),
              "instrument": text_value(row["instrument"], 80) if row.get("instrument") else None,
              "debt": _money(row.get("debt")), "collateral": _money(row.get("collateral"))}
    if row.get("term"):
        result["term"] = choice(row["term"], {"current", "fixed", "both"})
    if row.get("liquidation_source"):
        result["liquidation_source"] = source_text(row["liquidation_source"])
    return result | {key: amount(row.get(key)) for key in ("ltv_pct", "liquidation_pct")}


def _position(row, now):
    numbers = ("quantity", "notional", "margin", "unrealized_pnl", "mark_price", "liquidation_price", "maintenance_margin")
    labels = ("side", "quantity_unit", "notional_currency", "currency")
    fields(row, ("symbol", "source"), (*numbers, *labels, "source_at"))
    return {"symbol": text_value(row["symbol"], 80), "source": source_text(row["source"]),
            **{key: amount(row.get(key), signed=True) for key in numbers},
            **{key: text_value(row[key], 80) if row.get(key) is not None else None for key in labels},
            "source_at": _source_time(row.get("source_at"), now)}


def _items(value):
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise Problem("账户接口返回的数据范围无效")
    return value


def _warning(value):
    if not isinstance(value, str) or not SHORT_CODE.fullmatch(value):
        raise Problem("账户接口返回的状态格式无效")
    return value


def public_gate_checks(value):
    if value is None:
        return None
    fields(value, (), GATE_CHECK_STEPS)
    result = {}
    for step, row in value.items():
        fields(row, ("status", "outcome", "label"))
        result[step] = {
            "status": integer(row["status"], 100, 599) if row["status"] is not None else None,
            "outcome": choice(row["outcome"], GATE_CHECK_OUTCOMES),
            "label": choice(row["label"], GATE_CHECK_LABELS) if row["label"] is not None else None,
        }
    return result


def public_verification_checks(value):
    if value is None:
        return None
    fields(value, (), ("authenticated", "address_verified", "permissions", "balances", "positions", "orders", "fills", "trade", "account_trade",
                       "internal_transfer", "signer_expires_at", "key_expires_at", "ip_bound", "live_scope", "identity_conflict",
                       "scope_at", "scope_time_invalid"))
    result = {}
    if value.get("authenticated") is True:
        result["authenticated"] = True
    if value.get("address_verified") is True:
        result["address_verified"] = True
    if value.get("identity_conflict") is True:
        result["identity_conflict"] = True
    if value.get("scope_time_invalid") is True:
        result["scope_time_invalid"] = True
    if "internal_transfer" in value:
        result["internal_transfer"] = choice(value["internal_transfer"], {"allowed", "denied", "unknown"})
    if type(value.get("ip_bound")) is bool:
        result["ip_bound"] = value["ip_bound"]
    if "key_expires_at" in value:
        result["key_expires_at"] = integer(value["key_expires_at"], 1, 9_007_199_254_740_991)
    if "signer_expires_at" in value:
        result["signer_expires_at"] = integer(value["signer_expires_at"], 1, 9_007_199_254_740_991)
    if "scope_at" in value:
        result["scope_at"] = integer(value["scope_at"], 1, 9_007_199_254_740_991)
    if "live_scope" in value:
        scope = value["live_scope"]
        fields(scope, ("coverage", "restricted"), ("pairs", "ip_bound"))
        coverage = choice(scope["coverage"], {"SPOT_PAIR_ALLOWLIST", "BITGET_CLASSIC", "UTA_TRADING"})
        if type(scope["restricted"]) is not bool:
            raise Problem("账户交易范围格式无效")
        stored = {"coverage": coverage, "restricted": scope["restricted"]}
        if coverage == "SPOT_PAIR_ALLOWLIST":
            stored["ip_bound"] = scope.get("ip_bound") is True
            pairs = scope.get("pairs")
            if pairs is not None and (type(pairs) is not list or len(pairs) > 30 or any(
                    type(pair) is not str or not re.fullmatch(r"[A-Z0-9]{1,30}_[A-Z0-9]{1,30}", pair) for pair in pairs)):
                raise Problem("币对范围格式无效")
            stored["pairs"] = pairs
        result["live_scope"] = stored
    if "permissions" in value:
        result["permissions"] = choice(value["permissions"], VERIFICATION_OUTCOMES)
    for group in ("balances", "positions", "orders", "fills", "trade", "account_trade"):
        if group in ("account_trade", "orders", "fills") and group not in value:
            continue
        checks = value.get(group, {})
        trade = group in {"trade", "account_trade"}
        fields(checks, (), VERIFICATION_MARKETS if trade else VERIFICATION_WALLETS)
        outcomes = {"allowed", "denied", "unknown"} if trade else VERIFICATION_OUTCOMES
        result[group] = {step: choice(outcome, outcomes) for step, outcome in checks.items()}
    return result


def projection(venue, data, now, *, fixture):
    optional = ("source_at", "verification_checks", "loans")
    if venue == "gate":
        optional += ("account_profile", "gate_checks")
    fields(data, ("identity", "permissions", "wallets", "positions", "warnings"), optional)
    return {
        "identity": platform_identity(data["identity"]),
        "permissions": public_permissions(venue, data["permissions"], fixture=fixture),
        "wallets": [_wallet(row, now) for row in _items(data["wallets"])],
        "positions": [_position(row, now) for row in _items(data["positions"])],
        "loans": [_loan(row) for row in _items(data.get("loans", []))],
        "warnings": [_warning(value) for value in _items(data["warnings"])],
        "source_at": _source_time(data.get("source_at"), now),
        "account_profile": choice(data["account_profile"], VENUES[venue][1]) if "account_profile" in data else None,
        "gate_checks": public_gate_checks(data.get("gate_checks")),
        "verification_checks": public_verification_checks(data.get("verification_checks")),
    }
