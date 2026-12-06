"""A grant to read cached asset facts does not grant access to account management."""

import re

from account_center.contracts import (BALANCE_FIELDS, GATE_CHECK_OUTCOMES, GATE_CHECK_STEPS, PERMISSION_FIELDS,
                                     PERMISSION_SOURCES, VERIFICATION_MARKETS, VERIFICATION_OUTCOMES,
                                     VERIFICATION_WALLETS)
from account_center.live import MARKET, credential_href
from account_center.service import ERRORS
from monitoring.contracts import Problem


def _account(row):
    return {key: row.get(key) for key in (
        "id", "name", "venue", "profile", "asset_status", "connection_status", "last_success_at", "last_attempt_at")}


def _valuation(view):
    return {key: view.get(key) for key in ("status", "currency", "total", "known_total", "missing_assets", "excluded")}


def cached_accounts(runtime, *, include_assets=True, offset=0, limit=None):
    if not include_assets:
        size = limit or 50
        rows = runtime.verification_accounts(offset, size + 1)
        return {"mode": runtime.mode, "source": "ACCOUNT_CENTER_VERIFICATION_CACHE", "href": "#account-management",
                "accounts": rows[:size], "nextOffset": offset + size if len(rows) > size else None}
    summary = runtime.summary()
    rows = summary["accounts"]
    end = offset + limit if limit is not None else len(rows)
    return {"mode": summary["mode"], "source": "ACCOUNT_CENTER_CACHE", "href": "#account-center",
            "accounts": [_account(row) | {"valuation": _valuation(row.get("valuation", {})),
                "holdings": row.get("holdings")} for row in rows[offset:end]],
            "nextOffset": end if end < len(rows) else None}


def cached_snapshot(runtime, account_id, *, offset=0, limit=50):
    if not re.fullmatch(r"ac-[0-9a-f]{32}", account_id):
        raise Problem("账户标识无效。", 400)
    detail = runtime.detail(account_id)
    snapshot = detail["snapshot"]
    # The source already validates wallet/position contracts and marks stale rows.
    # Do not expose its identity, credential list, audit, or strategy bindings here.
    facts = None
    if snapshot is not None:
        facts = {key: snapshot.get(key) for key in ("status", "source", "source_at", "observed_at", "stale", "warnings")}
        wallets, positions = snapshot["wallets"], snapshot["positions"]
        end = offset + limit
        facts["wallets"] = [{key: row.get(key) for key in
                             ("kind", "state", "source", "source_at", "history_at", "equity", "count_mode")}
                            for row in wallets[offset:end]]
        facts["balances"] = []
        count = 0
        for wallet in wallets:
            assets = wallet["assets"]
            for asset in assets[max(0, offset-count):max(0, end-count)]:
                facts["balances"].append({"wallet": wallet["kind"], "state": wallet["state"],
                    "source_at": wallet.get("source_at"), "history_at": wallet.get("history_at"),
                    **{key: asset.get(key) for key in ("asset", *BALANCE_FIELDS)}})
            count += len(assets)
        facts["positions"] = [{key: row.get(key) for key in
            ("symbol", "side", "quantity", "quantity_unit", "notional", "notional_currency", "margin", "mark_price", "liquidation_price", "maintenance_margin",
             "unrealized_pnl", "currency", "source", "source_at")} for row in positions[offset:end]]
        facts["counts"] = {"wallets": len(wallets), "balances": count, "positions": len(positions)}
        loans = snapshot.get("loans") or []
        facts["loans"] = loans[offset:end]
        facts["counts"]["loans"] = len(loans)
        facts["nextOffset"] = end if end < max(facts["counts"].values()) else None
    return {"mode": detail["mode"], "source": "ACCOUNT_CENTER_CACHE", "account": _account(detail["account"]),
            "snapshot": facts, "valuation": _valuation(detail["valuation"]),
            "href": "#account-detail/" + account_id + "/overview"}


