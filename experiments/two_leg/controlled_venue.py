"""Nautilus lifecycle validation over the five isolated venue protocols."""

from dataclasses import replace
from decimal import Decimal, localcontext
import json

from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import LiquiditySide, OrderSide, TimeInForce
from nautilus_trader.model.events import OrderAccepted, OrderCanceled, OrderExpired, OrderFilled, OrderSubmitted
from nautilus_trader.model.identifiers import AccountId, InstrumentId, StrategyId, Symbol, TradeId, TraderId, Venue, VenueOrderId
from nautilus_trader.model.objects import Currency, Money, Price, Quantity

from .market import CALC_PRECISION, PUBLIC_PAPER, ZERO, SellExecutionBound, decimal as d
from .model import LEGS, PlanError, Snapshot, other
from .native import build_order
from .public_depth import PublicDepth
from .replay import ReplayVenue, books_for
from .venue_order_fixture import order_reference_fixture, submit_fixture
from .venue_protocol import (
    FixtureTransport, cancel_response, check_cancel_response, check_submit_response, decode_fill_history,
    decode_order_response, depth_for_book, fill_history_fixture, fill_history_response, fixture_fx, fixture_order_id,
    order_response, read_fixture_account, submit_response, unknown_order_response,
)


_SOURCE = "OFFLINE_CONTROLLED"
_NUMERIC_ERRORS = (ValueError, TypeError, KeyError, ArithmeticError, RuntimeError)
_NS = Decimal(1_000_000_000)
_LIQUIDITY = {"MAKER": LiquiditySide.MAKER, "TAKER": LiquiditySide.TAKER}
_MAX_SETTLED_CACHE = 128


class DispatchDenied(PlanError):
    """The local guard refused a command before the exchange fixture was invoked."""


def _precision(increment):
    return max(0, -d(increment).normalize().as_tuple().exponent)


def _native_fixed(factory, value, increment):
    number = d(value)
    native = factory.from_str(format(number, f".{_precision(increment)}f"))
    if native.as_decimal() != number:
        raise ValueError("fixture_native_precision_loss")
    return native


def _timestamp(value):
    return int(d(value) * _NS)


def _numeric_order_id(venue_id, identity):
    if venue_id == "sim-" + identity:
        return fixture_order_id(identity)
    if type(venue_id) is not str or not venue_id.isascii() or not venue_id.isdecimal() or len(venue_id) > 20:
        raise ValueError("fixture_unverified_venue_order_id")
    return venue_id


def _order_intent(native, intent, depth):
    return {**intent, "id": str(native.client_order_id),
            "side": "BUY" if native.side == OrderSide.BUY else "SELL",
            "policy": "IOC" if native.time_in_force == TimeInForce.IOC else "MAKER",
            "reduce_only": native.is_reduce_only,
            "quantity": format(native.quantity.as_decimal() * depth.base_per_unit, "f"),
            "limit_price": format(native.price.as_decimal(), "f")}


def _check_reservation(plan, intent):
    group = plan["group"]
    leg = intent["leg"]
    with localcontext() as context:
        context.prec = CALC_PRECISION
        reserved = dict.fromkeys(LEGS, ZERO)
        for identity in group["orders"]:
            order = plan["orders"][identity]
            if order["state"] != "TERMINAL":
                remaining = d(order["quantity"]) - d(order["filled_qty"])
                if remaining < ZERO:
                    raise ValueError("fixture_order_reservation_invalid")
                reserved[order["leg"]] += remaining * d(order["bound_price_usdt"])
        spent = {key: d(group["value"][key]) + reserved[key] for key in LEGS}
        if spent[leg] > d(group["limit_" + leg.lower() + "_usdt"]):
            raise ValueError("fixture_child_notional_exceeds_authority")
        total = d(group["total_limit_usdt"]) if "total_limit_usdt" in group else None
        if total is not None and sum(spent.values(), ZERO) > total:
            raise ValueError("fixture_total_notional_exceeds_authority")
        if intent["role"] == "FIRST" and "entry_bound_usdt" in group:
            entry = {key: d(group["entry_bound_usdt"][key]) for key in LEGS}
            if (any(not spent[key] <= entry[key] <= d(group["limit_" + key.lower() + "_usdt"])
                    for key in LEGS) or total is not None and sum(entry.values(), ZERO) > total):
                raise ValueError("fixture_pair_reservation_exceeds_authority")
        ceiling = group.get("hedge_buy_ceiling_usdt")
        if (ceiling is not None and intent["role"] == "HEDGE" and intent["side"] == "BUY"
                and d(intent["bound_price_usdt"]) > d(ceiling)):
            raise ValueError("fixture_hedge_exceeds_reserved_ceiling")


