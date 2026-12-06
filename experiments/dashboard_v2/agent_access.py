"""Owner-managed, scoped connections for the local product MCP server."""

import hashlib
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from monitoring.contracts import Problem, dump, fields, load, now_ms, text_value


SCOPES = frozenset({"operations.read", "accounts.read", "strategies.read", "strategies.create", "simulation.run",
                    "live-strategies.read", "live-strategies.draft", "markets.read", "incidents.read"})
TOKEN = re.compile(r"alpha_ops_[0-9a-f]{64}", re.ASCII)
EXECUTION_READ = frozenset({"operations.read", "live-strategies.read"})


@dataclass(frozen=True)
class Actor:
    id: str
    scopes: frozenset
    owner: bool = False
    local_installation: str | None = None
    account_verification: bool = False
    account_assets: bool = True

    def require(self, scope):
        if scope not in self.scopes:
            raise Problem("此连接未获此项权限，可在「系统 → Agent 接入」管理连接。", 403)


class AgentConnections:
    @staticmethod
    def database_path(directory, audience=None):
        directory = Path(directory)
        if audience:
            directory = directory / "connections" / audience
        return directory / "agent-access.sqlite3"

    def __init__(self, directory, *, local_installation=None, clock=now_ms, audience=None):
        self.path = self.database_path(directory, audience)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.local_installation = local_installation
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS connections (
                id TEXT PRIMARY KEY, label TEXT NOT NULL, scopes TEXT NOT NULL,
                verifier TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,
                last_used_at INTEGER, revoked_at INTEGER, local_installation TEXT,
                account_verification INTEGER NOT NULL DEFAULT 0, account_assets INTEGER NOT NULL DEFAULT 1)""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(connections)")}
            if "local_installation" not in columns:
                # Historical file or device grants identify a different authority. Keep their local scopes.
                db.execute("ALTER TABLE connections ADD COLUMN local_installation TEXT")
            if "account_verification" not in columns:
                # Existing accounts.read grants explicitly covered assets and positions.
                db.execute("ALTER TABLE connections ADD COLUMN account_verification INTEGER NOT NULL DEFAULT 0")
            if "account_assets" not in columns:
                db.execute("ALTER TABLE connections ADD COLUMN account_assets INTEGER NOT NULL DEFAULT 1")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def _public(self, row):
        data = {"id": row["id"], "name": row["label"], "scopes": load(row["scopes"]),
                "createdAt": row["created_at"], "lastUsedAt": row["last_used_at"]}
        installation = self.local_installation
        if installation is not None and EXECUTION_READ.intersection(data["scopes"]):
            data["readsLocalExecution"] = row["local_installation"] == installation
            if not data["readsLocalExecution"]:
                data["localExecutionTarget"] = installation
        if "accounts.read" in data["scopes"]:
            data["readsAccountVerification"] = bool(row["account_verification"])
            data["readsAccountAssets"] = bool(row["account_assets"])
        return data

    def list(self):
        with closing(self._db()) as db:
            return [self._public(row) for row in db.execute(
                "SELECT * FROM connections WHERE revoked_at IS NULL ORDER BY created_at DESC, id")]

    def create(self, body):
        fields(body, ("name", "scopes", "token"), ("includeAccountVerification", "includeAccountAssets"))
        name = text_value(body["name"], 60)
        requested = body["scopes"]
        if (type(requested) is not list or not requested or len(requested) > len(SCOPES)
                or any(type(scope) is not str or scope not in SCOPES for scope in requested)):
            raise Problem("请选择有效的 Agent 权限。")
        scopes = set(requested)
        verification = body.get("includeAccountVerification", False)
        if type(verification) is not bool or verification and "accounts.read" not in scopes:
            raise Problem("读取凭据核验结果需要本人授予账户读取权限。")
        assets = body.get("includeAccountAssets", True)
        if (type(assets) is not bool or "includeAccountAssets" in body and "accounts.read" not in scopes
                or "accounts.read" in scopes and not (verification or assets)):
            raise Problem("请选择要读取的账户数据。")
        if "live-strategies.draft" in scopes:
            scopes.add("live-strategies.read")
        if scopes & {"strategies.create", "simulation.run"}:
            scopes.add("strategies.read")
        encoded = dump(sorted(scopes))
        token = body["token"]
        if type(token) is not str or not TOKEN.fullmatch(token):
            raise Problem("连接密钥格式无效。")
        verifier = hashlib.sha256(token.encode("ascii")).hexdigest()
        # The browser retains the random token across a lost reply. Repeating the
        # same creation can recover its receipt but cannot revive a revoked grant.
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM connections WHERE verifier=?", (verifier,)).fetchone()
            if row is not None:
                if (row["revoked_at"] is not None or row["label"] != name or row["scopes"] != encoded
                        or bool(row["account_verification"]) != verification or bool(row["account_assets"]) != assets):
                    raise Problem("连接内容已变化，请重新创建连接。", 409)
            else:
                installation = self.local_installation if scopes & EXECUTION_READ else None
                db.execute("""INSERT INTO connections(id,label,scopes,verifier,created_at,local_installation,account_verification,account_assets)
                              VALUES(?,?,?,?,?,?,?,?)""", (uuid4().hex, name, encoded, verifier, self.clock(), installation, verification, assets))
                row = db.execute("SELECT * FROM connections WHERE verifier=?", (verifier,)).fetchone()
            return self._public(row)

    def allow_local_execution(self, connection_id, body):
        fields(body, ("installation",))
        installation = body["installation"]
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not isinstance(installation, str) or installation != self.local_installation:
                raise Problem("实盘服务已变化，请重新读取连接后确认。", 409)
            row = db.execute("SELECT * FROM connections WHERE id=? AND revoked_at IS NULL", (connection_id,)).fetchone()
            if row is None:
                raise Problem("找不到有效的 Agent 连接。", 404)
            if not EXECUTION_READ.intersection(load(row["scopes"])):
                raise Problem("此连接没有交易进度或实盘策略读取权限。", 403)
            db.execute("UPDATE connections SET local_installation=? WHERE id=?", (installation, connection_id))
            return self._public(db.execute("SELECT * FROM connections WHERE id=?", (connection_id,)).fetchone())

    def revoke(self, connection_id):
        with closing(self._db()) as db, db:
            changed = db.execute("UPDATE connections SET revoked_at=COALESCE(revoked_at,?) WHERE id=?",
                                 (self.clock(), connection_id))
            if not changed.rowcount:
                raise Problem("找不到这个 Agent 连接。", 404)
        return {"id": connection_id, "status": "REVOKED"}

    def authenticate(self, headers):
        values = headers.get_all("Authorization") or []
        token = values[0][7:] if len(values) == 1 and values[0].startswith("Bearer ") else ""
        if not TOKEN.fullmatch(token):
            raise Problem("需要已授权的 Agent 连接。", 401)
        verifier = hashlib.sha256(token.encode("ascii")).hexdigest()
        with closing(self._db()) as db, db:
            row = db.execute("SELECT * FROM connections WHERE verifier=? AND revoked_at IS NULL",
                             (verifier,)).fetchone()
            if row is None:
                raise Problem("Agent 连接无效或已撤销。", 401)
            now = self.clock()
            if row["last_used_at"] is None or now - row["last_used_at"] >= 30_000:
                db.execute("UPDATE connections SET last_used_at=? WHERE id=? AND revoked_at IS NULL",
                           (now, row["id"]))
            return Actor("agent-" + row["id"], frozenset(load(row["scopes"])), local_installation=row["local_installation"],
                         account_verification=bool(row["account_verification"]), account_assets=bool(row["account_assets"]))
