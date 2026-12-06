"""Owner-initiated, read-only installation of the packaged execution service."""
import json
from decimal import Decimal
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from threading import Lock, Thread

from experiments.openai_arbitrage.workspace_binding import PAIR_TEMPLATE, challenge, native_settings, specification
from experiments.openai_arbitrage.production_risk import optional_total, within_cap
from experiments.openai_arbitrage.mac_workspaces import MacWorkspace, installed_scopes
from monitoring.contracts import Problem
from lib.preparation import PreparationFailure


BASE = Path('/Library/AlphaExecutionCommunity')
LOCK = Lock()
LOCATOR = 'openai-workspace-install.json'
MESSAGES = {
    'INSTALL_REQUIRED':'两个账户已核验。请准备本机执行服务，交易会保持暂停。',
    'PREPARING':'正在准备本机执行服务。完成系统授权后可在此重新核对。',
    'INSTALLED':'已安装本机执行服务，正在核验所选账户及资金范围。',
    'INSTALL_PACKAGE_MISSING':'当前安装缺少支持这两个现货市场的完整执行组件。',
    'INSTALL_INCOMPLETE':'本机已有其他执行配置，当前策略无法使用这份安装。',
    'LEGACY_INSTALL_REQUIRED':'本机已有早期执行服务。准备时将核对暂停状态和未完成交易，保留原配置，并为此策略建立空账本。',
    'WORKSPACE_PRIOR_SERVICE_BUSY':'原执行服务尚未确认空闲。请在原工作台暂停交易，处理未完成的交易或风险提醒，再回到这里重新准备。',
    'WORKSPACE_PRIOR_SELECTION_CHANGED':'另一份草稿的本机服务交接正在进行，请回到首次提交交接的草稿继续准备。',
    'INSTALL_RISK_REQUIRED':'首次准备执行服务需先填写单轮和每日亏损上限。',
    'INSTALL_CANCELLED':'已取消系统授权。草稿仍可继续编辑，也可重新准备。',
    'INSTALL_FAILED':'本机准备未完成，请在这里重试。交易保持暂停。',
    'WORKSPACE_ROTATION_BLOCKED':'请先在原策略暂停交易。更换签名凭据需要保留相同账户、市场和额度，并核实原策略尚未下过单。',
    'WORKSPACE_EXISTING_GROUP':'原交易组仍在处理中。请进入该组核对原单及未配平数量。',
    'WORKSPACE_PEER_BUILD_REQUIRED':'当前运行包尚不能与先前安装的策略共用账户。原有策略可继续运行。',
}


def _result(code):
    return {'code':code,'message':MESSAGES[code]}


def layout_for(spec=None):
    primary = locator()
    return MacWorkspace(spec['id'] if primary and spec and spec['id']!=primary['strategyId'] else None, base=BASE)


def scope_locator(layout):
    marker = locator(layout.base) if layout.sid else locator()
    if marker and layout.sid and marker['strategyId']!=layout.sid:
        raise ValueError('WORKSPACE_INSTALL_SCOPE_INVALID')
    return marker


def locator(base=BASE):
    path = base/LOCATOR
    try:
        with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_uid,info.st_nlink,stat.S_IMODE(info.st_mode))!=(0,1,0o444):
                raise ValueError('invalid installation receipt')
            raw = file.read(4097)
        marker = json.loads(raw)
        if (len(raw)>4096 or type(marker) is not dict or marker.get('schema')!=1
                or not re.fullmatch('ls-[0-9a-f]{32}',marker.get('strategyId',''))
                or type(marker.get('strategyRevision')) is not int):
            raise ValueError('invalid installation receipt')
        return marker
    except FileNotFoundError:
        return None


def bundled(root,revision):
    folder = root/'workspace-operator'
    if not folder.is_dir():
        return None
    receipt = json.loads((folder/'stage.json').read_bytes())
    digest = sha256((folder/'source/SOURCE-MANIFEST.json').read_bytes()).hexdigest()
    if receipt.get('source')!=digest or receipt.get('revision')!=revision or receipt.get('mode')!='PROTECTED_PREFLIGHT_ONLY':
        raise ValueError('工作台与发行包中的执行组件不匹配。')
    return folder,digest


