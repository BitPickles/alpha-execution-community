"""Authoritative events, incident transitions and fixed P0 reminder rounds."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .contracts import MINUTE, Problem, decimal, dump, load, validate_event
from .delivery import CHANNELS, enqueue
from .auth import idempotent
from .storage import row_data, rows

BJ = timezone(timedelta(hours=8), "北京时间")
MAX_INCIDENT_AGE = 5 * MINUTE
RANK = {"P2": 0, "P1": 1, "P0": 2}
LOCAL_SIMULATION_SOURCE = "phase3-local-simulation"
KINDS = {
    "EXPOSURE": ("全平台未配平敞口", "核对量化权威汇总、订单与保护状态"),
    "ORDER_UNKNOWN": ("订单结果待核实", "查看权威订单回报和对账证据"),
    "CORE_UNAVAILABLE": ("核心服务持续不可用", "检查本机交易服务，核对最近一次响应"),
    "PROTECTION": ("核心风险保护待核实", "检查量化风险保护与账户对账"),
    "DATA_DEGRADED": ("关键数据链路降级", "检查对应数据源和保护状态"),
    "CONTROLLED": ("已受控低影响事件", "在 Dashboard 查看观察记录"),
}


def beijing(at):
    return datetime.fromtimestamp(at / 1000, BJ).strftime("%Y-%m-%d %H:%M:%S 北京时间")


def level(data):
    if data["quality"] != "VERIFIED":
        return "P1"
    if data["protection"] == "FAILED":
        return "P0"
    if data["type"] == "EXPOSURE":
        value = decimal(data.get("amount_usdt"))
        if value is not None and value > Decimal("200"):
            return "P0"
        return "P2" if value is not None and data["protection"] == "ACTIVE" else "P1"
    if data["protection"] == "UNKNOWN":
        return "P1"
    return "P2" if data["type"] == "CONTROLLED" else "P1"


def cancel_reminders(db, id, reason):
    db.execute("""UPDATE outbox SET state='CANCELED',result=? WHERE topic=? AND phase='REMINDER'
               AND state IN ('PENDING','RETRY')""", (reason, id))


def cancel_urgent(db, incident, reason):
    db.execute("""UPDATE outbox SET state='CANCELED',result=?
               WHERE topic=? AND priority=0 AND created_at>=? AND state IN ('PENDING','RETRY')""",
               (reason, incident['id'], incident['started_at']))


def confirmed_urgent(db, incident):
    if level(incident['body']) == 'P0':
        return True
    return any(level(load(row['body'])) == 'P0' for row in db.execute(
        """SELECT body FROM transitions WHERE id=? AND at>=? AND level='P0'
           AND phase IN ('OPENED','UPGRADED','WORSENED','RECLASSIFIED')""",
        (incident['id'], incident['started_at'])))


class Incidents:
    def __init__(self, database, clock, mode, link, *, bark_p1=False):
        self.database, self.clock, self.mode, self.link = database, clock, mode, link
        self.bark_p1 = bark_p1
        self._reclassify_legacy()

    def _reclassify_legacy(self):
        now = self.clock()
        with self.database.connect(write=True) as db:
            for row in db.execute("""SELECT * FROM incidents AS i WHERE level='P0' AND
                (status='OPEN' OR EXISTS(SELECT 1 FROM outbox WHERE topic=i.id AND priority=0
                 AND created_at>=i.started_at AND state IN ('PENDING','RETRY')))""").fetchall():
                old = row_data(row, 'body')
                if confirmed_urgent(db, old):
                    continue
                cancel_urgent(db, old, 'v1_0_1_unconfirmed_risk')
                if old['status'] != 'OPEN':
                    continue
                data, id, revision = old['body'], old['id'], old['revision'] + 1
                severity = level(data)
                db.execute("""UPDATE incidents SET level=?,revision=?,changed_at=?,round_at=NULL,
                           reminder_index=0,ack_at=NULL WHERE id=?""", (severity, revision, now, id))
                self._audit(db, id, now, 'RECLASSIFIED', severity, 'dashboard-upgrade', data)
                self._notify(db, id, revision, severity, 'RECLASSIFIED', data, old['observed_at'], now, old['source'])
            db.execute("""UPDATE outbox SET priority=1,
                       message=json_set(message,'$.level','P1','$.title',
                                        replace(json_extract(message,'$.title'),'[P0]','[P1]'))
                       WHERE phase='RECOVERED' AND priority=0 AND state IN ('PENDING','RETRY')""")

    def ingest(self, event, source, *, db=None, received=None):
        now = self.clock() if received is None else received
        validate_event(event, now)
        if db is None:
            with self.database.connect(write=True) as tx:
                return self._ingest(tx, event, source, now)
        return self._ingest(db, event, source, now)

    def _ingest(self, db, event, source, now):
        id, kind, observed, data = (event[key] for key in ("event_id", "kind", "observed_at", "payload"))
        raw = dump(event)
        previous = db.execute("SELECT body,source FROM input_events WHERE event_id=?", (id,)).fetchone()
        if previous:
            if (previous["body"], previous["source"]) != (raw, source):
                raise Problem("来源事件 ID 已用于不同事实", 409)
            return {"event_id": id, "status": "DUPLICATE"}
        db.execute("INSERT INTO input_events VALUES (?,?,?,?,?,?)", (id, kind, now, observed, source, raw))
        if kind == "incident":
            if now - observed > MAX_INCIDENT_AGE:
                raise Problem("事故事件已过有效期，请提交最新权威证据", 409)
            self._transition(db, data, source, now, observed)
        elif kind == "ledger":
            db.execute("""INSERT INTO ledger_windows VALUES (?,?,?) ON CONFLICT(window_end) DO UPDATE
                          SET observed_at=excluded.observed_at,event_id=excluded.event_id
                          WHERE excluded.observed_at>ledger_windows.observed_at""", (data["to"], observed, id))
        elif kind == "candidate_receipt":
            if not db.execute("SELECT 1 FROM candidates WHERE id=?", (data["candidate_id"],)).fetchone():
                raise Problem("候选不存在", 404)
            db.execute("INSERT INTO candidate_receipts(id,at,data) VALUES (?,?,?)",
                       (data["candidate_id"], observed, dump(dict(data, event_id=id, source=source))))
        return {"event_id": id, "status": "RECORDED"}

    def _transition(self, db, data, source, now, observed):
        id = data["incident_id"]
        old = row_data(db.execute("SELECT * FROM incidents WHERE id=?", (id,)).fetchone(), "body")
        phase = data["phase"]
        observed_level = severity = level(data)
        recovered = phase == "RECOVERED"
        if old and (old["type"] != data["type"] or old["source"] != source):
            raise Problem("事故类型或来源与现有事故冲突", 409)
        if old and observed <= old["observed_at"]:
            return
        if recovered:
            if not old or old["status"] != "OPEN":
                return
            if (data["evidence"] == old["body"]["evidence"] or data["protection"] == "FAILED"
                    or (data["protection"] != "ACTIVE" and
                        (data["type"] in {"ORDER_UNKNOWN", "PROTECTION"} or old["level"] == "P0"))):
                raise Problem("恢复需要不同的可信恢复证据", 409)
            past = db.execute("""SELECT min(priority) FROM outbox WHERE topic=? AND created_at>=?
                              AND state IN ('ACCEPTED','UNKNOWN','SENDING','SIMULATED')""",
                              (id, old["started_at"])).fetchone()[0]
            urgent = old["level"] == "P0" or (past == 0 and confirmed_urgent(db, old))
            severity = "P0" if urgent else "P1" if past == 1 else old["level"]
            db.execute("""UPDATE incidents SET status='RECOVERED',changed_at=?,observed_at=?,body=?,
                       round_at=NULL WHERE id=?""", (now, observed, dump(data), id))
            cancel_reminders(db, id, "incident_recovered")
            cancel_urgent(db, old, "incident_recovered")
            self._audit(db, id, now, "RECOVERED", severity, source, data)
            self._notify(db, id, old["revision"], severity, "RECOVERED", data, observed, now, source)
            return

        new = old is None or old["status"] != "OPEN"
        if (not new and old['level'] == 'P0' and severity != 'P0'
                and (data['quality'] != 'VERIFIED' or data['protection'] != 'ACTIVE')):
            # Keep verified risk open until there is positive evidence to lower it.
            severity = 'P0'
        worsened = phase == "WORSENED" and (severity != "P0" or observed_level == "P0") and not db.execute(
            "SELECT 1 FROM transitions WHERE id=? AND json_extract(body,'$.change_id')=?",
            (id, data.get("change_id"))).fetchone()
        upgraded = bool(old and not new and RANK[severity] > RANK[old["level"]])
        changed = new or bool(old and old["level"] != severity) or worsened
        round_reset = new or upgraded or worsened
        revision = (old["revision"] if old else 0) + int(round_reset)
        status = "OPEN"
        round_at = now if severity == "P0" and round_reset else old["round_at"] if severity == "P0" else None
        reminder_index = 0 if round_reset else old["reminder_index"]
        ack_at = None if round_reset else old["ack_at"]
        start = now if new else old["started_at"]
        changed_at = now if changed else old["changed_at"]
        db.execute("""INSERT INTO incidents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                   level=excluded.level,status=excluded.status,revision=excluded.revision,
                   started_at=excluded.started_at,changed_at=excluded.changed_at,observed_at=excluded.observed_at,
                   round_at=excluded.round_at,reminder_index=excluded.reminder_index,
                   ack_at=excluded.ack_at,body=excluded.body""",
                   (id, data["type"], severity, status, revision, start, changed_at, observed, round_at,
                    reminder_index, ack_at, dump(data), source))
        if changed:
            actual = "OPENED" if new else "UPGRADED" if upgraded else "WORSENED" if worsened else "RECLASSIFIED"
            self._audit(db, id, now, actual, severity, source, data)
            if round_reset or severity != "P0":
                cancel_reminders(db, id, "superseded_round")
            if not new and old['level'] == 'P0' and severity != 'P0':
                cancel_urgent(db, old, 'risk_reclassified')
            if round_reset or severity != old['level']:
                self._notify(db, id, revision, severity, actual, data, observed, now, source)

    @staticmethod
    def _audit(db, id, at, phase, severity, actor, data):
        db.execute("INSERT INTO transitions(id,at,phase,level,actor,body) VALUES (?,?,?,?,?,?)",
                   (id, at, phase, severity, actor, dump(data)))

    def _notify(self, db, id, revision, severity, phase, data, observed, now, source, reminder=None):
        if severity == "P2":
            return
        channels = CHANNELS if severity == "P0" or self.bark_p1 else ("telegram",)
        title, action = KINDS[data["type"]]
        marker = "恢复" if phase == "RECOVERED" else "催告" if phase == "REMINDER" else "告警"
        delivery_level = "P1" if phase == "RECOVERED" else severity
        protection = {"ACTIVE": "权威来源确认保护有效", "FAILED": "保护失效", "UNKNOWN": "保护未知"}[data["protection"]]
        current = now - observed <= MAX_INCIDENT_AGE and data["quality"] == "VERIFIED"
        if not current:
            protection = "当前保护待核实"
        exposure = data.get("amount_usdt") if current else None
        risk = f"{exposure} USDT · {data['strategy_count']} 个策略" if exposure is not None else "未知"
        last = data.get("last_heartbeat")
        health = (f"服务 {data['service']} · 最后可信心跳 {beijing(last) if last else '未知'}\n"
                  if data.get("service") else "")
        body = (f"事件 #{id} · 观测 {beijing(observed)} · 检测 {beijing(now)}\n"
                f"{health}保护状态 {protection} · 实际敞口 {risk}\n"
                + ("可信来源已报告恢复，查看原事故与时间线。" if phase == "RECOVERED" else f"处理建议 {action}。"))
        for channel in channels:
            mode = "FIXTURE" if source == LOCAL_SIMULATION_SOURCE else self.mode
            enqueue(db, f"{id}:{revision}:{phase}:{reminder or 0}:{channel}", id, channel, delivery_level, now, mode,
                    phase, f"[{delivery_level}] {title} · {marker}", body, self.link("monitor-event", id))

    def tick(self, now=None):
        now = self.clock() if now is None else now
        with self.database.connect(write=True) as db:
            for row in db.execute("SELECT * FROM incidents WHERE status='OPEN' AND level='P0' AND ack_at IS NULL"):
                if row["round_at"] is None:
                    continue
                minutes = (now - row["round_at"]) // MINUTE
                due = 0 if minutes < 3 else 1 if minutes < 10 else 2 + (minutes - 10) // 30
                if due <= row["reminder_index"]:
                    continue
                db.execute("UPDATE incidents SET reminder_index=? WHERE id=?", (due, row["id"]))
                data = load(row["body"])
                self._audit(db, row["id"], now, "REMINDER", "P0", "scheduler", {"index": due})
                self._notify(db, row["id"], row["revision"], "P0", "REMINDER", data, row["observed_at"], now,
                             row["source"], due)

    def ack(self, who, id, revision, retry_key):
        if who.role not in {"owner", "mobile"}:
            raise Problem("无确认知悉权限", 403)
        now = self.clock()
        with self.database.connect(write=True) as db:
            def apply():
                row = db.execute("SELECT * FROM incidents WHERE id=?", (id,)).fetchone()
                if not row:
                    raise Problem("事故不存在", 404)
                if row["revision"] != revision or row["status"] != "OPEN":
                    raise Problem("事故已发生变化，请重新查看", 409)
                at = row["ack_at"] if row["ack_at"] is not None else now
                if row["ack_at"] is None:
                    db.execute("INSERT INTO acknowledgements VALUES (?,?,?,?)", (id, revision, who.id, at))
                    db.execute("UPDATE incidents SET ack_at=? WHERE id=?", (at, id))
                    cancel_reminders(db, id, "acknowledged")
                    self._audit(db, id, at, "ACKNOWLEDGED", row["level"], who.id, {"revision": revision})
                return {"id": id, "revision": revision, "ack_at": at, "status": row["status"]}
            return idempotent(db, who, retry_key, ["ack", id, revision], apply)

    def list(self, *, limit=100, offset=0):
        with self.database.connect() as db:
            return [row_data(row, "body") for row in db.execute("""SELECT * FROM incidents ORDER BY
                    status='OPEN' DESC,level,changed_at DESC,id LIMIT ? OFFSET ?""", (limit,offset))]

    def owner_view(self, id):
        """The workbench needs business facts and milestones, without transport logs or private actor IDs."""
        with self.database.connect(read=True) as db:
            row = row_data(db.execute("""SELECT id,type,level,status,source,revision,started_at,observed_at,ack_at,body
                                         FROM incidents WHERE id=?""",(id,)).fetchone(), "body")
            if row is None:
                raise Problem("事故不存在",404)
            body = row['body']
            row['body'] = {k:body[k] for k in ('quality','protection','amount_usdt','strategy_count','service',
                                                'last_heartbeat','intervention') if k in body}
            if row['source'] != LOCAL_SIMULATION_SOURCE:
                row['source'] = None
            row['timeline'] = rows(db,"SELECT at,phase,level FROM transitions WHERE id=? ORDER BY seq DESC LIMIT 30",(id,))
            row['deliveries'] = rows(db,"""SELECT channel,phase,created_at,state FROM outbox WHERE topic=?
                                           ORDER BY created_at DESC,key LIMIT 30""",(id,))
            return row

    def detail(self, id):
        with self.database.connect(read=True) as db:
            row = row_data(db.execute("SELECT * FROM incidents WHERE id=?", (id,)).fetchone(), "body")
            if not row:
                raise Problem("事故不存在", 404)
            row["timeline"] = [row_data(r, "body") for r in db.execute(
                "SELECT * FROM transitions WHERE id=? ORDER BY seq DESC LIMIT 200", (id,))]
            row["deliveries"] = rows(db, """SELECT key,channel,phase,created_at,due_at,state,result,reference,attempts
                                          FROM outbox WHERE topic=? ORDER BY created_at DESC LIMIT 200""", (id,))
            row["attempts"] = rows(db, """SELECT a.* FROM attempts a JOIN outbox o ON o.key=a.key
                                        WHERE o.topic=? ORDER BY a.started_at DESC LIMIT 200""", (id,))
            row["acknowledgements"] = rows(db, "SELECT * FROM acknowledgements WHERE id=? ORDER BY revision DESC", (id,))
            return row
