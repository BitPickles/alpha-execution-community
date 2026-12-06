"""Owner-selected scope for the protected two-venue spot execution strategy."""
from decimal import Decimal
import re

from experiments.openai_arbitrage.production_policy import MARKETS, MAX_LEG, MIN_LEG, declared_rules
from experiments.openai_arbitrage.production_risk import ProductionBlocked, bounded_hedge_rules, hedge_floor_bp
from experiments.strategy_platform.inventory import DEFAULT_BP_POLICY
from monitoring.contracts import Problem, fields, integer, text_value
from .custom_live_strategy import CUSTOM_ID, custom_spec


TEMPLATE_ID = 'openai-spot-inventory'
LEG_FIELDS = [{'venue': venue, 'product': 'SPOT', 'symbol': symbol} for venue, symbol in MARKETS.items()]


def inventory_entry_policy():
    rules = declared_rules()
    examples = []
    for venue in MARKETS:
        result = DEFAULT_BP_POLICY.project('0.7', '0.3', '0.1', buy_venue=venue)
        examples.append(dict(buyOn=venue, bitgetBefore=str(result.before), bitgetAfter=str(result.after),
                             thresholdBp=str(result.threshold_bp)))
    return dict(type=rules['profitThreshold'], parameters=rules['dynamicInventoryBp'], examples=examples,
                hedge=bounded_hedge_rules())


TEMPLATE = dict(id=TEMPLATE_ID, name='OpenAI 跨所现货库存价差', legs=LEG_FIELDS,
                minLegUsdt=str(MIN_LEG), maxLegUsdt=str(MAX_LEG), entryPolicy=inventory_entry_policy())
STRATEGY_ID = re.compile(r'ls-[a-f0-9]{32}')
LOSS_FIELDS = ('maxRoundLossUsdt', 'maxDailyLossUsdt')
RISK_FIELDS = ('maxExposureUsdt', *LOSS_FIELDS)


def request_id(value):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{12,80}', value):
        raise Problem('保存请求编号无效，请重新打开表单。')
    return value


def draft_source(value):
    fields(value, ('id', 'revision'))
    if type(value['id']) is not str or not STRATEGY_ID.fullmatch(value['id']):
        raise Problem('找不到沿用的实盘策略。', 404)
    return dict(id=value['id'], revision=integer(value['revision'], 1))


def credential_replacement(original, candidate):
    """A continuation retains the owner's markets, accounts and economics."""
    previous = draft_spec(original)
    updated = draft_spec(candidate)
    if (previous['templateId'] != updated['templateId'] or previous['settings'] != updated['settings']
            or any(old['accountId'] != new['accountId'] or not new['credentialId']
                   for old, new in zip(previous['legs'], candidate['legs']))):
        raise Problem('换用凭据的草稿须沿用原策略的两地账户、市场、方向和额度。', 409)
    if any(old['credentialId'] == new['credentialId'] and new['generation'] < old['generation']
           for old, new in zip(previous['legs'], candidate['legs'])):
        raise Problem('所选凭据的版本早于原来的启用记录。', 409)
    return previous['legs'] != candidate['legs']


def _decimal(value):
    if value in ('', None):
        return ''
    if type(value) is not str or not re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?', value):
        raise Problem('额度请填写非负十进制金额，最多八位小数。')
    return format(Decimal(value).normalize(), 'f')


