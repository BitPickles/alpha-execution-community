"""Connect a selected local strategy to the installed worker without transporting signing material."""
import re
import sqlite3
from threading import Event, Thread
from time import monotonic, time_ns

from account_center.vault import VaultError
from monitoring.contracts import Problem
from experiments.openai_arbitrage.workspace_binding import challenge, lease_challenge, specification
from experiments.openai_arbitrage.production_risk import bounded_hedge_rules


NATIVE_PAGE = '#strategy/m4-openai-spot/rules'
UNAVAILABLE = (OSError, RuntimeError, ValueError, sqlite3.Error, VaultError, Problem)
MESSAGES = {
    'WORKSPACE_HEDGE_POLICY_MISMATCH': '本机执行服务未核对这份策略的补腿底线，请重新准备当前版本的执行服务。',
    'WORKSPACE_SIGNER_MISMATCH': '执行服务的签名凭据或账户身份与这两腿不同。请在账户页选择原先核验的凭据。',
    'WORKSPACE_WORKER_BUSY': '本机执行服务仍在运行、处理原组或处于风控暂停。请先查看当前策略。',
    'WORKSPACE_BINDING_CHANGED': '本机绑定的策略或配置已变化。请核对当前策略和两腿账户。',
    'WORKSPACE_EXISTING_GROUP': '当前还有原交易组需要处理。请核对该组的订单与敞口。',
    'WORKSPACE_ROTATION_BLOCKED': '请查看当前运行状态。只有本人已暂停且从未提交委托的策略可以重新准备凭据。',
    'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED': '当前凭据无法核验，请在账户详情复核。本组原单已保留。',
    'WORKSPACE_SEALED_LIMITS_CHANGED': '策略额度与本机已核对的风控额度不同。',
    'WORKSPACE_WORKER_NOT_READY': '执行服务正在核对启动状态。请稍后重新核对。',
    'WORKSPACE_PERMISSION_UNVERIFIED': '执行服务无法使用已保存的账户凭据，请在设置中查看对应 API 的状态。',
    'WORKSPACE_LEASE_EXPIRED': '本机执行服务与账户中心的连接已中断，正在恢复连接。',
    'PRODUCTION_STRATEGY_SETTINGS_OUTSIDE_SCOPE': '策略预算超出已安装的交易所资金分配或总额。',
    'PRODUCTION_STRATEGY_CAPITAL_LIMIT': '两地分配的资金加上按当前行情估算的持有库存，已超过这份草稿的总额度。请核对策略额度后重新复核。',
    'PRODUCTION_CAPITAL_LIMIT': '按当前库存和两地可用资金核算，本机已核准的资金范围不足。请核对两地分配和总额度，再重新准备。',
    'WORKSPACE_CAPITAL_VALUATION_UNAVAILABLE': '正在等待两地最新盘口和已对账的余额。取得估值后，点「重新核验」即可继续。',
    'PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED': '本机交易后台尚未完成当前版本的技术核验。',
    'PRODUCTION_MANAGED_GRANT_UNVERIFIED': '当前交易后台未取得本次本人授权。',
    'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED': '本机仍有待处置的原组或风控记录。请查看当前策略。',
}


def _blocked(code, message=None):
    result = dict(state='BLOCKED',code=code,message=message or MESSAGES.get(
        code, '本机交易后台未通过核验。请查看当前策略的运行状态。'))
    if code in ('WORKSPACE_WORKER_BUSY','PRODUCTION_ORIGINAL_RECOVERY_REQUIRED','WORKSPACE_WORKER_UNAVAILABLE',
                'WORKSPACE_BROKER_UPDATE_REQUIRED','WORKSPACE_EXISTING_GROUP','WORKSPACE_ROTATION_BLOCKED'):
        result['actionHref'] = NATIVE_PAGE
    return result


def _id(value, length):
    return type(value) is str and re.fullmatch('[0-9a-f]{' + str(length) + '}', value) is not None


def _receipt(native, identifier, expected=None):
    if (not isinstance(native, dict) or native.get('action') != 'workspace-bind' or native.get('id') != identifier
            or native.get('status') not in ('DONE','CHECKING','WAITING','BLOCKED','INTERRUPTED')):
        raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
    state = native['status']
    if state == 'DONE':
        facts = native.get('evidence') or {}
        if (facts.get('strategyVersion') != identifier or facts.get('runPreference') != 'RUN'
                or type(facts.get('strategyId')) is not str or not re.fullmatch('ls-[0-9a-f]{32}', facts['strategyId'])
                or type(facts.get('strategyRevision')) is not int or not 1 <= facts['strategyRevision'] < 2**31
                or expected and (facts['strategyId'],facts['strategyRevision']) != (expected['id'],expected['revision'])):
            raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
        return dict(id=identifier,status='ACTIVE',strategyId=facts['strategyId'],strategyRevision=facts['strategyRevision'],
                    message='执行服务已保存本次策略范围和启用决定，按行情及风控判断是否下单。')
    if state in ('CHECKING','WAITING'):
        return dict(id=identifier,status='PENDING',message='本机交易后台已受理，正在核对原生账户与运行条件。')
    reason = native.get('reason')
    code = reason if isinstance(reason,str) and re.fullmatch(r'[A-Z][A-Z_0-9]{1,95}',reason) else 'WORKSPACE_REQUEST_BLOCKED'
    return dict(id=identifier,status='BLOCKED',code=code,message=_blocked(code)['message'])


