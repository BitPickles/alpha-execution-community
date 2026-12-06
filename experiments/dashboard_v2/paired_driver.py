"""Owner-scoped access to the installed paired native worker. Never sends an exchange order."""
from contextlib import ExitStack
import re

from monitoring.contracts import Problem
from experiments.openai_arbitrage.production_risk import ProductionBlocked
from experiments.openai_arbitrage.workspace_binding import challenge, specification as native_spec
from .custom_live_strategy import CUSTOM_ID, FIXED_MARKETS, custom_spec, settings_issue
from experiments.openai_arbitrage.production_policy import MAX_LEG, MIN_LEG


_CODE = re.compile('[A-Z][A-Z0-9_]{1,94}')
_ID = re.compile('[a-f0-9]{32}')
_SCOPE = re.compile('[a-f0-9]{64}')
_NAMES = {'CUSTOM_MARKET_UNAVAILABLE':'本机尚未安装这个市场的受保护下单通道。',
          'WORKSPACE_WORKER_UNAVAILABLE':'暂时无法连接本机执行服务。',
          'PAIRED_PROTOCOL_UNAVAILABLE':'当前运行的执行服务尚未提供自定义双腿通道。',
          'WORKSPACE_SIGNER_MISMATCH':'当前执行服务使用的账户与所选凭据不一致。',
          'WORKSPACE_BINDING_CHANGED':'账户或策略条件已变化，请重新查看确认单。',
          'PAIRED_EXECUTION_RULE_UNAVAILABLE':'当前安装尚未核验所选运行方式或库存入场规则。',
          'PAIRED_NATIVE_LOT_RATIO_REQUIRED':'当前安装尚未核验这一配量关系的成交与补腿。',
          'PAIRED_QUANTITY_OUTSIDE_NATIVE_GRID':'首腿数量超出已核验的委托范围，或与交易所的数量步长不符。',
          'PAIRED_NEGATIVE_EDGE_UNSUPPORTED':'当前通道尚未核验负净价差门槛。',
          'PAIRED_LEG_BELOW_NATIVE_MINIMUM':'每腿额度低于当前市场已核验的最小委托金额。',
          'PAIRED_LEG_OUTSIDE_NATIVE_LIMIT':f'本机这组市场支持每次 {MIN_LEG} 至 {MAX_LEG} USDT 的等额委托。请调整首腿每次开仓金额。',
          'PAIRED_RECOVERY_IN_PROGRESS':'该策略仍有原委托或未配平数量。请查看这笔交易的实时进度。',
          'PAIRED_RESUME_UNAVAILABLE':'暂时无法开始下一轮。请查看原组进度及待处理事项。',
          'PAIRED_CHECK_RESUME_UNAVAILABLE':'目前无法确认这次冻结属于没有在途单时的账户核验中断。请查看原委托、风险提示及策略的暂停状态。',
          'VENUE_REQUEST_UNCONFIRMED':'交易所回执仍待核对，实盘保持暂停。请查看账户和原委托的核对结果。',
          'WORKSPACE_LEASE_EXPIRED':'本机账户核验超时，恢复前需要取得这两组凭据的最新核验。',
          'WORKSPACE_PERMISSION_UNVERIFIED':'当前凭据的交易授权已变化，请到设置核对这两组 API。',
          'PRODUCTION_CONTROL_STATE_CHANGED':'策略状态已变化。请查看当前进度和上一次操作的结果。',
          'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED':'有原单、敞口或其他风控条件待核对，请查看本策略的交易进度。',
          'PRODUCTION_DURABLE_DISPATCH_UNVERIFIED':'原委托是否已经送达交易所仍待确认。请查看本策略的交易记录。',
          'PRODUCTION_OPEN_ORDERS_REMAIN':'交易所仍有未结委托，实盘保持暂停。请核对挂单后再检测。',
          'PRODUCTION_ACCOUNT_LEDGER_MISMATCH':'交易所余额与本机账本有差异，实盘保持暂停。请核对账户流水。',
          'PRODUCTION_ACCOUNT_ID_CHANGED':'交易所返回的账户与原确认单不一致。请在设置里核对凭据所属账户。',
          'PRODUCTION_MANAGED_GRANT_UNVERIFIED':'本机未能确认这份策略原来的实盘授权。请核对策略的确认记录。',
          'PAIRED_CLOSE_UNAVAILABLE':'暂未核对到本策略可反向平仓的数量。',
          'INSTALL_REQUIRED':'本机尚未准备这组交易账户的执行服务。',
          'UNVERIFIED_RECEIPT':'执行服务回执待核对。'}


