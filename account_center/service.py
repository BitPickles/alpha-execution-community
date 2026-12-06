"""Account and credential lifecycle. This module only manages local projections."""

from collections import defaultdict
from contextlib import contextmanager
from hmac import compare_digest
import re
import sys
import time
from threading import BoundedSemaphore, Lock

from monitoring.contracts import MINUTE, SECOND, Problem, choice, dump, fields, identifier, load, now_ms, text_value
from monitoring.storage import rows

from .contracts import (
    FRESH_FOR, PERMISSION_FIELDS, UNKNOWN_PERMISSIONS, VENUES, projection, validate_materials, venue_catalog,
)
from .live import MARKET, credential_href, leg_evidence, verification_window
from .holdings import account_holdings, snapshot_loans, venue_holdings
from .valuation import value_accounts
from .store import AccountStore, new_id
from .vault import VaultError, current_user_vault


ERRORS = {
    "AUTH_INVALID": "凭据认证失败，请核对 API Key 和 Secret",
    "AUTH_SCOPE_UNCONFIRMED": "交易所回执未能确认这组凭据的权限，请核对账户环境和 API 设置",
    "ACCESS_BLOCKED": "交易所拦截了请求，未返回具体权限原因",
    "CLOCK_SKEW": "请求时间超出交易所窗口，请校准本机时间后复测",
    "ENVIRONMENT_MISMATCH": "API 所属环境与当前连接不一致，请核对正式站、模拟盘和注册地区",
    "ACCOUNT_PREREQUISITE": "Aster 回执显示主钱包尚未满足入金前置条件",
    "SIGNER_NOT_LISTED": "Aster 的授权列表里没有找到当前 API 钱包，请核对主钱包与 Agent 的绑定",
    "SIGNER_EXPIRED": "Aster 的 API 钱包授权已过期，请在 Aster 更新授权后复测",
    "KEY_EXPIRED": "交易所确认这把 API Key 已过期，请在账户页替换后复测",
    "ADDRESS_IS_AGENT": "这是 Hyperliquid API 钱包地址，请填写要观察的主账户、子账户或金库地址",
    "ADDRESS_NOT_FOUND": "Hyperliquid 尚未识别这个账户地址，请核对地址",
    "PASSPHRASE_INVALID": "交易所拒绝 Passphrase，请核对原配置",
    "IP_RESTRICTED": "交易所 IP 白名单不匹配，请核对服务出口 IP",
    "PERMISSION_DENIED": "交易所拒绝了本次读取请求",
    "READ_SCOPE_DISABLED": "当前凭据的权限回执显示读取开关未开启",
    "FUND_SCOPE_UNCONFIRMED": "Bitget 回执中的读写类型和资金权限标记无法共同确认这组 API 的资金权限",
    "RATE_LIMIT": "交易所限流，请稍后手动重试",
    "UNAVAILABLE": "交易所账户接口暂时不可用",
    "UNSUPPORTED": "当前账户类型或接口不受支持",
    "INVALID_RESPONSE": "交易所账户响应无法核验",
    "WRITE_PERMISSION": "凭据含写入权限，请另用只读凭据查询资产",
    "SENSITIVE_PERMISSION": "凭据含划转或提现权限",
    "VAULT_UNAVAILABLE": ("请在 macOS「钥匙串访问」解锁登录钥匙串，然后在账户页重新测试 API。"
                          if sys.platform == "darwin" else "当前 Windows 用户无法打开受保护的凭据"),
    "IDENTITY_MISMATCH": "凭据指向其他账户或子账户，请在对应账户下添加",
    "IDENTITY_UNVERIFIED": "无法证明凭据属于这个已核验账户",
    "DATA_STALE": "交易所账户响应已过期，保留上次成功记录",
    "DATA_MISSING": "交易所未提供可确认的资产数据",
    "CREDENTIAL_CHANGED": "原采集凭据已变更，等待重新验证并查询",
    "ACCOUNT_PROFILE_CHANGED": "交易所账户类型已更新，请刷新资产",
}
TERMINAL_READ_ERRORS = {
    "SIGNER_EXPIRED", "SIGNER_NOT_LISTED", "ADDRESS_IS_AGENT", "ADDRESS_NOT_FOUND", "ENVIRONMENT_MISMATCH", "KEY_EXPIRED",
    "AUTH_INVALID", "PASSPHRASE_INVALID", "IP_RESTRICTED", "IDENTITY_MISMATCH",
}
MODES = {"FIXTURE", "PRIVATE_READONLY"}
PURPOSES = {"READ_ONLY", "STRATEGY_REFERENCE"}
SCOPES = {"OBSERVE_ONLY", "PRODUCTION_REFERENCE"}
REFRESH_GAP = 15 * SECOND
VERIFY_GAP = 5 * SECOND
MAX_RETRY = 15 * MINUTE


class ProviderError(RuntimeError):
    """Transport and provider failures carry only a stable public code."""

    def __init__(self, code, *, gate_checks=None, verification_checks=None):
        self.code = code if isinstance(code, str) and code in ERRORS else "UNAVAILABLE"
        self.gate_checks = gate_checks
        self.verification_checks = verification_checks
        super().__init__(ERRORS[self.code])


def _error(code):
    return {"error_code": code, "error": ERRORS.get(code)}


def _permissions(row):
    return load(row["permissions"]) if row["permissions"] else UNKNOWN_PERMISSIONS.copy()


def _scopes_verified(permissions):
    return bool(permissions["source"]) and all(permissions[key] != "unknown" for key in PERMISSION_FIELDS)


def _identity_matches(account, row):
    return account["identity_id"] == row["identity_id"]


def _verified_active(account, row):
    return row["state"] == "ACTIVE" and row["verification"] == "VERIFIED" and _identity_matches(account, row)


def _can_query_assets(account, row, permissions=None):
    if row["state"] != "ACTIVE" or row["verification"] != "VERIFIED":
        return False
    if row["identity_id"] is not None and not _identity_matches(account, row):
        return False
    permissions = _permissions(row) if permissions is None else permissions
    return permissions["read"] != "denied"


def _can_read_assets(account, row, permissions=None):
    permissions = _permissions(row) if permissions is None else permissions
    return (_identity_matches(account, row) and permissions["read"] == "allowed"
            and _can_query_assets(account, row, permissions))


def _can_reference_production(account, row, now, permissions=None):
    if not account["identity_id"] or not _verified_active(account, row) or account["profile"] == "address":
        return False
    permissions = _permissions(row) if permissions is None else permissions
    return permissions["read"] == "allowed" and permissions["trade"] != "denied"


def _current_credential(account, row, now):
    # Old versions marked a usable Key as unsuitable solely because it could also write.
    if row["verification"] == "VERIFIED" and row["error_code"] in {"WRITE_PERMISSION", "SENSITIVE_PERMISSION", "FUND_SCOPE_UNCONFIRMED"}:
        row = dict(row, error_code=None)
    checks = load(row["verification_checks"]) if row["verification_checks"] else {}
    key_expiry = checks.get("key_expires_at")
    if row["verification"] == "VERIFIED" and type(key_expiry) is int and key_expiry <= now:
        return dict(row, verification="FAILED", error_code="KEY_EXPIRED")
    if account["venue"] != "aster" or row["verification"] != "VERIFIED":
        return row
    permissions = _permissions(row)
    if permissions["source"] != "Aster /fapi/v3/agent":
        return row
    expires = checks.get("signer_expires_at")
    if type(expires) is int and expires > now:
        return row
    # Earlier receipts did not store an expiry. Keep their reads and ask for fresh scope evidence.
    result = dict(row)
    result["permissions"] = dump(UNKNOWN_PERMISSIONS | {"read": permissions["read"]})
    outcome = "SIGNER_EXPIRED" if type(expires) is int else "UNCONFIRMED"
    result["verification_checks"] = dump(checks | {"permissions": outcome, "trade": {}})
    if outcome == "SIGNER_EXPIRED":
        result.update(verification="FAILED", error_code=outcome)
    return result


