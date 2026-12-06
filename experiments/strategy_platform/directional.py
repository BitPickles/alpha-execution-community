"""Plan bounded target-position changes from an already reconciled position."""

from decimal import localcontext

from experiments.two_leg import market


def _result(target_qty, reason, *, command=None, complete=False, reducing=False):
    return {
        "command": command,
        "target_qty": None if target_qty is None else format(target_qty, "f"),
        "reason": reason,
        "complete": complete,
        "reducing": reducing,
    }


def plan(target, book, *, current_qty, budget_usdt, max_order_usdt, allow_reverse, now):
    """Return a limit IOC proposal or a stable rejection reason, with no side effects.

    Quantities are normalized base units. Budget is the total allowed exposure,
    including the existing position. Reconciliation and free-balance checks
    belong to the caller. A reversal must pass through a confirmed flat position.
    """
    try:
        with localcontext() as context:
            context.prec = market.CALC_PRECISION
            return _plan(target, book, current_qty, budget_usdt, max_order_usdt, allow_reverse, now)
    except ValueError as exc:
        return _result(None, str(exc))


def _plan(target, book, current_qty, budget_usdt, max_order_usdt, allow_reverse, now):
    if not isinstance(book, market.Book):
        raise ValueError("missing_book")
    book.validate(now)
    if book.fx != market.ONE:
        raise ValueError("unsupported_non_usdt_book")
    if (type(target) is not dict
            or not {"qty", "unit", "limit_price", "reason"} <= target.keys()
            or target.keys() - {"qty", "unit", "limit_price", "reason", "allow_reverse"}):
        raise ValueError("invalid_target_fields")
    reverse = target.get("allow_reverse", False)
    if type(allow_reverse) is not bool or type(reverse) is not bool:
        raise ValueError("explicit_reverse_permission_required")
    signal, unit = target["reason"], target["unit"]
    if signal not in ("SIGNAL", "STOP", "TAKE", "TIME"):
        raise ValueError("invalid_target_reason")
    requested, limit = market.decimal(target["qty"]), market.decimal(target["limit_price"])
    current = market.decimal(current_qty)
    budget, cap = market.decimal(budget_usdt), market.decimal(max_order_usdt)
    if limit <= 0 or budget < 0 or not 0 < cap <= market.HARD_CAP:
        raise ValueError("invalid_price_or_exposure_limits")
    if not market._on_grid(current, book.step):
        raise ValueError("unreconciled_quantity_precision")

    # Use the greater of the visible offer and the operator's price limit
    # for both conversion and 1x exposure checks. The limit remains native.
    risk_price = max(limit, book.asks[0][0])
    if unit == "notional":
        requested /= risk_price
    elif unit == "weight":
        if abs(requested) > 1:
            raise ValueError("weight_exceeds_one_times_equity")
        requested = requested * budget / risk_price
    elif unit != "base":
        raise ValueError("invalid_target_unit")
    absolute_target = market._lot_count(abs(requested), book.step) * book.step
    if requested and not absolute_target:
        return _result(None, "target_below_quantity_increment")
    desired = absolute_target.copy_sign(requested) if absolute_target else market.ZERO
    if desired == current:
        return _result(desired, "target_reached", complete=True)

    if signal != "SIGNAL" and (
            not current or current * desired < 0 or abs(desired) > abs(current)):
        return _result(desired, "exit_signal_can_only_reduce")
    reversal = current * desired < 0
    if reversal and not (allow_reverse and reverse):
        return _result(desired, "reverse_permission_required")
    intermediate = market.ZERO if reversal else desired
    reducing = abs(intermediate) < abs(current)
    if not reducing and abs(intermediate) * risk_price > budget:
        return _result(desired, "target_exceeds_budget")

    delta = intermediate - current
    side = "BUY" if delta > 0 else "SELL"
    levels = book.asks if side == "BUY" else book.bids
    depth = sum((size for price, size in levels if (price <= limit if side == "BUY" else price >= limit)),
                market.ZERO)
    if not depth:
        return _result(desired, "limit_not_marketable", reducing=reducing)
    upper = min(abs(delta), depth)
    if book.max_qty is not None:
        upper = min(upper, book.max_qty)

    def affordable(lots):
        priced = market.quote(book, side, lots * book.step)
        if priced is None:
            return False
        return market._fits_max(book, side, priced, cap)

    highest = market._largest_count(market._lot_count(upper, book.step), affordable)
    for lots in market._minimum_candidates(highest, book.step, book if side == "SELL" else None):
        priced = market.quote(book, side, lots * book.step)
        if not market._fits_min(book, priced):
            continue
        command = {
            "side": side, "quantity": format(priced.quantity, "f"),
            "limit_price": format(priced.limit, "f"), "policy": "IOC", "reduce_only": reducing,
        }
        return _result(desired, "reduce_to_flat_before_reversal" if reversal else "bounded_ioc",
                       command=command, reducing=reducing)
    return _result(desired, "below_order_minimum_or_batch_capacity", reducing=reducing)
