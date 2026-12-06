"""Plan inputs and the normalized, offline reconciliation contract."""
from dataclasses import dataclass
from decimal import Decimal
import math
import re

from .market import decimal

VENUES = frozenset({'binance', 'bitget', 'gate', 'hyperliquid', 'aster'})
LEGS = ('A', 'B')
GROUP_ACTIONS = frozenset({'take-over', 'check-original', 'return-to-system'})
GROUP_ID = re.compile(r'[0-9a-f]{32}', re.ASCII)
PRIVATE_CAPTURE_SOURCE = 'OFFLINE_PRIVATE_CAPTURE'
ZERO = Decimal(0)
CAP = Decimal(200)
LEVERAGE_CAP = Decimal(1)


class PlanError(ValueError):
    pass


def amount(value, *, low=ZERO, high=Decimal('1000000000000')):
    result = decimal(value)
    if not low <= result <= high:
        raise PlanError('金额或数量超出允许范围')
    return result


def timestamp(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise PlanError('时间戳无效')
    return value


def direction(side):
    if side not in ('BUY', 'SELL'):
        raise PlanError('交易方向无效')
    return 1 if side == 'BUY' else -1


def reverse(side):
    return 'SELL' if direction(side) == 1 else 'BUY'


def other(leg):
    return 'B' if leg == 'A' else 'A'


def exact_fields(value, required, optional=()):
    if type(value) is not dict or not set(required) <= value.keys() <= set(required) | set(optional):
        raise PlanError('字段缺失或含有不支持的字段')


def parse_rules(value):
    exact_fields(value, ('edge_bp', 'floor_bp'), ('floor_enabled', 'rescue_usdt'))
    edge = amount(value['edge_bp'], low=Decimal('-9999.9999'), high=Decimal(100000))
    floor = amount(value['floor_bp'], low=Decimal('-9999.9999'), high=Decimal(100000))
    enabled = value.get('floor_enabled', True)
    if type(enabled) is not bool:
        raise PlanError('最低配平线开关无效')
    rescue = amount(value.get('rescue_usdt', '0'))
    return {'edge_bp': str(edge), 'floor_bp': str(floor), 'floor_enabled': enabled, 'rescue_usdt': str(rescue)}


def parse_leg(value):
    exact_fields(value, ('venue', 'account', 'product', 'symbol', 'side'))
    if any(type(v) is not str for v in value.values()):
        raise PlanError('交易腿字段必须为文本')
    if value['venue'] not in VENUES or value['product'] not in ('SPOT', 'PERP'):
        raise PlanError('请选择 V1 范围内的模拟交易所和产品')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', value['account']):
        raise PlanError('请提供短的模拟账户标签')
    if not re.fullmatch(r'[A-Z0-9]{2,16}/[A-Z0-9]{2,16}', value['symbol']):
        raise PlanError('标的格式为 BTC/USDT')
    if value['symbol'].split('/')[0] == value['symbol'].split('/')[1]:
        raise PlanError('标的和计价币不能相同')
    direction(value['side'])
    return dict(value)


def parse_plan(value, now, *, max_tranche=CAP):
    exact_fields(value, ('name', 'kind', 'target_usdt', 'legs', 'opening'),
                 ('tranche_usdt', 'expires_at', 'display_currency'))
    name = value['name']
    if type(name) is not str or not 1 <= len(name.strip()) <= 60 or any(ord(c) < 32 for c in name):
        raise PlanError('计划名应为 1 至 60 个字符')
    if value['kind'] not in ('FUNDING', 'SPREAD'):
        raise PlanError('套利类型无效')
    exact_fields(value['legs'], LEGS)
    legs = {key: parse_leg(value['legs'][key]) for key in LEGS}
    a, b = legs.values()
    if a['side'] == b['side'] or a['symbol'].split('/')[0] != b['symbol'].split('/')[0]:
        raise PlanError('双腿必须是同一标的的相反方向')
    if (a['venue'], a['account']) == (b['venue'], b['account']):
        raise PlanError('双腿需要可独立核对的账户余额，不能共用同一模拟账户')
    target, tranche = amount(value['target_usdt']), amount(value.get('tranche_usdt', CAP), high=max_tranche)
    if target <= 0 or tranche <= 0:
        raise PlanError('目标和批次金额必须大于零')
    expiry = value.get('expires_at')
    if expiry is not None and timestamp(expiry) <= now:
        raise PlanError('计划有效期已结束')
    display = value.get('display_currency', 'USDT')
    if display not in ('USDT', 'USD'):
        raise PlanError('显示币种可选 USDT 或 USD')
    return dict(name=name.strip(), kind=value['kind'], target_usdt=str(target), tranche_usdt=str(tranche),
                legs=legs, opening=parse_rules(value['opening']), expires_at=expiry, display_currency=display)


@dataclass(frozen=True)
class Account:
    """Amounts normalized by the source. Free quote already excludes reservations."""

    free_quote_usdt: Decimal
    free_base: Decimal
    equity_usdt: Decimal
    gross_usdt: Decimal
    leverage: Decimal
    native_position_base: Decimal = ZERO
    pending_reduce_base: Decimal = ZERO

    def normalized(self):
        return dict(free_quote_usdt=str(amount(self.free_quote_usdt)), free_base=str(amount(self.free_base)),
                    equity_usdt=str(amount(self.equity_usdt)), gross_usdt=str(amount(self.gross_usdt)),
                    leverage=str(amount(self.leverage)), native_position_base=str(decimal(self.native_position_base)),
                    pending_reduce_base=str(amount(self.pending_reduce_base)))


@dataclass(frozen=True)
class OrderReport:
    order_id: str
    state: str  # WORKING, TERMINAL, or NOT_SENT (definitively absent after query).
    cumulative_qty: Decimal
    venue_order_id: str | None = None
    absence_confirmed: bool = False  # Explicit proof that a dispatch can no longer arrive.


@dataclass(frozen=True)
class Snapshot:
    """Read-side proof from the offline execution fixture, never from a GUI input."""

    plan_id: str
    observed_at: float
    positions: dict[str, Decimal]  # Plan-relative, compared against all recorded fills.
    accounts: dict[str, Account]
    orders: tuple[OrderReport, ...] = ()
    fills: tuple[dict, ...] = ()
    complete: bool = True
    source: str = 'OFFLINE_REPLAY'
