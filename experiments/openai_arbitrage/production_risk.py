"""Explicit financial bounds for the continuous OpenAI strategy."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

from .production_policy import MAX_LEG, MIN_LEG, VENUES, ZERO

DEPTH_FIRST_HEDGE = 'DEPTH_FIRST_BOUNDED_GTC'
HEDGE_FLOOR_BP = Decimal('10')
HEDGE_REPRICE_WAIT_MS = 2_000


def hedge_floor_bp(settings=None):
    """Older bounded strategies used 10 BP. An explicitly supplied floor must be valid."""
    value = (settings or {}).get('hedgeFloorBp', str(HEDGE_FLOOR_BP))
    require(type(value) is str and re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?', value),
            'WORKSPACE_HEDGE_FLOOR_INVALID')
    return format(Decimal(value).normalize(), 'f')


def bounded_hedge_rules(settings=None):
    return dict(policy=DEPTH_FIRST_HEDGE, floorBp=hedge_floor_bp(settings), repriceWaitMs=HEDGE_REPRICE_WAIT_MS)


class ProductionBlocked(RuntimeError):
    """Fail-closed production control with a public-safe reason code."""


def require(condition, code):
    if not condition:
        raise ProductionBlocked(code)


def _amount(value, *, allow_zero=False):
    require(type(value) is str, 'PRODUCTION_LIMIT_VALUE_INVALID')
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ProductionBlocked('PRODUCTION_LIMIT_VALUE_INVALID') from None
    require(amount.is_finite() and (amount > 0 or allow_zero and amount == 0), 'PRODUCTION_LIMIT_VALUE_INVALID')
    return amount


def optional_total(value):
    """An explicit blank removes only the capital ceiling at this level."""
    return None if value == '' else _amount(value)


def within_cap(amount, ceiling):
    return ceiling is None or (amount is not None and amount <= ceiling)


def smaller_cap(first, second):
    if first is None:
        return second
    return first if second is None else min(first, second)


@dataclass(frozen=True)
class RealizedLossPolicy:
    small_loss: Decimal
    pause_seconds: int
    max_consecutive_losses: int

    @classmethod
    def parse(cls, value, round_limit):
        require(type(value) is dict and set(value)=={'smallLossUsdt','pauseSeconds','maxConsecutiveLosses'},
                'PRODUCTION_REALIZED_LOSS_POLICY_INVALID')
        small = _amount(value['smallLossUsdt'])
        pause, streak = value['pauseSeconds'], value['maxConsecutiveLosses']
        require(small < round_limit and type(pause) is int and 10<=pause<=86_400
                and type(streak) is int and streak>=2, 'PRODUCTION_REALIZED_LOSS_POLICY_INVALID')
        return cls(small,pause,streak)

    def document(self):
        return dict(smallLossUsdt=str(self.small_loss),pauseSeconds=self.pause_seconds,
                    maxConsecutiveLosses=self.max_consecutive_losses)


@dataclass(frozen=True)
class ApprovedLimits:
    bitget_quote: Decimal | None
    gate_quote: Decimal | None
    total_capital: Decimal | None
    max_exposure: Decimal
    max_daily_loss: Decimal
    max_round_loss: Decimal
    realized_loss_policy: RealizedLossPolicy | None = None
    replace_unused_budget: bool = False
    hedge_policy: str | None = None
    close_at_first_venue: bool = False

    @classmethod
    def parse(cls, value):
        """No defaults: historical capital pools cannot authorize new allocation."""
        required = {'quoteByVenue', 'totalCapitalUsdt', 'maxExposureUsdt', 'maxDailyLossUsdt', 'maxRoundLossUsdt'}
        optional = {'realizedLossPolicy','replaceUnusedBudget','hedgePolicy','closeAtFirstVenue'}
        require(type(value) is dict and required<=set(value)<=required|optional,
                'PRODUCTION_FUNDS_AUTHORIZATION_REQUIRED')
        require('replaceUnusedBudget' not in value or value['replaceUnusedBudget'] is True,
                'PRODUCTION_BUDGET_CHANGE_UNVERIFIED')
        pools = value['quoteByVenue']
        require(type(pools) is dict and set(pools) == set(VENUES), 'PRODUCTION_VENUE_CAPITAL_REQUIRED')
        round_limit = _amount(value['maxRoundLossUsdt'], allow_zero=True)
        policy = RealizedLossPolicy.parse(value['realizedLossPolicy'],round_limit) if 'realizedLossPolicy' in value else None
        hedge_policy = value.get('hedgePolicy')
        require('hedgePolicy' not in value or hedge_policy == DEPTH_FIRST_HEDGE, 'PRODUCTION_HEDGE_POLICY_INVALID')
        close_at_first_venue = value.get('closeAtFirstVenue',False)
        require('closeAtFirstVenue' not in value or close_at_first_venue is True and hedge_policy==DEPTH_FIRST_HEDGE,
                'PRODUCTION_HEDGE_POLICY_INVALID')
        result = cls(optional_total(pools['bitget']), optional_total(pools['gate']), optional_total(value['totalCapitalUsdt']),
                     _amount(value['maxExposureUsdt']), _amount(value['maxDailyLossUsdt'], allow_zero=True),
                     round_limit,policy,'replaceUnusedBudget' in value,hedge_policy,close_at_first_venue)
        require(result.max_round_loss <= result.max_daily_loss
                and within_cap(max((result.bitget_quote or ZERO) + (result.gate_quote or ZERO), result.max_exposure,
                                   result.max_daily_loss), result.total_capital),
                'PRODUCTION_FINANCIAL_BOUNDS_INCONSISTENT')
        return result

    def check(self, *, buy_venue, buy_notional, sell_notional, quote_needed, allocated_capital,
              current_exposure, resulting_exposure, projected_loss, realized_daily_loss):
        amounts = (buy_notional, sell_notional, quote_needed, allocated_capital, current_exposure,
                   resulting_exposure, projected_loss, realized_daily_loss)
        require(all(isinstance(x, Decimal) and x.is_finite() and x >= ZERO for x in amounts),
                'PRODUCTION_RISK_FACTS_UNVERIFIED')
        require(buy_venue in VENUES, 'PRODUCTION_DIRECTION_INVALID')
        require(MIN_LEG <= buy_notional <= MAX_LEG and MIN_LEG <= sell_notional <= MAX_LEG,
                'PRODUCTION_LEG_NOTIONAL_OUTSIDE_5_200')
        venue_cap = self.bitget_quote if buy_venue=='bitget' else self.gate_quote
        require(buy_notional <= quote_needed <= allocated_capital and within_cap(quote_needed, venue_cap)
                and within_cap(allocated_capital, self.total_capital),
                'PRODUCTION_CAPITAL_LIMIT')
        require(current_exposure == ZERO and resulting_exposure >= sell_notional
                and resulting_exposure <= self.max_exposure, 'PRODUCTION_EXPOSURE_LIMIT')
        self.check_loss(projected_loss,realized_daily_loss)

    def check_loss(self, projected_loss, realized_daily_loss):
        require(all(isinstance(x, Decimal) and x.is_finite() and x >= ZERO
                    for x in (projected_loss,realized_daily_loss)), 'PRODUCTION_RISK_FACTS_UNVERIFIED')
        require(projected_loss <= self.max_round_loss and (realized_daily_loss == ZERO or realized_daily_loss < self.max_daily_loss)
                and realized_daily_loss+projected_loss <= self.max_daily_loss, 'PRODUCTION_LOSS_LIMIT')

    def check_resume(self, *, allocated_capital, exposure, realized_daily_loss):
        require(isinstance(allocated_capital, Decimal) and allocated_capital.is_finite()
                and allocated_capital >= ZERO and within_cap(allocated_capital, self.total_capital),
                'PRODUCTION_CAPITAL_LIMIT')
        require(exposure == ZERO, 'PRODUCTION_OPEN_EXPOSURE_REMAINS')
        self.check_loss(ZERO, realized_daily_loss)