def installation_scope(strategies):
    try:
        recorded = locator()
        scope = (recorded or {}).get('scopeDigest')
        if isinstance(scope, str) and re.fullmatch('[a-f0-9]{64}', scope) and strategies.installed_spec(recorded) is not None:
            return scope
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass
    return None


def _needs_preparation(prior,spec):
    if (prior['id']!=spec['id'] or prior['legs']!=spec['legs'] or prior.get('hedgePolicy')!=spec.get('hedgePolicy')
            or prior.get('templateId')!=spec.get('templateId')):
        return True
    if prior['revision']==spec['revision'] and prior['settings'].get('hedgeFloorBp') != spec['settings'].get('hedgeFloorBp'):
        return True
    old,new = native_settings(prior),native_settings(spec)
    changed_risk = new.get('riskLimits') and any(new['riskLimits'].values()) and new['riskLimits']!=old.get('riskLimits')
    return (changed_risk or not within_cap(optional_total(new['totalCapitalUsdt']), optional_total(old['totalCapitalUsdt']))
            or any(not within_cap(optional_total(value),optional_total(old['quoteByVenue'][v]))
                   for v,value in new['quoteByVenue'].items()))


def _previous_service():
    for name in ('openai-production','openai-spot-once'):
        try:
            info = (BASE / name).lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return False
    return True


def state(server,spec=None):
    jobs = getattr(server,'workspace_install_jobs',{})
    job = jobs.get(spec['id']) if jobs and spec else getattr(server,'workspace_install_job',None)
    if job and job['running']:
        return _result('PREPARING')
    if not getattr(server,'native_launch',False):
        return _result('INSTALL_PACKAGE_MISSING')
    stage = getattr(server,'workspace_stage',None) or getattr(server,'operator_stage',None)
    try:
        layout = layout_for(spec)
        recorded = scope_locator(layout)
        if layout.sid and stage and locator().get('source')!=stage[1]:
            return _result('WORKSPACE_PEER_BUILD_REQUIRED')
        prior = server.operations.live_strategies.installed_spec(recorded) if recorded and spec else None
        rotate = False
        declined = False
        def available():
            return stage and ((BASE/'openai-spot-once').is_dir() or (stage[0]/'RUNTIME-MANIFEST.json').is_file())
        legacy = not layout.sid and not recorded and bool(getattr(server,'workspace_stage',None)) and _previous_service()
        broker = layout.control.is_socket()
        if broker and not legacy:
            scoped = getattr(server, 'workspace_bound', None)
            if scoped is not None and not scoped():
                return _result('INSTALL_INCOMPLETE')
            if layout.sid and not prior:
                return _result('INSTALL_INCOMPLETE')
            if not prior or not _needs_preparation(prior,spec) or not available():
                return _result('INSTALLED')
            from experiments.openai_arbitrage.production_local import operator_rpc
            from experiments.openai_arbitrage.workspace_channel import WorkerChannel
            rpc = (lambda row:operator_rpc(row,layout=layout)) if layout.sid else operator_rpc
            prior_consent = (rpc({'action':'workspace-setup-status'}).get('status')!='UNAUTHORIZED'
                             or server.operations.live_strategies.has_owner_decision(recorded['strategyId']))
            try:
                channel = WorkerChannel(layout) if layout.sid else WorkerChannel()
                code, result = channel(dict(action='workspace-reconfiguration', spec=specification(spec)))
            except OSError:
                code, result = 503, {}
            group = result.get('group')
            if code == 200 and isinstance(group, str) and re.fullmatch('grp-[a-f0-9]{20}', group):
                return dict(_result('WORKSPACE_EXISTING_GROUP'), actionHref='#group/' + group)
            if prior_consent or code==200 and result.get('state')!='UNSTARTED':
                if code != 200 or result.get('state') not in ('PAUSED_EMPTY','DECLINED_EMPTY'):
                    return _result('WORKSPACE_ROTATION_BLOCKED')
                declined = result['state']=='DECLINED_EMPTY'
                rotate = True
        if layout.root.exists() and not recorded and not legacy:
            return _result('INSTALL_INCOMPLETE')
        if not available():
            return _result('INSTALL_PACKAGE_MISSING')
        if spec is not None:
            if recorded and not broker and recorded.get('scopeDigest')!=challenge(specification(spec)):
                if not prior:
                    return _result('INSTALL_INCOMPLETE')
                if server.operations.live_strategies.has_owner_decision(recorded['strategyId']):
                    from experiments.openai_arbitrage.workspace_reconfiguration import rotation_allowed
                    approved = server.operations.live_strategies.confirmed_spec(recorded['strategyId'])
                    if not approved or not rotation_allowed(approved, spec):
                        return _result('WORKSPACE_ROTATION_BLOCKED')
                    rotate = True
            if spec.get('templateId')!=PAIR_TEMPLATE and not rotate and not all(spec.get('settings',{}).get('riskLimits',{}).get(k) for k in
                                      ('maxExposureUsdt','maxDailyLossUsdt','maxRoundLossUsdt')):
                return _result('INSTALL_RISK_REQUIRED')
    except (OSError,TypeError,ValueError,RuntimeError):
        return _result('INSTALL_INCOMPLETE')
    result = _result('LEGACY_INSTALL_REQUIRED' if legacy else 'INSTALL_REQUIRED')
    if recorded and spec and recorded.get('scopeDigest')!=challenge(specification(spec)):
        result['message'] = '所选凭据或额度已变化。可重新准备尚未开启的执行服务，然后复核新范围。'
    if rotate:
        result.update(rotation=True, message='核对原策略的暂停回执和空账本后，使用本次凭据重新准备。新草稿需要单独确认开启。')
    if declined:
        result.update(retryCapital=True, message='上次开启因资金上限被拒绝，未产生委托。请准备修改后的总额度，再重新确认开启。')
    if job and job.get('outcome') in ('INSTALL_FAILED','INSTALL_CANCELLED','WORKSPACE_PRIOR_SERVICE_BUSY',
                                      'WORKSPACE_PRIOR_SELECTION_CHANGED'):
        result['message'] = MESSAGES[job['outcome']]
    return result


