"""Signed wire capture under the terminal's persisted plan and Nautilus lifecycle."""

from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from hashlib import sha256

from .controlled_venue import DispatchDenied, NativeOrderLifecycle, _check_reservation, _order_intent
from .market import CALC_PRECISION, ZERO, SellExecutionBound, decimal
from .model import LEGS, PRIVATE_CAPTURE_SOURCE, PlanError, Snapshot, direction, other
from .private_session import CaptureResponseMissing, PrivateSession
from .public_depth import FxQuote, PublicDepth
from .venue_facts_fixture import decode_private_fills

_ERRORS = (ValueError, TypeError, KeyError, ArithmeticError, RuntimeError)
_CAPTURE_SELL_SOURCES = {"OFFLINE_CONTROLLED", "OFFLINE_NAUTILUS_FIXTURE"}


@dataclass(frozen=True)
class PrivateMarketInput:
    depth: PublicDepth
    quote_fx: FxQuote | None = None
    minimum_fx: FxQuote | None = None
    settlement_fx: FxQuote | None = None
    sell_bound: SellExecutionBound | None = None
    funding_window: tuple[int, int] | None = None
    funding_fx: FxQuote | None = None

    def book(self, leg, now):
        if self.sell_bound is not None and (self.sell_bound.source not in _CAPTURE_SELL_SOURCES
                                             or not self.sell_bound.matches(leg)):
            raise ValueError("private_capture_sell_bound_scope_mismatch")
        if self.depth.min_notional is not None and self.depth.min_notional_currency not in {
            "USDT", self.depth.quote_currency,
        } and not isinstance(self.minimum_fx, FxQuote):
            raise ValueError("private_execution_minimum_fx_missing")
        public = self.depth.preview_book(now=now, fx=self.quote_fx, minimum_fx=self.minimum_fx)
        return replace(public, sell_execution_bound=self.sell_bound)


