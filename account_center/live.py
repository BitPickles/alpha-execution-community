"""Public, credential-version-specific evidence for native live strategy selection."""
import re

from monitoring.contracts import SECOND, load

from .contracts import PERMISSION_SOURCES, VERIFICATION_MARKETS


SOURCES = {
    ("gate", "standard"): ("Gate /api/v4/account/main_keys", "SPOT_PAIR_ALLOWLIST"),
    ("gate", "unified"): ("Gate /api/v4/account/main_keys", "SPOT_PAIR_ALLOWLIST"),
    ("bitget", "unified"): ("Bitget /api/v3/account/info", "UTA_TRADING"),
    ("bitget", "standard"): ("Bitget /api/v2/spot/account/info", "BITGET_CLASSIC"),
}
DENIALS = {"PERMISSION_DENIED", "AUTH_INVALID", "IP_RESTRICTED", "PASSPHRASE_INVALID"}
MARKET = re.compile(r"(?=.{1,80}$)@?[A-Za-z0-9]+(?:[./_:\-][A-Za-z0-9]+){0,6}", re.ASCII)


def credential_href(account_id, credential_id):
    return f"#account-detail/{account_id}/credential/{credential_id}"


def verification_window(checks, profile, now):
    """Time window of this exact profile's signed check, independent of its outcome."""
    at = checks.get("sampled_at")
    checked = checks.get("checked_at")
    scope_time = checks.get("scope_at")
    valid_clock = not checks.get("scope_time_invalid")
    if type(scope_time) is int and type(at) is int and type(checked) is int:
        valid_clock = valid_clock and scope_time <= checked + 30 * SECOND
        at = min(at, scope_time)
    expiry = checks.get("key_expires_at") or checks.get("signer_expires_at")
    until = expiry if type(expiry) is int else None
    state = "UNVERIFIED"
    if valid_clock and type(at) is int and type(checked) is int and at <= checked <= now and checks.get("checked_profile") == profile:
        state = "EXPIRED" if until is not None and now >= until else "CURRENT"
    return {"state": state, "checked_at": at, "valid_until": until}