class NativeOrderLifecycle:
    """Build and reconcile native limit orders from independent order and fill facts."""

    def __init__(self):
        self._factory = OrderFactory(TraderId("OFFLINE-003"), StrategyId("DUAL-LEG-003"), TestClock())

    def _native_order(self, depth, intent):
        market = depth.market
        instrument = InstrumentId(Symbol(market.symbol + "-" + market.product), Venue(market.venue.upper()))
        return build_order(self._factory, instrument, intent, base_per_unit=depth.base_per_unit,
                           price_precision=_precision(depth.tick), size_precision=_precision(depth.native_step))

    def _native_reconcile(self, depth, intent, report, facts, now, *, account_id=None):
        order = self._native_order(depth, intent)
        venue_id = VenueOrderId(report.venue_order_id)
        account = AccountId(depth.market.venue.upper() + '-' + (account_id or 'SIM'))
        identity = (order.trader_id, order.strategy_id, order.instrument_id, order.client_order_id)
        observed = _timestamp(now)
        first = min((_timestamp(fact["time"]) for fact in facts), default=observed)
        if first > observed or any(_timestamp(fact["time"]) > observed for fact in facts):
            raise ValueError("fixture_fill_from_future")
        order.apply(OrderSubmitted(*identity, account, UUID4(), first, observed))
        order.apply(OrderAccepted(*identity, venue_id, account, UUID4(), first, observed, reconciliation=True))
        quote = Currency.from_str(depth.quote_currency)
        if quote is None:
            raise ValueError("fixture_unknown_quote_currency")
        seen = set()
        for fact in facts:
            trade_id = fact["trade_id"]
            if trade_id in seen:
                raise ValueError("fixture_duplicate_fill_id")
            seen.add(trade_id)
            commission_known = fact["fee"] is not None and fact["fee_currency"] is not None
            fee_currency = Currency.from_str(fact["fee_currency"]) if commission_known else quote
            # Nautilus requires a Money object; a missing source fee stays null in the returned fact.
            fee = Money(d(fact["fee"]) if commission_known else ZERO, fee_currency)
            amount = _native_fixed(Quantity, d(fact["qty"]) / depth.base_per_unit, depth.native_step)
            price = _native_fixed(Price, fact["price"], depth.tick)
            order.apply(OrderFilled(
                *identity, venue_id, account, TradeId(trade_id), None, order.side, order.order_type,
                amount, price, quote, fee, _LIQUIDITY.get(fact["liquidity"], LiquiditySide.NO_LIQUIDITY_SIDE),
                UUID4(), _timestamp(fact["time"]), observed, reconciliation=True,
                info={"fixture": True, "commission_known": commission_known},
            ))
        if report.state == "TERMINAL" and not order.is_closed:
            end = OrderExpired if order.time_in_force == TimeInForce.IOC else OrderCanceled
            order.apply(end(*identity, venue_id, account, UUID4(), observed, observed, reconciliation=True))
        if (order.is_closed != (report.state == "TERMINAL")
                or order.filled_qty.as_decimal() * depth.base_per_unit != report.cumulative_qty):
            raise ValueError("fixture_native_report_disagreement")

