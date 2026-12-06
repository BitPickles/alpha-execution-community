"""Build the same account, scope and execution review shown to the local owner."""
from hashlib import sha256
import re
import sqlite3

from account_center.contracts import VENUES
from account_center.vault import VaultError
from monitoring.contracts import Problem, dump
from .access import CONFIRM_SECONDS
from .custom_live_strategy import CUSTOM_ID, settings_issue as pair_issue

from .live_strategy_spec import bounded_hedge_rules, settings_issue
from .operations_state import LOCAL_FAILURES, M4_EXECUTION_MS, observed_execution, validate_m4_observation
from .strategy_progress import strategy_binding


UNAVAILABLE = (OSError, TimeoutError, sqlite3.Error, VaultError, RuntimeError)


def digest(value):
    return sha256(dump(value).encode('utf-8')).hexdigest()


def current_binding(server):
    runtime = getattr(getattr(server, 'operations', None), 'native_runtime', None)
    if runtime is None:
        return None
    try:
        return validate_m4_observation(runtime.read_observation())
    except LOCAL_FAILURES:
        return None


def execution_for(data, strategy, now):
    """Compare the current installation's sampled binding with one immutable owner decision."""
    if data is None or not 0 < data['lastSampleAtMs'] <= now:
        return dict(state='UNKNOWN')
    observed = data['lastSampleAtMs']
    current = dict(observedAtMs=observed, validUntilMs=observed + M4_EXECUTION_MS)
    if now > current['validUntilMs']:
        return dict(current, state='UNKNOWN')
    operator = data.get('operator') or {}
    bound = operator.get('workspaceStrategy')
    if 'workspaceStrategy' not in operator:
        state = 'UNKNOWN'
    elif bound is None:
        state = 'UNBOUND'
    elif (type(bound) is not dict or type(bound.get('revision')) is not int
          or not isinstance(bound.get('id'), str) or not re.fullmatch('ls-[a-f0-9]{32}', bound['id'])):
        state = 'UNKNOWN'
    elif (bound['id'], bound['revision']) != (strategy['id'], strategy['revision']):
        state = 'OTHER_STRATEGY'
    elif data.get('state') in ('STOPPED', 'STARTING'):
        state = data['state']
    elif operator.get('preference') == 'PAUSED':
        state = 'OWNER_PAUSED' if operator.get('ownerPauseRecorded') is True else 'PAUSED'
    elif data.get('executionState') in ('HEDGE_CHECKING','HEDGE_WORKING','ORDER_RECOVERY'):
        state = 'RECOVERING'
    elif data.get('executionState') in ('ACCOUNT_PAUSED','FROZEN','LOSS_PAUSED','MARKET_PAUSED','READ_ONLY_DEGRADED'):
        state = 'GUARDED'
    elif operator.get('preference') == 'RUN':
        state = 'ENABLED' if data['writeEnabled'] and data.get('executionState') == 'WAITING' else 'MONITORING'
    else:
        state = 'UNKNOWN'
    result = dict(current, state=state)
    if strategy_binding(operator) == {'id':strategy['id'], 'revision':strategy['revision']}:
        source, task, _ = observed_execution(data, now)
        result['progress'] = task['executionProgress']
        result['openingChannel'] = source['strategyEvidence']['openingChannel']
        result['openingReason'] = source['strategyEvidence']['openingReason']
        result['runnerObservedAtMs'] = observed
    return result


def catalog_accounts(server, legs):
    accounts = server.account_center
    if accounts is None:
        return [], '本次安装尚未启用账户中心。'
    try:
        rows = accounts.live_candidates()['accounts']
    except Problem as error:
        return [], str(error)
    except UNAVAILABLE:
        return [], '账户中心暂时无法读取。请在账户页重试。'
    choices = []
    markets = {}
    for leg in legs:
        markets.setdefault(leg['venue'], set()).add((leg['product'], leg['symbol']))
    for entry in rows:
        for key in entry['credentials']:
            eligible = []
            if key['state'] == 'ACTIVE':
                for product, symbol in sorted(markets.get(entry['venue'], ())):
                    try:
                        evidence = accounts.live_leg_evidence(entry['accountId'], key['credentialId'], product,
                            credential_version=key['credentialVersion'], venue=entry['venue'], symbol=symbol)
                    except (Problem, *UNAVAILABLE):
                        continue
                    if evidence['ready'] is True:
                        eligible.append(dict(product=product, symbol=symbol))
            choices.append(dict(accountId=entry['accountId'], accountName=entry['name'], venue=entry['venue'],
                                credentialId=key['credentialId'], credentialName=key['label'],
                                generation=key['credentialVersion'], state=key['state'], purpose=key.get('purpose'),
                                applicable=bool(eligible), applicableMarkets=eligible))
    return choices, None