def prepare(server,spec,authorize):
    with LOCK:
        current = state(server,spec)
        code = current['code']
        if code not in ('INSTALL_REQUIRED','LEGACY_INSTALL_REQUIRED'):
            return dict(current,status='READY' if code=='INSTALLED' else 'PREPARING' if code=='PREPARING' else 'BLOCKED')
        spec = specification(spec)
        stage = getattr(server,'workspace_stage',None) or server.operator_stage
        marker = dict(schema=1,source=stage[1],scopeDigest=challenge(spec),strategyId=spec['id'],strategyRevision=spec['revision'])
        settings = native_settings(spec)
        limits = dict(settings.get('riskLimits',{}), totalCapitalUsdt=settings['totalCapitalUsdt'],
                      quoteByVenue=settings['quoteByVenue'])
        if 'hedgePolicy' in spec:
            limits['hedgePolicy'] = spec['hedgePolicy']
        if spec.get('templateId')==PAIR_TEMPLATE:
            from experiments.openai_arbitrage.production_risk import DEPTH_FIRST_HEDGE
            limits.update(hedgePolicy=DEPTH_FIRST_HEDGE,closeAtFirstVenue=True)
        job = server.workspace_install_job = dict(running=True,outcome=None)
        if not hasattr(server,'workspace_install_jobs'):
            server.workspace_install_jobs={}
        server.workspace_install_jobs[spec['id']]=job

        def handoff(send):
            # This callback runs after OS consent and only inside the authenticated local socket.
            if specification(server.operations.live_strategies.spec_for_install(spec['id'],spec['revision'],server=server))!=spec:
                raise ValueError('draft changed')
            server.operations.live_strategies.remember_preparation(spec,marker['scopeDigest'])
            from scripts.open_openai_production_dashboard_m4 import workspace_access
            desktop = workspace_access()
            def deliver(credentials, accounts):
                data = dict(marker=marker, limits=limits, credentials=credentials, accounts=accounts, desktopOwner=desktop)
                if spec['templateId']==PAIR_TEMPLATE:
                    data['pairSpec']=spec
                if current.get('retryCapital') is True:
                    data['retryCapital'] = spec
                elif current.get('rotation') is True:
                    data['rotation'] = spec
                if code=='LEGACY_INSTALL_REQUIRED':
                    data['replaceIdleLegacy'] = True
                send(data)
            server.account_center.handoff_live_legs(spec['legs'],challenge=marker['scopeDigest'], install=deliver)

        def run():
            outcome = 'INSTALL_FAILED'
            failure = None
            try:
                options = {'replace_idle_legacy':True} if code=='LEGACY_INSTALL_REQUIRED' else {}
                report = authorize(stage,workspace_handoff=handoff,**options)
                if report.get('status')=='OPERATOR_INSTALLED':
                    outcome = 'INSTALLED'
                elif report.get('status')=='CANCELLED':
                    outcome = 'INSTALL_CANCELLED'
                elif report.get('reason') in ('WORKSPACE_PRIOR_SERVICE_BUSY','WORKSPACE_PRIOR_SELECTION_CHANGED','WORKSPACE_PEER_BUILD_REQUIRED'):
                    outcome = report['reason']
                elif code=='LEGACY_INSTALL_REQUIRED' and report.get('reason') in (
                        'PRODUCTION_PREFLIGHT_STOP_REQUIRED','PRODUCTION_ONE_SHOT_NOT_STOPPED'):
                    outcome = 'WORKSPACE_PRIOR_SERVICE_BUSY'
            except (OSError,TypeError,ValueError,RuntimeError,Problem) as error:
                failure = PreparationFailure('startup',error)
            finally:
                try:
                    if outcome!='INSTALLED':
                        failure = failure or PreparationFailure('startup',RuntimeError(),code=outcome,message=MESSAGES[outcome])
                        server.operations.live_strategies.record_preparation(spec,failure.result,failure.details)
                    else:
                        server.operations.live_strategies.record_preparation(spec,dict(status='READY',**_result(outcome)),{'stage':'startup'})
                finally:
                    with LOCK:
                        job.update(running=False,outcome=outcome)

        Thread(target=run,name='workspace-prepare',daemon=True).start()
    return dict(_result('PREPARING'),status='PREPARING')


