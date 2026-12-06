"""SQLite account metadata, opaque identity aliases and credential envelopes."""

from hashlib import sha256
from hmac import new as hmac_new
from pathlib import Path
from secrets import token_bytes
from uuid import uuid4

from monitoring.storage import Database

from .mac_vault import MacKeychainVault
from .vault import VaultError, WorkbenchCredentialEnvelope


APPLICATION_ID = 0x41434354
SCHEMA = """
CREATE TABLE center_settings (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), mode TEXT NOT NULL, protected_key BLOB NOT NULL
);
CREATE TABLE platform_identities (
  id TEXT PRIMARY KEY, venue TEXT NOT NULL, uid_token TEXT NOT NULL, UNIQUE(venue,uid_token)
);
CREATE TABLE accounts (
  id TEXT PRIMARY KEY, venue TEXT NOT NULL, profile TEXT NOT NULL, name TEXT NOT NULL,
  identity_id TEXT REFERENCES platform_identities(id), parent_identity_id TEXT REFERENCES platform_identities(id),
  identity_kind TEXT NOT NULL DEFAULT 'unknown', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  error_code TEXT, next_refresh_at INTEGER NOT NULL DEFAULT 0, refresh_failures INTEGER NOT NULL DEFAULT 0,
  probe_generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE credentials (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id), label TEXT NOT NULL,
  purpose TEXT NOT NULL, state TEXT NOT NULL, material BLOB, generation INTEGER NOT NULL DEFAULT 1,
  identity_id TEXT REFERENCES platform_identities(id), permissions TEXT,
  verification TEXT NOT NULL DEFAULT 'UNVERIFIED', verified_at INTEGER, last_attempt_at INTEGER,
  error_code TEXT, next_verify_at INTEGER NOT NULL DEFAULT 0, verify_failures INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE INDEX credentials_account ON credentials(account_id,state,purpose,verification);
CREATE TABLE snapshots (
  account_id TEXT PRIMARY KEY REFERENCES accounts(id), credential_id TEXT NOT NULL REFERENCES credentials(id),
  credential_generation INTEGER NOT NULL, observed_at INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE TABLE strategy_bindings (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
  credential_id TEXT REFERENCES credentials(id), credential_generation INTEGER,
  strategy_id TEXT NOT NULL, scope TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE INDEX bindings_account ON strategy_bindings(account_id,strategy_id);
CREATE TABLE account_audit (
  seq INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id), action TEXT NOT NULL,
  actor TEXT NOT NULL, at INTEGER NOT NULL, target_id TEXT NOT NULL, error_code TEXT
);
CREATE INDEX audit_account ON account_audit(account_id,seq DESC);
CREATE TABLE venue_throttles (
  venue TEXT PRIMARY KEY, retry_at INTEGER NOT NULL, failures INTEGER NOT NULL
);
"""


def new_id(prefix):
    return prefix + "-" + uuid4().hex


