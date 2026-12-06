"""The owner's two ordered instruments, sizing rule and execution conditions."""
from decimal import Decimal
import re

from experiments.openai_arbitrage.production_policy import MARKETS
from monitoring.contracts import Problem, choice, fields, integer, text_value
from .operations_watches import cached_monitor


CUSTOM_ID = 'custom-two-leg'
CUSTOM_TEMPLATE = dict(id=CUSTOM_ID, name='自定义双腿策略', legs=[],
                       sizingModes=['EQUAL_NOTIONAL', 'QUANTITY_RATIO'],
                       entryModes=['FIXED_BP', 'INVENTORY_BP'], executionModes=['CONTINUOUS', 'ONE_SHOT'])
LIMITS = ('totalUsdt', 'firstLegUsdt', 'secondLegUsdt', 'maxRoundLossUsdt', 'maxDailyLossUsdt')
MARKET_ID = re.compile(r'([a-z][a-z0-9_-]{0,31})/(SPOT|PERP)/([^\s\x00-\x1f\x7f]{1,120})')
NUMBER = r'(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,16})?'
FIXED_MARKETS = {f'{v}/SPOT/{s}':dict(venue=v,product='SPOT',symbol=s,base=s.removesuffix('USDT').rstrip('_'),quote='USDT')
                 for v,s in MARKETS.items()}


def _number(value, *, signed=False):
    if value is None or value == '':
        return ''
    if type(value) is not str or not re.fullmatch(('-?' if signed else '') + NUMBER, value):
        raise Problem('请填写十进制数值，最多 12 位整数和 16 位小数。')
    number = Decimal(value)
    return '0' if number == 0 else format(number.normalize(), 'f')


def _market(value):
    match = MARKET_ID.fullmatch(value) if type(value) is str else None
    if not match:
        raise Problem('请从市场目录选择完整的交易所、市场和合约。')
    venue, kind, symbol = match.groups()
    return dict(venue=venue, product={'SPOT':'SPOT', 'PERP':'PERPETUAL'}[kind], symbol=symbol)


def _leg(raw):
    fields(raw, ('marketId', 'side'), ('accountId','credentialId','generation','venue','product','symbol'))
    market = _market(raw['marketId'])
    if any(key in raw and raw[key] != value for key, value in market.items()):
        raise Problem('所选市场与交易所、类型或合约名称不一致。')
    account = raw.get('accountId') or None
    credential = raw.get('credentialId') or None
    generation = raw.get('generation')
    if ((raw.get('accountId') not in ('',None) and (type(account) is not str or not re.fullmatch('ac-[a-f0-9]{32}', account)))
            or (raw.get('credentialId') not in ('',None) and (not account or type(credential) is not str or not re.fullmatch('ak-[a-f0-9]{32}', credential)))
            or (credential is None and generation is not None)):
        raise Problem('所选账户或凭据引用无效。')
    if credential:
        integer(generation,1)
    return dict(marketId=raw['marketId'], side=choice(raw['side'], ('BUY','SELL')), **market,
                accountId=account, credentialId=credential, generation=generation)


def _rule(source, choices, numeric, *, signed=False):
    fields(source, (), ('mode', *numeric))
    mode = choice(source.get('mode',''), ('', *choices))
    allowed = choices.get(mode, ())
    if any(k != 'mode' and k not in allowed for k in source):
        raise Problem('所填参数与选择的配量或入场规则不符。')
    return dict(mode=mode, **{k:_number(source.get(k), signed=signed and k != 'targetFirstShare') for k in allowed})


def custom_spec(body):
    chosen = body.get('legs', [])
    if type(chosen) is not list or len(chosen) > 2:
        raise Problem('每份双腿策略最多选择两个市场。')
    legs = [_leg(leg) for leg in chosen]
    if len(legs) == 2 and (legs[0]['marketId'] == legs[1]['marketId'] or legs[0]['side'] == legs[1]['side']):
        raise Problem('请选择两个不同的市场，并给两条腿设置相反的买卖方向。')
    settings = fields(body.get('settings', {}), (), ('executionMode','sizing','entry','hedge','limits','recovery'))
    sizing = _rule(settings.get('sizing',{}), {'EQUAL_NOTIONAL':('firstNotionalUsdt',),
                   'QUANTITY_RATIO':('firstQuantity','secondPerFirst')}, ('firstNotionalUsdt','firstQuantity','secondPerFirst'))
    entry = _rule(settings.get('entry',{}), {'FIXED_BP':('minNetBp',),
                  'INVENTORY_BP':('minNetBp','maxNetBp','targetFirstShare')}, ('minNetBp','maxNetBp','targetFirstShare'), signed=True)
    hedge = fields(settings.get('hedge',{}), (), ('minNetBp',))
    limits = fields(settings.get('limits',{}), (), LIMITS)
    recovery = fields(settings.get('recovery',{}), (), ('mode',))
    rule = 'WAIT_OR_FLATTEN_AT_BREAKEVEN'
    mode = choice(settings.get('executionMode',''), ('','CONTINUOUS','ONE_SHOT'))
    result = dict(name=text_value(body['name'],64), templateId=CUSTOM_ID, legs=legs,
        settings=dict(executionMode=mode, sizing=sizing, entry=entry, hedge={'minNetBp':_number(hedge.get('minNetBp'),signed=True)},
                      limits={k:_number(limits.get(k)) for k in LIMITS}, recovery={'mode':choice(recovery.get('mode',rule),(rule,))}))
    if 'origin' in body:
        origin = fields(body['origin'], ('kind','id','version'))
        if origin['kind'] != 'MONITOR' or type(origin['id']) is not str or not re.fullmatch('m-[a-f0-9]{32}',origin['id']):
            raise Problem('找不到这份监控来源。')
        result['origin'] = dict(kind='MONITOR',id=origin['id'],version=integer(origin['version'],1))
    return result


