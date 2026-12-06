"""Shared UI and Agent monitor lifecycle, evaluation and candidate handoff."""
import operator
from itertools import islice
from uuid import uuid4

from experiments.openai_arbitrage.production_policy import MARKETS as NATIVE_SPOT_MARKETS
from .auth import idempotent
from .contracts import MINUTE, Problem, amount, choice, decimal, dump, fields, flag, identifier, integer, load, text_value
from .delivery import CHANNELS, enqueue
from .market import BP, READABLE, compare, wire
from .storage import History, row_data, rows

OPERATORS = {">": operator.gt, "<": operator.lt, ">=": operator.ge, "<=": operator.le}
SPREAD_TYPES = {"SPOT_SPREAD": ("SPOT", "SPOT"), "PERP_SPREAD": ("PERP", "PERP"),
                "SPOT_PERP_SPREAD": ("SPOT", "PERP")}
TYPES = {"PRICE", "FUNDING", "COMPOSITE", *SPREAD_TYPES}
METRICS = {"PRICE_LONG", "PRICE_SHORT", "SPREAD_BP", "FUNDING_LONG_BP", "FUNDING_SHORT_BP", "FUNDING_WINDOW_BP"}
HISTORY_TRIM_BATCH = 3000
SAMPLE_FRESH_FOR = 3 * MINUTE
NATIVE_ORDER_MARKETS = frozenset(f"{venue}/SPOT/{symbol}" for venue,symbol in NATIVE_SPOT_MARKETS.items())


def validate_spec(spec):
    fields(spec, ("name", "type", "long", "short", "basis", "conditions"), (
        "note", "logic", "consecutive", "cooldown_minutes", "active_from", "active_to", "timezone",
        "state", "recording", "subscriptions", "funding_hours",
    ))
    kind = choice(spec["type"], TYPES)
    left = identifier(spec["long"])
    right = identifier(spec["short"]) if spec["short"] is not None else None
    if right == left or ((kind in SPREAD_TYPES or kind == "COMPOSITE") and right is None) or (kind == "PRICE" and right):
        raise Problem("监控类型与市场腿数量不一致")
    allowed = ({"PRICE_LONG"} if kind == "PRICE" else {"SPREAD_BP"} if kind.endswith("_SPREAD")
               else {"FUNDING_LONG_BP"} if kind == "FUNDING" and not right
               else {"FUNDING_WINDOW_BP"} if kind == "FUNDING" else METRICS)
    conditions = spec["conditions"]
    minimum = 0 if kind in SPREAD_TYPES else 1
    if not isinstance(conditions, list) or not minimum <= len(conditions) <= (8 if kind == "COMPOSITE" else 1):
        raise Problem("监控条件数量与类型不符")
    for row in conditions:
        fields(row, ("metric", "op", "threshold"))
        choice(row["metric"], allowed)
        choice(row["op"], OPERATORS)
        if amount(row["threshold"], signed=True) is None:
            raise Problem("条件需要阈值")
    if kind == "COMPOSITE" and len(conditions) < 2:
        raise Problem("组合观察至少需要两个条件")
    start, end = spec.get("active_from"), spec.get("active_to")
    for bound in (start, end):
        if bound is not None:
            integer(bound, 1)
    if start is not None and end is not None and start >= end:
        raise Problem("监控有效时段的结束需晚于开始")
    channels = spec.get("subscriptions", [])
    if channels and not conditions:
        raise Problem("请先填写触发条件再订阅提醒")
    if (not isinstance(channels, list) or len(channels) > 2
            or any(not isinstance(channel, str) or channel not in CHANNELS for channel in channels)
            or len(channels) != len(set(channels))):
        raise Problem("订阅通道无效")
    return {
        "name": text_value(spec["name"], 100), "type": kind, "long": left, "short": right,
        "basis": choice(spec["basis"], {"auto", "last", "mark", "index", "mid"}),
        "conditions": conditions, "note": text_value(spec.get("note", ""), 600, empty=True),
        "logic": choice(spec.get("logic", "ALL"), {"ALL", "ANY"}),
        "consecutive": integer(spec.get("consecutive", 1), 1, 30),
        "cooldown_minutes": integer(spec.get("cooldown_minutes", 30), 1, 1440),
        "active_from": start, "active_to": end, "timezone": choice(spec.get("timezone", "Asia/Shanghai"), {"Asia/Shanghai"}),
        "state": choice(spec.get("state", "ACTIVE"), {"ACTIVE", "PAUSED"}),
        "recording": flag(spec.get("recording", True)), "subscriptions": sorted(channels),
        "funding_hours": integer(spec.get("funding_hours", 24), 1, 48),
    }