def check(key, label, ok, message, *, href=None, code=None):
    item = dict(id=key, label=label, state='PASS' if ok else 'BLOCKED', message=message)
    if href:
        item['href'] = href
    if code:
        item['code'] = code
    return item


def installation_blocker(driver):
    if driver is None:
        return dict(code='EXECUTOR_NOT_INSTALLED', message='当前入口可保存策略草稿，未提供本机实盘执行服务。')
    try:
        return driver.installation_blocker()
    except (Problem, *UNAVAILABLE):
        return dict(code='EXECUTOR_UNAVAILABLE', message='暂时无法核对本机实盘执行服务，草稿可继续保存。')


def driver_for(server, strategy):
    name = 'paired_strategy_driver' if strategy['templateId'] == CUSTOM_ID else 'live_strategy_driver'
    return getattr(server, name, None)


def _leg(server, leg):
    aid, cid, venue = leg['accountId'], leg['credentialId'], leg['venue']
    href = f'#account-detail/{aid}/credential' if aid else '#account-management'
    if aid and cid:
        href += '/' + cid
    title = VENUES.get(venue, (venue,))[0] + ' · ' + leg['symbol']
    service = server.account_center
    if service is None or not aid or not cid:
        return check(venue, title, False, '请选择此腿的账户和 API 凭据。', href=href), None
    try:
        ev = service.live_leg_evidence(aid, cid, leg['product'], credential_version=leg['generation'],
                                       venue=venue, symbol=leg['symbol'])
    except Problem as error:
        return check(venue, title, False, str(error), href=href), None
    except UNAVAILABLE:
        return check(venue, title, False, '暂未取得账户核验结果，请重新测试。', href=href), None
    ready = (ev['ready'] is True and ev['credentialVersion'] == leg['generation']
             and ev['accountId'] == aid and ev['credentialId'] == cid and ev['venue'] == venue
             and str(ev.get('product', '')).upper() == leg['product'] and ev.get('symbol') == leg['symbol']
             and ev['identity'] == ev['read'] == 'VERIFIED'
             and ev['trade'] in ('VERIFIED', 'UNKNOWN') and not ev.get('blockers'))
    if not ready:
        issues = ev.get('blockers', [])
        issue = issues[0] if issues else {}
        return check(venue, title, False, issue.get('message') or '请在账户详情核验该凭据在此市场的交易权限。',
                     href=href, code=issue.get('code')), None
    evidence = {k: ev.get(k) for k in ('accountId', 'credentialId', 'credentialVersion', 'venue', 'product',
                'symbol', 'coverage', 'source', 'identity', 'read', 'trade', 'checkedAtMs', 'validUntilMs')}
    evidence.pop('checkedAtMs')
    evidence['validUntilMs'] = ev.get('signerExpiresAtMs')
    product = {'SPOT':'现货', 'PERPETUAL':'永续'}.get(leg['product'], '该市场')
    message = (f'已沿用账户中心的凭据，{product}交易权限已核验。' if ev['trade'] == 'VERIFIED'
               else f'已沿用账户中心的凭据。身份和读取已核验，{product}交易权限无法预查。')
    return dict(check(venue, title, True, message, href=href), tradePermission=ev['trade']), evidence