def settings_issue(strategy):
    rules, legs = strategy['settings'], strategy['legs']
    if len(legs) != 2:
        return '请选择首腿和补腿的两个市场。'
    if not rules['executionMode']:
        return '请选择单次开仓或持续运行。'
    sizing, entry, limits = rules['sizing'], rules['entry'],rules['limits']
    if not sizing['mode'] or any(not v or Decimal(v) <= 0 for k,v in sizing.items() if k != 'mode'):
        return '请填写首腿每次开仓量，以及按实际成交配平的金额或数量关系。'
    if not entry['mode'] or entry['minNetBp'] == '':
        return '请填写入场净价差门槛。'
    if entry['mode'] == 'INVENTORY_BP' and (not entry['maxNetBp'] or not entry['targetFirstShare']
            or Decimal(entry['minNetBp']) > Decimal(entry['maxNetBp']) or not 0 < Decimal(entry['targetFirstShare']) < 1):
        return '库存入场条件需要高低门槛和介于 0 与 1 之间的首腿目标库存占比。'
    if rules['hedge']['minNetBp'] == '':
        return '请填写首腿成交后的补腿最低净价差。'
    if any(limits[k] != '' and Decimal(limits[k]) <= 0 for k in ('totalUsdt','firstLegUsdt','secondLegUsdt')):
        return '资金与每腿额度可留空，填写时须大于零。'
    round_loss, daily_loss = limits['maxRoundLossUsdt'], limits['maxDailyLossUsdt']
    if Decimal(round_loss or '0') > Decimal(daily_loss or '0'):
        return '单轮亏损上限须在每日上限内。每日亏损上限留空按 0 USDT 执行。'
    return None


def market_catalogue(runtime, *, q='', venue='', product='', offset=0, limit=40):
    query = text_value(q,120,empty=True).casefold()
    venue = text_value(venue,32,empty=True)
    product = choice(product, ('','SPOT','PERPETUAL'))
    offset,limit = integer(offset,0,1000000),integer(limit,1,100)
    found = {mid:dict(id=mid,source='EXECUTION_CATALOGUE',**info) for mid,info in FIXED_MARKETS.items()
             if (not venue or info['venue']==venue) and (not product or info['product']==product)
             and (not query or query in mid.casefold() or query in info['base'].casefold())}
    if runtime is not None:
        with runtime.book.lock:
            for (exchange,kind), instruments in runtime.book.by_partition.items():
                if (venue and exchange != venue) or (product and (kind == 'PERP') != (product == 'PERPETUAL')):
                    continue
                for mid, row in instruments.items():
                    if query and query not in mid.casefold() and query not in row['base'].casefold():
                        continue
                    found[mid]=dict(id=mid,venue=exchange,product='PERPETUAL' if kind=='PERP' else 'SPOT',
                                    symbol=row['symbol'],base=row['base'],quote=row['quote'],
                                    source='BOTH' if mid in FIXED_MARKETS else 'MARKET_CACHE')
    for mid,market in found.items():
        market['orderChannel'] = 'NATIVE_ADAPTER' if mid in FIXED_MARKETS else 'MARKET_DATA_ONLY'
    ordered=sorted(found)
    return dict(markets=[found[key] for key in ordered[offset:offset+limit]],
                nextOffset=offset+limit if len(ordered)>offset+limit else None,marketCacheAvailable=runtime is not None)


def check_sources(server, spec, prior):
    origin = spec.get('origin')
    if prior and prior.get('origin') != origin:
        raise Problem('已保存的草稿不能更改其机会来源。',409)
    layout = [(leg['marketId'],leg['side']) for leg in spec['legs']]
    runtime = getattr(server,'monitoring',None)
    if origin:
        if prior:
            fixed = [(leg['marketId'],leg['side']) for leg in prior['legs']]
        else:
            monitor = cached_monitor(runtime,origin['id'])['monitor']
            if monitor['version'] != origin['version'] or len(monitor['markets']) != 2:
                raise Problem('监控的版本或市场已变化，请从当前监控重新打开。',409)
            fixed = list(zip(monitor['markets'],('BUY','SELL')))
        if layout != fixed or spec['settings']['executionMode'] != 'ONE_SHOT':
            raise Problem('从监控发起的开仓必须沿用这两个市场、方向和单次执行。',409)
    old = {leg['marketId'] for leg in prior.get('legs',[])}
    new = {mid for mid,_ in layout} - old - FIXED_MARKETS.keys()
    if new:
        if runtime is None:
            raise Problem('市场目录暂不可读，无法核对新选择的市场。',503)
        known = runtime.book.reference_markets(runtime.clock(),ids=new)
        if not new.issubset(known):
            raise Problem('所选市场不在当前工作区的市场目录中。',409)
