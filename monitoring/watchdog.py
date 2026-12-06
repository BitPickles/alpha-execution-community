"""Gorkbot's independent, health-only heartbeat receiver and alert loop."""
import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler
import logging
import os
from pathlib import Path
from threading import Event, Thread
from urllib.parse import quote

from .auth import Auth, Principal
from .contracts import SECOND, Problem, dump, fields, identifier, integer, load, now_ms
from .delivery import CHANNELS, Delivery, build_transports, https_url
from .heartbeat import HEARTBEAT_PATH, MAX_OBSERVATION_AGE, hmac_key, validate_heartbeat, verify
from .http_io import LocalHTTPServer, body_bytes, body_json, json_bytes, required_header, target_for
from .incidents import Incidents
from .process import instance_lock
from .storage import Database, rows

LOG = logging.getLogger("gorkbot")
STATIC = Path(__file__).with_name("watch_ui")


class Watchdog:
    def __init__(self, database, host, critical, secret, clock, mode, link, *,
                 degrade=75 * SECOND, lost=180 * SECOND, service_lost=120 * SECOND, recovery_proofs=2):
        if not (0 < degrade < lost and service_lost >= degrade and 1 <= recovery_proofs <= 10):
            raise ValueError("看门狗阈值无效")
        self.database, self.host, self.critical, self.secret = database, host, tuple(dict.fromkeys(critical)), secret
        if not self.critical or "host" in self.critical:
            raise ValueError("需要独立的核心服务标识")
        self.clock, self.link, self.mode = clock, link, mode
        self.degrade, self.lost, self.service_lost, self.recovery_proofs = degrade, lost, service_lost, recovery_proofs
        self.incidents = Incidents(database, clock, mode, link)
        self.last_tick = None

    def receive(self, raw, signature):
        verify(self.secret, raw, signature)
        now = self.clock()
        payload = validate_heartbeat(load(raw.decode("utf-8")), now, self.host)
        sent = payload["sent_at"]
        with self.database.connect(write=True) as db:
            old = db.execute("SELECT signed_at FROM heartbeat WHERE host=?", (self.host,)).fetchone()
            if old and old["signed_at"] >= sent:
                raise Problem("心跳重放或时间逆序", 409)
            db.execute("""INSERT INTO heartbeat VALUES (?,?,?,?) ON CONFLICT(host) DO UPDATE SET
                       signed_at=excluded.signed_at,received_at=excluded.received_at,body=excluded.body""",
                       (self.host, sent, now, dump(payload)))
            self._observe(db, now)
        return {"accepted_at": now}

    def tick(self):
        now = self.clock()
        with self.database.connect(write=True) as db:
            self._observe(db, now)
        self.incidents.tick(now)
        self.last_tick = now

    def _observe(self, db, now):
        beat = db.execute("SELECT * FROM heartbeat WHERE host=?", (self.host,)).fetchone()
        payload = load(beat["body"]) if beat else None
        age = now - beat["received_at"] if beat else None
        good_host = age is not None and 0 <= age < self.degrade
        self._target(db, now, "host", good_host, beat["signed_at"] if good_host else None,
                     None if beat is None else beat["received_at"], self.lost)
        if good_host:
            for id in self.critical:
                detail = payload["services"].get(id)
                good = bool(detail and detail["status"] == "HEALTHY"
                            and -5 * SECOND <= now - detail["observed_at"] <= MAX_OBSERVATION_AGE)
                self._target(db, now, id, good, detail["observed_at"] if good else None, None, self.service_lost)

    def _target(self, db, now, id, good, proof, last_good, timeout):
        old = db.execute("SELECT * FROM health_observations WHERE host=? AND target=?", (self.host, id)).fetchone()
        previous = old["status"] if old else "UNKNOWN"
        bad_since = old["bad_since"] if old else None
        last_proof = old["last_proof"] if old else None
        good_count = old["good_count"] if old else 0
        sequence = old["sequence"] if old else 0
        if good:
            bad_since = None
            if last_proof is None or proof > last_proof:
                good_count += 1
                last_proof = proof
            if previous == "UNREACHABLE":
                state = "RECOVERED" if good_count >= self.recovery_proofs else previous
            elif previous == "RECOVERED":
                state = "HEALTHY" if good_count > self.recovery_proofs else previous
            else:
                state = "HEALTHY"
        else:
            if bad_since is None:
                bad_since = last_good if last_good is not None else now
            good_count = 0
            state = ("UNREACHABLE" if previous == "UNREACHABLE" or now - bad_since >= timeout
                     else "DEGRADED" if previous != "UNKNOWN" or now - bad_since >= self.degrade else "UNKNOWN")
        change = state != previous
        if change:
            sequence += 1
            LOG.info("watch_transition host=%s target=%s state=%s", self.host, id, state)
        db.execute("""INSERT INTO health_observations VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(host,target) DO UPDATE SET status=excluded.status,changed_at=excluded.changed_at,
            bad_since=excluded.bad_since,good_count=excluded.good_count,sequence=excluded.sequence,last_proof=excluded.last_proof""",
                   (self.host, id, state, now if change or old is None else old["changed_at"], bad_since,
                    good_count, sequence, last_proof))
        if change and state in {"UNREACHABLE", "RECOVERED"}:
            incident_id = f"watch-{self.host}-{id}"
            event = {"schema_version": 1, "event_id": f"{incident_id}-{sequence}",
                     "kind": "incident", "observed_at": now,
                     "payload": {"incident_id": incident_id, "type": "CORE_UNAVAILABLE",
                                 "phase": "OPEN" if state == "UNREACHABLE" else "RECOVERED",
                                 "protection": "UNKNOWN", "quality": "VERIFIED",
                                     "intervention": state == "UNREACHABLE", "evidence": f"watch-proof-{sequence}",
                                 "service": id,
                                 "last_heartbeat": self._last_heartbeat(db)}}
            self.incidents.ingest(event, "gorkbot", db=db, received=now)

    def _last_heartbeat(self, db):
        row = db.execute("SELECT received_at FROM heartbeat WHERE host=?", (self.host,)).fetchone()
        return row["received_at"] if row else None

    def status(self):
        now = self.clock()
        with self.database.connect(read=True) as db:
            beat = db.execute("SELECT * FROM heartbeat WHERE host=?", (self.host,)).fetchone()
            targets = rows(db, "SELECT target,status,changed_at,bad_since,last_proof FROM health_observations WHERE host=?",
                           (self.host,))
            events = rows(db, """SELECT id,type,level,status,ack_at,revision,observed_at,json_extract(body,'$.service') AS service
                                 FROM incidents ORDER BY changed_at DESC,id LIMIT 30""")
        for event in events:
            event["link"] = self.link("monitor-event", event["id"])
        return {"schema_version": 1, "at": now, "host": self.host, "mode": self.mode,
                "gorkbot": "HEALTHY" if self.last_tick and now - self.last_tick < 15 * SECOND else "UNKNOWN",
                "watch_tick_at": self.last_tick, "last_m4": beat["received_at"] if beat else None,
                "last_m4_signed": beat["signed_at"] if beat else None, "targets": targets, "incidents": events}


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, _format, *_args):
        pass

    def _reply(self, status, data, mime="application/json; charset=utf-8"):
        content = json_bytes(data) if isinstance(data, dict) else data
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def dispatch(self):
        try:
            target = target_for(self.path)
            path = target.path
            if target.query:
                raise Problem("看门狗接口不接受查询参数", 400)
            watch = self.server.watch
            if self.command == "POST" and path == HEARTBEAT_PATH:
                self._reply(202, watch.receive(body_bytes(self, 8192), required_header(self, "X-Heartbeat-Signature")))
                return
            origins = self.headers.get_all("Origin") or []
            port = self.server.server_port
            if origins and origins not in ([self.server.origin], [f"http://127.0.0.1:{port}"]):
                raise Problem("请求来源未授权", 403)
            static = {"/": ("index.html", "text/html"), "/watch.mjs": ("watch.mjs", "text/javascript"),
                      "/watch.css": ("watch.css", "text/css")}
            if self.command == "GET" and path in static:
                name, mime = static[path]
                self._reply(200, (STATIC / name).read_bytes(), mime + "; charset=utf-8")
                return
            posted = body_json(self) if self.command == "POST" else None
            who = self.server.auth.authenticate(self.headers)
            if self.command == "GET" and path == "/v1/status":
                self._reply(200, watch.status())
                return
            if path.startswith("/v1/incidents/") and who.role == "mobile":
                parts = path.strip("/").split("/")
                id = identifier(parts[2])
                if self.command == "GET" and len(parts) == 4 and parts[3] == "summary":
                    self._reply(200, watch.incidents.owner_view(id))
                    return
                if self.command == "GET" and len(parts) == 3:
                    self._reply(200, watch.incidents.detail(id))
                    return
                if self.command == "POST" and len(parts) == 4 and parts[3] == "ack":
                    data = fields(posted, ("revision",))
                    self._reply(200, watch.incidents.ack(who, id, integer(data["revision"], 1),
                                                        required_header(self, "Idempotency-Key")))
                    return
            raise Problem("路径不存在或当前身份无权限", 404)
        except Problem as error:
            if self.path == HEARTBEAT_PATH:
                LOG.warning("heartbeat_rejected status=%d", error.status)
            self._reply(error.status, {"error": str(error)})
        except (ValueError, UnicodeError):
            self._reply(400, {"error": "请求格式无效"})
        except (OSError, TimeoutError):
            pass

    do_GET = dispatch
    do_POST = dispatch