def get_legs(markets, long_id, short_id=None):
    left, right = markets.get(long_id), markets.get(short_id)
    if not left or (short_id and not right):
        raise Problem("此市场不在当前已知清单", 409)
    if right and (left["id"] == right["id"] or (right["kind"] == "SPOT" and left["kind"] != "SPOT")
                  or (left["kind"] == right["kind"] and left["venue"] == right["venue"])):
        raise Problem("请选择跨所现货、跨所永续或现货与永续两腿")
    return left, right


def validate_markets(spec, markets):
    left, right = get_legs(markets, spec["long"], spec["short"])
    if (spec["type"] in SPREAD_TYPES and (left["kind"], right["kind"]) != SPREAD_TYPES[spec["type"]]
            or spec["type"] == "FUNDING" and (right or left)["kind"] != "PERP"):
        raise Problem("市场产品与监控类型不符")


def fresh_point(row, basis):
    if not row:
        return None
    names = ("last", "mark", "index", "mid") if basis == "auto" else (basis,)
    return next((point for name in names if (point := row["prices"].get(name))
                 and point["quality"] in READABLE), None)


def current_funding(row, now):
    point = row.get("funding") if row else None
    if (point and point["quality"] in READABLE and point["kind"] in {"INDICATIVE", "FORECAST"}
            and point.get("next_at") and point["next_at"] > now):
        return wire(decimal(point["value"]) * BP)
    return None


def evaluate(spec, markets, fx, now):
    a, b = markets.get(spec["long"]), markets.get(spec["short"])
    pair = compare(a, b, now, fx, spec["funding_hours"], basis_choice="book") if a and b else None
    points = [fresh_point(row, spec["basis"]) for row in (a, b)]
    values = {
        "PRICE_LONG": points[0]["value"] if points[0] else None,
        "PRICE_SHORT": points[1]["value"] if points[1] else None,
        "SPREAD_BP": pair["spread_bp"] if pair else None,
        "FUNDING_LONG_BP": current_funding(a, now),
        "FUNDING_SHORT_BP": current_funding(b, now),
        "FUNDING_WINDOW_BP": pair["funding_bp"] if pair else None,
    }
    conditions = []
    for row in spec["conditions"]:
        value = values[row["metric"]]
        hit = OPERATORS[row["op"]](decimal(value), decimal(row["threshold"])) if value is not None else None
        conditions.append(dict(row, value=value, hit=hit))
    hits = [row["hit"] for row in conditions]
    valid = None not in hits if hits else values["SPREAD_BP"] is not None
    met = bool(hits) and valid and (all(hits) if spec["logic"] == "ALL" else any(hits))
    return {"conditions": conditions, "valid": valid, "matched": met, "pair": pair, "legs": [a, b],
            "spread_basis": "book" if b else None, "book_spread_bp": values["SPREAD_BP"],
            "quality": "VALID" if valid else "UNKNOWN"}


def _lifecycle(spec, now):
    if spec["state"] != "ACTIVE":
        return spec["state"]
    if spec["active_from"] is not None and now < spec["active_from"]:
        return "SCHEDULED"
    if spec["active_to"] is not None and now >= spec["active_to"]:
        return "ENDED"
    return "ACTIVE"


def is_active(spec, now):
    return _lifecycle(spec, now) == "ACTIVE"


def _same_rule_version(row, state):
    at = state["sample_at"]
    if at < row["updated_at"]:
        return False
    sample = state["data"]
    if row["spec"]["short"] and any(c["metric"] == "SPREAD_BP" for c in row["spec"]["conditions"]) and sample.get("spread_basis") != "book":
        return False
    if "rule_version" in sample:
        version = sample["rule_version"]
        return type(version) is int and version == row["version"]

    # An old sample with the same timestamp as an edit could describe either version.
    if at == row["updated_at"] and row["version"] > 1:
        return False
    spec = row["spec"]
    legs = [leg.get("id") if leg else None for leg in sample.get("legs", [])]
    conditions = [{key: reading.get(key) for key in ("metric", "op", "threshold")}
                  for reading in sample.get("conditions", [])]
    return legs == [spec["long"], spec["short"]] and conditions == spec["conditions"]