def restore_credentials(server,strategies):
    """After a broker reboot restore only the credentials sealed into this first-run installation."""
    if not getattr(server,'native_launch',False) or not server.account_center or server.account_center.mode!='PRIVATE_READONLY':
        return
    for layout in [MacWorkspace(base=BASE), *installed_scopes(BASE)]:
        try:
            _restore_scope(server,strategies,layout)
        except (OSError, RuntimeError, ValueError, Problem):
            continue


def _restore_scope(server,strategies,layout):
    marker = scope_locator(layout)
    if marker is None:
        return
    from experiments.openai_arbitrage.production_local import operator_rpc
    spec = strategies.installed_spec(marker)
    if spec is None:
        return
    if layout.sid:
        driver=getattr(server,'live_strategy_driver',None)
        if hasattr(driver,'for_strategy'):
            driver.for_strategy(spec)
    discover = getattr(server,'refresh_installed_runtime',None)
    if discover is not None:
        discover()
    rpc = (lambda row:operator_rpc(row,layout=layout)) if layout.sid else operator_rpc
    if rpc({'action':'status'}).get('keychainReady') is not False:
        return
    def restore(materials,accounts):
        response = rpc({'action':'workspace-keychain','credentials':materials})
        if response.get('status')!='OK':
            raise ValueError('worker has not accepted selected credentials')
    server.account_center.handoff_live_legs(spec['legs'],challenge=marker['scopeDigest'],install=restore)