class AccountStore(Database):
    def __init__(self, directory, mode, vault):
        self.path = Path(directory) / "account-center.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self.vault = vault
        for path in (self.path, self.path.with_suffix(".sqlite3-wal"), self.path.with_suffix(".sqlite3-shm")):
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                raise ValueError("账户中心数据必须使用本机普通文件")
        with self.connect(write=True) as db:
            application_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if application_id == 0 and version == 0 and not db.execute(
                    "SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                version = 1
                protected_key = vault.seal(token_bytes(32), self.context("master-key"))
                db.execute("INSERT INTO center_settings VALUES (1,?,?)", (mode, protected_key))
            elif application_id != APPLICATION_ID or version not in {1, 2, 3, 4, 5, 6, 7}:
                raise ValueError("无法识别账户中心数据库")
            settings = db.execute("SELECT mode,protected_key FROM center_settings WHERE singleton=1").fetchone()
            if settings is None or settings["mode"] != mode:
                raise ValueError("测试数据目录与真实只读数据目录必须分开")
            master_key = vault.unseal(settings["protected_key"], self.context("master-key"))
            if len(master_key) != 32:
                raise VaultError()
            if version == 1:
                db.execute("ALTER TABLE accounts ADD COLUMN last_asset_attempt_at INTEGER")
                db.execute("""UPDATE accounts SET last_asset_attempt_at=(
                    SELECT at FROM account_audit WHERE account_id=accounts.id AND action='ASSET_REFRESH'
                    ORDER BY seq DESC LIMIT 1)""")
                db.execute("""CREATE TABLE account_connect_requests (
                    actor TEXT NOT NULL, request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    account_id TEXT NOT NULL REFERENCES accounts(id),
                    credential_id TEXT NOT NULL REFERENCES credentials(id),
                    PRIMARY KEY (actor, request_key))""")
                version = 2
            if version == 2:
                db.execute("ALTER TABLE accounts ADD COLUMN deleted_at INTEGER")
                version = 3
            if version == 3:
                db.execute("ALTER TABLE credentials ADD COLUMN gate_checks TEXT")
                version = 4
            if version == 4:
                db.execute("ALTER TABLE credentials ADD COLUMN verification_checks TEXT")
                version = 5
            if version == 5:
                # Pre-existing permissions never establish a live key/UID binding by migration.
                db.execute("ALTER TABLE credentials ADD COLUMN live_identity TEXT")
                db.execute("ALTER TABLE credentials ADD COLUMN live_principal BLOB")
                db.execute("ALTER TABLE credentials ADD COLUMN live_lease_until INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE credentials ADD COLUMN live_prepared_scope TEXT")
                version=6
            if version==6:
                db.execute("""CREATE TABLE prepared_credential_scopes (
                    credential_id TEXT NOT NULL REFERENCES credentials(id), generation INTEGER NOT NULL, scope TEXT NOT NULL,
                    PRIMARY KEY (credential_id,generation,scope))""")
                db.execute("""INSERT INTO prepared_credential_scopes SELECT id,generation,live_prepared_scope FROM credentials
                    WHERE state='ACTIVE' AND live_identity IS NOT NULL AND live_principal IS NOT NULL
                    AND length(live_prepared_scope)=64 AND live_prepared_scope NOT GLOB '*[^0-9a-f]*'""")
                db.execute("PRAGMA user_version=7")
            self._identity_key = hmac_new(master_key, b"account-center:identity:v1", sha256).digest()
            # The Mac may lock or switch keychains while the workbench remains open.
            self._wrapped_key = settings["protected_key"] if isinstance(vault, MacKeychainVault) else None
            self._envelopes = None if self._wrapped_key is not None else self._record_codec(master_key)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")

    @staticmethod
    def _record_codec(master_key):
        key = hmac_new(master_key, b"account-center:credentials:v1", sha256).digest()
        return WorkbenchCredentialEnvelope(key)

    @property
    def envelopes(self):
        if self._wrapped_key is None:
            return self._envelopes
        master_key = self.vault.unseal(self._wrapped_key, self.context("master-key"))
        return self._record_codec(master_key)

    def context(self, *parts):
        return ("/".join(("alpha-execution", "account-center", "v1", self.mode, *map(str, parts)))).encode("ascii")

    def connect_fingerprint(self, data):
        return hmac_new(self._identity_key, b"account-center:connect-request:v1\0" + data, sha256).hexdigest()

    def identity_alias(self, db, venue, uid):
        if uid is None:
            return None
        token = hmac_new(self._identity_key, (venue + "\0" + uid).encode("utf-8"), sha256).hexdigest()
        db.execute("INSERT OR IGNORE INTO platform_identities VALUES (?,?,?)", (new_id("ai"), venue, token))
        return db.execute("SELECT id FROM platform_identities WHERE venue=? AND uid_token=?", (venue, token)).fetchone()[0]

    @staticmethod
    def audit(db, account_id, action, actor, now, target, error_code=None):
        db.execute("""INSERT INTO account_audit(account_id,action,actor,at,target_id,error_code)
                      VALUES (?,?,?,?,?,?)""", (account_id, action, actor, now, target, error_code))
