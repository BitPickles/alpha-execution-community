"""Run one bounded IOC in NautilusTrader's local, synthetic L2 exchange."""

from decimal import Decimal, localcontext
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.cache.cache import Cache
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig, RiskEngineConfig, StrategyConfig
from nautilus_trader.model.currencies import BTC, USDT
from nautilus_trader.model.data import BookOrder, OrderBookDelta, OrderBookDeltas
from nautilus_trader.model.enums import AccountType, BookAction, BookType, OmsType, OrderSide, OrderType, TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId, Symbol, TraderId, Venue
from nautilus_trader.model.instruments import CryptoPerpetual, CurrencyPair
from nautilus_trader.model.objects import FIXED_PRECISION, MONEY_MAX, PRICE_MAX, QUANTITY_MAX, Money, Price, Quantity
from nautilus_trader.trading.strategy import Strategy

from experiments.two_leg import market
from experiments.two_leg.native import build_order, fill_fact
from integrations.nautilus.recovery import load_native_snapshot, save_native_snapshot


_SECOND = 1_000_000_000
_MAX_NATIVE_ORDER_EVIDENCE = 2_000_000


def _order_snapshot(order):
    # The platform tape only needs this native order, not a second copy of the
    # synthetic account, warm-up position or their historical event streams.
    cache = Cache()
    cache.add_order(order, position_id=order.position_id)
    with TemporaryDirectory() as temporary:
        path = Path(temporary) / "order.json"
        save_native_snapshot(cache, path)
        if path.stat().st_size > _MAX_NATIVE_ORDER_EVIDENCE:
            raise ValueError("native_order_evidence_too_large")
        return json.loads(path.read_text(encoding="utf-8"))


def verify_receipt(receipt, *, command=None):
    """Restore the native event history and require an exact terminal projection."""
    try:
        evidence = receipt["native_evidence"]
        payload = evidence["payload"]
        if (type(evidence) is not dict or evidence.keys() != {"payload", "sha256"}
                or type(payload) is not dict
                or payload.keys() != {"schema_version", "engine_version", "mode", "instruments",
                                      "accounts", "orders", "positions"}
                or payload["instruments"] != [] or payload["accounts"] != [] or payload["positions"] != []
                or type(payload["orders"]) is not list or len(payload["orders"]) != 1):
            raise ValueError("unexpected_native_order_evidence_shape")
        serialized = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(serialized) > _MAX_NATIVE_ORDER_EVIDENCE:
            raise ValueError("native_order_evidence_too_large")
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "order.json"
            path.write_text(serialized, encoding="utf-8")
            order, = load_native_snapshot(path).orders()
        if (not order.is_closed or order.order_type != OrderType.LIMIT or order.time_in_force != TimeInForce.IOC
                or order.tags or str(order.client_order_id) != receipt["order_id"]
                or (str(order.venue_order_id) if order.venue_order_id is not None else None)
                != receipt["venue_order_id"]
                or order.status.name != receipt["status"]
                or order.quantity.as_decimal() != market.decimal(receipt["quantity"])
                or order.filled_qty.as_decimal() != market.decimal(receipt["filled_qty"])
                or [fill_fact(event) for event in order.events if isinstance(event, OrderFilled)] != receipt["fills"]):
            raise ValueError("native_terminal_facts_differ")
        if command is not None and (
                str(order.client_order_id) != command["id"] or order.side.name != command["side"]
                or order.quantity.as_decimal() != market.decimal(command["quantity"])
                or order.price.as_decimal() != market.decimal(command["limit_price"])
                or command["policy"] != "IOC" or order.is_reduce_only is not command["reduce_only"]):
            raise ValueError("native_order_does_not_match_approved_command")
    except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError) as exc:
        raise ValueError("native_receipt_verification_failed") from exc


def _precision(value):
    places = max(0, -value.normalize().as_tuple().exponent)
    if places > FIXED_PRECISION:
        raise ValueError("native_precision_not_supported")
    return places