def _blocked(code, message=None):
    return dict(state='BLOCKED',code=code,message=message or _NAMES.get(code,'本机执行服务未通过本次条件核对。'))


def specification(raw):
    if (not isinstance(raw,dict) or raw.get('templateId') != CUSTOM_ID or not isinstance(raw.get('id'),str)
            or not re.fullmatch('ls-[a-f0-9]{32}',raw['id']) or type(raw.get('revision')) is not int or raw['revision']<1):
        raise ValueError('实盘策略标识无效。')
    planned = custom_spec(raw)
    issue = settings_issue(planned)
    if issue:
        raise ValueError(issue)
    return dict(planned,id=raw['id'],revision=raw['revision'])


def _problem(raw):
    try:
        native_spec(raw)
    except ProductionBlocked as error:
        code = str(error)
        if code == 'CUSTOM_MARKET_UNAVAILABLE':
            names = '、'.join(f"{title} {leg['venue']} {leg['symbol']}"
                            for title,leg in zip(('首腿','补腿'),raw['legs']) if leg['marketId'] not in FIXED_MARKETS)
            return _blocked(code,f'{names} 目前仅接入行情。可以保存草稿和继续监控盘口。')
        return _blocked(code)
    return None


def _failure(data):
    code = data.get('code',data.get('reason'))
    if code == 'INVALID_REQUEST':
        code = 'PAIRED_PROTOCOL_UNAVAILABLE'
    if type(code) is not str or not _CODE.fullmatch(code):
        code = 'WORKSPACE_WORKER_UNAVAILABLE'
    return _blocked(code, data.get('message') if type(data.get('message')) is str else None)


