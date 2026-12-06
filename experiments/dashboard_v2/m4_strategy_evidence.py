"""Deliberately small, credential-free projection of the protected M4 strategy."""

from decimal import Decimal
import re


MARKETS = {'bitget': 'PREOPAIUSDT', 'gate': 'OPENAI_USDT'}
WATCHED_OUTCOMES = ('VERIFIED', 'READ_ONLY', 'LOOKUP_DENIED', 'UNAVAILABLE', 'UNVERIFIED')


def _record(value):
    return value if type(value) is dict else {}


def _hex(value, size):
    return value if type(value) is str and re.fullmatch('[a-f0-9]{%d}' % size, value) else None


def _amount(value):
    return value if (type(value) is str and re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?', value)
                     and Decimal(value) > 0) else None


def configuration(data):
    operator = _record(data.get('operator'))
    if 'strategySettings' not in operator and 'strategyConfiguration' in data:
        saved = _record(data['strategyConfiguration'])
        state = saved.get('state')
        settings = saved
    else:
        saved = _record(operator.get('strategySettings'))
        settings = _record(saved.get('settings'))
        if operator.get('strategySettings') is None:
            state = 'NOT_SAVED' if 'strategySettings' in operator else 'UNKNOWN'
        elif (operator.get('strategySettingsValid') is True and _hex(saved.get('scope'),64)
                and saved['scope'] == operator.get('strategyScope')):
            state = 'SAVED'
        else:
            state = 'SCOPE_UNVERIFIED'
    version = _hex(saved.get('version'),32)
    if state != 'SAVED':
        return dict(state=state if state in ('NOT_SAVED','SCOPE_UNVERIFIED') else 'UNKNOWN',
                    version=version if state == 'SCOPE_UNVERIFIED' else None)
    directions = settings.get('buyOn')
    raw_pools = _record(settings.get('quoteByVenue'))
    pools = {v:'' if raw_pools.get(v) == '' else _amount(raw_pools.get(v)) for v in MARKETS}
    raw_total = settings.get('totalCapitalUsdt')
    total = '' if raw_total == '' else _amount(raw_total)
    leg = _amount(settings.get('maxLegUsdt'))
    if (not version or type(directions) is not list or not 1 <= len(directions) <= 2
            or any(type(v) is not str or v not in MARKETS for v in directions) or len(set(directions)) != len(directions)
            or total is None or not leg or None in pools.values()
            or total and max(Decimal(leg), sum(Decimal(v) for v in pools.values() if v)) > Decimal(total)):
        return dict(state='UNKNOWN', version=None)
    return dict(state='SAVED',version=version,buyOn=sorted(directions),quoteByVenue=pools,
                totalCapitalUsdt=total,maxLegUsdt=leg)


def owner_authorization(data):
    value = _record(data['authorization']).get('state') if 'authorization' in data else data.get('ownerAuthorization')
    return value if value in ('ACTIVE','REVIEW') else 'UNKNOWN'


def historical_gate_scope(data):
    return data.get('gateKeyScope') == 'VERIFIED' if 'gateKeyScope' in data else data.get('gateScopeReported') is True


def inventory_opportunities(data, settings):
    """Publish only the native engine's priced estimates for this installed strategy."""
    rows = data.get('opportunities')
    if (settings.get('state') != 'SAVED' or data.get('state') != 'WAITING'
            or data.get('executionState') != 'WAITING' or data.get('durableHalt') or data.get('unfinishedPair')
            or not all(_record(data.get('accounts')).get(v) == '已核对' for v in MARKETS)
            or type(rows) is not list or len(rows) > len(MARKETS)):
        return []
    result = {}
    for row in rows:
        if type(row) is not dict:
            continue
        buy, sell = row.get('buy_venue'), row.get('sell_venue')
        if (buy not in settings['buyOn'] or sell not in ('bitget','gate') or sell == buy
                or row.get('estimateSource') != 'RECONCILED_ACCOUNT_PROJECTION'
                or row.get('fundingBasis') not in ('ACCOUNT_OBSERVATION','APPROVED_POOL')
                or row.get('executable') is not False or type(row.get('passesDynamicBp')) is not bool):
            continue
        numbers = {key:row.get(key) for key in ('canonicalQuantity','inventoryThresholdBp','netEdgeBp')}
        # The pricing engine can return 96 significant digits for a BP figure.
        if (not all(type(v) is str and len(v) <= 128 and re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?(?:E[+-]?[0-9]{1,2})?',v)
                    for v in numbers.values()) or Decimal(numbers['canonicalQuantity']) <= 0
                or Decimal(numbers['inventoryThresholdBp']) <= 0):
            continue
        if buy in result:
            return []
        result[buy] = dict(buy_venue=buy,sell_venue=sell,estimateSource='RECONCILED_ACCOUNT_PROJECTION',
                           fundingBasis=row['fundingBasis'],executable=False,passesDynamicBp=row['passesDynamicBp'],**numbers)
    return list(result.values())