def draft_spec(body):
    if body['templateId'] == CUSTOM_ID:
        return custom_spec(body)
    if 'origin' in body:
        raise Problem('监控发起的单次开仓须使用双腿策略。')
    name = text_value(body['name'], 64)
    if body['templateId'] != TEMPLATE_ID:
        raise Problem('当前实盘执行器无法运行这个策略模板。')
    chosen = body.get('legs', [])
    if type(chosen) is not list or len(chosen) > len(MARKETS):
        raise Problem('请选择本策略的两个市场。')
    selections = {}
    for leg in chosen:
        fields(leg, ('venue',), ('accountId', 'credentialId', 'generation', 'product', 'symbol'))
        venue = leg['venue']
        if (type(venue) is not str or venue not in MARKETS or venue in selections
                or leg.get('product', 'SPOT') != 'SPOT' or leg.get('symbol', MARKETS[venue]) != MARKETS[venue]):
            raise Problem('两腿市场与所选实盘模板不符。')
        aid, cid, generation = leg.get('accountId'), leg.get('credentialId'), leg.get('generation')
        aid, cid = (None if value == '' else value for value in (aid, cid))
        if (aid is not None and (type(aid) is not str or not re.fullmatch(r'ac-[a-f0-9]{32}', aid))
                or cid is not None and (not aid or type(cid) is not str or not re.fullmatch(r'ak-[a-f0-9]{32}', cid))
                or cid is None and generation is not None):
            raise Problem('所选账户或凭据引用无效。')
        if cid:
            integer(generation, 1)
        selections[venue] = dict(accountId=aid, credentialId=cid, generation=generation)
    legs = [dict(leg, **selections.get(leg['venue'], dict(accountId=None, credentialId=None, generation=None)))
            for leg in LEG_FIELDS]
    settings = fields(body.get('settings', {}), (), ('buyOn', 'totalCapitalUsdt', 'maxLegUsdt', 'quoteByVenue', 'riskLimits', 'hedgeFloorBp'))
    directions = settings.get('buyOn', [])
    if (type(directions) is not list or any(type(v) is not str or v not in MARKETS for v in directions)
            or len(set(directions)) != len(directions)):
        raise Problem('请选择本策略允许买入的交易所。')
    pools = fields(settings.get('quoteByVenue', {}), (), tuple(MARKETS))
    risk = fields(settings.get('riskLimits', {}), (), RISK_FIELDS)
    result = dict(buyOn=sorted(directions), totalCapitalUsdt=_decimal(settings.get('totalCapitalUsdt')),
                  maxLegUsdt=_decimal(settings.get('maxLegUsdt')),
                  quoteByVenue={v: _decimal(pools.get(v)) for v in MARKETS},
                  riskLimits={k: _decimal(risk.get(k)) for k in RISK_FIELDS})
    if 'hedgeFloorBp' in settings:
        try:
            result['hedgeFloorBp'] = hedge_floor_bp(settings)
        except ProductionBlocked:
            raise Problem('补腿最低净价差请填写非负 BP 数值，最多 9 位整数和 8 位小数。') from None
    return dict(name=name, templateId=TEMPLATE_ID, legs=legs, settings=result)


def editable_settings(settings, previous=None):
    """Project a never-confirmed strategy. Approved scopes keep their original economics."""
    floor = hedge_floor_bp(settings if 'hedgeFloorBp' in settings else previous)
    return dict(settings, hedgeFloorBp=floor,
                riskLimits={k:settings.get('riskLimits', {}).get(k, '') for k in LOSS_FIELDS})


def settings_issue(settings):
    if not settings['buyOn']:
        return '请选择至少一个允许买入的方向。'
    if not settings['maxLegUsdt']:
        return '请填写每腿上限。'
    total = Decimal(settings['totalCapitalUsdt']) if settings['totalCapitalUsdt'] != '' else None
    leg = Decimal(settings['maxLegUsdt'])
    pools = {venue: Decimal(amount) for venue, amount in settings['quoteByVenue'].items() if amount != ''}
    if not MIN_LEG <= leg <= MAX_LEG:
        return f'该执行器支持的每腿上限为 {MIN_LEG} 至 {MAX_LEG} USDT。'
    if any(cap <= 0 for cap in pools.values()):
        return '交易所额度留空表示不限，填写时须大于零。'
    if total is not None and max(sum(pools.values()), leg) > total:
        return '两地分配之和及每腿上限须在填写的策略总额度内。'
    if all(v in pools and pools[v] < MIN_LEG for v in settings['buyOn']):
        return f'至少一个允许买入的交易所需要分配 {MIN_LEG} USDT 才能达到最小单量。'
    risk = settings.get('riskLimits', {})
    if any(risk.values()):
        if not risk.get('maxRoundLossUsdt') or not risk.get('maxDailyLossUsdt'):
            return '请填写单轮和每日亏损上限。'
        per_round, daily = Decimal(risk['maxRoundLossUsdt']), Decimal(risk['maxDailyLossUsdt'])
        if per_round > daily:
            return '单轮亏损上限须在每日上限内。'
        if total is not None and daily > total:
            return '每日亏损上限须在填写的策略总额度内。'
    return None
