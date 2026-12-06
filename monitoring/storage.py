"""Persistent operations ledger and independently bounded market-history cache."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import zlib

from .contracts import DAY, HOUR, MINUTE, dump, load, now_ms

SCHEMA = """
CREATE TABLE IF NOT EXISTS monitors (
  id TEXT PRIMARY KEY, owner TEXT NOT NULL, version INTEGER NOT NULL, updated_at INTEGER NOT NULL, spec TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS monitor_targets (
  id TEXT NOT NULL REFERENCES monitors(id), market_id TEXT NOT NULL, scope TEXT NOT NULL, PRIMARY KEY(id,market_id)
);
CREATE TABLE IF NOT EXISTS monitor_state (
  id TEXT PRIMARY KEY REFERENCES monitors(id), sample_at INTEGER, valid_at INTEGER,
  streak INTEGER NOT NULL, last_hit INTEGER, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS monitor_samples (
  id TEXT NOT NULL REFERENCES monitors(id), at INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(id,at)
);
CREATE TABLE IF NOT EXISTS monitor_history (
  id TEXT NOT NULL REFERENCES monitors(id), step INTEGER NOT NULL, bucket INTEGER NOT NULL,
  at INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(id,step,bucket)
);
CREATE INDEX IF NOT EXISTS monitor_history_expiry ON monitor_history(step,bucket);
CREATE TABLE IF NOT EXISTS monitor_hits (
  id TEXT NOT NULL REFERENCES monitors(id), at INTEGER NOT NULL, version INTEGER NOT NULL,
  data TEXT NOT NULL, PRIMARY KEY(id,at)
);
CREATE TABLE IF NOT EXISTS monitor_audit (
  seq INTEGER PRIMARY KEY, id TEXT NOT NULL REFERENCES monitors(id), actor TEXT NOT NULL, at INTEGER NOT NULL,
  action TEXT NOT NULL, before_data TEXT, after_data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
  actor TEXT NOT NULL, key TEXT NOT NULL, request_hash TEXT NOT NULL, reply TEXT NOT NULL,
  PRIMARY KEY(actor,key)
);
CREATE TABLE IF NOT EXISTS candidates (
  id TEXT PRIMARY KEY, monitor_id TEXT REFERENCES monitors(id), at INTEGER NOT NULL, actor TEXT NOT NULL,
  snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidate_receipts (
  seq INTEGER PRIMARY KEY, id TEXT NOT NULL REFERENCES candidates(id), at INTEGER NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS input_events (
  event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, received_at INTEGER NOT NULL, observed_at INTEGER NOT NULL,
  source TEXT NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS input_event_kind ON input_events(kind,observed_at DESC);
CREATE TABLE IF NOT EXISTS ledger_windows (
  window_end INTEGER PRIMARY KEY, observed_at INTEGER NOT NULL, event_id TEXT NOT NULL REFERENCES input_events(event_id)
);
CREATE TABLE IF NOT EXISTS incidents (
  id TEXT PRIMARY KEY, type TEXT NOT NULL, level TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL,
  started_at INTEGER NOT NULL, changed_at INTEGER NOT NULL, observed_at INTEGER NOT NULL,
  round_at INTEGER, reminder_index INTEGER NOT NULL, ack_at INTEGER, body TEXT NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transitions (
  seq INTEGER PRIMARY KEY, id TEXT NOT NULL REFERENCES incidents(id), at INTEGER NOT NULL, phase TEXT NOT NULL,
  level TEXT NOT NULL, actor TEXT NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS transitions_id ON transitions(id,seq);
CREATE TABLE IF NOT EXISTS acknowledgements (
  id TEXT NOT NULL REFERENCES incidents(id), revision INTEGER NOT NULL, actor TEXT NOT NULL,
  at INTEGER NOT NULL, PRIMARY KEY(id,revision)
);
CREATE TABLE IF NOT EXISTS outbox (
  key TEXT PRIMARY KEY, topic TEXT NOT NULL, channel TEXT NOT NULL, priority INTEGER NOT NULL, created_at INTEGER NOT NULL,
  due_at INTEGER NOT NULL, state TEXT NOT NULL, mode TEXT NOT NULL, message TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, result TEXT, reference TEXT, phase TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_ready ON outbox(channel,state,due_at,priority);
CREATE INDEX IF NOT EXISTS outbox_topic ON outbox(topic,created_at);
CREATE TABLE IF NOT EXISTS attempts (
  key TEXT NOT NULL REFERENCES outbox(key), number INTEGER NOT NULL, started_at INTEGER NOT NULL,
  finished_at INTEGER, state TEXT NOT NULL, detail TEXT, PRIMARY KEY(key,number)
);
CREATE TABLE IF NOT EXISTS reports (
  window_end INTEGER PRIMARY KEY, generated_at INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS heartbeat (
  host TEXT PRIMARY KEY, signed_at INTEGER NOT NULL, received_at INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS health_observations (
  host TEXT NOT NULL, target TEXT NOT NULL, status TEXT NOT NULL, changed_at INTEGER NOT NULL,
  bad_since INTEGER, good_count INTEGER NOT NULL, sequence INTEGER NOT NULL, last_proof INTEGER,
  PRIMARY KEY(host,target)
);
"""

HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  step INTEGER NOT NULL, bucket INTEGER NOT NULL, captured_at INTEGER NOT NULL, payload BLOB NOT NULL,
  PRIMARY KEY(step,bucket)
);
CREATE TABLE IF NOT EXISTS sample_versions (
  step INTEGER NOT NULL, bucket INTEGER NOT NULL, version BLOB NOT NULL, PRIMARY KEY(step,bucket)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS sample_version_insert AFTER INSERT ON samples BEGIN
  INSERT OR REPLACE INTO sample_versions VALUES(NEW.step,NEW.bucket,randomblob(16));
END;
CREATE TRIGGER IF NOT EXISTS sample_version_update AFTER UPDATE ON samples BEGIN
  DELETE FROM sample_versions WHERE step=OLD.step AND bucket=OLD.bucket;
  INSERT OR REPLACE INTO sample_versions VALUES(NEW.step,NEW.bucket,randomblob(16));
END;
CREATE TRIGGER IF NOT EXISTS sample_version_delete AFTER DELETE ON samples BEGIN
  DELETE FROM sample_versions WHERE step=OLD.step AND bucket=OLD.bucket;
END;
INSERT INTO sample_versions SELECT s.step,s.bucket,randomblob(16) FROM samples s
  WHERE NOT EXISTS (SELECT 1 FROM sample_versions v WHERE v.step=s.step AND v.bucket=s.bucket);
"""


class Database:
    def __init__(self, path, *, schema=SCHEMA):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1}:
                raise ValueError("无法打开更高版本的监控数据")
            db.executescript("BEGIN IMMEDIATE;\n" + schema + "PRAGMA user_version=1;\nCOMMIT;")

    @contextmanager
    def connect(self, *, write=False, read=False):
        db = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write or read:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


def rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]


def row_data(row, *fields):
    if row is None:
        return None
    data = dict(row)
    for field in fields:
        if data[field] is not None:
            data[field] = load(data[field])
    return data


class History:
    FAST = 5 * MINUTE
    SLOW = HOUR
    FAST_RETENTION = DAY
    SLOW_RETENTION = 7 * DAY
    TIERS = ((FAST, FAST_RETENTION), (SLOW, SLOW_RETENTION))
    TRIM_BATCH = 16

    def __init__(self, path):
        self.database = Database(path, schema=HISTORY_SCHEMA)
        self._last_pair = (), {}

    def sample(self, markets, now):
        if not markets:
            with self.database.connect(write=True) as db:
                self.trim(db, now)
            return
        with self.database.connect() as db:
            known = {row["step"] for row in db.execute(
                "SELECT step FROM samples WHERE (step=? AND bucket=?) OR (step=? AND bucket=?)",
                (self.FAST, now // self.FAST, self.SLOW, now // self.SLOW))}
        needed = {self.FAST, self.SLOW} - known
        if not needed:
            return
        data = {}
        for market_id, row in markets.items():
            if row["prices"] or row.get("funding"):
                data[market_id] = {"prices": row["prices"], "funding": row.get("funding")}
        blob = zlib.compress(dump(data).encode("utf-8"), 3)
        with self.database.connect(write=True) as db:
            self.trim(db, now)
            for step in needed:
                db.execute("INSERT OR IGNORE INTO samples VALUES (?,?,?,?)", (step, now // step, now, blob))

    def trim(self, db, now):
        for step, age in self.TIERS:
            cutoff = now - age
            db.execute("""DELETE FROM samples WHERE rowid IN (
                SELECT rowid FROM samples WHERE step=? AND bucket<=? AND captured_at<?
                ORDER BY bucket LIMIT ?
            )""", (step, cutoff // step, cutoff, self.TRIM_BATCH))

    def read(self, market_ids, *, slow=False, limit=24, now=None):
        step, age = (self.SLOW, self.SLOW_RETENTION) if slow else (self.FAST, self.FAST_RETENTION)
        cutoff = (now_ms() if now is None else now) - age
        keys = tuple(market_ids)
        last_keys, previous = self._last_pair
        pair = 0 < len(keys) <= 2 and all(isinstance(key, str) and len(key) <= 512 for key in keys)
        previous = previous if pair and keys == last_keys else {}
        markers = ",".join("?" for _ in previous) or "NULL"
        # SQLite returns compressed market data only for buckets the pair has not seen.
        # An old writer can still use the original table; its triggers update the version.
        with self.database.connect() as db:
            batch = db.execute(f"""SELECT s.captured_at,v.version,
                CASE WHEN v.version IN ({markers}) THEN NULL ELSE s.payload END AS payload
                FROM samples s
                LEFT JOIN sample_versions v ON v.step=s.step AND v.bucket=s.bucket
                WHERE s.step=? AND s.bucket>=? AND s.captured_at>=? ORDER BY s.bucket DESC LIMIT ?
            """, (*previous, step, cutoff // step, cutoff, min(limit, 168 if slow else 72))).fetchall()
        selected = {}
        results = []
        for row in reversed(batch):
            version = row["version"]
            cached = previous.get(version)
            if cached is None:
                quotes = load(zlib.decompress(row["payload"]))
                markets = {key: quotes.get(key) for key in keys}
                if pair and version is not None:
                    cached = json.dumps(markets, separators=(',', ':'))
            else:
                markets = json.loads(cached)
            if cached is not None and len(cached) <= 8192 and len(selected) < 168:
                selected[version] = cached
            results.append({"at": row["captured_at"], "markets": markets})
        if pair:
            self._last_pair = keys, selected
        return results