class UnavailableLiveDriver:
    isolated = False

    def installation_blocker(self):
        return _blocked('INSTALL_PACKAGE_MISSING', '当前安装可核验账户、保存策略草稿，尚不支持这两个现货市场的实盘下单。')

    def inspect(self, _spec):
        return self.installation_blocker()

    def lookup(self, identifier):
        raise RuntimeError('WORKSPACE_RUNTIME_UNAVAILABLE')


class LiveStrategyDriver:
    isolated = False

    def __init__(self, accounts, request, authorize, install_state, prepare_install, *, clock=None, broker_ready=None):
        self.accounts, self.request, self.authorize = accounts, request, authorize
        self.install_state, self.prepare_install = install_state, prepare_install
        self.broker_ready = broker_ready
        self.clock = clock or (lambda: time_ns() // 1_000_000)
        self.stop, self.wake = Event(), Event()
        self.workers = []
        self.selected = None

    def installation_blocker(self):
        state = self.install_state(None)
        if state.get('code') in ('INSTALL_PACKAGE_MISSING', 'INSTALL_INCOMPLETE'):
            return _blocked(state['code'], state['message'])
        return None

    def _installation(self, spec):
        state = self.install_state(spec)
        code = state.get('code')
        if code == 'INSTALLED':
            return None
        prepare = code in ('INSTALL_REQUIRED','LEGACY_INSTALL_REQUIRED')
        if prepare and state.get('rotation') is not True and 'riskLimits' not in spec['settings']:
            return _blocked('WORKSPACE_INITIAL_LIMITS_REQUIRED', '首次准备需要填写单轮和每日亏损上限。')
        result = _blocked(code, state.get('message'))
        href = state.get('actionHref')
        if isinstance(href, str) and (href in (NATIVE_PAGE, '#overview/live') or re.fullmatch('#group/grp-[0-9a-f]{20}', href)):
            result['actionHref'] = href
        if prepare or code=='WORKSPACE_START_RETRY':
            result['action'] = 'prepare'
        return result

    def prepare(self, raw):
        spec = specification(raw)
        state = self._installation(spec)
        if not state:
            return dict(status='READY',code='INSTALLED',message='本机执行服务已准备好。')
        if state.get('action') != 'prepare':
            return dict(status='PREPARING' if state['code']=='PREPARING' else 'BLOCKED',
                        code=state['code'],message=state['message'])
        return self.prepare_install(spec)

    def _review(self, spec, proofs):
        status, result = self.request(dict(action='workspace-inspect',spec=spec,proofs=proofs))
        if (status == 200 and result.get('status') == 'READY' and _id(result.get('scopeToken'),64)
                and _id(result.get('review'),64)):
            if 'hedgePolicy' in spec and result.get('hedge') != bounded_hedge_rules(spec['settings']):
                return _blocked('WORKSPACE_HEDGE_POLICY_MISMATCH')
            if not result.get('ownerGrant') and self.broker_ready is not None and not self.broker_ready():
                return _blocked('WORKSPACE_BROKER_UPDATE_REQUIRED','本机授权组件尚不能签收新策略，请查看当前后台版本。')
            return dict(state='READY', code='NATIVE_SCOPE_VERIFIED', scopeToken=result['scopeToken'],
                        limits=result['limits'], hedge=result.get('hedge'), quotePreview=result.get('quotePreview'),
                        message='本机已核对两腿的实际签名身份、当前运行包和可用额度。')
        return _blocked(result.get('reason','WORKSPACE_WORKER_NOT_READY'))

    def inspect(self, raw):
        spec = specification(raw)
        state = self._installation(spec)
        if state:
            return state
        try:
            with self.accounts.hold_live_legs(spec['legs'], challenge=challenge(spec)) as proofs:
                return self._review(spec, proofs)
        except (OSError, TimeoutError):
            return self._installation(spec) or _blocked('WORKSPACE_WORKER_UNAVAILABLE',
                                '当前已安装的执行后台尚未提供可验证的策略绑定连接。请查看本机后台状态和版本。')

    def confirm(self, raw, once_id, scope_token):
        if not _id(once_id,32) or not _id(scope_token,64):
            raise ValueError('WORKSPACE_REQUEST_INVALID')
        spec = specification(raw)
        with self.accounts.hold_live_legs(spec['legs'], challenge=challenge(spec)) as proofs:
            _, result = self.request(dict(action='workspace-bind',id=once_id,spec=spec,proofs=proofs,scopeToken=scope_token))
        self.wake.set()
        return _receipt(result, once_id, spec)

    def lookup(self, identifier):
        if not _id(identifier,32):
            raise ValueError('WORKSPACE_REQUEST_INVALID')
        status, result = self.request(dict(action='workspace-receipt',id=identifier))
        if status != 200 or result.get('id') != identifier or result.keys() != {'id','state','receipt'}:
            raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
        if result['state'] == 'NOT_FOUND' and result['receipt'] is None:
            return None
        if result['state'] != 'RECORDED':
            raise ValueError('WORKSPACE_RECEIPT_UNVERIFIED')
        return _receipt(result['receipt'],identifier)

    def renew(self, *, discover=True):
        if discover:
            self.selected = None
            status, result = self.request(dict(action='workspace-current'))
            if status != 200 or result.get('status') != 'CURRENT':
                raise RuntimeError('WORKSPACE_WORKER_UNAVAILABLE')
            if result.get('spec') is not None and _id(result.get('id'),32):
                self.selected = (specification(result['spec']),result['id'],result.get('ownerReview'))
        if self.selected is None:
            return False
        spec, identifier, review = self.selected
        expires = self.clock() + 1650
        with self.accounts.hold_live_legs(spec['legs'],challenge=lease_challenge(spec,expires),lease_until_ms=expires) as proofs:
            status, result = self.request(dict(action='workspace-lease',spec=spec,proofs=proofs,expiresAtMs=expires))
            if status != 200 or result.get('status') != 'LEASED':
                raise RuntimeError('WORKSPACE_LEASE_EXPIRED')
            if review is not None:
                if not _id(review,64):
                    raise RuntimeError('WORKSPACE_BINDING_CHANGED')
                result = self.authorize(review, identifier)
                if result.get('status') == 'AUTHORIZED':
                    self.selected = spec, identifier, None
        return True

    def _leases(self):
        next_read = 0
        while not self.stop.is_set():
            discover = monotonic() >= next_read or self.wake.is_set()
            self.wake.clear()
            try:
                active = self.renew(discover=discover)
            except UNAVAILABLE:
                active = bool(self.selected)
                next_read = 0
            else:
                if discover:
                    next_read = monotonic() + (5 if active else 15)
            self.wake.wait(.55 if active else 8)

    def sync_trade_denials(self):
        status, result = self.request({'action':'workspace-trade-denials'})
        if status != 200 or not isinstance(result,dict) or not isinstance(result.get('rows'),list):
            return
        for row in result['rows']:
            try:
                if not _id(row['id'],32):
                    continue
                self.accounts.record_trade_denial(row['accountId'],row['credentialId'],row['generation'],
                                                 row['product'],row['code'],symbol=row['symbol'])
                self.request({'action':'workspace-denial-recorded','id':row['id']})
            except (KeyError,TypeError,ValueError,*UNAVAILABLE):
                continue

    def _trade_denials(self):
        while not self.stop.wait(5):
            try:
                self.sync_trade_denials()
            except UNAVAILABLE:
                continue

    def start(self):
        for target in (self._leases, self._trade_denials):
            thread = Thread(target=target,name='local-strategy-' + target.__name__[1:],daemon=True)
            self.workers.append(thread)
            thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        for thread in self.workers:
            thread.join(10)


def installed_driver(server):
    if not server.native_launch or server.account_center is None:
        return UnavailableLiveDriver()
    from .mac_strategy_drivers import MacStrategyDrivers
    return MacStrategyDrivers(server)


def mac_driver(server, layout):
    from experiments.openai_arbitrage.production_local import operator_rpc
    from experiments.openai_arbitrage.workspace_channel import WorkerChannel
    from .m4_native_launch import workspace_install_state, prepare_workspace_install
    from .workspace_install import scope_locator
    rpc = (lambda row:operator_rpc(row,layout=layout)) if layout.sid else operator_rpc
    def broker_ready():
        try:
            return rpc({'action':'workspace-protocol'}) == {'status':'READY','version':1}
        except (OSError,ValueError):
            return False
    channel = WorkerChannel(layout) if layout.sid else WorkerChannel()
    def request(data):
        bound = getattr(server, 'workspace_bound', None)
        if bound is not None and not bound():
            raise RuntimeError('WORKSPACE_WORKER_UNAVAILABLE')
        if layout.sid and (not (marker:=scope_locator(layout)) or
                server.operations.live_strategies.installed_spec(marker) is None):
            raise RuntimeError('WORKSPACE_BINDING_CHANGED')
        return channel(data)
    driver = LiveStrategyDriver(server.account_center,request,
                                lambda review, identifier: rpc(dict(action='workspace-authorize',review=review,id=identifier)),
                                lambda spec: workspace_install_state(server,spec),
                                lambda spec: prepare_workspace_install(server,spec),broker_ready=broker_ready)
    from experiments.openai_arbitrage.workspace_signing import owner_listener
    def installed_spec():
        marker = scope_locator(layout)
        return server.operations.live_strategies.installed_spec(marker) if marker else None
    listener = Thread(target=owner_listener,args=(server.account_center,installed_spec,driver.stop),kwargs=dict(layout=layout),
                      name='native-account-proof',daemon=True)
    driver.signer_listener = listener
    return driver
