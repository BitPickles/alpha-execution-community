"""Keep exchange precision on the same durable Nautilus cash event as its native balances."""
from decimal import Decimal, InvalidOperation, ROUND_DOWN, localcontext

from nautilus_trader.model.objects import AccountBalance, Currency, FIXED_PRECISION, Money


EXCHANGE_BALANCES = 'exchangeBalances'
FIELDS = ('total', 'available', 'locked')


def _native_parts(amounts, currency):
    total, free, locked = amounts
    with localcontext() as context:
        context.prec = 80
        if not all(x.is_finite() and x >= 0 for x in amounts) or total != free + locked:
            raise ValueError('NATIVE_CASH_COMPONENT_CONFLICT')
        quantum = Decimal(1).scaleb(-currency.precision)
        # Project each component down. The total stays equal to free plus locked,
        # and the native account can never spend a fractional amount it cannot represent.
        free = free.quantize(quantum, rounding=ROUND_DOWN)
        locked = locked.quantize(quantum, rounding=ROUND_DOWN)
        return free + locked, free, locked


def cash_event_balances(observed):
    balances, exact = [], {}
    for asset, values in observed.items():
        currency = Currency.from_str(asset)
        amounts = tuple(Decimal(value) for value in values)
        native = _native_parts(amounts, currency)
        with localcontext() as context:
            context.prec = 80
            try:
                total, free, locked = (Money.from_raw(int(n.scaleb(FIXED_PRECISION)),currency) for n in native)
            except (OverflowError,InvalidOperation) as error:
                raise ValueError('NATIVE_CASH_AMOUNT_OUT_OF_RANGE') from error
        if (total.as_decimal(),free.as_decimal(),locked.as_decimal()) != native:
            raise ValueError('NATIVE_CASH_AMOUNT_OUT_OF_RANGE')
        balances.append(AccountBalance(total,locked,free))
        if amounts != native:
            exact[asset] = {key:format(value,'f') for key,value in zip(FIELDS,amounts,strict=True)}
    return balances, {EXCHANGE_BALANCES:exact} if exact else {}


def exchange_cash_balances(account):
    """Read the last account event, including older events with wholly native amounts."""
    balances = account.balances()
    exact = account.last_event.info.get(EXCHANGE_BALANCES, {})
    if type(exact) is not dict or not exact.keys() <= {currency.code for currency in balances}:
        raise ValueError('NATIVE_CASH_EVIDENCE_INVALID')
    result = {}
    for currency, balance in balances.items():
        native = (balance.total.as_decimal(),balance.free.as_decimal(),balance.locked.as_decimal())
        values = native
        if currency.code in exact:
            row = exact[currency.code]
            if type(row) is not dict or row.keys() != set(FIELDS) or any(type(val) is not str for val in row.values()):
                raise ValueError('NATIVE_CASH_EVIDENCE_INVALID')
            try:
                values = tuple(Decimal(row[key]) for key in FIELDS)
                projected = _native_parts(values,currency)
            except (ValueError,InvalidOperation) as error:
                raise ValueError('NATIVE_CASH_EVIDENCE_INVALID') from error
            if projected != native:
                raise ValueError('NATIVE_CASH_EVIDENCE_CONFLICT')
        result[currency.code] = values
    return result