def assessment(server, strategy, now, *, needs_new_credential=False):
    rows, evidence = [], []
    custom = strategy['templateId'] == CUSTOM_ID
    for index, leg in enumerate(strategy['legs'],1):
        row, facts = _leg(server, leg)
        if custom:
            row.update(id=f'leg{index}',venue=leg['venue'])
        if facts:
            if facts['validUntilMs'] is None or type(facts['validUntilMs']) is int and now < facts['validUntilMs']:
                if facts['validUntilMs'] is not None:
                    row['validUntilMs'] = facts['validUntilMs']
                evidence.append(facts)
            else:
                row.update(state='BLOCKED', code='CREDENTIAL_EXPIRED', message='交易所签发的凭据已到期，请在账户页更换。')
        rows.append(row)
    issue = pair_issue(strategy) if custom else settings_issue(strategy['settings'])
    rows.append(check('settings', '配量、入场与补腿规则' if custom else '策略额度与买入方向', not issue,
                      issue or ('已核对所选两腿、配量、价差条件和额度。' if custom else '已核对每腿上限、交易所额度和买入方向。')))
    driver = driver_for(server, strategy)
    native = {}
    if needs_new_credential:
        native = dict(code='REPLACEMENT_CREDENTIAL_REQUIRED', message='请选择至少一组已复测的新凭据或新版本，然后重新准备。')
    elif custom and driver is None:
        native = dict(code='PAIR_EXECUTION_UNAVAILABLE',message='当前安装尚未提供此组合的实盘执行通道。已保存两腿和规则。')
    elif driver is None or not evidence or len(evidence) != len(strategy['legs']) or issue:
        native = (None if custom else installation_blocker(driver)) or dict(code='SCOPE_INCOMPLETE',
            message='补全策略所用的账户和额度后，将核对本机执行服务。')
    elif server.account_center.mode == 'FIXTURE' and (custom or not getattr(driver, 'isolated', False)):
        native = dict(code='SIMULATED_CREDENTIALS', message='当前为模拟账户。实盘需要经过交易所核验的账户凭据。')
    else:
        try:
            native = driver.inspect(strategy)
        except Problem as error:
            native = dict(code='EXECUTOR_NOT_READY', message=str(error))
        except UNAVAILABLE:
            native = dict(code='EXECUTOR_UNAVAILABLE', message='本机执行服务暂时无响应，可在此重新核对。')
    token = native.get('scopeToken')
    ready = native.get('state') == 'READY' and type(token) is str and 1 <= len(token) <= 256
    if ready and strategy.get('hedgePolicy') and native.get('hedge') != bounded_hedge_rules(strategy['settings']):
        ready = False
        native = dict(code='WORKSPACE_HEDGE_POLICY_MISMATCH', message='本机执行服务尚未核对补腿底线，请重新准备当前版本。')
    url = native.get('actionHref')
    if type(url) is not str or not re.fullmatch(r'#[a-z0-9][a-z0-9_:/-]{0,150}|/openai(?:#[a-z0-9-]+)?', url):
        url = None
    rows.append(check('execution', '本机实盘执行服务', ready,
                      native.get('message') or ('本机已核对账户、市场和执行范围。' if ready else '本机执行范围待核验。'),
                      code=native.get('code'), href=url))
    if native.get('action') == 'prepare' and not ready:
        rows[-1]['action'] = 'prepare'
    limits = native.get('limits') or {}
    public_limits = {k: limits[k] for k in ('maxExposureUsdt', 'maxRoundLossUsdt', 'maxDailyLossUsdt')
                     if type(limits.get(k)) is str and re.fullmatch(r'[0-9]{1,18}(?:\.[0-9]{1,18})?', limits[k])}
    result = dict(checks=rows, canReview=ready and all(row['state'] == 'PASS' for row in rows),
                  runtimeLimits=public_limits, runtimeHedge=native.get('hedge') if ready else None,
                  quotePreview=native.get('quotePreview') if ready else None)
    # The owner can inspect the saved terms before first-time local preparation. The final
    # activation still requires a separate, current, signer-bound review and owner decision.
    result['canViewConfirmation'] = result['canReview'] or (
        all(row['state'] == 'PASS' for row in rows[:-1]) and
        native.get('code') in ('INSTALL_REQUIRED', 'PREPARING', 'WORKSPACE_WORKER_NOT_READY') and
        not needs_new_credential and (custom or all(strategy['settings'].get('riskLimits', {}).get(k)
                                                    for k in ('maxRoundLossUsdt', 'maxDailyLossUsdt'))))
    if not result['canReview']:
        return result, None
    scope = {k: strategy[k] for k in ('id', 'revision', 'templateId', 'name', 'legs', 'settings')}
    signature = [scope, evidence, token, public_limits]
    if strategy.get('origin'):
        signature.append(strategy['origin'])
    if strategy.get('hedgePolicy'):
        signature.append([strategy['hedgePolicy'], result['runtimeHedge']])
    return result, dict(fingerprint=digest(signature), scopeToken=token,
                        validUntilMs=min([now + CONFIRM_SECONDS * 1000,
                                          *(row['validUntilMs'] for row in evidence if row['validUntilMs'] is not None)]))
