"""Windows/M4 orchestration. Scanning, incident scheduling and delivery use separate loops."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
from threading import Event, RLock, Thread
import time
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from .auth import Auth, Principal
from .contracts import MINUTE, SECOND, VENUES, decimal, dump, identifier, load, now_ms
from .delivery import CHANNELS, Delivery, NoRedirect, build_transports, https_url
from .fixture import platform as fixture_platform, quotes
from .incidents import Incidents
from .market import MarketBook, READABLE, observation_expires_at, scan, spot_spreads
from .monitors import Monitors
from .process import instance_lock
from .reports import Reports
from .storage import Database, History
from .watchdog import loop

VERSION = "monitor-v1.0.0"
GIB = 1024 ** 3
HISTORY_LIMIT = 4 * GIB
WATCH_SECONDS = 30
FEED = Path(__file__).with_name("feed") / "collector.mjs"


class NodeFeed:
    def __init__(self):
        self.process = None
        self.replies = None

    @staticmethod
    def _receive(stdout, replies):
        try:
            line_limit = 20 * 1024 * 1024
            while line := stdout.readline(line_limit + 1):
                if len(line) > line_limit or not line.endswith(b"\n"):
                    break
                replies.put_nowait(line)
        except (OSError, ValueError, queue.Full):
            pass

    def __call__(self, _now, *, open_interest=True, targets=None):
        try:
            if not self.process or self.process.poll() is not None:
                self.close()
                env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP") if key in os.environ}
                self.process = subprocess.Popen(
                    ["node", "--max-old-space-size=256", str(FEED)], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                self.replies = queue.Queue(maxsize=1)
                Thread(target=self._receive, args=(self.process.stdout, self.replies), daemon=True).start()
            command = "scan" if open_interest else "scan-quotes"
            if targets is not None:
                command = "watch " + dump(targets)
            self.process.stdin.write((command + "\n").encode("utf-8"))
            self.process.stdin.flush()
            return load(self.replies.get(timeout=50))
        except (OSError, ValueError, queue.Empty):
            self.close()
            if targets is not None:
                return []
            return [{"venue": venue, "kind": kind, "status": "UNAVAILABLE", "markets": [],
                     "note": "公共行情进程未返回可用批次"} for venue in VENUES for kind in ("SPOT", "PERP")]

    def close(self):
        process = self.process
        self.process = None
        if not process:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        process.stdin.close()
        process.stdout.close()


def resource_pressure(directory, history_path):
    try:
        if shutil.disk_usage(directory).free < 20 * GIB:
            return "磁盘可用低于 20 GiB"
        if history_path.exists():
            uri = history_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, timeout=3, uri=True)) as db:
                used = db.execute("""SELECT (page_count - freelist_count) * page_size
                    FROM pragma_page_count(), pragma_freelist_count(), pragma_page_size()
                """).fetchone()[0]
            if used >= HISTORY_LIMIT:
                return "行情历史达到 4 GiB"
    except (OSError, sqlite3.Error):
        return "磁盘健康待核实"
    if hasattr(os, "getloadavg") and os.getloadavg()[0] >= max(1, os.cpu_count() or 1) * 0.85:
        return "主机负载达到容量线"
    if os.name != "nt":
        import resource
        import sys
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if peak * (1 if sys.platform == "darwin" else 1024) > 384 * 1024 ** 2:
            return "监控进程内存达到容量线"
    return None


def poll_watch(base, token):
    request = Request(base + "/v1/status", headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=5) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("watch_response_size")
    return load(raw)


class Runtime:
    def __init__(self, directory, mode, auth, *, clock=now_ms, feed=None, transports=None,
                 base=None, authority=False, bark_p1=False, watch=None, pressure=resource_pressure, scan_seconds=60):
        self.directory = Path(directory)
        self.database = Database(self.directory / "monitoring.sqlite3")
        self.history = History(self.directory / "market-cache.sqlite3")
        self.book = MarketBook()
        self.auth, self.clock, self.mode = auth, clock, mode
        self.authority, self.base, self.watch = authority, base, watch
        self.pressure = pressure
        self.scan_seconds = scan_seconds
        self.feed = feed if feed is not None else quotes if mode == "FIXTURE" else NodeFeed()
        self.watch_feed = NodeFeed() if feed is None and mode != "FIXTURE" else None
        self.lock = RLock()
        self.market_info = {}
        self.market_rank = []
        self._single_period_rank = []
        self._single_period_markets = {}
        self._rank_at = None
        self._rank_until = None
        self.rank_lock = RLock()
        self.health = {"gorkbot": "UNKNOWN", "last_m4": None, "targets": [], "incidents": []}
        self.local_tick = {}
        self.monitors = Monitors(self.database, self.book, clock, mode, self.link)
        self.incidents = Incidents(self.database, clock, mode, self.link, bark_p1=bark_p1)
        self.reports = Reports(self.database, clock, mode, self.link)
        self.delivery = Delivery(self.database, transports or {}, clock)

    def link(self, view, id):
        if not self.base:
            return None
        return self.base + "/#" + view + ("/" + quote(id, safe="") if id else "")

    def poll_watch(self):
        if not self.watch:
            return
        at = self.clock()
        try:
            data = self.watch()
            if data.get("schema_version") != 1 or type(data.get("at")) is not int or abs(at - data["at"]) > 2 * MINUTE:
                raise ValueError("watch_clock_or_version")
        except (ValueError, OSError, TypeError, AttributeError):
            with self.lock:
                self.health = dict(self.health, gorkbot="UNREACHABLE", failure_at=at)
            return
        with self.lock:
            self.health = data

    def _degrade_market(self, reason):
        with self.rank_lock:
            self.book.set_degraded(reason)
            with self.lock:
                self.market_info.update(degraded=reason, candidate_count=None)

    def scan_once(self):
        started = self.clock()
        pressure = self.pressure(self.directory, self.history.database.path)
        # Discovery uses bulk prices. A paired monitor has its own executable-side observations.
        if pressure:
            self._degrade_market(pressure)
        batch = (self.feed(started, open_interest=not pressure) if isinstance(self.feed, NodeFeed)
                 else self.feed(started))
        # Publish the opportunity list with this market scan before writing monitor history.
        with self.rank_lock:
            now = self.clock()
            self.book.apply(batch, now, complete=not pressure)
            markets, fx, meta = self.book.snapshot(now)
            if meta["degraded"] and not pressure and not self._has_fresh_collection(batch, markets):
                pressure = meta["degraded"]
            if pressure:
                with self.lock:
                    self.market_info = dict(meta, candidate_count=None)
            elif self._update_rank(markets, fx, dict(meta, degraded=None), now):
                self.book.set_degraded(None)
            else:
                pressure = meta["degraded"]
        if self.mode == "FIXTURE":
            self.incidents.ingest(fixture_platform(now), "local-fixture")
        if isinstance(self.feed, NodeFeed):
            singles = [row for row in self.monitors.active(now) if not row["spec"]["short"]]
            self.monitors.sample(markets, fx, now, active=singles)
        else:
            self.monitors.sample(markets, fx, now)
        try:
            self.history.sample({} if pressure else markets, now)
        except (OSError, sqlite3.Error):
            pressure = pressure or "行情历史无法写入"
            self._degrade_market(pressure)
        return pressure

    @staticmethod
    def _has_fresh_collection(batch, markets):
        collected = {(part["venue"], part["kind"]) for part in batch if part["status"] == "OK" and part["markets"]}
        for market in markets.values():
            if (market["venue"], market["kind"]) in collected:
                if any(point["quality"] in READABLE for point in market["prices"].values()):
                    return True
                if (market.get("funding") or {}).get("quality") in READABLE:
                    return True
        return False

    def watch_once(self):
        started = self.clock()
        active = self.monitors.active(started)
        targets = self.monitors.watch_targets(active)
        if not targets:
            return
        batch = (self.watch_feed or self.feed)(started, open_interest=False, targets=targets)
        now = self.clock()
        personal = MarketBook()
        personal.apply(batch, now, complete=False)
        markets, _, _ = personal.snapshot(now)
        self.monitors.sample(markets, self.book.exchange_rates(now), now, active=active)

    def _update_rank(self, markets, fx, meta, now):
        expires = now + 45 * SECOND
        for market in markets.values():
            points = list(market["prices"].values())
            if market.get("funding"):
                points.append(market["funding"])
            for point in points:
                if point["quality"] not in READABLE:
                    continue
                for limit in (observation_expires_at(point), point.get("next_at") or expires):
                    if now < limit < expires:
                        expires = limit
        funding_pairs = list(scan(markets, fx, now))
        spot_pairs = list(spot_spreads(markets, fx, now))
        pairs = [row for row in funding_pairs if (decimal(row["funding_bp"]) or 0) > 0] + spot_pairs
        with self.lock:
            if self._rank_at is not None and now < self._rank_at:
                return False
            self._rank_until = expires
            self.market_rank = pairs
            self._single_period_rank = funding_pairs + spot_pairs
            self._single_period_markets = markets
            self.market_info = dict(meta, candidate_count=len(pairs), comparison_count=len(pairs))
            self._rank_at = now
            return True

    def _refresh_rank(self, now):
        # The caller holds rank_lock across the cached snapshot read.
        with self.lock:
            needs_refresh = (self._rank_until is not None and now >= self._rank_until
                             and not self.market_info.get("degraded"))
        if needs_refresh:
            markets, fx, details = self.book.snapshot(now)
            self._update_rank(markets, fx, details, now)

    def ranks(self, now):
        with self.rank_lock:
            self._refresh_rank(now)
            with self.lock:
                meta = dict(self.market_info)
                rank = self.market_rank
        if meta.get("degraded"):
            # Keep the last complete catalogue visible, with no current ranking claims.
            rank = [dict(row, price_state="STALE", funding_state="STALE", spread_bp=None, funding_bp=None)
                    for row in rank]
        return rank, meta

    def single_period_ranks(self, now):
        with self.rank_lock:
            self._refresh_rank(now)
            with self.lock:
                rank, markets = self._single_period_rank, self._single_period_markets
                meta = dict(self.market_info)
            if "coverage" not in meta:
                _, _, meta = self.book.snapshot(now)
        if not meta.get("degraded"):
            meta.update(candidate_count=len(rank), comparison_count=len(rank))
        return rank, markets, meta

    def opportunity_snapshot(self, now):
        with self.rank_lock:
            markets, fx, meta = self.book.snapshot(now)
            if meta["degraded"] and self._single_period_markets:
                markets = self._single_period_markets
            return markets, fx, meta

    def snapshot_info(self):
        with self.lock:
            return dict(self.market_info), dict(self.health)

    def scheduler(self):
        now = self.clock()
        self.incidents.tick(now)
        market, health = self.snapshot_info()
        self.reports.tick(market, health, now)
        self.local_tick["monitoring"] = now

    def channel(self, name):
        work = self.delivery.once(name)
        self.local_tick[name] = self.clock()
        return work

    def local_health(self, service):
        now = self.clock()
        keys = CHANNELS if service == "notifications" else ("monitoring",)
        good = all(key in self.local_tick and now - self.local_tick[key] <= 20 * SECOND for key in keys)
        return {"service": service, "status": "HEALTHY" if good else "UNKNOWN",
                "observed_at": min((self.local_tick.get(key, now) for key in keys)), "version": VERSION}

    @contextmanager
    def workers(self):
        stop = Event()
        self.delivery.recover()
        def scan_loop():
            while not stop.is_set():
                start = time.monotonic()
                try:
                    degraded = self.scan_once()
                except Exception as error:
                    degraded = "扫描循环异常"
                    self._degrade_market(degraded)
                    print("monitor_scan_failed " + type(error).__name__, flush=True)
                interval = self.scan_seconds * (3 if degraded else 1)
                stop.wait(max(1, start + interval - time.monotonic()))
        tasks = [("scheduler", self.scheduler, 1)] + [(c, lambda c=c: self.channel(c), 0.5) for c in CHANNELS]
        if self.watch_feed is not None:
            tasks.append(("watch-quotes", self.watch_once, min(WATCH_SECONDS, self.scan_seconds / 2)))
        if self.watch:
            tasks.append(("watch-status", self.poll_watch, 30))
        threads = [Thread(target=loop, args=(stop, *task), daemon=True) for task in tasks]
        threads.append(Thread(target=scan_loop, daemon=True))
        for thread in threads:
            thread.start()
        try:
            yield
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=8)
            if isinstance(self.feed, NodeFeed):
                self.feed.close()
            if self.watch_feed is not None:
                self.watch_feed.close()


def args_for(parser):
    parser.add_argument("--monitor-mode", choices=("fixture", "public"))
    parser.add_argument("--monitor-dir", type=Path, default=Path("tmp/monitoring-v1"))
    parser.add_argument("--monitor-public-url")
    parser.add_argument("--monitor-deliver", action="store_true")
    parser.add_argument("--monitor-quant-events", action="store_true")
    parser.add_argument("--monitor-bark-p1", action="store_true")
    parser.add_argument("--monitor-agent-id", default="agent")
    parser.add_argument("--monitor-agent-grant", action="append", default=[])
    parser.add_argument("--monitor-scan-seconds", type=int, default=60)
    parser.add_argument("--monitor-watch-url")


@contextmanager
def from_args(args):
    if not args.monitor_mode:
        yield None
        return
    mode = args.monitor_mode.upper()
    base = https_url(args.monitor_public_url) if args.monitor_public_url else f"http://127.0.0.1:{args.port}"
    if args.monitor_deliver and (mode != "PUBLIC" or not args.monitor_public_url):
        raise ValueError("外发需使用公共数据模式和已批准的 HTTPS Dashboard 地址")
    if not 30 <= args.monitor_scan_seconds <= 600:
        raise ValueError("扫描间隔需在 30–600 秒")
    roles = [("OWNER", Principal("3D", "owner")), ("MOBILE", Principal("mobile", "mobile")),
             ("AGENT", Principal(identifier(args.monitor_agent_id), "agent",
                                 frozenset(identifier(item) for item in args.monitor_agent_grant)))]
    if args.monitor_quant_events:
        roles.append(("QUANT", Principal("quant-authority" if mode == "PUBLIC" else "quant-stub", "quant")))
    auth = Auth([(token, who) for key, who in roles if (token := os.getenv(f"MONITOR_{key}_TOKEN"))])
    watch = None
    if args.monitor_watch_url:
        watch_base = https_url(args.monitor_watch_url)
        watch_token = os.getenv("GORKBOT_STATUS_TOKEN")
        if not watch_token:
            raise ValueError("读取看门狗需配置只读状态令牌")
        watch = lambda: poll_watch(watch_base, watch_token)
    directory = args.monitor_dir / args.monitor_mode
    with instance_lock(directory / "monitoring.lock"):
        runtime = Runtime(directory, mode, auth, base=base, authority=args.monitor_quant_events,
                          transports=build_transports(args.monitor_deliver), bark_p1=args.monitor_bark_p1,
                          watch=watch, scan_seconds=args.monitor_scan_seconds)
        with runtime.workers():
            yield runtime