def _instrument(identifier, book, margin, fee):
    inputs = dict(
        instrument_id=identifier, raw_symbol=Symbol("LABBTCUSDT"), base_currency=BTC, quote_currency=USDT,
        price_precision=_precision(book.tick), size_precision=_precision(book.step),
        price_increment=Price.from_str(format(book.tick.normalize(), "f")),
        size_increment=Quantity.from_str(format(book.step.normalize(), "f")),
        min_quantity=Quantity.from_str(format(max(book.min_qty, book.step), "f")),
        min_notional=Money(book.min_notional, USDT) if book.min_notional else None,
        maker_fee=fee, taker_fee=fee, ts_event=0, ts_init=0,
    )
    if margin:
        return CryptoPerpetual(**inputs, settlement_currency=USDT, is_inverse=False, margin_init=market.ONE,
                               margin_maint=market.ONE, lot_size=inputs["size_increment"])
    return CurrencyPair(**inputs)


def _deltas(instrument, ts, bids, asks):
    instrument_id = instrument.id
    levels = [(OrderSide.BUY, *level) for level in bids] + [(OrderSide.SELL, *level) for level in asks]
    deltas = [OrderBookDelta.clear(instrument_id, 0, ts, ts)]
    for seq, (side, price, quantity) in enumerate(levels, 1):
        order = BookOrder(
            side, Price.from_str(format(price, f".{instrument.price_precision}f")),
            Quantity.from_str(format(quantity, f".{instrument.size_precision}f")), seq,
        )
        deltas.append(OrderBookDelta(instrument_id, BookAction.ADD, order, 128 if seq == len(levels) else 0,
                                     seq, ts, ts))
    return OrderBookDeltas(instrument_id, deltas)


class _Probe(Strategy):
    def __init__(self, instrument, command, action_at, seed, risk_engine, order_cap):
        super().__init__(StrategyConfig(strategy_id="PLATFORM-IOC", log_events=False, log_commands=False))
        self.instrument = instrument
        self.command = command
        self.action_at = action_at
        self.seed = seed
        self.risk_engine = risk_engine
        self.order_cap = order_cap
        self.seed_order = None
        self.order = None
        self.fills = []

    def on_start(self):
        self.subscribe_order_book_deltas(self.instrument.id, BookType.L2_MBP)

    def on_order_book_deltas(self, event):
        if event.ts_event == self.action_at - _SECOND and self.seed:
            self.seed_order = self._build(self.seed)
            self.submit_order(self.seed_order)
        elif event.ts_event == self.action_at:
            if self.seed_order is not None and self.seed_order.status.name != "FILLED":
                raise ValueError("native_opening_position_not_restored")
            self.risk_engine.set_max_notional_per_order(self.instrument.id, self.order_cap)
            self.order = self._build(self.command)
            self.submit_order(self.order)

    def _build(self, command):
        return build_order(self.order_factory, self.instrument.id, command,
                           price_precision=self.instrument.price_precision,
                           size_precision=self.instrument.size_precision)

    def on_order_filled(self, event):
        fact = fill_fact(event)
        if fact["order_id"] == self.command["id"]:
            self.fills.append(fact)


