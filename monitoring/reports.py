"""Beijing noon reports built from current health and the exact authority-ledger window."""
from .contracts import DAY, HOUR, MINUTE, SECOND, display_platform, dump, load
from .delivery import enqueue
from .incidents import MAX_INCIDENT_AGE, beijing

# China Standard Time is UTC+08. Local noon is 04:00 UTC on that date.
NOON_UTC_OFFSET = 4 * HOUR
LEDGER_GRACE = 25 * SECOND


def last_noon(now):
    return (now - NOON_UTC_OFFSET) // DAY * DAY + NOON_UTC_OFFSET


def platform(db, now, simulated):
    row = db.execute("SELECT body FROM input_events WHERE kind='platform' ORDER BY observed_at DESC LIMIT 1").fetchone()
    return display_platform(load(row["body"]) if row else None, now, simulated)


def risk(db, now):
    row = db.execute("""SELECT id,observed_at,body,source FROM incidents WHERE type='EXPOSURE'
                      ORDER BY observed_at DESC LIMIT 1""").fetchone()
    if not row:
        return {"quality": "UNKNOWN", "amount_usdt": None, "observed_at": None, "source": None}
    payload = load(row["body"])
    fresh = 0 <= now - row["observed_at"] <= MAX_INCIDENT_AGE
    return {"quality": payload["quality"] if fresh else "STALE",
            "amount_usdt": payload.get("amount_usdt") if fresh else None,
            "observed_at": row["observed_at"], "source": row["source"], "evidence": payload["evidence"],
            "strategy_count": payload["strategy_count"], "incident_id": row["id"]}


def ledger(db, end):
    row = db.execute("""SELECT i.source,i.observed_at,i.body FROM ledger_windows w
                        JOIN input_events i ON w.event_id=i.event_id WHERE w.window_end=?""", (end,)).fetchone()
    if not row:
        return None
    payload = load(row["body"])["payload"]
    if payload["fee_basis"] is None or payload["fees_usdt"] is None:
        payload["net_usdt"] = None
    return dict(payload, source=row["source"], observed_at=row["observed_at"])


def counts(db, now):
    result = {"active": 0, "paused": 0, "archived": 0, "stale": 0}
    for row in db.execute("SELECT spec,valid_at FROM monitors m LEFT JOIN monitor_state s ON m.id=s.id"):
        spec = load(row["spec"])
        result[spec["state"].lower()] += 1
        if spec["state"] == "ACTIVE" and (row["valid_at"] is None or now - row["valid_at"] > 3 * MINUTE):
            result["stale"] += 1
    return result


