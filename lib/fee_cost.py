"""Shared platform-token fee estimates. Actual fees come from exchange fills."""

from decimal import Decimal, ROUND_HALF_UP, localcontext


PLATFORM_TOKENS = {'bitget': 'BGB', 'gate': 'GT'}
PLATFORM_FEE_DISCOUNT = Decimal('0.8')
QUOTE_ASSET = 'USDT'
PLATFORM_FEE_QUANTUM = Decimal('0.0001')


def rounded_platform_fee(amount):
    with localcontext() as context:
        context.prec = 80
        return amount.quantize(PLATFORM_FEE_QUANTUM, rounding=ROUND_HALF_UP)


def estimated_fee_rate(standard_rate, *, platform_deduction):
    return standard_rate * PLATFORM_FEE_DISCOUNT if platform_deduction else standard_rate