class Monitors:
    def __init__(self, database, book, clock, mode, link):
        self.database, self.book = database, book
        self.clock, self.mode, self.link = clock, mode, link
        self._migrate_history(clock())

    def _migrate_history(self, now):
        # The legacy table holds individual observations. Keep the first in each retained bucket.
        with self.database.connect() as db:
            legacy_ids = [row["id"] for row in db.execute("SELECT DISTINCT id FROM monitor_samples")]
        for monitor_id in legacy_ids:
            with self.database.connect(write=True) as db:
                for step, age in History.TIERS:
                    db.execute("""INSERT OR IGNORE INTO monitor_history(id,step,bucket,at,data)
                        SELECT sample.id, ?, grouped.bucket, sample.at, sample.data
                        FROM (
                            SELECT at / ? AS bucket, MIN(at) AS at FROM monitor_samples
                            WHERE id=? AND at>=? GROUP BY bucket
                        ) AS grouped
                        JOIN monitor_samples AS sample ON sample.id=? AND sample.at=grouped.at
                    """, (step, step, monitor_id, now - age, monitor_id))
                db.execute("DELETE FROM monitor_samples WHERE id=?", (monitor_id,))

    @staticmethod
    def allowed(who, row):
        return who.role in {"owner", "mobile"} or (who.role == "agent" and (row["owner"] == who.id or row["id"] in who.allowed))

    def _get(self, db, who, id):
        row = row_data(db.execute("SELECT * FROM monitors WHERE id=?", (id,)).fetchone(), "spec")
        if not row or not self.allowed(who, row):
            raise Problem("监控对象不存在或无权读取", 404)
        return row

    def _observe(self, db, row, now):
        state = row_data(db.execute("SELECT * FROM monitor_state WHERE id=?", (row["id"],)).fetchone(), "data")
        at = state["sample_at"] if state else None
        expires = at + SAMPLE_FRESH_FOR + 1 if at is not None else None
        version_matches = at is not None and _same_rule_version(row, state)
        status = _lifecycle(row["spec"], now)
        if status == "ACTIVE":
            if at is None or at > now:
                status = "AWAITING_SAMPLE"
            elif not version_matches:
                status = "AWAITING_VERSION"
            elif not is_active(row["spec"], at):
                status = "AWAITING_SAMPLE"
            elif now >= expires or state["data"].get("quality") == "STALE":
                status = "STALE"
            else:
                status = "CURRENT" if state["data"].get("valid") is True else "UNKNOWN"
        if expires is not None and now >= expires:
            state["data"] = dict(state["data"], quality="STALE")
        row["current"] = state
        row["observation"] = {"status": status, "checked_at": now, "sample_expires_at": expires,
                              "same_version": version_matches, "last_valid_at": state["valid_at"] if state else None}
        return row

    def list(self, who, *, offset=0, limit=1500):
        with self.database.connect(read=True) as db:
            records = db.execute("""SELECT * FROM monitors WHERE json_extract(spec,'$.state')!='ARCHIVED'
                                  ORDER BY updated_at DESC,id LIMIT 1500""")
            now = self.clock()
            permitted = (raw for raw in records if self.allowed(who, raw))
            return [self._observe(db, row_data(raw, "spec"), now) for raw in islice(permitted, offset, offset+limit)]

    def cached_diagnostics(self, who, id):
        """Read one rule, its latest sample and bounded event metadata in one snapshot."""
        with self.database.connect(read=True) as db:
            row = self._observe(db, self._get(db, who, id), self.clock())
            row['triggers'] = rows(db, 'SELECT at,version FROM monitor_hits WHERE id=? ORDER BY at DESC LIMIT 20', (id,))
            row['changes'] = rows(db, 'SELECT at,action FROM monitor_audit WHERE id=? ORDER BY seq DESC LIMIT 20', (id,))
        return row

    def notifications(self):
        with self.database.connect(read=True) as db:
            recent = db.execute("""
                SELECT n.topic AS monitor_id, n.created_at AS at, m.spec,
                       json_group_object(n.channel, n.state) AS channels
                FROM outbox n JOIN monitors m ON m.id = n.topic
                WHERE n.phase = 'MONITOR_HIT' AND n.mode = ?
                GROUP BY n.topic, n.created_at
                ORDER BY n.created_at DESC, n.topic
                LIMIT 50
            """, (self.mode,))
            return [{"monitor_id": row["monitor_id"], "name": row["spec"]["name"],
                     "at": row["at"], "channels": row["channels"]}
                    for row in (row_data(raw, "spec", "channels") for raw in recent)]

    def detail(self, who, id, *, slow=False):
        step, age = History.TIERS[1 if slow else 0]
        with self.database.connect(read=True) as db:
            row = self._get(db, who, id)
            now = self.clock()
            cutoff = now - age
            self._observe(db, row, now)
            row["orderChannels"] = [{"marketId": market_id, "status": "NATIVE_ADAPTER" if market_id in NATIVE_ORDER_MARKETS
                                     else "MARKET_DATA_ONLY"} for market_id in (row["spec"]["long"],row["spec"]["short"]) if market_id]
            row["history"] = [row_data(r, "data") for r in db.execute(
                """SELECT id,at,data FROM monitor_history
                   WHERE id=? AND step=? AND bucket>=? AND at>=? ORDER BY bucket DESC""",
                (id, step, cutoff // step, cutoff))]
            row["hits"] = [row_data(r, "data") for r in db.execute(
                "SELECT * FROM monitor_hits WHERE id=? ORDER BY at DESC LIMIT 80", (id,))]
            row["audit"] = [row_data(r, "before_data", "after_data") for r in db.execute(
                "SELECT * FROM monitor_audit WHERE id=? ORDER BY seq DESC LIMIT 80", (id,))]
            row["handoffs"] = self.candidates(db, id) if who.role in {"owner", "mobile"} else []
        return row

    def change(self, who, operation, id, request, retry_key):
        if who.role not in {"owner", "agent"}:
            raise Problem("当前身份只能查看", 403)
        now = self.clock()
        markets = self.book.snapshot(now)[0] if operation in {"create", "watch-pair", "edit", "copy"} else {}
        with self.database.connect(write=True) as db:
            def apply():
                previous = self._get(db, who, id) if id is not None else None
                if previous:
                    version = integer(request.get("version"), 1)
                    if version != previous["version"]:
                        raise Problem("版本已变化，请重新读取后再修改", 409)
                before = previous["spec"] if previous else None
                if operation == "delete":
                    fields(request, ("version",))
                    db.execute("""UPDATE outbox SET state='CANCELED',result='monitor_deleted'
                               WHERE topic=? AND state IN ('PENDING','RETRY')""", (id,))
                    # The independent candidate snapshot and execution records retain the original market IDs and version.
                    db.execute("UPDATE candidates SET monitor_id=NULL WHERE monitor_id=?", (id,))
                    for table in ("monitor_state", "monitor_history", "monitor_samples", "monitor_hits", "monitor_audit", "monitor_targets"):
                        db.execute(f"DELETE FROM {table} WHERE id=?", (id,))
                    db.execute("DELETE FROM monitors WHERE id=?", (id,))
                    return {"id": id, "version": version, "deleted": True}
                if operation == "watch-pair":
                    fields(request, ("long", "short"))
                    long, short = (identifier(request[side]) for side in ("long", "short"))
                    left, right = get_legs(markets, long, short)
                    if (left["mapping"] != "VERIFIED_MAPPING" or right["mapping"] != "VERIFIED_MAPPING"
                            or left["asset_id"] != right["asset_id"]):
                        raise Problem("该组合的市场规格待核对", 409)
                    existing = db.execute("""SELECT * FROM monitors WHERE owner=?
                        AND json_extract(spec,'$.long')=? AND json_extract(spec,'$.short')=?
                        AND json_extract(spec,'$.state')='ACTIVE' ORDER BY updated_at DESC LIMIT 1""",
                                          (who.id, long, short)).fetchone()
                    if existing:
                        return row_data(existing, "spec")
                    kind = next(name for name, kinds in SPREAD_TYPES.items() if kinds == (left["kind"], right["kind"]))
                    spec = validate_spec(dict(name=f'{left["base"]} · {left["venue"]} 买 / {right["venue"]} 卖',
                                              type=kind, long=long, short=short, basis="auto", conditions=[]))
                elif operation == "create":
                    spec = validate_spec(request)
                elif operation == "edit":
                    fields(request, ("version", "spec"))
                    spec = validate_spec(request["spec"])
                elif operation == "copy":
                    fields(request, ("version",))
                    spec = dict(before, name=(before["name"][:94] + " 副本"), state="ACTIVE", recording=True, subscriptions=[])
                else:
                    fields(request, ("version",))
                    spec = dict(before, state={"pause": "PAUSED", "resume": "ACTIVE"}[operation])
                new = previous is None or operation == "copy"
                if before and before["state"] == "ARCHIVED" and operation != "copy":
                    raise Problem("归档监控只可查看或复制", 409)
                if who.role == "agent" and spec["subscriptions"] != ([] if new else before["subscriptions"]):
                    raise Problem("机会订阅须由用户逐项开启", 403)
                if new or (spec["long"], spec["short"], spec["type"]) != (before["long"], before["short"], before["type"]):
                    validate_markets(spec, markets)
                if new:
                    if db.execute("SELECT count(*) FROM monitors WHERE json_extract(spec,'$.state')!='ARCHIVED'").fetchone()[0] >= 1500:
                        raise Problem("监控对象达到容量上限", 409)
                    monitor_id = "m-" + uuid4().hex
                    version = 1
                    db.execute("INSERT INTO monitors VALUES (?,?,?,?,?)", (monitor_id, who.id, version, now, dump(spec)))
                else:
                    monitor_id = id
                    version = previous["version"] + 1
                    db.execute("UPDATE monitors SET version=?,updated_at=?,spec=? WHERE id=?", (version, now, dump(spec), id))
                    db.execute("UPDATE monitor_state SET streak=0 WHERE id=?", (id,))
                    for channel in set(before["subscriptions"]) - set(spec["subscriptions"]):
                        db.execute("""UPDATE outbox SET state='CANCELED',result='subscription_disabled'
                                   WHERE topic=? AND channel=? AND state IN ('PENDING','RETRY')""", (id, channel))
                    if spec["state"] != "ACTIVE":
                        db.execute("""UPDATE outbox SET state='CANCELED',result='monitor_inactive'
                                   WHERE topic=? AND state IN ('PENDING','RETRY')""", (id,))
                if new or operation == "edit":
                    for market_id in (spec["long"], spec["short"]):
                        scope = (markets.get(market_id) or {}).get("scope")
                        if scope:
                            db.execute("INSERT OR REPLACE INTO monitor_targets VALUES (?,?,?)", (monitor_id, market_id, scope))
                    db.execute("DELETE FROM monitor_targets WHERE id=? AND market_id NOT IN (?,?)",
                               (monitor_id, spec["long"], spec["short"] or spec["long"]))
                previous_revision = {"version": previous["version"], "spec": before} if previous else None
                next_revision = {"version": version, "spec": spec}
                db.execute("""INSERT INTO monitor_audit(id,actor,at,action,before_data,after_data)
                           VALUES (?,?,?,?,?,?)""", (monitor_id, who.id, now, operation, dump(previous_revision), dump(next_revision)))
                return {"id": monitor_id, "owner": who.id if new else previous["owner"], "version": version,
                        "updated_at": now, "spec": spec}
            return idempotent(db, who, retry_key, [operation, id, request], apply)

    def active(self, now):
        with self.database.connect() as db:
            monitors = [row_data(r, "spec") for r in db.execute("SELECT * FROM monitors")]
        return [monitor for monitor in monitors if is_active(monitor["spec"], now)]

    def watch_targets(self, active):
        market_ids = {row["spec"][side] for row in active for side in ("long", "short") if row["spec"][side]}
        targets = self.book.watch_targets(market_ids)
        if not market_ids:
            return targets
        # A saved subscription survives an empty discovery catalogue on restart.
        with self.database.connect(read=True) as db:
            for market_id, scope in db.execute("SELECT DISTINCT market_id,scope FROM monitor_targets"):
                if market_id not in market_ids:
                    continue
                venue, kind, symbol = market_id.split("/", 2)
                group = targets.setdefault("/".join((venue, kind, scope)), [])
                if symbol not in group:
                    group.append(symbol)
        return targets

    def sample(self, markets, fx, now, *, active=None):
        # Compute outside write transactions. Recheck the version and sample watermark before committing.
        active = self.active(now) if active is None else active
        for monitor in active:
            id, spec = monitor["id"], monitor["spec"]
            if not is_active(spec, now):
                continue
            snapshot = evaluate(spec, markets, fx, now)
            with self.database.connect(write=True) as db:
                latest = db.execute("SELECT version FROM monitors WHERE id=?", (id,)).fetchone()
                if not latest or latest[0] != monitor["version"]:
                    continue
                prior = db.execute("SELECT * FROM monitor_state WHERE id=?", (id,)).fetchone()
                if prior and now <= prior["sample_at"]:
                    continue
                last = prior["last_hit"] if prior else None
                valid = now if snapshot["valid"] else prior["valid_at"] if prior else None
                sequential = prior and now - prior["sample_at"] <= SAMPLE_FRESH_FOR
                streak = ((prior["streak"] if sequential else 0) + 1) if snapshot["matched"] else 0
                hit = (streak >= spec["consecutive"] and (last is None or now - last >= spec["cooldown_minutes"] * MINUTE))
                packed = dump(dict(snapshot, rule_version=monitor["version"]))
                sample = dump({k: snapshot[k] for k in ("conditions", "valid", "matched", "quality", "spread_basis", "book_spread_bp")})
                if spec["recording"]:
                    db.executemany("INSERT OR IGNORE INTO monitor_history VALUES (?,?,?,?,?)",
                                   ((id, step, now // step, now, sample) for step, _ in History.TIERS))
                if hit:
                    if spec["recording"]:
                        db.execute("INSERT INTO monitor_hits VALUES (?,?,?,?)", (id, now, monitor["version"], sample))
                    for channel in spec["subscriptions"]:
                        enqueue(db, f"{id}:{now}:{channel}", id, channel, "OPPORTUNITY", now, self.mode,
                                "MONITOR_HIT", "监控条件命中 · 静默",
                                f"监控 {id} 的观察条件已命中。价格和费率为研究数据。",
                                self.link("watch-detail", id))
                    last = now
                db.execute("""INSERT INTO monitor_state VALUES (?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET sample_at=excluded.sample_at,valid_at=excluded.valid_at,
                    streak=excluded.streak,last_hit=excluded.last_hit,data=excluded.data""",
                           (id, now, valid, streak, last, packed))
        with self.database.connect(write=True) as db:
            for step, age in History.TIERS:
                cutoff = now - age
                db.execute("""DELETE FROM monitor_history WHERE rowid IN (
                    SELECT rowid FROM monitor_history WHERE step=? AND bucket<=? AND at<?
                    ORDER BY bucket LIMIT ?
                )""", (step, cutoff // step, cutoff, HISTORY_TRIM_BATCH))

    def submit(self, who, request, retry_key):
        if who.role != "owner":
            raise Problem("候选须由用户显式提交", 403)
        fields(request, ("reason",), ("monitor_id", "version", "long", "short"))
        reason = text_value(request["reason"], 600)
        now = self.clock()
        markets, fx, _ = self.book.snapshot(now)
        with self.database.connect(write=True) as db:
            def apply():
                monitor_id = request.get("monitor_id")
                if monitor_id:
                    fields(request, ("reason", "monitor_id", "version"))
                    monitor = self._get(db, who, identifier(monitor_id))
                    if integer(request["version"], 1) != monitor["version"]:
                        raise Problem("监控已变更，请重新查看快照", 409)
                    spec = monitor["spec"]
                    a, b = get_legs(markets, spec["long"], spec["short"])
                else:
                    fields(request, ("reason", "long", "short"))
                    a, b = get_legs(markets, identifier(request["long"]), identifier(request["short"]))
                if b and b["kind"] == "SPOT":
                    raise Problem("原有研究候选仅接受现货／永续或双永续组合")
                id = "c-" + uuid4().hex
                candidate = {"schema_version": 1, "candidate_id": id, "monitor_id": monitor_id, "created_at": now,
                             "actor": who.id, "mode": self.mode, "reason": reason, "legs": [a, b],
                             "observation": compare(a, b, now, fx) if b else None, "status": "SUBMITTED"}
                db.execute("INSERT INTO candidates VALUES (?,?,?,?,?)", (id, monitor_id, now, who.id, dump(candidate)))
                return candidate
            return idempotent(db, who, retry_key, ["submit", request], apply)

    @staticmethod
    def candidates(db, monitor_id=None, after=(0, ""), limit=50):
        if monitor_id:
            items = db.execute("SELECT * FROM candidates WHERE monitor_id=? ORDER BY at DESC,id DESC LIMIT ?",
                               (monitor_id, limit)).fetchall()
        else:
            items = db.execute("SELECT * FROM candidates WHERE (at,id)>(?,?) ORDER BY at,id LIMIT ?", (*after, limit)).fetchall()
        return [dict(row_data(item, "snapshot"), receipts=[row_data(r, "data") for r in db.execute(
            "SELECT at,data FROM candidate_receipts WHERE id=? ORDER BY seq DESC LIMIT 20", (item["id"],))]) for item in items]