class Reports:
    def __init__(self, database, clock, mode, link):
        self.database, self.clock, self.mode, self.link = database, clock, mode, link

    def summary(self, market, health, now=None):
        now = self.clock() if now is None else now
        with self.database.connect(read=True) as db:
            end = last_noon(now)
            current = self._facts(db, market, health, now, end)
            current["last_report"] = self.latest(db)
            report = current["last_report"]
            delivery = db.execute("SELECT state,result,attempts FROM outbox WHERE key=?",
                                  (f'report:{report["to"]}:telegram',)).fetchone() if report else None
            current["report_delivery"] = dict(delivery) if delivery else None
            return current

    def tick(self, market, health, now=None):
        now = self.clock() if now is None else now
        end = last_noon(now)
        with self.database.connect(write=True) as db:
            latest = db.execute("SELECT max(window_end) FROM reports").fetchone()[0]
            if latest is not None and latest >= end:
                return None
            if now - end < LEDGER_GRACE and ledger(db, end) is None:
                return None
            data = self._facts(db, market, health, now, end)
            data["delivery_window"] = "ON_TIME" if now - end < MINUTE else "LATE"
            data["missed_previous_days"] = None if latest is None else max(0, (end - latest) // DAY - 1)
            db.execute("INSERT INTO reports VALUES (?,?,?)", (end, now, dump(data)))
            label = "准时报表" if data["delivery_window"] == "ON_TIME" else "补报"
            enqueue(db, f"report:{end}:telegram", f"report:{end}", "telegram", "REPORT", now, self.mode,
                    "NOON_REPORT", f"运营日报 · {label}" + (" · 模拟" if self.mode == "FIXTURE" else ""),
                    render_report(data), self.link("monitor-events", None))
            return data

    @staticmethod
    def latest(db):
        row = db.execute("SELECT body FROM reports ORDER BY window_end DESC LIMIT 1").fetchone()
        return load(row["body"]) if row else None

    def _facts(self, db, market, health, now, end):
        open_events = [dict(row) for row in db.execute("""SELECT id,level,type,ack_at FROM incidents
                       WHERE status='OPEN' AND level IN ('P0','P1') ORDER BY level,changed_at DESC LIMIT 50""")]
        resolved = [dict(row) for row in db.execute("""SELECT id,at,level FROM transitions
                    WHERE phase='RECOVERED' AND level IN ('P0','P1') AND at>=? AND at<?
                    ORDER BY at DESC LIMIT 50""", (end - DAY, end))]
        failed = {r["channel"]: r["n"] for r in db.execute("""SELECT o.channel,count(*) AS n FROM attempts a
                    JOIN outbox o ON a.key=o.key WHERE a.state IN ('RETRY','FAILED','UNAVAILABLE','UNKNOWN')
                    AND a.started_at>=? AND a.started_at<? GROUP BY o.channel""", (end - DAY, end))}
        open_counts = {r["level"]: r["n"] for r in db.execute("""SELECT level,count(*) AS n FROM incidents
                      WHERE status='OPEN' GROUP BY level""")}
        return {"from": end - DAY, "to": end, "as_of": now, "timezone": "Asia/Shanghai",
                "risk_daily_boundary": "UTC 00:00", "mode": self.mode, "market": market, "health": health,
                "platform": platform(db, now, self.mode == "FIXTURE"), "ledger": ledger(db, end),
                "risk": risk(db, now), "monitors": counts(db, now), "open_incidents": open_events,
                "open_counts": open_counts, "resolved_incidents": resolved, "failed_attempts": failed,
                "needs_attention": any(r["level"] == "P0" for r in open_events)}


def render_report(data):
    ledger = data["ledger"]
    mode = data["platform"]
    market, health, watch = data["market"], data["health"], data["monitors"]
    get = lambda key: ledger[key] if ledger and ledger.get(key) is not None else "待核算"
    money = data["risk"]["amount_usdt"]
    risk_value = f"{money} USDT" if money is not None else "未知"
    strategies = mode.get("strategies")
    labels = ("策略未知" if strategies is None else "策略 " + str(len(strategies)) + " · " + "、".join(
        f'{s["id"]} {s["mode"]}（{s["reason"]}）' for s in strategies[:12]))
    cover = sum(row["status"] == "OK" for row in market.get("coverage", []))
    heart = health.get("last_m4")
    lines = [
        f'{beijing(data["from"])} 至 {beijing(data["to"])}',
        f'生成 {beijing(data["as_of"])} · 风控日界 UTC 00:00',
        f'量化 {mode["mode"]}（{mode.get("reason", mode["quality"])}） · {labels}',
        f'本机交易服务最近响应 {beijing(heart) if heart else "未知"}',
        f'派单尝试 {get("attempts")} · 订单 {get("orders")} · 成交 {get("fills")} · 完整配平 {get("paired")}',
        f'已实现净收益 {get("net_usdt")} USDT · 费用 {get("fees_usdt")} USDT · 费用口径 {get("fee_basis")}',
        f'账本证据 {get("evidence")} · 未配平 {risk_value} · 风险来源 {data["risk"]["source"] or "未知"}',
        f'敞口观测 {beijing(data["risk"]["observed_at"]) if data["risk"]["observed_at"] else "未知"}',
        f'未解决 P0 {data["open_counts"].get("P0", 0)} / P1 {data["open_counts"].get("P1", 0)}',
        '待查 ' + ("、".join(r["id"] for r in data["open_incidents"][:6]) or "无本地记录"),
        '报告期恢复 ' + ("、".join(r["id"] for r in data["resolved_incidents"][:6]) or "无本地记录"),
        f'报告期未确认送达尝试 TG {data["failed_attempts"].get("telegram", 0)} / Bark {data["failed_attempts"].get("bark", 0)}',
        f'监控运行 {watch["active"]} / 暂停 {watch["paused"]} / 待核实数据 {watch["stale"]}',
        f'市场覆盖 {cover}/10 · 候选 {market.get("candidate_count", "未知")} · {market.get("degraded") or "扫描状态见 Dashboard"}',
        f'上次完整扫描 {beijing(market["last_full"]) if market.get("last_full") else "未知"}',
        "需要人工介入" if data["needs_attention"] else "本地事件记录中暂无待人工紧急事件",
    ]
    if data.get("missed_previous_days"):
        lines.append(f'此前缺报 {data["missed_previous_days"]} 个工作周期，留存缺报记录。')
    return "\n".join(lines)
