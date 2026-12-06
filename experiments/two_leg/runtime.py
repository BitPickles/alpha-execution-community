"""Dashboard integration for the isolated dual-leg terminal."""

from contextlib import contextmanager
from decimal import Decimal, localcontext
import logging
from pathlib import Path
from sqlite3 import Error as DatabaseError
from threading import BoundedSemaphore, Event, Thread
from time import time

from monitoring.contracts import Problem, identifier, load
from monitoring.incidents import LOCAL_SIMULATION_SOURCE
from monitoring.monitors import get_legs
from monitoring.process import instance_lock

from . import market
from .model import PlanError, reverse
from .paper_market import PublicPaperMarket, funding_view
from .public_depth import FxQuote, depth_error_message, load_depth_with_fx, plan_markets, selected_books, selection_from_market
from .venue_capabilities import venue_catalog


_LOG = logging.getLogger(__name__)
INCIDENT_SOURCE = LOCAL_SIMULATION_SOURCE
WORKER_INCIDENT = "phase3-simulation-worker"


def _seconds(value):
    return value / 1000 if type(value) is int else None


def _funding(row, now):
    return funding_view(row, now) if row["kind"] == "PERP" else None


class TerminalRuntime:
    def __init__(self, plans, *, monitoring=None, account_center=None, clock=time):
        self.plans = plans
        self.monitoring = monitoring
        self.account_center = account_center
        self.clock = clock
        self.worker = {"status": "STARTING", "last_tick": None, "consecutive_failures": 0,
                       "notifications": "LOCAL_SIMULATION" if monitoring else "PENDING"}
        self._incident_state = None
        self._public_slots = BoundedSemaphore(1)

    def _account_rows(self):
        if self.account_center is None:
            return []
        fields = ("id", "name", "venue", "profile", "connection_status", "asset_status", "last_success_at")
        try:
            rows = self.account_center.account_rows()
        except (OSError, DatabaseError, ValueError, RuntimeError):
            _LOG.warning("trade_terminal_account_projection_unavailable")
            return None
        return [{key: row.get(key) for key in fields} | {
            "source": self.account_center.mode, "execution_allowed": False,
        } for row in rows]

    def _worker_status(self):
        state = dict(self.worker)
        if state["status"] == "RUNNING" and not 0 <= self.clock() - state["last_tick"] <= 6:
            state["status"] = "STALE"
        return state

    def health(self):
        """Provide only liveness for the existing independent heartbeat publisher."""
        worker = self._worker_status()
        status = {"RUNNING": "HEALTHY", "DEGRADED": "DEGRADED"}.get(worker["status"], "UNKNOWN")
        observed_at = int(1000 * (worker["last_tick"] if worker["last_tick"] is not None else self.clock()))
        return {"service": "trade-terminal", "status": status, "observed_at": observed_at,
                "version": "phase3-simulation-v1"}

    def execution_snapshot(self):
        snapshot = self.plans.state()
        worker = self._worker_status()
        last_tick = worker["last_tick"]
        if worker["status"] != "RUNNING":
            unavailable = dict.fromkeys(("equity_usdt", "available_margin_usdt", "frozen_usdt",
                                         "gross_usdt", "margin_risk_rate", "positions", "orders"))
            snapshot["accounts"] = [{**row, **unavailable, "status": "UNKNOWN", "observed_at": last_tick}
                                    for row in snapshot["accounts"]]
        return {**snapshot, "mode": "SIMULATION", "live_enabled": False,
                "last_tick": last_tick, "worker": worker}

    def state(self):
        return {**self.execution_snapshot(), "draft_quote_available": True,
                "market_source": self.monitoring.mode if self.monitoring else None,
                "account_center": self._account_rows(), "venues": venue_catalog()}

    def detail(self, plan_id, *, reference=True):
        try:
            result = self.plans.get(plan_id)
        except PlanError as error:
            if str(error) in {"计划不存在", "交易计划不存在"}:
                raise Problem("计划不存在", 404) from error
            raise
        if result is None:
            raise Problem("计划不存在", 404)
        if reference:
            result["public_funding"] = self._public_funding(result["plan"]["legs"])
            result["public_depth_available"] = self.monitoring is not None and self.monitoring.mode == "PUBLIC"
        return result

    def _public_funding(self, legs):
        if self.monitoring is None:
            return None
        now = self.monitoring.clock()
        contracts = [(row["venue"], "PERP", *row["symbol"].split("/", 1))
                     for row in legs.values() if row["product"] == "PERP"]
        markets = self.monitoring.book.reference_markets(now, contracts=contracts)
        funding = {}
        for leg, selection in legs.items():
            if selection["product"] != "PERP":
                continue
            rows = [row for row in markets.values() if row["kind"] == "PERP"
                    and row["mapping"] == "VERIFIED_MAPPING" and row["venue"] == selection["venue"]
                    and f'{row["base"]}/{row["quote"]}' == selection["symbol"]]
            if len(rows) == 1:
                funding[leg] = _funding(rows[0], now)
        return {"source": self.monitoring.mode, "legs": funding}

    def prefill(self, token):
        if self.monitoring is None:
            raise Problem("机会发现未启动，请手动创建计划", 404)
        keys = token.split("|")
        if len(keys) != 2:
            raise Problem("机会标识无效", 400)
        long_id, short_id = map(identifier, keys)
        now = self.monitoring.clock()
        markets = self.monitoring.book.reference_markets(now, ids=(long_id, short_id))
        left, right = get_legs(markets, long_id, short_id)
        if (left["venue"] == right["venue"] or left["asset_id"] != right["asset_id"]
                or any(row["mapping"] != "VERIFIED_MAPPING" for row in (left, right))):
            raise Problem("仅可预填已匹配标的的跨所现货–永续或永续–永续计划", 422)
        legs = {}
        reference = {}
        for name, row, side in (("A", left, "BUY"), ("B", right, "SELL")):
            legs[name] = {"venue": row["venue"], "product": row["kind"], "side": side,
                          "symbol": f'{row["base"]}/{row["quote"]}'}
            reference[name] = {"id": row["id"], "native_symbol": row["symbol"],
                               "funding": _funding(row, now)}
        return {"prefill": {"name": f'{left["base"]} 双腿计划', "legs": legs},
                "opportunity": {"source": self.monitoring.mode, "observed_at": _seconds(now), "legs": reference}}

    def public_depth(self, plan_id, *, exit_quote=False):
        monitor = self.monitoring
        if monitor is None or monitor.mode != "PUBLIC":
            raise Problem("当前没有接入公开盘口预览", 404)
        detail = self.detail(plan_id, reference=False)
        plan, position = detail["plan"], detail["position"]
        phase = plan["phase"]
        sides = {name: row["side"] for name, row in plan["legs"].items()}
        cap = Decimal(plan["tranche_usdt"])
        quantity = None
        total_cash = None
        if phase == "CLOSE":
            remaining = Decimal(plan["quantity"]) - max(map(Decimal, plan["closed_quantity"].values()))
            quantity = min(Decimal(position["quantity"]), remaining) if position else Decimal(0)
        elif exit_quote or (position and plan["status"] in {"HEDGED", "CANCELED", "EXPIRED"}):
            phase = "CLOSE"
            sides = {name: reverse(side) for name, side in sides.items()}
            quantity = Decimal(position["quantity"]) if position else Decimal(0)
        else:
            total_cash = Decimal(plan["target_usdt"]) - sum(map(Decimal, plan["used_open_usdt"].values()))

        output = {"source": "PUBLIC_DEPTH", "phase": phase, "status": "UNAVAILABLE", "as_of": None,
                  "gross_bp": None, "quantity": None, "reason": None, "legs": {}, "fx": {}, "live_enabled": False}
        if cap <= 0 or (quantity is not None and quantity <= 0) or (total_cash is not None and total_cash <= 0):
            return {**output, "reason": "当前计划没有可预览的剩余数量"}
        now = monitor.clock()
        try:
            candidates = plan_markets(monitor, plan["legs"], now)
        except ValueError as error:
            return {**output, "reason": str(error)}
        selections = {}
        currencies = {row["quote"] for row in candidates.values()} - {"USDT"}
        for leg, row in candidates.items():
            try:
                selections[leg] = selection_from_market(row)
            except ValueError as error:
                return {**output, "reason": f"{leg} 腿：{depth_error_message(str(error))}"}
            settlement = row.get("settle")
            if settlement and settlement != "USDT":
                currencies.add(settlement)

        if not self._public_slots.acquire(blocking=False):
            raise Problem("已有公开盘口查询，请稍后再试", 429)
        try:
            received, fx_results = load_depth_with_fx(selections, currencies)
        finally:
            self._public_slots.release()
        at = monitor.clock()
        fx_quotes = {asset: result["quote"] for asset, result in fx_results.items() if result["quote"] is not None}
        if currencies - fx_quotes.keys():
            for asset, raw in monitor.book.exchange_rates(at).items():
                source_at = raw["source_at"]
                if asset in currencies - fx_quotes.keys() and type(source_at) is int and 0 <= at - source_at <= 5000:
                    fx_quotes[asset] = FxQuote(asset, Decimal(raw["rate"]), Decimal(source_at) / 1000,
                                               raw["source"], Decimal(source_at) / 1000)
        try:
            books = selected_books(candidates, received, fx_quotes, Decimal(at) / 1000)
        except ValueError as error:
            return {**output, "reason": str(error)}

        with localcontext() as context:
            context.prec = market.CALC_PRECISION
            bounded = market.entry(books, sides, {}, dict.fromkeys(books, quantity), cap,
                                   Decimal("-9999.9999"), Decimal(at) / 1000, max_cap=None, total_cash=total_cash)
            if bounded is None:
                return {**output, "reason": "公开深度或共同交易规格不足，无法估算本组"}
            prices = {leg: market.quote(books[leg], side, bounded.quantity) for leg, side in sides.items()}
            price_by_side = {sides[leg]: price.average_usdt for leg, price in prices.items()}
            bp = (price_by_side["SELL"] / price_by_side["BUY"] - 1) * 10000
        legs = {leg: {"venue": depth.market.venue, "symbol": depth.market.symbol,
                      "average_price_usdt": str(prices[leg].average_usdt), "limit_price": str(prices[leg].limit),
                      "quote_currency": depth.quote_currency, "min_quantity": str(depth.min_qty),
                      "min_notional": str(depth.min_notional) if depth.min_notional is not None else None,
                      "min_notional_currency": depth.min_notional_currency,
                      "source_at": float(depth.source_at) if depth.source_at is not None else None,
                      "observed_at": float(depth.received_at)}
                for leg, result in received.items() if (depth := result["depth"]) is not None}
        fx = {asset: {"rate": str(quote.rate), "source": quote.source, "observed_at": float(quote.observed_at),
                      "source_at": float(quote.source_at) if quote.source_at is not None else None}
              for asset, quote in fx_quotes.items()}
        return {**output, "status": "AVAILABLE", "as_of": _seconds(at), "gross_bp": str(bp),
                "quantity": str(bounded.quantity), "legs": legs, "fx": fx}

    def tick_once(self):
        previous = self.worker
        try:
            self.plans.tick()
        except Exception as error:
            failures = previous["consecutive_failures"] + 1
            self.worker = dict(previous, status="DEGRADED", consecutive_failures=failures)
            if failures == 1:
                _LOG.warning("trade_terminal_worker_degraded error=%s", type(error).__name__)
        else:
            self.worker = dict(previous, status="RUNNING", last_tick=self.clock(), consecutive_failures=0)
        self._sync_simulated_incidents()

    def _sync_simulated_incidents(self):
        monitor = self.monitoring
        if monitor is None:
            return
        try:
            if self._incident_state is None:
                with monitor.database.connect(read=True) as db:
                    self._incident_state = {row["id"]: (row["type"], load(row["body"])["protection"])
                                            for row in db.execute(
                        "SELECT id,type,body FROM incidents WHERE source=? AND status='OPEN'", (INCIDENT_SOURCE,)
                    )}
            worker = self.worker
            active = {}
            reconciled = set()
            if worker["status"] == "RUNNING":
                state = self.plans.state()
                for row in state["plans"]:
                    if row.get("reconciled") is True:
                        reconciled.add(row["id"])
                for risk in state.get("risks", []):
                    kind, plan_id = risk["kind"], identifier(risk["plan_id"])
                    if kind in {"ORDER_UNKNOWN", "PROTECTION"}:
                        active[f"phase3-{kind.lower()}-{plan_id}"] = (kind, risk["protection"])
            elif worker["consecutive_failures"] >= 3:
                active[WORKER_INCIDENT] = ("CORE_UNAVAILABLE", "UNKNOWN")

            protection_rank = {"ACTIVE": 0, "UNKNOWN": 1, "FAILED": 2}
            for incident_id, (kind, protection) in active.items():
                previous = self._incident_state.get(incident_id)
                phase = "OPEN" if previous is None else "WORSENED"
                if previous is None or protection_rank[protection] > protection_rank[previous[1]]:
                    if self._emit(incident_id, kind, phase, protection):
                        self._incident_state[incident_id] = (kind, protection)
            for incident_id, (kind, _protection) in tuple(self._incident_state.items()):
                if incident_id in active or worker["status"] != "RUNNING":
                    continue
                if incident_id == WORKER_INCIDENT or incident_id.removeprefix(f"phase3-{kind.lower()}-") in reconciled:
                    if self._emit(incident_id, kind, "RECOVERED", "ACTIVE"):
                        del self._incident_state[incident_id]
        except (OSError, DatabaseError, ValueError, RuntimeError) as error:
            _LOG.warning("trade_terminal_simulated_incident_pending error=%s", type(error).__name__)

    def _emit(self, incident_id, kind, phase, protection):
        monitor = self.monitoring
        now = monitor.clock()
        if phase in {"WORSENED", "RECOVERED"}:
            with monitor.database.connect(read=True) as db:
                old = db.execute("SELECT observed_at FROM incidents WHERE id=?", (incident_id,)).fetchone()
                if old and old["observed_at"] >= now:
                    return False
        evidence = f"{incident_id}-{phase.lower()}-{now}"
        monitor.incidents.ingest({
            "schema_version": 1, "event_id": evidence, "kind": "incident", "observed_at": now,
            "payload": {"incident_id": incident_id, "type": kind, "phase": phase, "protection": protection,
                        "quality": "VERIFIED" if phase == "RECOVERED" or protection == "FAILED" else "UNKNOWN",
                        "evidence": evidence, "intervention": phase != "RECOVERED",
                        **({"change_id": evidence} if phase == "WORSENED" else {})},
        }, INCIDENT_SOURCE)
        return True

    @contextmanager
    def workers(self):
        stop = Event()

        def run():
            while not stop.is_set():
                self.tick_once()
                stop.wait(1)

        thread = Thread(target=run, name="trade-terminal-simulation", daemon=True)
        thread.start()
        try:
            yield self
        finally:
            stop.set()
            thread.join(timeout=5)


def args_for(parser):
    parser.add_argument("--trade-terminal-mode", choices=("simulation",))
    parser.add_argument("--trade-terminal-dir", type=Path, default=Path("tmp/trade-terminal-v1"))


@contextmanager
def from_args(args, monitoring, account_center):
    if not args.trade_terminal_mode:
        yield None
        return

    try:
        from .terminal import Terminal
    except ModuleNotFoundError as error:
        if error.name and error.name.startswith("nautilus_trader"):
            raise SystemExit("交易终端需要项目锁定的 NautilusTrader Python 环境") from error
        raise

    directory = args.trade_terminal_dir / "simulation"
    with instance_lock(directory / "terminal.lock"):
        public_market = PublicPaperMarket(monitoring, time) if monitoring and monitoring.mode == "PUBLIC" else None
        spot_fixture = monitoring is not None and monitoring.mode == "FIXTURE"
        try:
            yield TerminalRuntime(Terminal(directory, public_market=public_market, spot_fixture=spot_fixture), monitoring=monitoring,
                                  account_center=account_center)
        finally:
            if public_market:
                public_market.close()