def _validate(command, book, cash_usdt, base_units, leverage, fault, taker_fee_bp):
    if type(command) is not dict or command.keys() != {"id", "side", "quantity", "limit_price", "policy", "reduce_only"}:
        raise ValueError("invalid_native_command_fields")
    if not isinstance(book, market.Book):
        raise ValueError("missing_book")
    book.validate(book.observed_at)  # Live time and snapshot identity are checked by the planner/gateway.
    if book.fx != market.ONE:
        raise ValueError("native_venue_requires_usdt")
    if type(leverage) is not bool or type(command["reduce_only"]) is not bool:
        raise ValueError("invalid_native_authorization")
    if not isinstance(command["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", command["id"]):
        raise ValueError("invalid_client_order_id")
    side = command["side"]
    if side not in ("BUY", "SELL") or command["policy"] != "IOC":
        raise ValueError("only_bounded_ioc_supported")
    if fault not in (None, "partial", "no_fill", "PARTIAL", "NO_FILL"):
        raise ValueError("invalid_local_replay_fault")
    quantity, limit, cash, base, fee_bp = map(market.decimal, (
        command["quantity"], command["limit_price"], cash_usdt, base_units, taker_fee_bp))
    if (quantity < max(book.step, book.min_qty) or limit <= 0 or cash < 0
            or not 0 <= fee_bp <= 100 or not market._on_grid(quantity, book.step)
            or not market._on_grid(limit, book.tick) or not market._on_grid(base, book.step)):
        raise ValueError("invalid_native_size_price_or_balance")
    if (quantity > QUANTITY_MAX or abs(base) > QUANTITY_MAX or limit > PRICE_MAX
            or cash > MONEY_MAX or book.asks[0][0] > PRICE_MAX
            or any(price > PRICE_MAX or depth > QUANTITY_MAX for price, depth in book.bids + book.asks)):
        raise ValueError("native_fixed_point_range_exceeded")
    if ((book.min_price is not None and limit < book.min_price)
            or (book.max_price is not None and limit > book.max_price)
            or (book.max_qty is not None and quantity > book.max_qty)
            or quantity * limit < book.min_notional):
        raise ValueError("native_instrument_limit_exceeded")
    native_max = min(market.HARD_CAP, book.max_notional or market.HARD_CAP)
    worst = max(limit, book.bids[0][0]) if side == "SELL" else limit
    if quantity * worst > native_max:
        raise ValueError("native_notional_cap_exceeded")
    if command["reduce_only"] and (
            not base or (side == "BUY") == (base > 0) or quantity > abs(base)):
        raise ValueError("reduce_only_would_increase_exposure")
    fee = fee_bp / market.BPS
    if leverage:
        margin_price = max(worst, book.asks[0][0])
        if not command["reduce_only"] and quantity * margin_price * (1 + fee) > cash:
            raise ValueError("insufficient_one_times_collateral")
        if not command["reduce_only"] and base and (side == "BUY") != (base > 0):
            raise ValueError("closing_margin_order_must_be_reduce_only")
    else:
        if max(_precision(base), _precision(quantity)) > BTC.precision:
            raise ValueError("cash_inventory_precision_exceeded")
        if base < 0 or (side == "SELL" and quantity > base) or (side == "BUY" and quantity * limit * (1 + fee) > cash):
            raise ValueError("insufficient_local_inventory_or_cash")
    return quantity, limit, cash, base, fee, native_max


def _execution_book(book, side, quantity, limit, fault):
    if fault is None:
        return book.bids, book.asks
    if fault.lower() == "partial":
        depth = book.asks if side == "BUY" else book.bids
        price = depth[0][0]
        smaller = min((market._lot_count(quantity, book.step) // 2) * book.step, depth[0][1])
        if not 0 < smaller < quantity or (price > limit if side == "BUY" else price < limit):
            raise ValueError("partial_fixture_requires_executable_multi_lot_order")
        return (book.bids, ((price, smaller),)) if side == "BUY" else (((price, smaller),), book.asks)
    if side == "BUY":
        ask = max(book.asks[0][0], limit + book.tick)
        return book.bids, ((ask, book.asks[0][1]),)
    bid = min(book.bids[0][0], limit - book.tick)
    if bid <= 0:
        raise ValueError("no_fill_fixture_requires_positive_bid")
    return ((bid, book.bids[0][1]),), book.asks


def execute(command, book, *, cash_usdt, base_units, leverage=False, fault=None, taker_fee_bp="5"):
    """Obtain a terminal native receipt from an isolated, synthetic account.

    Margin mode uses a linear 1x contract; cash_usdt is free after the held
    position and base_units is its signed size. Cash mode uses available spot
    balances. The caller persists request/receipt and owns recovery authority.
    """
    with localcontext() as context:
        context.prec = market.CALC_PRECISION
        quantity, limit, cash, base, fee, cap = _validate(
            command, book, cash_usdt, base_units, leverage, fault, taker_fee_bp)
        return _execute(command, book, quantity, limit, cash, base, fee, cap, leverage, fault)


def _execute(command, book, quantity, limit, cash, base, fee, cap, leverage, fault):
    # A unique synthetic venue namespace keeps generated native receipt IDs
    # stable across offline reruns and distinct across platform orders.
    suffix = sha256(command["id"].encode("ascii")).hexdigest()[:24].upper()
    venue = Venue("LAB" + suffix)
    instrument = _instrument(InstrumentId(Symbol("LABBTCUSDT"), venue), book, leverage, fee)
    action_at = max(3 * _SECOND, int(book.observed_at * _SECOND))
    if action_at > (1 << 63) - 1:
        raise ValueError("native_event_time_out_of_range")
    bids, asks = _execution_book(book, command["side"], quantity, limit, fault)
    ticks = [_deltas(instrument, action_at, bids, asks)]
    seed = None
    if leverage and base:
        side = "BUY" if base > 0 else "SELL"
        reference = book.asks[0][0] if base > 0 else book.bids[0][0]
        seed = dict(id="seed-" + suffix, side=side, quantity=format(abs(base), "f"),
                    limit_price=format(reference, "f"), policy="IOC", reduce_only=False)
        seed_bids = ((book.bids[0][0], abs(base)),)
        seed_asks = ((book.asks[0][0], abs(base)),)
        ticks.insert(0, _deltas(instrument, action_at - _SECOND, seed_bids, seed_asks))
        # The isolated engine starts before the simulated previous position.
        # Reconstruct its encumbered collateral and the prior replay fee.
        cash += abs(base) * reference * (1 + 2 * fee)
        if cash > MONEY_MAX:
            raise ValueError("native_fixed_point_range_exceeded")
    balances = [Money(cash, USDT)]
    if not leverage:
        balances.append(Money(base, BTC))

    engine = BacktestEngine(BacktestEngineConfig(
        trader_id=TraderId("PLATFORM-001"), logging=LoggingConfig(bypass_logging=True),
        risk_engine=RiskEngineConfig(bypass=False),
    ))
    try:
        engine.add_venue(venue=venue, oms_type=OmsType.NETTING,
                         account_type=AccountType.MARGIN if leverage else AccountType.CASH,
                         starting_balances=balances, default_leverage=market.ONE, book_type=BookType.L2_MBP,
                         bar_execution=False, trade_execution=False, allow_cash_borrowing=False,
                         liquidity_consumption=True)
        engine.add_instrument(instrument)
        probe = _Probe(instrument, command, action_at, seed, engine.kernel.risk_engine, cap)
        engine.add_strategy(probe)
        engine.add_data(ticks)
        engine.run()
        order = probe.order
        if order is None or not order.is_closed:
            raise ValueError("native_terminal_receipt_unavailable")
        facts = probe.fills
        cumulative = sum((market.decimal(fact["qty"]) for fact in facts), market.ZERO)
        if cumulative != order.filled_qty.as_decimal():
            raise ValueError("native_fill_reconciliation_failed")
        after = base + (cumulative if command["side"] == "BUY" else -cumulative)
        if leverage:
            positions = engine.cache.positions_open(instrument_id=instrument.id)
            position = sum((p.quantity.as_decimal() if p.is_long else -p.quantity.as_decimal()
                            for p in positions), market.ZERO)
        else:
            account = engine.cache.account_for_venue(venue)
            position = account.balance_total(BTC).as_decimal()
        if position != after:
            raise ValueError("native_position_reconciliation_failed")
        return {
            "order_id": str(order.client_order_id),
            "venue_order_id": str(order.venue_order_id) if order.venue_order_id is not None else None,
            "status": order.status.name,
            "quantity": format(quantity, "f"),
            "filled_qty": format(cumulative, "f"),
            "position_qty": format(position, "f"),
            "fills": facts,
            "native_evidence": _order_snapshot(order),
        }
    finally:
        engine.dispose()