def _credential_view(account, row, now):
    permissions = _permissions(row)
    checks = load(row["verification_checks"]) if row["verification_checks"] else None
    if account["venue"] == "hyperliquid":
        permissions = UNKNOWN_PERMISSIONS | {"read": permissions["read"]}
        if checks and checks.get("permissions") == "NOT_APPLICABLE":
            # Older address probes used "authenticated" for a public lookup.
            if checks.pop("authenticated", False):
                checks["address_verified"] = True
            checks["trade"] = {}
    result = {key: row[key] for key in (
        "id", "label", "purpose", "state", "generation", "verification", "verified_at", "last_attempt_at", "created_at", "updated_at")}
    return result | _error(row["error_code"]) | {
        "permissions": permissions,
        "permissions_verified": _verified_active(account, row) and _scopes_verified(permissions),
        "usable_for_assets": _can_read_assets(account, row, permissions),
        "asset_query_available": _can_query_assets(account, row, permissions),
        "production_reference_allowed": _can_reference_production(account, row, now, permissions),
        "gate_checks": load(row["gate_checks"]) if row["gate_checks"] else None,
        "verification_checks": checks,
        "live_verification": verification_window(checks or {}, account["profile"], now),
    }


def _snapshot_view(account, snapshot, credentials, now):
    if snapshot is None:
        return None
    current = next((row for row in credentials if row["id"] == snapshot["credential_id"]), None)
    data = load(snapshot["body"])
    data["loans"] = snapshot_loans(account["venue"], data)
    observed_identity = data.pop("identity_id", None)
    at = snapshot["observed_at"]
    source_at = data["source_at"] or at
    code = account["error_code"]
    if code is None:
        if observed_identity != account["identity_id"]:
            code = "IDENTITY_UNVERIFIED"
        elif not (current and current["generation"] == snapshot["credential_generation"] and _can_read_assets(account, current)):
            code = current["error_code"] if current and current["error_code"] else "CREDENTIAL_CHANGED"
        elif not (0 <= now - at <= FRESH_FOR and -30 * SECOND <= now - source_at <= FRESH_FOR):
            code = "DATA_STALE"
    stale = code is not None
    incomplete = (any(wallet["state"] != "ok" for wallet in data["wallets"])
                  or any(warning.startswith("POSITIONS_") for warning in data["warnings"]))
    return data | _error(code) | {
        "source": VENUES[account["venue"]][0],
        "observed_at": at,
        "last_success_at": at,
        "stale": stale,
        "status": "STALE" if stale else "PARTIAL" if incomplete else "CURRENT",
        "verified": bool(observed_identity and observed_identity == account["identity_id"]),
    }


def _account_view(row, snapshot, credentials):
    can_query = any(_can_query_assets(row, cred) for cred in credentials)
    active = [cred for cred in credentials if cred["state"] == "ACTIVE"]
    connection_code = next((cred["error_code"] for cred in active if cred["error_code"] in TERMINAL_READ_ERRORS), None)
    if any(cred["verification"] == "VERIFIED" and cred["error_code"] not in TERMINAL_READ_ERRORS for cred in active):
        connection = "CONNECTED"
        connection_code = None
    elif any(cred["verification"] == "FAILED" or cred["error_code"] for cred in active):
        connection = "ERROR"
        connection_code = connection_code or next((cred["error_code"] for cred in active if cred["error_code"]), None)
    else:
        connection = "DISABLED" if credentials and not active else "UNVERIFIED"
    if snapshot is not None:
        state = {"STALE": "STALE", "PARTIAL": "PARTIAL", "CURRENT": "CONNECTED"}[snapshot["status"]]
    elif row["error_code"] or any(cred["error_code"] for cred in credentials if cred["state"] == "ACTIVE"):
        state = "ERROR"
    elif credentials and all(cred["state"] == "DISABLED" for cred in credentials):
        state = "DISABLED"
    elif can_query:
        state = "CONNECTED"
    else:
        state = "UNVERIFIED"
    code = snapshot["error_code"] if snapshot is not None else row["error_code"]
    if code is None and state == "ERROR":
        code = next((cred["error_code"] for cred in credentials if cred["state"] == "ACTIVE" and cred["error_code"]), None)
    identity = row["identity_id"]
    return {key: row[key] for key in ("id", "name", "venue", "profile", "created_at", "updated_at")} | _error(code) | {
        "status": state,
        "connection_status": connection,
        "connection_error_code": connection_code,
        "connection_error": ERRORS.get(connection_code),
        "asset_query_available": can_query,
        "asset_status": snapshot["status"] if snapshot else "ERROR" if row["error_code"] else "NOT_QUERIED",
        "last_attempt_at": row["last_asset_attempt_at"],
        "last_success_at": snapshot["observed_at"] if snapshot else None,
        "next_refresh_at": row["next_refresh_at"],
        "identity": {"id": identity, "uid": identity, "parent_uid": row["parent_identity_id"],
                     "kind": row["identity_kind"], "verified": identity is not None},
    }


def _safe_snapshot(data, now):
    wallets = data["wallets"]
    if not any(wallet["state"] in {"ok", "partial"} and wallet["count_mode"] != "EXCLUDED" for wallet in wallets):
        raise ProviderError("DATA_MISSING")
    times = [wallet["source_at"] for wallet in wallets if wallet["source_at"] is not None]
    if data["source_at"] is not None:
        times.append(data["source_at"])
    at = min(times, default=None)
    if at is not None and now - at > FRESH_FOR:
        raise ProviderError("DATA_STALE")
    return {"wallets": wallets, "positions": data["positions"], "loans": data["loans"], "warnings": data["warnings"], "source_at": at}


def _with_wallet_history(snapshot, previous):
    if previous is None:
        return snapshot
    old_snapshot = load(previous["body"])
    if not snapshot["identity_id"] or snapshot["identity_id"] != old_snapshot.get("identity_id"):
        return snapshot
    prior = {(wallet["kind"], wallet["source"]): wallet for wallet in old_snapshot["wallets"]}
    wallets = []
    for wallet in snapshot["wallets"]:
        old = prior.get((wallet["kind"], wallet["source"]))
        if (wallet["state"] == "error" and old
                and (old["state"] in {"ok", "partial"} or old.get("history_at"))):
            wallet = dict(wallet, assets=old["assets"], equity=old["equity"], source_at=old["source_at"],
                          history_at=old.get("history_at") or previous["observed_at"])
        wallets.append(wallet)
    return dict(snapshot, wallets=wallets)


def _without_materials(data, materials):
    # Identity inputs are projected to opaque aliases before they reach SQLite.
    visible = dump({key: data[key] for key in ("wallets", "positions", "loans", "warnings", "verification_checks")})
    if any(value in visible for value in materials.values() if len(value) >= 8):
        raise ProviderError("INVALID_RESPONSE")
    return data


def _require_owner(who):
    if who.role != "owner":
        raise Problem("当前身份不能管理账户中心", 403)


def _retry_delay(failures):
    return min(MAX_RETRY, (30 * SECOND) << min(5, max(0, failures - 1)))