class GuardedReplayVenue(NativeOrderLifecycle):
    """A no-network exchange fixture. The tape is its sole durable fact source."""

    def __init__(self, path):
        super().__init__()
        self._tape = ReplayVenue(path)
        self.transport = FixtureTransport()
        self._settled = {}

    @property
    def data(self):
        return self._tape.data

    @property
    def trace(self):
        return self.transport.counts

    def bind(self, plan):
        self._tape.bind(plan)

    def set_conditions(self, **conditions):
        self._tape.set_conditions(**conditions)

    def execution_bounds(self, plan, *, tape=None):
        return self._tape.execution_bounds(plan, source=_SOURCE, tape=tape)

    @staticmethod
    def paper_bounds(plan, books):
        group = plan.get("group") or {}
        existing = group.get("pair_sell_execution_bound")
        bounds = {}
        for leg, book in books.items():
            if existing and existing.get("source") == PUBLIC_PAPER and all(
                    existing[key] == plan["legs"][leg][key] for key in ("venue", "account", "product", "symbol")):
                proof = SellExecutionBound(**existing)
            else:
                # The matcher enforces this price for the lifetime of each
                # simulated sell order, including a passive sell at the ask.
                price = book.asks[0][0]
                info = plan["legs"][leg]
                proof = SellExecutionBound(price, PUBLIC_PAPER, info["venue"], info["account"], info["product"], info["symbol"])
            bounds[leg] = proof
        return bounds

    def accept(self, intent, *, plan, book, account, now, paper_bounds=None):
        """Guard the final fixture request derived from a persisted native limit order."""
        invoked = False
        try:
            identity, leg = intent["id"], intent["leg"]
            persisted = plan["orders"][identity]
            if (persisted != intent or intent["state"] != "PENDING" or intent["plan_id"] != plan["id"]
                    or intent["group"] != plan["group"]["id"] or identity not in plan["group"]["orders"]):
                raise ValueError("fixture_submit_has_no_persisted_intent")
            book.validate(now)
            if d(intent["fx"]) != book.fx:
                raise ValueError("fixture_intent_fx_mismatch")
            bounds = self.execution_bounds(plan) if paper_bounds is None else paper_bounds
            if intent["side"] == "SELL":
                proof = bounds[leg]
                if (book.sell_execution_bound != proof or intent["sell_execution_bound"] != proof.record()
                        or d(intent["bound_price_usdt"]) != d(proof.price) * book.fx):
                    raise ValueError("fixture_sell_bound_mismatch")
            elif d(intent["bound_price_usdt"]) != d(intent["limit_price"]) * book.fx:
                raise ValueError("fixture_buy_bound_mismatch")
            if intent["role"] == "FIRST":
                sell_leg = leg if intent["side"] == "SELL" else other(leg)
                if intent["pair_sell_execution_bound"] != bounds[sell_leg].record():
                    raise ValueError("fixture_missing_pair_sell_bound")
            if account.normalized() != plan["accounts"][leg]:
                raise ValueError("fixture_submit_account_mismatch")
            _check_reservation(plan, intent)
            depth = depth_for_book(plan["legs"][leg], book)
            checked = read_fixture_account(self.transport, depth, account, observed_at=plan["sync_at"], now=now,
                                           pending_reduce_base=account.pending_reduce_base,
                                           plan_position_base=plan["position_base"][leg] if intent["phase"] == "CLOSE" else None,
                                           account_id=plan["legs"][leg]["account"])
            if intent["phase"] == "OPEN" and depth.market.product == "PERP":
                with localcontext() as context:
                    context.prec = CALC_PRECISION
                    bound = d(intent["quantity"]) * d(intent["bound_price_usdt"])
                    facts = checked.facts
                    if bound > min(facts.free_quote_usdt, facts.equity_usdt - facts.gross_usdt):
                        raise ValueError("fixture_bound_exceeds_available_margin")
            native = self._native_order(depth, intent)
            request = submit_fixture(depth, _order_intent(native, intent, depth), checked, now=now,
                                     fx=fixture_fx(depth, book))
            venue_id = fixture_order_id(identity)

            def acknowledged():
                nonlocal invoked
                invoked = True
                self._tape.accept(intent, venue_order_id=venue_id, paper_bounds=paper_bounds,
                                  paper_fx=book.fx if paper_bounds is not None else None,
                                  paper_spec=depth.order_spec() if paper_bounds is not None else None)
                return submit_response(depth, intent, venue_id)

            response = self.transport.exchange(request, acknowledged)
            check_submit_response(depth, intent, venue_id, response)
        except _NUMERIC_ERRORS as error:
            if not invoked:
                raise DispatchDenied("受控委托未获原生指令或账户核验") from error
            raise PlanError("受控委托回执未知，等待核对原委托") from error

    def cancel(self, command, *, plan, book, now):
        """A checked cancel acknowledgement precedes a later status query."""
        try:
            identity, leg = command["id"], command["leg"]
            intent = plan["orders"][identity]
            venue_id = intent["venue_order_id"]
            if (command["action"] != "CANCEL" or intent["state"] != "CANCEL_PENDING" or intent["leg"] != leg
                    or command["venue_order_id"] != venue_id or self.data["orders"][identity]["venue_order_id"] != venue_id):
                raise ValueError("fixture_cancel_has_no_verified_order")
            numeric_id = _numeric_order_id(venue_id, identity)
            depth = self._order_depth(plan, leg, self.data["orders"][identity], now, book=book)
            request = order_reference_fixture(depth, "cancel", venue_order_id=numeric_id)

            def acknowledged():
                self._tape.finish(identity)
                return cancel_response(depth, intent, numeric_id)

            response = self.transport.exchange(request, acknowledged)
            check_cancel_response(depth, intent, numeric_id, response)
        except _NUMERIC_ERRORS as error:
            raise PlanError("受控撤单结果待原委托核对") from error

    def finish(self, order_id):
        """Natural terminal event for a scripted IOC."""
        self._tape.finish(order_id)

    def settle_fill(self, order_id, qty, **fields):
        return self._tape.fill(order_id, qty, **fields)

    def fill(self, order_id, qty, **fields):
        return self.settle_fill(order_id, qty, **fields)

    def observe_external_fill(self, order_id, qty, **fields):
        """Fault-injection fact. This entry point has no Dashboard or venue route."""
        return self._tape.observe_external_fill(order_id, qty, **fields)

    @staticmethod
    def _order_depth(plan, leg, order, now, *, book=None):
        if order.get("native_spec") is not None:
            return PublicDepth.for_order(order["native_spec"])
        return depth_for_book(plan["legs"][leg], book or books_for(plan, now)[leg])

    def _read_order(self, depth, intent, report, facts, now):
        identity = intent["id"]
        persisted_id = intent["venue_order_id"]
        signature = None
        if report.state == intent["state"] == "TERMINAL" and persisted_id == report.venue_order_id:
            signature = (depth.market, depth.base_per_unit, depth.native_step, depth.tick, report,
                         json.dumps((intent, facts), sort_keys=True, separators=(",", ":"), allow_nan=False))
            cached = self._settled.get(identity)
            if cached and cached[0] == signature and all(d(fact["time"]) <= d(now) for fact in facts):
                return cached[1], tuple(dict(fact) for fact in cached[2])
        confirmed_id = None if persisted_id is None else _numeric_order_id(persisted_id, identity)
        query = order_reference_fixture(depth, "query", venue_order_id=confirmed_id, persisted_client_id=identity)
        if report.state == "NOT_SENT":
            raw = self.transport.exchange(query, lambda: unknown_order_response(depth))
            parsed = decode_order_response(depth, intent, raw, venue_order_id=confirmed_id,
                                           fenced_absence=report.absence_confirmed)
            if parsed != report or facts:
                raise ValueError("fixture_order_absence_unverified")
            return parsed, ()
        numeric_id = _numeric_order_id(report.venue_order_id, identity)
        raw = self.transport.exchange(query, lambda: order_response(
            depth, intent, venue_order_id=numeric_id, state=report.state, cumulative_qty=report.cumulative_qty,
        ))
        parsed = decode_order_response(depth, intent, raw, venue_order_id=confirmed_id)
        if parsed is None or parsed.venue_order_id != numeric_id:
            raise ValueError("fixture_order_query_unknown")
        fill_request = fill_history_fixture(depth, venue_order_id=numeric_id, persisted_client_id=identity)
        raw_fills = self.transport.exchange(fill_request, lambda: fill_history_response(
            depth, intent, facts, venue_order_id=numeric_id,
        ))
        normalized = decode_fill_history(depth, intent, raw_fills, parsed, original_facts=facts)
        self._native_reconcile(depth, intent, parsed, normalized, now)
        # Preserve original engine-facing identities in earlier tapes.
        result = replace(parsed, venue_order_id=report.venue_order_id)
        if signature is not None and (identity in self._settled or len(self._settled) < _MAX_SETTLED_CACHE):
            self._settled[identity] = signature, result, tuple(dict(fact) for fact in normalized)
        return result, tuple(normalized)

    def snapshot(self, plan, now, *, accounts=None, books=None, external=None, tape=None):
        frame = self._tape.snapshot(plan, now, accounts=accounts, external=external, tape=tape)
        if not frame.complete:
            return frame
        try:
            if books is None:
                books = books_for(plan, now, execution_bounds=self.execution_bounds(plan))
            tape = self.data if frame.orders else None
            fixture_books = books_for(plan, now)
            depths = {leg: depth_for_book(plan["legs"][leg], books.get(leg, fixture_books[leg])) for leg in LEGS}
            checked = {}
            for leg, depth in depths.items():
                account = read_fixture_account(self.transport, depth, frame.accounts[leg], observed_at=frame.observed_at,
                                               now=now, pending_reduce_base=frame.accounts[leg].pending_reduce_base,
                                               account_id=plan["legs"][leg]["account"])
                checked[leg] = replace(account.facts, pending_reduce_base=account.pending_reduce_base)
            reports, reconciled = [], {}
            by_order = {}
            for fact in frame.fills:
                by_order.setdefault(fact["order_id"], []).append(fact)
            for row in frame.orders:
                intent = plan["orders"][row.order_id]
                leg = intent["leg"]
                depth = self._order_depth(plan, leg, tape["orders"].get(row.order_id, {}), now,
                                          book=fixture_books[leg])
                report, facts = self._read_order(depth, intent, row, by_order.pop(row.order_id, ()), now)
                reports.append(report)
                reconciled[row.order_id] = {fact["trade_id"]: fact for fact in facts}
            if by_order:
                raise ValueError("fixture_fill_without_confirmed_order")
            # Retain tape chronology when facts from both legs interleave.
            fills = tuple(reconciled[fact["order_id"]][fact["trade_id"]] for fact in frame.fills)
            return replace(frame, accounts=checked, orders=tuple(reports), fills=fills)
        except _NUMERIC_ERRORS:
            return Snapshot(plan["id"], now, {}, {}, complete=False)