def scope_checks(data):
    evidence = _record(data.get('keyScopeChecks'))
    source = evidence.get('source')
    if source not in ('M4_SIGNED_READ','ISOLATED_CAPTURE'):
        return dict(source='UNKNOWN',venues={})
    observed = {}
    for venue in MARKETS:
        row = _record(_record(evidence.get('venues')).get(venue))
        state, stamp, http = row.get('state'), row.get('checkedAtMs'), row.get('httpStatus')
        if state not in WATCHED_OUTCOMES or type(stamp) is not int or not 0 < stamp < 2**53:
            continue
        record = dict(state=state,checkedAtMs=stamp)
        if type(http) is int and 400 <= http <= 599:
            record['httpStatus'] = http
            if state == 'VERIFIED':
                record['state'] = 'LOOKUP_DENIED' if http in (401,403) else 'UNAVAILABLE'
        observed[venue] = record
    return dict(source=source,venues=observed)


def strategy_evidence(data, now, *, current, execution_current):
    evidence = scope_checks(data)
    current = current and data.get('state') not in ('STARTING','STOPPED')
    execution_current = current and execution_current
    accounts = _record(data.get('accounts'))
    at = data.get('accountObservedAtMs')
    fresh_accounts = current and type(at) is int and 0 <= now-at <= 30_000
    venues = {}
    for venue, symbol in MARKETS.items():
        scope = evidence['venues'].get(venue, {})
        checked = scope.get('checkedAtMs')
        if type(checked) is not int or checked > now:
            scope = dict(state='UNKNOWN',checkedAtMs=None)
            if venue == 'gate' and checked is None and historical_gate_scope(data):
                scope['lastState'] = 'REPORTED_VERIFIED'
        elif not current or evidence['source'] != 'M4_SIGNED_READ':
            scope = dict(scope,state='UNKNOWN',lastState=scope['state'])
        elif now-checked > 30_000:
            scope = dict(scope,state='LAST_OBSERVED',lastState=scope['state'])
        venues[venue] = dict(market='SPOT',symbol=symbol,
            balanceRead='VERIFIED' if fresh_accounts and accounts.get(venue) in ('已核对','有挂单') else 'UNKNOWN',
            balanceObservedAtMs=at if type(at) is int and 0 < at <= now else None, keyScope=scope,
            scopeCoverage='UTA_TRADING' if venue == 'bitget' else 'SPOT_PAIR_ALLOWLIST')
    channel = 'UNKNOWN'
    if execution_current and not data['writeEnabled'] and not data['liveEnabled']:
        channel = 'DISABLED'
    elif (execution_current and data['mode'] == 'PROTECTED_EXECUTION' and data['writeEnabled'] and data['liveEnabled']
          and data.get('orderChannel') == 'ARMED' and data.get('executionState') == 'WAITING'
          and owner_authorization(data) == 'ACTIVE' and _record(data.get('operator')).get('preference') == 'RUN'
          and not (data.get('durableHalt') or data.get('executionReason') or data.get('unfinishedPair') or data.get('blockers'))
          and fresh_accounts and all(accounts.get(v)=='已核对' for v in MARKETS) and data.get('orders')==0
          and all(re.fullmatch(r'0(?:\.0+)?',str(data.get(k))) for k in ('exposureQuantity','exposureUsdt'))
          and evidence['source'] != 'ISOLATED_CAPTURE'):
        channel = 'REPORTED_OPEN'
    channel_reason = None
    for venue,row in venues.items():
        if row['keyScope'].get('state')=='READ_ONLY' and evidence['source']=='M4_SIGNED_READ' and execution_current:
            channel = 'DISABLED'
            channel_reason = ('Gate' if venue=='gate' else 'Bitget') + ' 已明确报告这组 API 只有读取权限。'
            break
    preference = _record(data.get('operator')).get('preference')
    sample = data['lastSampleAtMs']
    last_preference = (dict(value=preference, observedAtMs=sample) if not execution_current
                       and preference in ('RUN', 'PAUSED') and type(sample) is int and 0 < sample <= now else None)
    settings = configuration(data)
    return dict(source='M4', asOfMs=data['lastSampleAtMs'], current=current, venues=venues, scopeSource=evidence['source'],
                runPreference=preference if execution_current and preference in ('RUN','PAUSED') else 'UNKNOWN',
                lastRunPreference=last_preference,
                configuration=settings, ownerAuthorization=owner_authorization(data) if execution_current else 'UNKNOWN',
                inventoryOpportunities=inventory_opportunities(data,settings) if execution_current and fresh_accounts else [],
                openingChannel=channel,openingReason=channel_reason)