class PrivateCaptureBackend(NativeOrderLifecycle):
    """Opt-in for tests through Terminal, with no HTTP configuration or socket transport."""

    def __init__(self):
        super().__init__()
        self._routes = {}

    def bind(self, plan_id, sessions, read_markets):
        if (type(sessions) is not dict or set(sessions) != set(LEGS) or not callable(read_markets)
                or any(type(session) is not PrivateSession or not session.captured
                       or plan_id not in session.grant.plan_ids for session in sessions.values())
                or plan_id in self._routes):
            raise PlanError("签名捕获需要已绑定本计划的独立账户会话")
        left, right = (sessions[leg].grant for leg in LEGS)
        if (left.scope.exchange, left.remote_uid) == (right.scope.exchange, right.remote_uid):
            raise PlanError("签名捕获需要可独立核对的双腿账户")
        self._routes[plan_id] = dict(sessions), read_markets

    @staticmethod
    def _funding_key(grant, symbol):
        parts = (grant.scope.exchange, grant.scope.market, grant.scope.environment,
                 grant.remote_uid.lower(), symbol)
        return sha256("\0".join(parts).encode("ascii")).hexdigest()

    def register_funding_owners(self, registry):
        # Once a captured account/symbol has been shared, its aggregate bills need allocation proof.
        owners = registry.setdefault("private_funding_owners", {})
        for plan_id, (sessions, _) in self._routes.items():
            for session in sessions.values():
                grant = session.grant
                if grant.scope.market != "PERP":
                    continue
                for symbol in grant.symbols:
                    key = self._funding_key(grant, symbol)
                    if owners.setdefault(key, plan_id) != plan_id:
                        owners[key] = "SHARED"

    def _inputs(self, plan, now):
        sessions, reader = self._routes[plan["id"]]
        markets = reader(plan, now)
        if type(markets) is not dict or set(markets) != set(LEGS):
            raise ValueError("private_market_scope_missing")
        for leg in LEGS:
            item = markets[leg]
            if type(item) is not PrivateMarketInput or type(item.depth) is not PublicDepth:
                raise ValueError("private_market_scope_missing")
            depth, expected, grant = item.depth, plan["legs"][leg], sessions[leg].grant
            if ((depth.market.venue, depth.market.product, depth.base + "/" + depth.quote_currency, grant.account_id)
                    != (expected["venue"], expected["product"], expected["symbol"], expected["account"])):
                raise ValueError("private_market_scope_mismatch")
        return sessions, markets

    def _snapshot(self, plan, now, sessions, markets):
        proofs = {
            leg: sessions[leg].read_account(markets[leg].depth, plan["legs"][leg]["account"],
                                            fx=markets[leg].settlement_fx or markets[leg].quote_fx)
            for leg in LEGS
        }
        accounts = {leg: proof.facts for leg, proof in proofs.items()}
        group_ids = set(plan["group"]["orders"]) if plan["group"] is not None else set()
        required = [intent for intent in plan["orders"].values()
                    if intent["id"] in group_ids or intent["state"] != "TERMINAL"]
        working = {leg: set() for leg in LEGS}
        positions = {leg: decimal(plan["position_base"][leg]) for leg in LEGS}
        existing = {(fact["leg"], fact["trade_id"]) for fact in plan["fills"]}
        reports, fills = [], []
        for intent in required:
            leg = intent["leg"]
            session, depth, account_id = sessions[leg], markets[leg].depth, plan["legs"][leg]["account"]
            report = session.order("query", depth, account_id, intent, venue_order_id=intent["venue_order_id"])
            if report is None:
                raise ValueError("private_original_order_unknown")
            response = session.order("fills", depth, account_id, intent, venue_order_id=report.venue_order_id)
            facts = decode_private_fills(depth, intent, response, report)
            self._native_reconcile(depth, intent, report, facts, now, account_id=account_id)
            reports.append(report)
            fills.extend(facts)
            if report.state == "WORKING":
                working[leg].add(report.venue_order_id)
            for fact in facts:
                key = leg, fact["trade_id"]
                if key not in existing:
                    positions[leg] += decimal(fact["qty"]) * direction(intent["side"])
                    existing.add(key)
        for leg in LEGS:
            if proofs[leg].working_order_ids != frozenset(working[leg]):
                raise ValueError("private_account_open_orders_disagree")
            if (markets[leg].depth.market.product == "PERP" and
                    accounts[leg].native_position_base != positions[leg]):
                raise ValueError("private_account_position_disagrees")
        return Snapshot(plan["id"], now, positions, accounts, tuple(reports),
                        tuple(sorted(fills, key=lambda fact: (fact["time"], fact["order_id"], fact["trade_id"]))),
                        source=PRIVATE_CAPTURE_SOURCE), proofs

    @staticmethod
    def _position_at_bill(plan, leg, fact):
        position = ZERO
        for fill in plan["fills"]:
            if fill["leg"] != leg:
                continue
            stamp = decimal(fill["time"])
            if stamp == fact.occurred_at:
                raise ValueError("funding_position_time_ambiguous")
            if stamp < fact.occurred_at:
                position += decimal(fill["qty"]) * direction(fill["side"])
        return position

    def _record_funding(self, registry, engine, plan, sessions, markets):
        for leg, item in markets.items():
            if item.funding_window is None or item.depth.market.product != "PERP":
                continue
            session = sessions[leg]
            grant = session.grant
            key = self._funding_key(grant, item.depth.market.symbol)
            if not grant.exclusive_funding or registry["private_funding_owners"].get(key) != plan["id"]:
                engine.funding_ledger_status(leg, "PENDING_ATTRIBUTION")
                continue
            account_id = plan["legs"][leg]["account"]
            try:
                start, end = item.funding_window
                facts = session.read_funding(item.depth, account_id, start_ms=start, end_ms=end)
            except _ERRORS:
                engine.funding_ledger_status(leg, "PENDING_SOURCE")
                continue
            pending = False
            with localcontext() as context:
                context.prec = CALC_PRECISION
                for fact in facts:
                    try:
                        position = self._position_at_bill(plan, leg, fact)
                    except ValueError:
                        position = ZERO
                    native_size_missing = item.depth.market.venue == "hyperliquid" and fact.position_base is None
                    if (not position or decimal(plan["confirmed_at"]) > fact.occurred_at or native_size_missing
                            or (fact.position_base is not None and fact.position_base != position)):
                        pending = True
                        continue
                    converted = fact.amount if fact.currency == "USDT" else None
                    if converted is None and item.funding_fx is not None:
                        try:
                            converted = fact.amount * item.funding_fx.checked_rate(fact.currency, fact.occurred_at)
                        except ValueError:
                            pass
                    try:
                        engine.cashflow(event=dict(
                            id=fact.reference, leg=leg, kind="FUNDING", time=float(fact.occurred_at),
                            amount_usdt=converted, amount_native=fact.amount, currency=fact.currency,
                            rate_bp=None if fact.reported_rate is None else fact.reported_rate * Decimal(10000),
                        ))
                    except PlanError:
                        pending = True
            if pending:
                status = "PENDING_ATTRIBUTION"
            elif not facts:
                status = "NO_SETTLEMENT"
            else:
                booked = engine.read()["plan"]["cashflows"]
                matched = {row["id"] for row in booked if row["leg"] == leg and row["kind"] == "FUNDING"
                           and row["amount_usdt"] is not None}
                status = "WINDOW_RECORDED" if all(fact.reference in matched for fact in facts) else "PENDING_FX"
            engine.funding_ledger_status(leg, status)

    def advance(self, registry, engine, plan, funding, now):
        previous = max(value for value in (0, plan["sync_at"], plan["sync_floor"]) if value is not None)
        if now <= previous:
            return
        try:
            sessions, markets = self._inputs(plan, now)
            with localcontext() as context:
                context.prec = CALC_PRECISION
                frame, proofs = self._snapshot(plan, now, sessions, markets)
        except _ERRORS as error:
            message = str(error) if type(error) is ValueError and str(error).startswith("private_") else "核验失败"
            engine.disconnect("签名捕获对账待核实 · " + message)
            engine.step({}, funding=funding)
            return
        if not engine.reconcile(frame):
            return
        if any(item.funding_window is not None for item in markets.values()):
            self._record_funding(registry, engine, engine.read()["plan"], sessions, markets)
        try:
            books = {leg: markets[leg].book(plan["legs"][leg], now) for leg in LEGS}
        except _ERRORS:
            books = {}
        command = engine.step(books, funding=funding)
        if command is None:
            return
        persisted = engine.read()["plan"]
        leg = command["leg"]
        try:
            if command["action"] == "CANCEL":
                intent = persisted["orders"][command["id"]]
                if (intent["state"] != "CANCEL_PENDING" or command["venue_order_id"] != intent["venue_order_id"]):
                    raise PlanError("撤单缺少已核实的原委托")
                sessions[leg].order("cancel", markets[leg].depth, persisted["legs"][leg]["account"], intent,
                                    venue_order_id=command["venue_order_id"])
            else:
                self._submit(sessions[leg], markets[leg], persisted, books, command, proofs[leg])
        except DispatchDenied as error:
            engine.pause_on_dispatch_denial(command["id"], str(error))
        except _ERRORS:
            engine.disconnect("签名捕获回执待核实，继续查询原委托")

    def _submit(self, session, item, plan, books, intent, account):
        leg, identity = intent["leg"], intent["id"]
        try:
            group = plan["group"]
            if (plan["orders"][identity] != intent or intent["state"] != "PENDING"
                    or plan["id"] != intent["plan_id"] or group["id"] != intent["group"]
                    or identity not in group["orders"] or plan["accounts"][leg] != account.facts.normalized()):
                raise ValueError("private_pending_authority_mismatch")
            book = books[leg]
            with localcontext() as context:
                context.prec = CALC_PRECISION
                qty, bound = decimal(intent["quantity"]), decimal(intent["bound_price_usdt"])
                if decimal(intent["fx"]) != book.fx:
                    raise ValueError("private_intent_fx_mismatch")
                if intent["side"] == "SELL":
                    proof = book.sell_execution_bound
                    if (proof is None or intent["sell_execution_bound"] != proof.record()
                            or bound != proof.price * book.fx):
                        raise ValueError("private_sell_bound_mismatch")
                elif bound != decimal(intent["limit_price"]) * book.fx:
                    raise ValueError("private_buy_bound_mismatch")
                if intent["role"] == "FIRST":
                    sell_leg = leg if intent["side"] == "SELL" else other(leg)
                    proof = books[sell_leg].sell_execution_bound
                    if proof is None or intent["pair_sell_execution_bound"] != proof.record():
                        raise ValueError("private_pair_sell_bound_missing")
                if intent["phase"] == "OPEN" and item.depth.market.product == "PERP":
                    facts = account.facts
                    if qty * bound > min(facts.free_quote_usdt, facts.equity_usdt - facts.gross_usdt):
                        raise ValueError("private_execution_margin_insufficient")
                _check_reservation(plan, intent)
            native = self._native_order(item.depth, intent)
            command = _order_intent(native, intent, item.depth)
            session.order("submit", item.depth, plan["legs"][leg]["account"], command, account=account,
                          fx=item.quote_fx, minimum_fx=item.minimum_fx,
                          plan_position_base=decimal(plan["position_base"][leg]) if intent["phase"] == "CLOSE" else None)
        except CaptureResponseMissing:
            raise
        except _ERRORS as error:
            raise DispatchDenied("签名捕获未通过委托、资金或权限校验") from error
