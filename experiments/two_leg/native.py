"""Translate offline intents and Nautilus fill events without a venue client."""
from decimal import Decimal, InvalidOperation

from nautilus_trader.model.enums import LiquiditySide, OrderSide, TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.model.objects import FIXED_PRECISION, PRICE_MAX, QUANTITY_MAX, Price, Quantity


def _positive_decimal(value, field):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be a positive decimal") from None
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{field} must be a positive decimal")
    return number


def _native_decimal(value, precision, maximum):
    if precision is None:
        precision = max(0, -value.as_tuple().exponent)
    if type(precision) is not int or not 0 <= precision <= FIXED_PRECISION:
        raise ValueError("unsupported native precision")
    if value > maximum or value.adjusted() < -FIXED_PRECISION:
        raise ValueError("value is outside native fixed-point range")
    return format(value, f".{precision}f")


def build_order(order_factory, instrument_id, intent, base_per_unit=Decimal("1"), *,
                price_precision=None, size_precision=None):
    """Build a native limit order. Quantity is supplied in common base units.

    ``base_per_unit`` is a constant instrument multiplier for spot or linear
    contracts. Pass native instrument precisions when supplied values do not
    already use the venue's declared fixed-point formatting.
    """
    side = intent["side"]
    policy = intent["policy"]
    reduce_only = intent["reduce_only"]
    identity = intent["id"]
    if side not in ("BUY", "SELL") or policy not in ("MAKER", "IOC"):
        raise ValueError("unsupported side or limit policy")
    if type(reduce_only) is not bool or not isinstance(identity, str) or not identity:
        raise ValueError("invalid order identity or reduce-only instruction")
    multiplier = _positive_decimal(base_per_unit, "base_per_unit")
    quantity = _positive_decimal(intent["quantity"], "quantity")
    price = _positive_decimal(intent["limit_price"], "limit_price")
    native_qty = Quantity.from_str(_native_decimal(quantity / multiplier, size_precision, QUANTITY_MAX))
    native_price = Price.from_str(_native_decimal(price, price_precision, PRICE_MAX))
    if native_qty.as_decimal() * multiplier != quantity or native_price.as_decimal() != price:
        raise ValueError("intent cannot be represented exactly in native fixed-point units")
    is_maker = policy == "MAKER"
    if isinstance(instrument_id, str):
        instrument_id = InstrumentId.from_str(instrument_id)
    return order_factory.limit(
        instrument_id=instrument_id,
        order_side=OrderSide.BUY if side == "BUY" else OrderSide.SELL,
        quantity=native_qty,
        price=native_price,
        time_in_force=TimeInForce.GTC if is_maker else TimeInForce.IOC,
        post_only=is_maker,
        reduce_only=reduce_only,
        client_order_id=ClientOrderId(identity),
    )


def fill_fact(event, base_per_unit=Decimal("1")):
    """Preserve the native execution identity and economics of one fill."""
    if not isinstance(event, OrderFilled):
        raise TypeError("expected a native OrderFilled event")
    multiplier = _positive_decimal(base_per_unit, "base_per_unit")
    liquidity = {
        LiquiditySide.MAKER: "MAKER",
        LiquiditySide.TAKER: "TAKER",
    }.get(event.liquidity_side)
    return {
        "order_id": str(event.client_order_id),
        "trade_id": str(event.trade_id),
        "qty": format(event.last_qty.as_decimal() * multiplier, "f"),
        "price": format(event.last_px.as_decimal(), "f"),
        "fee": format(event.commission.as_decimal(), "f"),
        "fee_currency": str(event.commission.currency),
        "liquidity": liquidity,
        "time": event.ts_event / 1_000_000_000,
    }