class PairedStrategyDriver:
    def __init__(self, accounts, native):
        self.accounts,self.native = accounts,native

    def _native(self,spec):
        select = getattr(self.native,'for_strategy',None)
        return select(spec) if select and spec else self.native

    def _ask(self, action, *, subject=None, **params):
        request = getattr(self._native(subject or params.get('spec')),'request',None)
        if request is None:
            return 503,dict(reason='WORKSPACE_WORKER_UNAVAILABLE')
        status,value = request(dict(action=action,**params))
        if type(status) is not int or type(value) is not dict:
            raise ValueError('执行服务回执格式无效。')
        return status,value

    def _signed(self, action, spec, **params):
        with self.accounts.hold_live_legs(spec['legs'],challenge=challenge(spec)) as proofs:
            return self._ask(action,spec=spec,proofs=proofs,**params)

    def inspect(self, raw):
        spec = specification(raw)
        if problem := _problem(spec):
            return problem
        install = getattr(self._native(spec),'install_state',None)
        if install is not None:
            state = install(spec)
            if state.get('code') != 'INSTALLED':
                issue = _failure(state)
                if state.get('code') in ('INSTALL_REQUIRED','LEGACY_INSTALL_REQUIRED','WORKSPACE_START_RETRY'):
                    issue['action'] = 'prepare'
                return issue
        try:
            status,data = self._signed('paired-inspect',spec)
        except (OSError,TimeoutError,RuntimeError):
            return _blocked('WORKSPACE_WORKER_UNAVAILABLE')
        if (status==200 and data.get('state',data.get('status'))=='READY' and isinstance(data.get('scopeToken'),str)
                and _SCOPE.fullmatch(data['scopeToken'])):
            return dict(state='READY',code='PAIRED_SCOPE_VERIFIED',scopeToken=data['scopeToken'],
                        message='已核对这份策略两腿的账户、市场、配量和执行条件。')
        blocked = _failure(data)
        if data.get('action')=='prepare' and blocked['code']=='INSTALL_REQUIRED':
            blocked['action'] = 'prepare'
        return blocked

    def prepare(self, raw):
        spec = specification(raw)
        if problem := _problem(spec):
            return dict(status='BLOCKED',code=problem['code'],message=problem['message'])
        native = self._native(spec)
        install = getattr(native,'install_state',None)
        if install is not None:
            state = install(spec)
            if state.get('code') in ('INSTALL_REQUIRED','LEGACY_INSTALL_REQUIRED','WORKSPACE_START_RETRY'):
                return native.prepare_install(spec)
            if state.get('code') == 'INSTALLED':
                return dict(status='READY',code='INSTALLED',message='本机执行服务已准备好。')
            return dict(_failure(state),status='PREPARING' if state.get('code')=='PREPARING' else 'BLOCKED')
        status,data = self._signed('paired-prepare',spec)
        if status in (200,202) and data.get('status') in ('READY','PREPARING'):
            return data
        return dict(_failure(data),status='BLOCKED')

    @staticmethod
    def _receipt(response,command,spec=None,*,closing=False):
        status,data = response
        if type(data) is not dict or data.get('id') != command:
            raise ValueError('执行服务未返回原请求的回执。')
        allowed = ('PENDING','BLOCKED','COMPLETED' if closing else 'ACTIVE')
        if data.get('status') not in allowed or status not in (200,202,409):
            raise ValueError('执行服务回执待核对。')
        if spec is not None and (data.get('strategyId') != spec['id'] or data.get('strategyRevision') != spec['revision']):
            raise ValueError('执行回执与该策略版本不符。')
        receipt = {k:data[k] for k in ('id','status','strategyId','strategyRevision','code','message','groupId','atMs') if k in data}
        if receipt['status']=='BLOCKED' and receipt.get('code') in _NAMES and not receipt.get('message'):
            receipt['message'] = _NAMES[receipt['code']]
        return receipt

    def confirm(self,raw,once_id,scope_token):
        spec = specification(raw)
        if (_problem(spec) or not isinstance(once_id,str) or not _ID.fullmatch(once_id)
                or not isinstance(scope_token,str) or not _SCOPE.fullmatch(scope_token)):
            raise ValueError('双腿实盘开启范围无效。')
        result = self._receipt(self._signed('paired-bind',spec,id=once_id,scopeToken=scope_token),once_id,spec)
        native = self._native(spec)
        if hasattr(native,'wake'):
            native.wake.set()
        return result

    def lookup(self,identifier):
        return self._lookup(identifier,None)

    def lookup_for(self,raw,identifier):
        return self._lookup(identifier,specification(raw))

    def _lookup(self,identifier,spec):
        if type(identifier) is not str or not _ID.fullmatch(identifier):
            raise ValueError('无法核对开启请求。')
        status,data = self._ask('paired-receipt',subject=spec,id=identifier)
        if status==200 and data.get('id')==identifier and data.get('state')=='NOT_FOUND' and data.get('receipt') is None:
            return None
        return self._receipt((status,data.get('receipt',data)),identifier,spec)

    def execution_for(self,raw):
        spec = self._close_spec(raw)
        if spec is None:
            return dict(state='UNKNOWN')
        status,data = self._ask('paired-status',spec=spec)
        if (status==200 and data.get('strategyId')==spec['id'] and data.get('strategyRevision')==spec['revision']
                and data.get('state') in ('ENABLED','MONITORING','OWNER_PAUSED','PAUSED','STOPPED','RECOVERING','UNKNOWN')):
            return {k:data[k] for k in ('strategyId','strategyRevision','state','progress','positions','lifecycleSupported','lifecycle','canArchive','canResume','canCheckResume','runIntent','fundsWarning','openingChannel',
                                        'observedAtMs','runnerObservedAtMs','validUntilMs','action') if k in data}
        return dict(state='UNKNOWN')

    def strategy_balance(self,raw,command=None):
        spec=self._close_spec(raw)
        if not spec:
            raise ValueError('策略账户范围无效。')
        args={'command':command} if command is not None else {}
        status,data=self._ask('paired-owner-balance',spec=spec,**args)
        if command is not None:
            return status,data
        if status!=200 or 'handoff' not in data:
            raise OSError('WORKSPACE_BALANCE_UNAVAILABLE')
        return data

    def close_preview(self,raw):
        spec = self._close_spec(raw)
        if spec is None:
            return _blocked('CUSTOM_MARKET_UNAVAILABLE')
        status,data = self._signed('paired-close-review',spec)
        if (status==200 and data.get('state')=='READY' and data.get('strategyId')==spec['id']
                and data.get('strategyRevision')==spec['revision'] and type(data.get('scopeToken')) is str
                and _SCOPE.fullmatch(data['scopeToken'])):
            return data
        return _failure(data)

    @staticmethod
    def _close_spec(raw):
        if raw.get('templateId') == CUSTOM_ID:
            spec = specification(raw)
            return None if _problem(spec) else spec
        return native_spec(raw)

    def close_strategy(self,raw,command_id,scope_token):
        spec = self._close_spec(raw)
        if (not spec or type(command_id) is not str or not _ID.fullmatch(command_id)
                or type(scope_token) is not str or not _SCOPE.fullmatch(scope_token)):
            raise ValueError('双腿平仓范围无效。')
        return self._receipt(self._signed('paired-close',spec,id=command_id,scopeToken=scope_token),command_id,spec,closing=True)

    def lookup_close(self,raw,command_id):
        spec = self._close_spec(raw)
        if not spec or type(command_id) is not str or not _ID.fullmatch(command_id):
            raise ValueError('平仓请求无效。')
        status,data = self._ask('paired-close-receipt',subject=spec,id=command_id)
        if status==200 and data.get('id')==command_id and data.get('state')=='NOT_FOUND' and data.get('receipt') is None:
            return None
        return self._receipt((status,data.get('receipt',data)),command_id,spec,closing=True)

    def control(self,raw,operation,command_id):
        spec = self._close_spec(raw)
        if not spec or operation not in ('PAUSE','RESUME','CHECK_RESUME','STOP','FREEZE','FINISH') or type(command_id) is not str or not _ID.fullmatch(command_id):
            raise ValueError('策略运行操作无效。')
        if operation in ('RESUME','CHECK_RESUME'):
            with ExitStack() as stack:
                try:
                    proofs=stack.enter_context(self.accounts.hold_live_legs(spec['legs'],challenge=challenge(spec)))
                except Problem as error:
                    return dict(id=command_id,strategyId=spec['id'],strategyRevision=spec['revision'],status='BLOCKED',
                                code='WORKSPACE_PERMISSION_UNVERIFIED',message=str(error))
                response=self._ask('paired-control',spec=spec,proofs=proofs,operation=operation,id=command_id)
            native=self._native(spec)
            if response[0]==202 and hasattr(native,'wake'):
                native.wake.set()
        else:
            response=self._ask('paired-control',spec=spec,operation=operation,id=command_id)
            if operation in ('FREEZE','FINISH') and response[0]==202:
                native=self._native(spec)
                if hasattr(native,'wake'): native.wake.set()
        if response[0]==409 and response[1].get('status')=='BLOCKED' and not response[1].get('id'):
            issue=_failure(response[1])
            return dict(id=command_id,strategyId=spec['id'],strategyRevision=spec['revision'],
                        status='BLOCKED',code=issue['code'],message=issue['message'])
        return self._receipt(response,command_id,spec,closing=True)

    def lookup_control(self,raw,command_id):
        spec = self._close_spec(raw)
        if not spec or type(command_id) is not str or not _ID.fullmatch(command_id):
            raise ValueError('无法核对策略运行操作。')
        status,data = self._ask('paired-control-receipt',subject=spec,id=command_id)
        if status==200 and data.get('id')==command_id and data.get('state')=='NOT_FOUND' and data.get('receipt') is None:
            return None
        result=self._receipt((status,data.get('receipt',data)),command_id,spec,closing=True)
        if result['status']=='BLOCKED' and 'message' not in result:
            result['message']=_NAMES.get(result.get('code'),'恢复前核对未通过。请查看策略与账户的当前状态。')
        return result
