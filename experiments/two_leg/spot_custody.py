"""Local inventory observations and manual location records for a bought spot leg."""

from decimal import localcontext
from uuid import uuid4

from .market import CALC_PRECISION, ZERO, _on_grid, decimal
from .model import PlanError, amount, exact_fields


LOCATION_STEP = decimal('1e-32')
ACTIONS = {
    'REGISTER': (('destination',), ('note',)),
    'RETURN': (('registration_id',), ('note',)),
    'SIM_OUT': ((), ()),
    'SIM_IN': ((), ('registration_id',)),
}
AUDIT = {
    'REGISTER': ('SPOT_LOCATION_REGISTERED', '已登记现货去向'),
    'RETURN': ('SPOT_LOCATION_RETURNED', '已登记现货转回'),
    'SIM_OUT': ('SPOT_FIXTURE_OUT', '模拟现货转出'),
    'SIM_IN': ('SPOT_FIXTURE_IN', '模拟现货到账'),
}


def spot_leg(plan):
    return next((leg for leg, info in plan['legs'].items()
                 if info['product'] == 'SPOT' and info['side'] == 'BUY'), None)


def observed_outside(plan):
    return decimal(plan['terminal'].get('spot_custody', {}).get('observed_outside', '0'))


def _quantity(value):
    return format(value.normalize(), 'f')


def balances(plan, leg, *, detail=False):
    custody = plan['terminal'].get('spot_custody', {})
    registrations = custody.get('registrations', [])
    outside = observed_outside(plan)
    with localcontext() as context:
        context.prec = CALC_PRECISION
        registered = sum((decimal(row['outside_quantity']) for row in registrations), ZERO)
        awaiting_return = sum((decimal(row['pending_return']) for row in registrations), ZERO)
        expected = max(ZERO, decimal(plan['position_base'][leg]))
        result = dict(
            leg=leg, asset=plan['legs'][leg]['symbol'].split('/')[0], revision=custody.get('revision', 0),
            in_exchange=_quantity(max(ZERO, expected - outside)), registered_outside=_quantity(registered),
            unexplained=_quantity(max(ZERO, outside - registered)), pending_return=_quantity(awaiting_return),
        )
    if detail:
        result['registrations'] = registrations
    return result


def _label(value, limit, field, *, empty=False):
    if type(value) is not str or len(value.strip()) > limit or any(ord(c) < 32 for c in value):
        raise PlanError(f'{field}须为最多 {limit} 个字符的文本')
    result = value.strip()
    if not result and not empty:
        raise PlanError(f'请填写{field}')
    return result


def apply(plan, leg, raw):
    action = raw.get('action') if isinstance(raw, dict) else None
    if type(action) is not str or action not in ACTIONS:
        raise PlanError('未知的现货登记操作')
    required, optional = ACTIONS[action]
    exact_fields(raw, ('action', 'quantity', 'revision', *required), optional)
    revision = raw['revision']
    if type(revision) is not int or revision < 0:
        raise PlanError('现货登记版本无效')
    try:
        quantity = amount(raw['quantity'])
    except ValueError:
        raise PlanError('请输入有效的现货数量') from None
    if quantity <= ZERO:
        raise PlanError('数量须大于零')
    if not _on_grid(quantity, LOCATION_STEP):
        raise PlanError('现货数量最多支持 32 位小数')

    custody = plan['terminal'].setdefault('spot_custody', dict(revision=0, observed_outside='0', registrations=[]))
    if revision != custody['revision']:
        raise PlanError('现货库存或登记已更新，请刷新持仓后重试')
    registrations = custody['registrations']
    registration_id = raw.get('registration_id')
    if registration_id is not None and type(registration_id) is not str:
        raise PlanError('现货去向无效')
    registration = next((row for row in registrations if row['id'] == registration_id), None)
    destination = ''
    note = _label(raw.get('note', ''), 160, '备注', empty=True)
    with localcontext() as context:
        context.prec = CALC_PRECISION
        current = balances(plan, leg)
        outside = observed_outside(plan)
        if action == 'REGISTER':
            if quantity > decimal(current['unexplained']):
                raise PlanError('登记数量不能超过当前未登记差额')
            destination = _label(raw['destination'], 80, '去向')
            registrations.append(dict(id=uuid4().hex, destination=destination, outside_quantity=_quantity(quantity),
                                      pending_return='0'))
        elif action == 'RETURN':
            if registration is None or quantity > decimal(registration['pending_return']):
                raise PlanError('转回登记数量不能超过该去向已到账、待登记的数量')
            registration['pending_return'] = _quantity(decimal(registration['pending_return']) - quantity)
            destination = registration['destination']
            if not decimal(registration['pending_return']) and not decimal(registration['outside_quantity']):
                registrations.remove(registration)
        elif action == 'SIM_OUT':
            if quantity > decimal(current['in_exchange']):
                raise PlanError('模拟转出不能超过该持仓的所内现货')
            custody['observed_outside'] = _quantity(outside + quantity)
        else:
            if registration_id is not None and registration is None:
                raise PlanError('原登记去向不存在')
            returnable = current['unexplained'] if registration is None else registration['outside_quantity']
            if quantity > decimal(returnable):
                raise PlanError('模拟到账不能超过该去向的在外数量')
            if registration is not None:
                # An observation reconciles this location immediately so its
                # returned quantity cannot hide a new unexplained deficit.
                destination = registration['destination']
                registration['outside_quantity'] = _quantity(decimal(returnable) - quantity)
                registration['pending_return'] = _quantity(decimal(registration['pending_return']) + quantity)
            custody['observed_outside'] = _quantity(outside - quantity)

    custody['revision'] += 1
    kind, message = AUDIT[action]
    return custody['revision'], kind, message, dict(
        leg=leg, asset=current['asset'], quantity=_quantity(quantity), destination=destination, note=note,
    )