def _reference(account_id, row):
    return {"credentialId": row["id"], "generation": row["generation"], "label": row["label"],
            "purpose": row["purpose"], "state": row["state"], "href": credential_href(account_id, row["id"])}


def _stamp(value):
    return value if type(value) is int and 0 < value < 2**53 else None


def _outcomes(raw, keys, allowed):
    return {key: raw[key] for key in keys if isinstance(raw.get(key), str) and raw[key] in allowed}


def cached_verification(runtime, account_id, *, credential_id=None, generation=None, market=None, offset=0, limit=25):
    """Serve a named cache receipt, without calling a provider, opening a key, or enumerating audit records."""
    if not re.fullmatch(r"ac-[0-9a-f]{32}", account_id):
        raise Problem("账户标识无效。", 400)
    if credential_id is not None and not re.fullmatch(r"ak-[0-9a-f]{32}", credential_id):
        raise Problem("凭据标识无效。", 400)
    if (credential_id is None) != (generation is None) or market is not None and credential_id is None:
        raise Problem("查看某次凭据核验需要同时指定 credential_id 和 generation。")
    if market is not None and (set(market) != {"product", "symbol"} or market.get("product") not in VERIFICATION_MARKETS
                               or type(market["symbol"]) is not str or not MARKET.fullmatch(market["symbol"])):
        raise Problem("市场须提供 spot 或 perpetual 与完整的大写交易品种。")
    if credential_id is not None and (offset or limit != 25):
        raise Problem("分页仅用于按账户查看凭据目录。")
    detail = runtime.verification_receipts(account_id, credential_id=credential_id, generation=generation,
                                           market=market, offset=offset, limit=limit)
    account = detail["account"]
    base = dict(source="ACCOUNT_CENTER_VERIFICATION_CACHE", mode=detail["mode"], asOfMs=detail["asOfMs"], account=account)
    if credential_id is None:
        return dict(base, credentials=[_reference(account_id, row) for row in detail["credentials"]],
                    total=detail["total"], nextOffset=offset + limit if offset + limit < detail["total"] else None,
                    href="#account-detail/" + account_id + "/credential")
    row = detail["credential"]
    checks, perms = row.get("verification_checks") or {}, row.get("permissions") or {}
    checked, attempted = _stamp(checks.get("checked_at")), _stamp(row.get("last_attempt_at"))
    window = row.get("live_verification") or {}
    freshness = window.get("state", "LAST_OBSERVED" if checked else "UNVERIFIED")
    error = row.get("error_code") if row.get("error_code") in ERRORS else None
    if row["state"] != "ACTIVE":
        freshness = "INACTIVE"
    elif row["verification"] == "FAILED" and attempted and (not checked or checked < attempted):
        freshness = "SUPERSEDED"
    permission_check = checks.get("permissions")
    if account["venue"] == "aster" and permission_check == "SIGNER_EXPIRED" and freshness not in {"INACTIVE", "SUPERSEDED"}:
        freshness = "EXPIRED"
    source = perms.get("source")
    verified_source = (isinstance(source, str) and permission_check == "OK"
                       and (source in PERMISSION_SOURCES.get(account["venue"], ())
                            or source == "FIXTURE" and detail["mode"] == "FIXTURE"))
    address = account["venue"] == "hyperliquid"
    auth = ("NOT_APPLICABLE" if address else
            "DENIED" if checks.get("identity_conflict") or error in {"AUTH_INVALID", "PASSPHRASE_INVALID", "IDENTITY_MISMATCH", "SIGNER_EXPIRED", "KEY_EXPIRED"}
            else "VERIFIED" if checks.get("authenticated") is True else "UNKNOWN")
    facts = dict(authentication=auth, permissionLookup=permission_check if permission_check in VERIFICATION_OUTCOMES else "UNCONFIRMED",
                 permissionSource=source if verified_source else None,
                 permissions=_outcomes(perms, PERMISSION_FIELDS, {"allowed", "denied", "unknown"}) if verified_source else {},
                 balances=_outcomes(checks.get("balances") or {}, VERIFICATION_WALLETS, VERIFICATION_OUTCOMES),
                 orders=_outcomes(checks.get("orders") or {}, VERIFICATION_WALLETS, VERIFICATION_OUTCOMES),
                 fills=_outcomes(checks.get("fills") or {}, VERIFICATION_WALLETS, VERIFICATION_OUTCOMES),
                 positions=_outcomes(checks.get("positions") or {}, VERIFICATION_WALLETS, VERIFICATION_OUTCOMES),
                 tradeByMarket=_outcomes(checks.get("trade") or {}, VERIFICATION_MARKETS, {"allowed", "denied", "unknown"})
                               if verified_source else {})
    if address:
        facts["addressVerified"] = bool(checks.get("address_verified") or (
            checks.get("authenticated") and permission_check == "NOT_APPLICABLE"))
    if account["venue"] == "aster" and _stamp(checks.get("signer_expires_at")):
        facts["signerExpiresAtMs"] = checks["signer_expires_at"]
    if type(checks.get("ip_bound")) is bool:
        facts["ipBound"] = checks["ip_bound"]
    if _stamp(checks.get("key_expires_at")):
        facts["keyExpiresAtMs"] = checks["key_expires_at"]
    if checks.get("execution_denials"):
        facts["executionDenials"] = checks["execution_denials"]
    if checks.get("account_trade") and account["venue"] == "binance":
        facts["accountTradeByMarket"] = _outcomes(checks["account_trade"], VERIFICATION_MARKETS, {"allowed", "denied", "unknown"})
    if verified_source and source == "Bitget /api/v3/account/info":
        within = checks.get("internal_transfer")
        if within in {"allowed", "denied", "unknown"}:
            facts["internalTransfer"] = within
        elif (checks.get("live_scope") or {}).get("restricted"):
            facts["internalTransfer"] = "allowed"
    if account["venue"] == "gate":
        facts["gate"] = {}
        for step in GATE_CHECK_STEPS:
            observation = (row.get("gate_checks") or {}).get(step) or {}
            status, outcome = observation.get("status"), observation.get("outcome")
            if outcome in GATE_CHECK_OUTCOMES:
                facts["gate"][step] = {"outcome": outcome, "httpStatus": status if type(status) is int and 100 <= status <= 599 else None}
    ref = _reference(account_id, row)
    result = dict(base, credential=ref, observation=facts, freshness=freshness, checkedAtMs=checked,
                  sampledAtMs=_stamp(window.get("checked_at")) or _stamp(checks.get("sampled_at")),
                  validUntilMs=_stamp(window.get("valid_until")),
                  lastAttemptAtMs=attempted, lastError=error,
                  ownerAction={"kind": "OPEN_CREDENTIAL", "label": "在账户页核对这组凭据", "href": ref["href"]})
    if market is not None:
        evidence = detail["market"]
        result["market"] = {**market, **{name: evidence.get(name) for name in
            ("identity", "read", "trade", "coverage", "ready", "checkedAtMs", "validUntilMs")},
            "blockers": [item["code"] if item["code"] in MARKET_BLOCKERS else "EVIDENCE_UNAVAILABLE"
                         for item in evidence.get("blockers", ())]}
    return result


MARKET_BLOCKERS = set(ERRORS) | {
    "SIMULATION_ONLY", "VENUE_CHANGED", "CREDENTIAL_DISABLED", "READ_ONLY_PURPOSE", "PRODUCT_UNSUPPORTED",
    "PROFILE_UNSUPPORTED", "VERIFY_REQUIRED", "VERIFY_EXPIRED", "MARKET_READ_UNVERIFIED", "TRADE_DENIED",
    "TRADE_UNVERIFIED", "SCOPES_UNSUITABLE", "IP_ALLOWLIST_UNVERIFIED", "SYMBOL_REQUIRED", "PAIR_UNVERIFIED",
    "PAIR_EXCLUDED", "CREDENTIAL_EXPIRED",
}