def make_server(watch, auth, port=8812, origin=None):
    server = LocalHTTPServer(("127.0.0.1", port), Handler)
    server.watch, server.auth, server.origin = watch, auth, origin
    return server


def loop(stop, name, task, seconds):
    while not stop.is_set():
        try:
            again = task()
        except Exception as error:
            LOG.error("%s failed type=%s", name, type(error).__name__)
            again = False
        stop.wait(0 if again else seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8812)
    parser.add_argument("--host", default="m4")
    parser.add_argument("--critical", action="append", default=None)
    parser.add_argument("--degrade-seconds", type=int, default=75)
    parser.add_argument("--lost-seconds", type=int, default=180)
    parser.add_argument("--service-lost-seconds", type=int, default=120)
    parser.add_argument("--public-url")
    parser.add_argument("--deliver", action="store_true")
    args = parser.parse_args()
    base = https_url(args.public_url) if args.public_url else None
    if args.deliver and (args.degrade_seconds < 60 or args.lost_seconds < 120 or args.service_lost_seconds < 90):
        parser.error("开启外发时不得使用本机故障注入的短阈值")
    if args.deliver and not base:
        parser.error("外发需要已配置的 HTTPS 看门狗详情地址")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    auth = Auth([(token, Principal(role, role)) for role, key in (
        ("observer", "GORKBOT_STATUS_TOKEN"), ("mobile", "GORKBOT_ACK_TOKEN")) if (token := os.getenv(key))])
    secret = hmac_key(os.getenv("GORKBOT_HEARTBEAT_SECRET"))
    mode = "WATCHDOG" if args.deliver else "FIXTURE"
    stop = Event()
    workers = []
    try:
        with ExitStack() as stack:
            stack.enter_context(instance_lock(args.data_dir / "gorkbot.lock"))
            database = Database(args.data_dir / "gorkbot.sqlite3")
            link = lambda view, id: (base or f"http://127.0.0.1:{args.port}") + "/#" + view + ("/" + quote(id, safe="") if id else "")
            watch = Watchdog(database, identifier(args.host),
                             [identifier(v) for v in (args.critical or ["monitoring", "notifications", "quant-core"])],
                             secret, now_ms, mode, link, degrade=args.degrade_seconds * SECOND,
                             lost=args.lost_seconds * SECOND, service_lost=args.service_lost_seconds * SECOND)
            transports = build_transports(args.deliver, prefix="GORKBOT_")
            delivery = Delivery(database, transports)
            delivery.recover()
            origin = f"https://{urlsplit(base).netloc}" if base else None
            server = stack.enter_context(make_server(watch, auth, args.port, origin))
            tasks = [("watch", watch.tick, 2)] + [(c, lambda c=c: delivery.once(c), 0.5) for c in CHANNELS]
            for name, task, delay in tasks:
                worker = Thread(target=loop, args=(stop, name, task, delay), daemon=True)
                worker.start()
                workers.append(worker)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                for worker in workers:
                    worker.join(timeout=7)
    finally:
        stop.set()


if __name__ == "__main__":
    main()