class AccountCenter:
    def __init__(self, directory, *, mode, auth, provider, strategies, valuation, clock=now_ms, vault=None, quotes=None):
        self.mode = choice(mode, MODES)
        self.auth = auth
        self.provider = provider
        self.strategies = strategies
        self.valuation = valuation
        self.quotes = quotes
        self.clock = clock
        self.vault = current_user_vault() if vault is None else vault
        self._store_directory = directory
        self._store_lock = Lock()
        from .mac_vault import MacKeychainVault
        self._store = None if isinstance(self.vault, MacKeychainVault) else AccountStore(directory, mode, self.vault)
        self._network_slots = BoundedSemaphore(4)

    @property
    def store(self):
        # A locked login keychain must not prevent the strategy and execution services from starting.
        if self._store is None:
            with self._store_lock:
                if self._store is None:
                    try:
                        self._store = AccountStore(self._store_directory, self.mode, self.vault)
                    except VaultError as error:
                        raise Problem(str(error), 503) from None
        return self._store

    @staticmethod
    def _account(db, account_id):
        row = db.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
                         (identifier(account_id),)).fetchone()
        if row is None:
            raise Problem("未找到账户", 404)
        return row

    @staticmethod
    def _credential(db, account_id, credential_id):
        row = db.execute("""SELECT * FROM credentials WHERE id=? AND account_id=? AND state!='DELETED'""",
                         (identifier(credential_id), account_id)).fetchone()
        if row is None:
            raise Problem("未找到凭据", 404)
        return row

    def _strategy_map(self):
        return {identifier(row["id"]): text_value(row["name"], 120) for row in self.strategies()}

    def catalog(self):
        return {"venues": venue_catalog(), "strategies": [
            {"id": strategy_id, "name": name} for strategy_id, name in self._strategy_map().items()]}

    def _account_entries(self, now):
        with self.store.connect(read=True) as db:
            accounts = rows(db, "SELECT * FROM accounts WHERE deleted_at IS NULL ORDER BY venue,created_at,id")
            snapshots = {row["account_id"]: row for row in rows(db, "SELECT * FROM snapshots")}
            credentials = defaultdict(list)
            for row in rows(db, "SELECT * FROM credentials WHERE state!='DELETED' ORDER BY created_at,id"):
                credentials[row["account_id"]].append(row)
        entries = []
        for account in accounts:
            available = [_current_credential(account, cred, now) for cred in credentials[account["id"]]]
            snapshot = _snapshot_view(account, snapshots.get(account["id"]), available, now)
            view = _account_view(account, snapshot, available)
            view["credentials"] = [_credential_view(account, cred, now) for cred in available]
            entries.append((view, snapshot))
        return entries

    def account_rows(self):
        return [account for account, _ in self._account_entries(self.clock())]

    def live_candidates(self):
        """Owner's local selection list. Reading this list never opens a credential."""
        with self.store.connect(read=True) as db:
            accounts = {row["id"]: {"accountId": row["id"], "name": row["name"], "venue": row["venue"],
                                    "profile": row["profile"], "credentials": []}
                        for row in db.execute("SELECT id,name,venue,profile FROM accounts WHERE deleted_at IS NULL "
                                              "ORDER BY venue,name,id")}
            for row in db.execute("SELECT id,account_id,label,purpose,state,generation FROM credentials "
                                  "WHERE state!='DELETED' ORDER BY created_at,id"):
                account = accounts.get(row["account_id"])
                if account:
                    account["credentials"].append({
                        "credentialId": row["id"], "credentialVersion": row["generation"],
                        "label": row["label"], "purpose": row["purpose"], "state": row["state"],
                        "href": credential_href(account["accountId"], row["id"]),
                    })
        return {"accounts": list(accounts.values())}

    def verification_accounts(self, offset, limit):
        with self.store.connect(read=True) as db:
            return rows(db, """SELECT id,name,venue,profile FROM accounts WHERE deleted_at IS NULL
                               ORDER BY venue,created_at,id LIMIT ? OFFSET ?""",(limit,offset))

    def verification_receipts(self, account_id, *, credential_id=None, generation=None, market=None, offset=0, limit=25):
        """Read a credential directory or one saved check and market assessment in the same transaction."""
        with self.store.connect(read=True) as db:
            account = db.execute("SELECT id,name,venue,profile,identity_id FROM accounts WHERE id=? AND deleted_at IS NULL",
                                 (identifier(account_id),)).fetchone()
            if account is None:
                raise Problem("未找到账户", 404)
            at = self.clock()
            result = dict(mode=self.mode, asOfMs=at, account={key: account[key] for key in ("id", "name", "venue", "profile")})
            if credential_id is None:
                total = db.execute("SELECT count(*) FROM credentials WHERE account_id=? AND state!='DELETED'",
                                   (account_id,)).fetchone()[0]
                page = rows(db, """SELECT id,label,purpose,state,generation FROM credentials
                                   WHERE account_id=? AND state!='DELETED' ORDER BY created_at,id LIMIT ? OFFSET ?""",
                            (account_id, limit, offset))
                return dict(result, credentials=page, total=total)
            row = db.execute("""SELECT id,label,purpose,state,generation,verification,verified_at,last_attempt_at,
                                created_at,updated_at,error_code,gate_checks,verification_checks,permissions,identity_id
                                FROM credentials WHERE account_id=? AND id=? AND state!='DELETED'""",
                             (account_id, identifier(credential_id))).fetchone()
            if row is None:
                raise Problem("所选凭据不在这个账户中。", 404)
            if row["generation"] != generation:
                raise Problem("凭据已换代，请从此账户重新读取凭据目录和版本。", 409)
            result["credential"] = _credential_view(account, _current_credential(account, row, at), at)
            if market is not None:
                result["market"] = self._live_selection(db, account_id, credential_id, market["product"], generation,
                                                       account["venue"], market["symbol"], now=at)
            return result

    def _live_selection(self, db, account_id, credential_id, product, version, venue, symbol, *, now=None):
        account_id, credential_id = identifier(account_id), identifier(credential_id)
        account = db.execute("SELECT id,venue,profile,identity_id FROM accounts WHERE id=? AND deleted_at IS NULL",
                             (account_id,)).fetchone()
        row = db.execute("""SELECT id,generation,state,purpose,verification,verification_checks,permissions,
                            identity_id,live_identity,error_code FROM credentials WHERE account_id=? AND id=?
                            AND state!='DELETED'""", (account_id, credential_id)).fetchone() if account else None
        if row is None:
            href = f"#account-detail/{account_id}/credential" if account else "#accounts"
            return {"accountId": account_id, "credentialId": credential_id, "credentialVersion": None,
                    "venue": account["venue"] if account else None, "product": product, "symbol": None,
                    "ready": False, "identity": "UNKNOWN", "read": "UNKNOWN", "trade": "UNKNOWN",
                    "checkedAtMs": None, "validUntilMs": None, "coverage": None, "source": None, "href": href,
                    "blockers": [{"code": "CREDENTIAL_MISSING", "message": "所选账户或凭据已不存在，请重新选择。", "href": href}]}
        return leg_evidence(self.mode, account, row, self.clock() if now is None else now, product, version, venue, symbol,
                            ERRORS.get(row["error_code"]))

    def live_leg_evidence(self, account_id, credential_id, product, *, credential_version=None, venue=None, symbol=None):
        with self.store.connect(read=True) as db:
            return self._live_selection(db, account_id, credential_id, product, credential_version, venue, symbol)

    def record_trade_denial(self, account_id, credential_id, generation, product, code, *, symbol=None):
        """Persist only a classified exchange rejection from an order for this exact binding."""
        if code not in {"TRADE_DENIED", "PAIR_EXCLUDED", "AUTH_INVALID", "KEY_EXPIRED", "IP_RESTRICTED", "PASSPHRASE_INVALID"}:
            return False
        product = str(product).lower()
        if product not in {"spot", "perpetual"} or type(generation) is not int:
            return False
        if code == "PAIR_EXCLUDED":
            symbol = str(symbol or "").upper().replace("/", "_")
            if not MARKET.fullmatch(symbol):
                return False
        with self.store.connect(write=True) as db:
            row = db.execute("""SELECT verification_checks,error_code FROM credentials
                WHERE id=? AND account_id=? AND generation=? AND state='ACTIVE'""",
                (credential_id, account_id, generation)).fetchone()
            if row is None:
                return False
            now = self.clock()
            if code in {"TRADE_DENIED", "PAIR_EXCLUDED"}:
                checks = load(row["verification_checks"]) if row["verification_checks"] else {}
                denials = checks.setdefault("execution_denials", {})
                scope = product + "/" + symbol if code == "PAIR_EXCLUDED" else product
                if scope in denials:
                    return True
                denials[scope] = {"code": code, "at": now}
                db.execute("UPDATE credentials SET verification_checks=?,updated_at=? WHERE id=?",
                           (dump(checks), now, credential_id))
            else:
                if row["error_code"] == code:
                    return True
                db.execute("UPDATE credentials SET verification='FAILED',error_code=?,updated_at=? WHERE id=?",
                           (code, now, credential_id))
            self.store.audit(db, account_id, "TRADE_REJECTED", "execution", now, credential_id, code)
        return True

    @contextmanager
    def _fenced_live_bindings(self, legs, challenge, lease_until_ms=None, *, for_install=False, original_read=False):
        from experiments.openai_arbitrage.workspace_binding import credential_identity, credential_proof
        if not isinstance(challenge, str) or not re.fullmatch("[0-9a-f]{64}", challenge):
            raise Problem("实盘策略绑定请求无效")
        if isinstance(legs, dict) and all(type(leg) is dict and leg.get("venue") == key for key, leg in legs.items()):
            legs = list(legs.values())
        if (not isinstance(legs, (list, tuple)) or len(legs) != 2
                or any(type(leg) is not dict or not isinstance(leg.get("venue"), str) for leg in legs)
                or {leg.get("venue") for leg in legs} != {"gate", "bitget"}):
            raise Problem("请选择两家交易所各自的账户和凭据")
        proofs, protected, principals = {}, {}, {}
        try:
            # Keys saved by older versions as "read only" may lack the encrypted exchange UID.
            # Recover that missing identity once through an ordinary signed balance read.
            if for_install:
                for leg in legs:
                    with self.store.connect(read=True) as db:
                        old = db.execute("""SELECT live_principal FROM credentials WHERE id=? AND account_id=?
                            AND generation=? AND state='ACTIVE' AND verification='VERIFIED'""",
                            (leg.get("credentialId"),leg.get("accountId"),leg.get("credentialVersion",leg.get("generation")))).fetchone()
                    if old is not None and not old["live_principal"]:
                        evidence = self.live_leg_evidence(leg["accountId"], leg["credentialId"], leg.get("product"),
                            credential_version=leg.get("credentialVersion",leg.get("generation")), venue=leg["venue"], symbol=leg.get("symbol"))
                        if not evidence["ready"]:
                            raise Problem(evidence["blockers"][0]["message"], 409)
                        self._probe("workspace-identity", leg["accountId"], leg["credentialId"], operation="fetch",
                                    selection=(leg["venue"],leg.get("credentialVersion",leg.get("generation"))))
            # A replace, disable, delete, or new verification cannot cross the native handoff.
            with self.store.connect(write=True) as db:
                deadline = None
                for leg in legs:
                    version = leg.get("credentialVersion", leg.get("generation"))
                    if type(version) is not int or version != leg.get("generation", version):
                        raise Problem("请重新选择当前版本的策略凭据", 409)
                    venue = leg["venue"]
                    evidence = self._live_selection(db, leg.get("accountId"), leg.get("credentialId"), leg.get("product"),
                                                    version, venue, leg.get("symbol"))
                    if not evidence["ready"]:
                        raise Problem(evidence["blockers"][0]["message"], 409)
                    row = db.execute("SELECT material,live_identity,live_principal FROM credentials WHERE id=?",
                                     (leg["credentialId"],)).fetchone()
                    if not row["live_identity"] or not row["live_principal"]:
                        raise Problem("当前回执缺少交易所账户身份，无法准备这组凭据。", 409)
                    if original_read and not db.execute("""SELECT 1 FROM prepared_credential_scopes
                            WHERE credential_id=? AND generation=? AND scope=?""",(leg['credentialId'],version,challenge)).fetchone():
                        raise Problem("本组凭据与已准备的策略范围不符，请核对账户", 409)
                    codec = self.store.envelopes
                    protected[venue] = load(codec.unseal(leg["credentialId"], row["material"]))
                    proofs[venue] = credential_proof(venue, protected[venue], challenge, row["live_identity"])
                    if for_install or original_read:
                        principal = codec.unseal(f"live-account/{leg['credentialId']}/{version}",
                                                 row["live_principal"]).decode("ascii")
                        if not compare_digest(credential_identity(venue, protected[venue], principal), row["live_identity"]):
                            raise Problem("实盘账户身份已变更，请重新测试所选凭据", 409)
                        principals[venue] = principal
                    until = evidence.get("signerExpiresAtMs") if evidence.get("reusable") else evidence["validUntilMs"]
                    if until is not None:
                        deadline = until if deadline is None else min(deadline, until)
                now = self.clock()
                if deadline is not None and now >= deadline:
                    raise Problem("凭据核验已过期，请在账户页重新测试 API", 409)
                if lease_until_ms is not None:
                    if (type(lease_until_ms) is not int or not now < lease_until_ms <= now + 2 * SECOND
                            or deadline is not None and lease_until_ms > deadline):
                        raise Problem("本次凭据绑定已过期，请重新取得运行授权", 409)
                    db.executemany("UPDATE credentials SET live_lease_until=MAX(live_lease_until,?) WHERE id=?",
                                   [(lease_until_ms, leg["credentialId"]) for leg in legs])
                    # Persist before the native process can receive its proof, even if its reply or our process is lost.
                    db.commit()
                yield proofs, protected, principals
                if for_install:
                    # Each successful protected handoff authorizes original-order reads for its exact pair of versions.
                    db.executemany("""INSERT OR IGNORE INTO prepared_credential_scopes(credential_id,generation,scope)
                        VALUES(?,?,?)""", [(leg['credentialId'],leg.get('credentialVersion',leg.get('generation')),challenge) for leg in legs])
        except VaultError:
            raise Problem(ERRORS["VAULT_UNAVAILABLE"], 503) from None
        finally:
            for values in protected.values():
                values.clear()
            protected.clear()
            principals.clear()

    @contextmanager
    def hold_live_legs(self, legs, *, challenge, lease_until_ms=None):
        """Internal native confirmation. Only one-use challenge proofs leave the account service."""
        with self._fenced_live_bindings(legs, challenge, lease_until_ms) as (proofs, _, __):
            yield proofs

    def handoff_live_legs(self, legs, *, challenge, install, original_read=False):
        """Private transfer to the same-host installer or the sealed reader of an already prepared scope."""
        with self._fenced_live_bindings(legs, challenge, for_install=not original_read, original_read=original_read) as (_, materials, principals):
            credentials = {venue: {"api_key": data["apiKey"], "api_secret": data["secret"],
                                   **({"passphrase": data["passphrase"]} if venue == "bitget" else {})}
                           for venue, data in materials.items()}
            try:
                install(credentials, principals)
            finally:
                for values in credentials.values():
                    values.clear()

    def refresh_live_legs(self, legs):
        """Compatibility with older workers. The next use checks the saved version and actual expiry."""
        return None

    def _settle_live_lease(self, db, account_id, credential_id=None):
        # Called under BEGIN IMMEDIATE: no newer lease can be issued while the owner changes the binding.
        if credential_id is None:
            value = db.execute("SELECT MAX(live_lease_until) FROM credentials WHERE account_id=?", (account_id,)).fetchone()[0]
        else:
            value = db.execute("SELECT live_lease_until FROM credentials WHERE id=? AND account_id=?",
                               (credential_id, account_id)).fetchone()[0]
        if not value or value <= self.clock():
            return
        delay = value - self.clock()
        if delay > 2 * SECOND:
            raise Problem("本机时钟发生变化，请校准时间后重试", 409)
        time.sleep(max(0, delay) / SECOND)
        if self.clock() < value:
            raise Problem("凭据变更等待本机运行授权结束，请稍后重试", 409)

    def summary(self):
        now = self.clock()
        entries = self._account_entries(now)
        prices = self.quotes(now) if self.quotes and entries else {}
        for account, snapshot in entries:
            account["holdings"] = account_holdings(snapshot, prices)
            account["valuation"] = (value_accounts([(account, snapshot)], now, prices) if self.quotes
                                    else self.valuation([(account, snapshot)], now))
        accounts = [account for account, _ in entries]
        return {"mode": self.mode, "accounts": accounts, "venues": venue_holdings(accounts)}

    def detail(self, account_id):
        now = self.clock()
        with self.store.connect(read=True) as db:
            account = self._account(db, account_id)
            credentials = rows(db, """SELECT * FROM credentials WHERE account_id=? AND state!='DELETED'
                                      ORDER BY created_at,id""", (account_id,))
            snapshots = db.execute("SELECT * FROM snapshots WHERE account_id=?", (account_id,)).fetchone()
            bindings = rows(db, """SELECT * FROM strategy_bindings WHERE account_id=? ORDER BY created_at,id""",
                            (account_id,))
            audit = rows(db, """SELECT action,actor,at,target_id,error_code FROM account_audit
                                  WHERE account_id=? ORDER BY seq DESC LIMIT 50""", (account_id,))
        credentials = [_current_credential(account, cred, now) for cred in credentials]
        snapshot = _snapshot_view(account, snapshots, credentials, now)
        account_view = _account_view(account, snapshot, credentials)
        strategies = self._strategy_map() if bindings else {}
        by_id = {row["id"]: row for row in credentials}
        assets_enabled = any(_can_read_assets(account, row) for row in credentials)
        return {
            "mode": self.mode, "account": account_view, "snapshot": snapshot,
            "valuation": self.valuation([(account_view, snapshot)], now),
            "credentials": [_credential_view(account, row, now) for row in credentials],
            "bindings": [self._binding_view(row, account, by_id.get(row["credential_id"]), assets_enabled,
                                            strategies.get(row["strategy_id"]), now) for row in bindings],
            "audit": audit,
        }

    @staticmethod
    def _binding_view(row, account, credential, assets_enabled, name, now):
        if row["credential_id"] is not None:
            active = credential and _verified_active(account, credential)
        else:
            active = assets_enabled
        if not active:
            state = "BLOCKED_CREDENTIAL"
        elif name is None:
            state = "NEEDS_REVIEW"
        elif row["scope"] == "OBSERVE_ONLY":
            state = "OBSERVE_ONLY"
        elif (credential["generation"] != row["credential_generation"]
              or not _can_reference_production(account, credential, now)):
            state = "NEEDS_REVIEW"
        else:
            state = "REVIEW_ONLY"
        return {key: row[key] for key in ("id", "strategy_id", "credential_id", "scope", "created_at")} | {
            "status": state, "strategy_name": name or row["strategy_id"], "authorization_effect": "NONE",
        }

    @staticmethod
    def _account_fields(request):
        venue = choice(request["venue"], VENUES)
        return {
            "venue": venue,
            "profile": choice(request["profile"], VENUES[venue][1]),
            "name": text_value(request["name"], 80),
        }

    def _insert_account(self, db, who, account, now):
        account_id = new_id("ac")
        db.execute("INSERT INTO accounts(id,venue,profile,name,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                   (account_id, account["venue"], account["profile"], account["name"], now, now))
        self.store.audit(db, account_id, "ACCOUNT_ADD", who.id, now, account_id)
        return account_id

    def add_account(self, who, request):
        _require_owner(who)
        fields(request, ("name", "venue", "profile"))
        account = self._account_fields(request)
        now = self.clock()
        with self.store.connect(write=True) as db:
            account_id = self._insert_account(db, who, account, now)
        return self.detail(account_id)

    def connect_account(self, who, request, request_key=None):
        _require_owner(who)
        fields(request, ("name", "venue", "profile", "materials"), ("purpose",))
        account = self._account_fields(request)
        purpose = choice(request.get("purpose", "READ_ONLY"), PURPOSES)
        materials = validate_materials(account["venue"], account["profile"], request["materials"],
                                       fixture=self.mode == "FIXTURE")
        if any(len(value) >= 8 and value in account["name"] for value in materials.values()):
            raise Problem("账户名称不能包含凭据")
        fingerprint = None
        if request_key is not None:
            request_key = identifier(request_key)
            content = account | {"materials": materials}
            if purpose != "READ_ONLY":
                content["purpose"] = purpose
            fingerprint = self.store.connect_fingerprint(dump(content).encode("utf-8"))
        now = self.clock()
        with self.store.connect(write=True) as db:
            saved = db.execute("""SELECT account_id,credential_id,fingerprint FROM account_connect_requests
                                  WHERE actor=? AND request_key=?""", (who.id, request_key)).fetchone() if request_key else None
            if saved is not None:
                self._account(db, saved["account_id"])
                if not compare_digest(saved["fingerprint"], fingerprint):
                    raise Problem("此保存请求编号已用于另一笔录入", 409)
                account_id, credential_id = saved["account_id"], saved["credential_id"]
            else:
                account_id = self._insert_account(db, who, account, now)
                label = "钱包地址" if account["profile"] == "address" else "API"
                credential_id = self._insert_credential(db, who, account | {"id": account_id},
                                                        label, purpose, materials, now)
                if request_key:
                    db.execute("INSERT INTO account_connect_requests VALUES (?,?,?,?,?)",
                               (who.id, request_key, fingerprint, account_id, credential_id))
        deferred = None
        if saved is None:
            try:
                self._probe(who.id, account_id, credential_id, operation="verify")
            except Problem as error:
                if error.status not in {409, 429}:
                    raise
                deferred = str(error)
        result = self.detail(account_id)
        credential = next((row for row in result["credentials"] if row["id"] == credential_id), None)
        if deferred:
            connection = {"status": "DEFERRED", "error_code": None, "error": deferred}
        elif credential is None or credential["state"] != "ACTIVE":
            connection = {"status": "FAILED", "error_code": None, "error": "本次保存的凭据已不可用"}
        elif credential["error_code"] or credential["verification"] == "FAILED":
            connection = {"status": "FAILED", "error_code": credential["error_code"], "error": credential["error"]}
        else:
            state = "VERIFIED" if credential["verification"] == "VERIFIED" else "PENDING"
            connection = {"status": state, "error_code": None, "error": None}
        return result | {"connection": connection | {"credential_id": credential_id}}

    def delete_account(self, who, account_id, request):
        _require_owner(who)
        fields(request)
        account_id = identifier(account_id)
        now = self.clock()
        with self.store.connect(write=True) as db:
            account = db.execute("SELECT deleted_at FROM accounts WHERE id=?", (account_id,)).fetchone()
            if account is None:
                raise Problem("未找到账户", 404)
            if account["deleted_at"] is None:
                self._settle_live_lease(db, account_id)
                # Retain identifiers for audit and replay protection, and clear the live account data.
                db.execute("PRAGMA secure_delete=ON")
                db.execute("""UPDATE accounts SET deleted_at=?,updated_at=?,name='',identity_id=NULL,
                              parent_identity_id=NULL,identity_kind='unknown' WHERE id=?""", (now, now, account_id))
                db.execute("""UPDATE credentials SET state='DELETED',label='',material=NULL,identity_id=NULL,
                              permissions=NULL,gate_checks=NULL,verification_checks=NULL,live_identity=NULL,live_principal=NULL,
                              live_prepared_scope=NULL,live_lease_until=0,
                              verification='UNVERIFIED',generation=generation+1,updated_at=?
                              WHERE account_id=?""", (now, account_id))
                db.execute("DELETE FROM snapshots WHERE account_id=?", (account_id,))
                db.execute("""DELETE FROM prepared_credential_scopes WHERE credential_id IN
                    (SELECT id FROM credentials WHERE account_id=?)""",(account_id,))
                db.execute("DELETE FROM strategy_bindings WHERE account_id=?", (account_id,))
                db.execute("UPDATE account_connect_requests SET fingerprint='' WHERE account_id=?", (account_id,))
                self.store.audit(db, account_id, "ACCOUNT_DELETE", who.id, now, account_id)
        return {"deleted": True, "account_id": account_id}

    def rename(self, who, account_id, request):
        _require_owner(who)
        fields(request, ("name",))
        name = text_value(request["name"], 80)
        now = self.clock()
        with self.store.connect(write=True) as db:
            self._account(db, account_id)
            db.execute("UPDATE accounts SET name=?,updated_at=? WHERE id=?", (name, now, account_id))
            self.store.audit(db, account_id, "ACCOUNT_RENAME", who.id, now, account_id)
        return self.detail(account_id)

    def _seal(self, account, credential_id, materials):
        parsed = validate_materials(account["venue"], account["profile"], materials, fixture=self.mode == "FIXTURE")
        try:
            return self.store.envelopes.seal(credential_id, dump(parsed).encode("utf-8"))
        except VaultError as error:
            message = str(error) if sys.platform == "darwin" else ERRORS["VAULT_UNAVAILABLE"]
            raise Problem(message, 503) from None

    def _insert_credential(self, db, who, account, label, purpose, materials, now):
        account_id = account["id"]
        credential_id = new_id("ak")
        sealed = self._seal(account, credential_id, materials)
        db.execute("""INSERT INTO credentials(id,account_id,label,purpose,state,material,created_at,updated_at)
                      VALUES (?,?,?,?,'ACTIVE',?,?,?)""", (credential_id, account_id, label, purpose, sealed, now, now))
        db.execute("UPDATE accounts SET updated_at=? WHERE id=?", (now, account_id))
        self.store.audit(db, account_id, "CREDENTIAL_ADD", who.id, now, credential_id)
        return credential_id

    def add_credential(self, who, account_id, request):
        _require_owner(who)
        fields(request, ("label", "materials"), ("purpose",))
        label = text_value(request["label"], 80)
        purpose = choice(request.get("purpose", "READ_ONLY"), PURPOSES)
        now = self.clock()
        with self.store.connect(write=True) as db:
            account = self._account(db, account_id)
            if db.execute("""SELECT 1 FROM credentials WHERE account_id=? AND state!='DELETED' AND label=? COLLATE NOCASE""",
                          (account_id, label)).fetchone():
                raise Problem("这个账户已有同名凭据", 409)
            credential_id = self._insert_credential(db, who, account, label, purpose, request["materials"], now)
        return self._verify_saved(who, account_id, credential_id)

    def _verify_saved(self, who, account_id, credential_id):
        try:
            self._probe(who.id, account_id, credential_id, operation="verify")
        except Problem as issue:
            if issue.status not in {409, 429}:
                raise
            return self.detail(account_id) | {"connection": {"credential_id": credential_id,
                    "status": "DEFERRED", "error": str(issue)}}
        return self.detail(account_id)

    def change_credential(self, who, account_id, credential_id, action, request):
        _require_owner(who)
        if action == "verify":
            fields(request)
            self._probe(who.id, account_id, credential_id, operation="verify")
            return self.detail(account_id)
        choice(action, {"replace", "disable", "enable", "delete"})
        fields(request, ("materials",) if action == "replace" else ())
        now = self.clock()
        with self.store.connect(write=True) as db:
            account = self._account(db, account_id)
            row = self._credential(db, account_id, credential_id)
            if ((action == "disable" and row["state"] == "DISABLED")
                    or (action == "enable" and row["state"] == "ACTIVE")):
                raise Problem("凭据已处于此状态", 409)
            self._settle_live_lease(db, account_id, credential_id)
            state = {"disable": "DISABLED", "enable": "ACTIVE", "delete": "DELETED"}.get(action, row["state"])
            material = row["material"]
            if action == "replace":
                material = self._seal(account, credential_id, request["materials"])
            elif action == "delete":
                material = None
                db.execute("PRAGMA secure_delete=ON")
            db.execute("""UPDATE credentials SET state=?,material=?,generation=generation+1,identity_id=NULL,
                          verification='UNVERIFIED',permissions=NULL,gate_checks=NULL,verification_checks=NULL,
                          live_identity=NULL,live_principal=NULL,live_lease_until=0,live_prepared_scope=NULL,
                          verified_at=NULL,last_attempt_at=NULL,
                          error_code=NULL,next_verify_at=0,verify_failures=0,updated_at=? WHERE id=?""",
                       (state, material, now, credential_id))
            db.execute("UPDATE accounts SET updated_at=?,next_refresh_at=0 WHERE id=?", (now, account_id))
            db.execute("DELETE FROM prepared_credential_scopes WHERE credential_id=?",(credential_id,))
            self.store.audit(db, account_id, "CREDENTIAL_" + action.upper(), who.id, now, credential_id)
        if action in {"enable", "replace"} and state == "ACTIVE":
            return self._verify_saved(who, account_id, credential_id)
        return self.detail(account_id)

    def add_binding(self, who, account_id, request):
        _require_owner(who)
        fields(request, ("strategy_id", "scope"), ("credential_id",))
        strategy_id = identifier(request["strategy_id"])
        if strategy_id not in self._strategy_map():
            raise Problem("请从现有策略目录中选择策略", 404)
        scope = choice(request["scope"], SCOPES)
        credential_id = request.get("credential_id")
        now = self.clock()
        with self.store.connect(write=True) as db:
            account = self._account(db, account_id)
            credential = self._credential(db, account_id, credential_id) if credential_id is not None else None
            if scope == "PRODUCTION_REFERENCE" and (
                    credential is None or not _can_reference_production(account, credential, now)):
                raise Problem("生产关联需要已核验且范围合规的策略凭据", 409)
            existing = db.execute("""SELECT 1 FROM strategy_bindings
                WHERE account_id=? AND strategy_id=? AND scope=? AND credential_id IS ?""",
                                  (account_id, strategy_id, scope, credential_id)).fetchone()
            if existing:
                raise Problem("该策略关联已经存在", 409)
            binding_id = new_id("ab")
            generation = credential["generation"] if credential is not None else None
            db.execute("INSERT INTO strategy_bindings VALUES (?,?,?,?,?,?,?)",
                       (binding_id, account_id, credential_id, generation, strategy_id, scope, now))
            self.store.audit(db, account_id, "BINDING_ADD", who.id, now, binding_id)
        return self.detail(account_id)

    def delete_binding(self, who, account_id, binding_id, request):
        _require_owner(who)
        fields(request)
        now = self.clock()
        with self.store.connect(write=True) as db:
            self._account(db, account_id)
            if db.execute("DELETE FROM strategy_bindings WHERE account_id=? AND id=?",
                          (account_id, identifier(binding_id))).rowcount != 1:
                raise Problem("未找到策略关联", 404)
            self.store.audit(db, account_id, "BINDING_DELETE", who.id, now, binding_id)
        return self.detail(account_id)

    def refresh(self, who, account_id, request):
        _require_owner(who)
        fields(request)
        self._probe(who.id, account_id, None, operation="fetch")
        return self.detail(account_id)

    def verify_strategy_leg(self, who, leg):
        _require_owner(who)
        self._probe(who.id, leg["accountId"], leg["credentialId"], operation="verify",
                    selection=(leg["venue"], leg["generation"]))

    def _start_probe(self, account_id, credential_id, operation, now, selection=None):
        with self.store.connect(write=True) as db:
            account = self._account(db, account_id)
            throttle = db.execute("SELECT retry_at FROM venue_throttles WHERE venue=?", (account["venue"],)).fetchone()
            if throttle and throttle["retry_at"] > now:
                raise Problem(ERRORS["RATE_LIMIT"], 429)
            if operation == "verify":
                credential = self._credential(db, account_id, credential_id)
                if selection is not None and (account["venue"], credential["generation"]) != selection:
                    raise Problem("所选凭据已变更，请在草稿中重新选择。", 409)
                if credential["state"] != "ACTIVE":
                    raise Problem("请先启用此凭据再验证", 409)
                if credential["next_verify_at"] > now:
                    raise Problem("验证过于频繁，请稍后再试", 429)
                self._settle_live_lease(db, account_id, credential_id)
                db.execute("UPDATE credentials SET live_identity=NULL,live_principal=NULL WHERE id=?", (credential_id,))
                db.execute("UPDATE credentials SET next_verify_at=?,last_attempt_at=? WHERE id=?",
                           (now + VERIFY_GAP, now, credential_id))
            else:
                if selection is not None:
                    chosen = self._credential(db, account_id, credential_id)
                    if (account["venue"], chosen["generation"]) != selection:
                        raise Problem("所选凭据已变更。", 409)
                    candidates = [chosen]
                else:
                    candidates = db.execute("""SELECT * FROM credentials
                    WHERE account_id=? AND state='ACTIVE' AND verification='VERIFIED'
                    ORDER BY verified_at DESC,created_at DESC,id""", (account_id,))
                credential = next((row for row in candidates if _can_query_assets(account, _current_credential(account, row, now))), None)
                if credential is None:
                    raise Problem("这个账户尚无可读取资产的 API，请在设置中查看核验结果。", 409)
                if selection is None and account["next_refresh_at"] > now:
                    raise Problem("资产刷新过于频繁，请稍后再试", 429)
                db.execute("UPDATE accounts SET next_refresh_at=?,last_asset_attempt_at=? WHERE id=?",
                           (now + REFRESH_GAP, now, account_id))
            probe_generation = account["probe_generation"] + 1
            db.execute("UPDATE accounts SET probe_generation=? WHERE id=?", (probe_generation, account_id))
            return account, credential, probe_generation

    def _call_provider(self, account, credential, operation):
        try:
            material = self.store.envelopes.unseal(credential["id"], credential["material"])
            materials = validate_materials(account["venue"], account["profile"], load(material),
                                           fixture=self.mode == "FIXTURE")
        except (VaultError, ValueError, UnicodeError):
            raise ProviderError("VAULT_UNAVAILABLE") from None
        try:
            response = self.provider(account["venue"], account["profile"], materials, operation=operation)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("UNAVAILABLE") from None
        try:
            result = projection(account["venue"], response, self.clock(), fixture=self.mode == "FIXTURE")
        except (ValueError, TypeError, UnicodeError):
            raise ProviderError("INVALID_RESPONSE") from None
        result = _without_materials(result, materials)
        if self.mode == "PRIVATE_READONLY" and account["venue"] in {"gate", "bitget"}:
            from experiments.openai_arbitrage.workspace_binding import credential_identity
            uid = result["identity"]["uid"]
            if uid is not None and re.fullmatch("[0-9]{1,32}", uid):
                result["live_identity"] = credential_identity(account["venue"], materials, uid)
                try:
                    result["live_principal"] = self.store.envelopes.seal(
                        f"live-account/{credential['id']}/{credential['generation']}", uid.encode("ascii"))
                except VaultError:
                    raise ProviderError("VAULT_UNAVAILABLE") from None
        return result

    def _probe(self, actor, account_id, credential_id, *, operation, selection=None):
        if not self._network_slots.acquire(blocking=False):
            raise Problem("账户查询暂时繁忙，请稍后再试", 429)
        try:
            started = self._start_probe(account_id, credential_id, operation, self.clock(), selection)
            if started is None:
                return
            account, credential, probe_generation = started
            error = None
            data = None
            gate_checks = verification_checks = None
            try:
                data = self._call_provider(account, credential, operation)
            except ProviderError as failure:
                error = failure.code
                gate_checks = failure.gate_checks
                verification_checks = failure.verification_checks
            self._finish_probe(actor, account_id, credential, probe_generation, operation, data, error,
                               gate_checks, verification_checks)
        finally:
            self._network_slots.release()

    def _resolve_identity(self, db, account, data, *, allow_missing=False):
        alias = self.store.identity_alias(db, account["venue"], data["uid"])
        parent = self.store.identity_alias(db, account["venue"], data["parent_uid"])
        if account["identity_id"] is not None and alias is None and not allow_missing:
            raise ProviderError("IDENTITY_UNVERIFIED")
        if (alias is not None and account["identity_id"] not in {None, alias}
                or parent is not None and account["parent_identity_id"] not in {None, parent}
                or data["kind"] != "unknown" and account["identity_kind"] not in {"unknown", data["kind"]}):
            raise ProviderError("IDENTITY_MISMATCH")
        return (alias, parent or account["parent_identity_id"],
                account["identity_kind"] if data["kind"] == "unknown" else data["kind"])

    def _finish_probe(self, actor, account_id, attempted_credential, probe_generation, operation, data, error,
                      gate_checks, verification_checks):
        now = self.clock()
        with self.store.connect(write=True) as db:
            account = self._account(db, account_id)
            credential = db.execute("SELECT * FROM credentials WHERE id=?", (attempted_credential["id"],)).fetchone()
            if (account["probe_generation"] != probe_generation or credential["state"] != "ACTIVE"
                    or credential["generation"] != attempted_credential["generation"]):
                raise Problem("账户凭据已更新，本次查询结果已丢弃", 409)
            if operation == "verify" and credential["live_identity"]:
                self._settle_live_lease(db, account_id, credential["id"])
            action = "CREDENTIAL_VERIFY" if operation == "verify" else "ASSET_REFRESH"
            if error is None:
                try:
                    if data.get("account_profile") and data["account_profile"] != account["profile"]:
                        self._settle_live_lease(db, account_id)
                    self._record_success(db, account, credential, operation, data, now)
                except ProviderError as failure:
                    error = failure.code
            if error is not None:
                self._record_failure(db, account, credential, operation, data, error, now)
            if operation == "verify":
                checks = data["gate_checks"] if data is not None else gate_checks
                verification = data["verification_checks"] if data is not None else verification_checks
                if verification is not None:
                    profile = data.get("account_profile") if data is not None else None
                    verification = verification | {"checked_at": now, "sampled_at": credential["last_attempt_at"],
                                                   "checked_profile": profile or account["profile"]}
                    previous = load(credential["verification_checks"]) if credential["verification_checks"] else {}
                    retained = {}
                    for key, denial in previous.get("execution_denials", {}).items():
                        market, _, pair = key.partition("/")
                        scope = verification.get("live_scope", {})
                        permission = verification.get("trade", {}).get(market)
                        restored = (data is not None and error is None and data["permissions"]["source"]
                                    and verification.get("permissions") == "OK" and permission == "allowed")
                        if pair:
                            restored = restored and scope.get("coverage") == "SPOT_PAIR_ALLOWLIST" and (
                                scope.get("pairs") == [] or pair in (scope.get("pairs") or ()))
                        if not restored:
                            retained[key] = denial
                    if retained:
                        verification["execution_denials"] = retained
                identity = data.get("live_identity") if data is not None and error is None else None
                principal = data.get("live_principal") if identity else None
                db.execute("UPDATE credentials SET gate_checks=?,verification_checks=?,live_identity=?,live_principal=? WHERE id=?",
                           (dump(checks) if checks else None,
                            dump(verification) if verification is not None else None, identity, principal, credential["id"]))
            self.store.audit(db, account_id, action, actor, now, credential["id"], error)

    def _record_success(self, db, account, credential, operation, data, now):
        verify = operation == "verify"
        identity_id, parent_id, kind = self._resolve_identity(db, account, data["identity"], allow_missing=verify)
        permissions = data["permissions"]
        read_scope_pending = (verify and permissions["read"] == "unknown"
                              and "ASSET_READ_SCOPE_UNVERIFIED" in data["warnings"])
        credential_error = None
        read_disabled = (verify and permissions["read"] == "denied" and permissions["source"]
                         and (data.get("verification_checks") or {}).get("authenticated") is True)
        if read_disabled and credential_error is None:
            credential_error = "READ_SCOPE_DISABLED"
        if permissions["read"] != "allowed" and not (read_scope_pending or read_disabled):
            raise ProviderError(credential_error or "PERMISSION_DENIED")
        if not verify and credential_error:
            raise ProviderError(credential_error)
        snapshot = _safe_snapshot(data, now) if operation == "fetch" else None
        profile = account["profile"]
        if data["account_profile"] and (identity_id is not None or account["identity_id"] is None):
            profile = data["account_profile"]
        if verify and identity_id is None:
            # Metadata alone cannot bind a new credential to an existing account.
            credential_identity_id = credential["identity_id"]
            db.execute("UPDATE accounts SET profile=?,updated_at=? WHERE id=?", (profile, now, account["id"]))
        else:
            credential_identity_id = identity_id
            db.execute("""UPDATE accounts SET profile=?,identity_id=?,parent_identity_id=?,identity_kind=?,
                          updated_at=? WHERE id=?""", (profile, identity_id, parent_id, kind, now, account["id"]))
        if verify and profile != account["profile"]:
            db.execute("""UPDATE accounts SET error_code='ACCOUNT_PROFILE_CHANGED',next_refresh_at=0
                          WHERE id=? AND EXISTS(SELECT 1 FROM snapshots WHERE account_id=?)""",
                       (account["id"], account["id"]))
        if verify:
            db.execute("""UPDATE credentials SET identity_id=?,permissions=?,verification='VERIFIED',verified_at=?,
                          error_code=?,verify_failures=0,updated_at=? WHERE id=?""",
                       (credential_identity_id, dump(permissions), now, credential_error, now, credential["id"]))
        elif identity_id:
            # Asset reads can complete legacy account bindings, but are not new permission receipts.
            known = _permissions(credential)
            if permissions["read"] == "allowed":
                known["read"] = "allowed"
            db.execute("""UPDATE credentials SET identity_id=?,permissions=?,live_identity=COALESCE(live_identity,?),
                          live_principal=COALESCE(live_principal,?) WHERE id=?""",
                       (identity_id, dump(known), data.get("live_identity"), data.get("live_principal"), credential["id"]))
        if snapshot is not None:
            snapshot["identity_id"] = identity_id
            if identity_id:
                previous = db.execute("SELECT observed_at,body FROM snapshots WHERE account_id=?",
                                      (account["id"],)).fetchone()
                snapshot = _with_wallet_history(snapshot, previous)
            db.execute("""INSERT INTO snapshots VALUES (?,?,?,?,?)
                ON CONFLICT(account_id) DO UPDATE SET credential_id=excluded.credential_id,
                    credential_generation=excluded.credential_generation,observed_at=excluded.observed_at,body=excluded.body""",
                       (account["id"], credential["id"], credential["generation"], now, dump(snapshot)))
            db.execute("UPDATE accounts SET error_code=NULL,refresh_failures=0 WHERE id=?", (account["id"],))
        elif credential_error is None:
            db.execute("UPDATE accounts SET next_refresh_at=0 WHERE id=?", (account["id"],))

    def _record_failure(self, db, account, credential, operation, data, error, now):
        known = data["permissions"] if data is not None else _permissions(credential)
        if error in {"IDENTITY_MISMATCH", "IDENTITY_UNVERIFIED"}:
            known = UNKNOWN_PERMISSIONS
        if operation == "verify":
            failures = credential["verify_failures"] + 1
            db.execute("""UPDATE credentials SET verification='FAILED',permissions=?,error_code=?,
                          verify_failures=?,next_verify_at=?,updated_at=? WHERE id=?""",
                       (dump(known), error, failures, now + _retry_delay(failures), now, credential["id"]))
        else:
            failures = account["refresh_failures"] + 1
            if error in TERMINAL_READ_ERRORS:
                db.execute("""UPDATE credentials SET verification='FAILED',permissions=?,error_code=?,updated_at=? WHERE id=?""",
                           (dump(known), error, now, credential["id"]))
            db.execute("""UPDATE accounts SET error_code=?,refresh_failures=?,next_refresh_at=?,updated_at=? WHERE id=?""",
                       (error, failures, now + _retry_delay(failures), now, account["id"]))
        if error == "RATE_LIMIT":
            venue = account["venue"]
            row = db.execute("SELECT retry_at,failures FROM venue_throttles WHERE venue=?", (venue,)).fetchone()
            failures = (row["failures"] if row and row["retry_at"] + 15 * MINUTE > now else 0) + 1
            db.execute("""INSERT INTO venue_throttles VALUES (?,?,?) ON CONFLICT(venue) DO UPDATE
                          SET retry_at=excluded.retry_at,failures=excluded.failures""",
                       (venue, now + _retry_delay(failures), failures))