def leg_evidence(mode, account, row, now, product, version, venue, symbol, failure_hint):
    checks = load(row["verification_checks"]) if row["verification_checks"] else {}
    permissions = load(row["permissions"]) if row["permissions"] else {}
    scope = checks.get("live_scope", {})
    expected_source = SOURCES.get((account["venue"], account["profile"]))
    trusted = permissions.get("source") in PERMISSION_SOURCES.get(account["venue"], ())
    trusted_scope = trusted and expected_source is not None and expected_source == (permissions.get("source"), scope.get("coverage"))
    product = product.lower() if isinstance(product, str) else None
    symbol = symbol if isinstance(symbol, str) and MARKET.fullmatch(symbol) else None
    window = verification_window(checks, account["profile"], now)
    # The account receipt belongs to this exact credential generation. Its age describes
    # the observation, while replacements, disabled keys and signer expiry revoke usability.
    saved = window["state"] == "CURRENT"
    href = credential_href(account["id"], row["id"])
    evidence = {
        "accountId": account["id"], "credentialId": row["id"], "credentialVersion": row["generation"],
        "venue": account["venue"], "product": product, "symbol": symbol, "ready": False,
        "checkedAtMs": window["checked_at"], "validUntilMs": window["valid_until"], "reusable": saved,
        "signerExpiresAtMs": checks.get("signer_expires_at"),
        "identity": "UNKNOWN", "read": "UNKNOWN", "trade": "UNKNOWN",
        "coverage": scope.get("coverage") if trusted_scope else None, "source": permissions.get("source") if trusted else None,
        "blockers": [], "href": href,
    }

    def block(code, message):
        evidence["blockers"].append({"code": code, "message": message, "href": href})

    if mode != "PRIVATE_READONLY":
        block("SIMULATION_ONLY", "当前为模拟账户。请从本机账户页录入实盘策略凭据。")
    if venue is not None and venue != account["venue"]:
        block("VENUE_CHANGED", "所选账户与这条腿的交易所不同，请重新选择。")
    if version is not None and (type(version) is not int or version != row["generation"]):
        block("CREDENTIAL_CHANGED", "凭据已变更，请选择新版本并重新核验。")
    if row["state"] != "ACTIVE":
        block("CREDENTIAL_DISABLED", "请在账户页启用这组凭据，或选择其他有效凭据。")
    if product not in VERIFICATION_MARKETS:
        block("PRODUCT_UNSUPPORTED", "所选市场没有适用的交易权限核验。")
    if account["profile"] == "address":
        block("ADDRESS_ONLY", "公开地址只能查看持仓，无法签署交易。")
    if checks.get("permissions") == "SIGNER_NOT_LISTED":
        block("SIGNER_NOT_LISTED", "交易所的有效签名人列表里没有这组 API。")
    if row["verification"] != "VERIFIED" and row["error_code"] not in ("SENSITIVE_PERMISSION", "FUND_SCOPE_UNCONFIRMED"):
        block(row["error_code"] or "VERIFY_REQUIRED", failure_hint or "请在所选凭据页重新测试 API。")
    if not saved and window["state"] != "EXPIRED":
        block("VERIFY_REQUIRED", "账户中心尚未取得这组凭据的身份和读取回执。")
    expiry = checks.get("key_expires_at") or checks.get("signer_expires_at")
    if isinstance(expiry, int) and expiry <= now:
        block("CREDENTIAL_EXPIRED", "交易所报告这组 API 已到期，请在账户中心替换。")
    if (mode != "PRIVATE_READONLY" or row["state"] != "ACTIVE" or version is not None and version != row["generation"]
            or venue is not None and venue != account["venue"] or not saved):
        return evidence
    if checks.get("identity_conflict") or row["error_code"] == "IDENTITY_MISMATCH":
        evidence["identity"] = "DENIED"
    elif (checks.get("authenticated") is True and account["identity_id"]
          and row["identity_id"] == account["identity_id"]):
        evidence["identity"] = "VERIFIED"
    if evidence["identity"] != "VERIFIED":
        block("IDENTITY_UNVERIFIED", "请核对账户或子账户身份，使用该账户自己的 API 重新测试。")
        if evidence["identity"] == "DENIED":
            return evidence
    if product == "spot":
        bank = "unified" if account["profile"] == "unified" or account["venue"] == "okx" else "spot"
        read = checks.get("balances", {}).get(bank)
    else:
        markets = checks.get("positions", {})
        suffix = re.sub(r"[/:_-]", "", (symbol or "").upper())
        settlement = next((kind for token, kind in (("USD1", "perpetual_usd1"), ("USDC", "perpetual_usdc"), ("USD", "perpetual_coin"))
                           if suffix.endswith(token) and kind in markets), None)
        read = markets.get(settlement or product)
    # A partial valuation still proves that the signed account read returned. The native preflight checks funds.
    evidence["read"] = "VERIFIED" if read in {"OK", "PARTIAL"} else "DENIED" if read in DENIALS else "UNKNOWN"
    if evidence["read"] != "VERIFIED":
        block("MARKET_READ_UNVERIFIED", "请检查所选市场的账户读取权限和出口 IP，在账户页重新测试余额或持仓。")
    if trusted and checks.get("permissions") == "OK":
        evidence["trade"] = {"allowed": "VERIFIED", "denied": "DENIED"}.get(
            checks.get("trade", {}).get(product), "UNKNOWN")
    runtime_denials = checks.get("execution_denials", {})
    denial = runtime_denials.get(product)
    if checks.get("account_trade", {}).get(product) == "denied" or denial:
        evidence["trade"] = "DENIED"
    if evidence["trade"] == "DENIED":
        block("TRADE_DENIED", "交易所明确报告这组 API 没有所选市场的交易权限。")
    if symbol and product and product + "/" + symbol.upper().replace("/", "_") in runtime_denials:
        block("PAIR_EXCLUDED", "交易所已拒绝这组 API 在此币对下单。")
    if trusted_scope and scope.get("coverage") == "SPOT_PAIR_ALLOWLIST" and product == "spot":
        if not symbol or "/" not in symbol and "_" not in symbol:
            block("SYMBOL_REQUIRED", "请在策略中选择完整的 Gate 现货币对。")
        elif scope.get("pairs") and symbol.upper().replace("/", "_") not in scope["pairs"]:
            block("PAIR_EXCLUDED", "这组 API 已设置现货交易白名单，其中没有当前币对。")
    elif product == "spot" and not symbol:
        block("SYMBOL_REQUIRED", "请在策略中选择现货品种。")
    evidence["ready"] = not evidence["blockers"]
    return evidence
