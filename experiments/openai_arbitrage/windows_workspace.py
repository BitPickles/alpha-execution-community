"""One owner's sealed Windows native strategy service, operated through the existing local workspace."""
from contextlib import ExitStack, closing
from copy import deepcopy
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import sqlite3
from threading import Event, RLock, Thread
from time import monotonic, time_ns

from account_center.vault import VaultError
from integrations.nautilus.phase2.persistence import DurableNativeStore
from lib.local_paths import long_io
from lib.preparation import PreparationFailure
from monitoring.contracts import Problem
from monitoring.process import instance_lock
from .gate_book import BookUnavailable
from .gate_feed import GateFeed
from .once_authority import OnceBlocked
from .market import ExecutionMarketReader
from .production_controls import COMMAND,GROUP_ACTIONS,STRATEGY_SETTINGS,STRATEGY_TEST,group_alias,validate_action
from .production_dashboard import DashboardLedger
from .production_funnel import OpportunityFunnel
from .production_journal import ACCOUNT_LEDGER_HALT, BUDGET_EPOCH, ProductionJournal
from .production_observer import Observer, _wait_for_market
from .production_policy import POLL_SECONDS
from .production_risk import ApprovedLimits, DEPTH_FIRST_HEDGE, ProductionBlocked, hedge_floor_bp, require
from .production_run import MarketPause, ProductionExecution
from .venue_execution import ExecutionBlocked, VenueRequestUnconfirmed
from .windows_authority import (INSTALL, RISK_LIMITS, SIGNERS, WINDOWS_GRANT, WindowsProductionAuthority, build_identity, limits_for,
                                verified_package)
from .windows_private import PrivateState, account_writer, private_path
from .windows_upgrade_scope import accepts_previous_build
from .workspace_binding import BINDING, challenge, specification
from .workspace_reconfiguration import replacement_state


DATABASE = 'openai-production-native.sqlite3'
SELECTION = 'selected-workspace.dpapi'
ROTATION_VERIFIED = 'openai:windows:credential-rotation-verified'
ERRORS = (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error, VaultError)
MESSAGES = {
    'INSTALL_REQUIRED':'请准备本机执行服务。准备会核对两把凭据、所选市场与期初账户。',
    'PREPARING':'正在准备本机执行服务并核对两地账户。',
    'INSTALL_INCOMPLETE':'本机执行资料无法核实，原有账本已保留。',
    'WINDOWS_WORKSPACE_BUILD_CHANGED':'现有执行资料绑定了另一份运行包，当前版本尚未取得该工作区的执行授权。',
    'WORKSPACE_ORIGINAL_APPROVAL_UNVERIFIED':'请核对原策略的开启回执和账户绑定。原账本可查看，后台已限制新的交易操作。',
    'WORKSPACE_BINDING_CHANGED':'当前本机执行服务属于其他策略或不同版本的账户范围。',
    'WORKSPACE_PERMISSION_UNVERIFIED':'请到对应账户核对当前 API 的现货权限并重新测试。',
    'WORKSPACE_LEASE_EXPIRED':'本机账户签名核对超时，工作台会自动重试。',
    'WINDOWS_ACCOUNT_WORKER_BUSY':'已存在使用同一账户或工作区的执行服务。请查看正在运行的策略。',
    'LIVE_ACCOUNT_OR_FEE_UNVERIFIED':'执行服务未能核实所选账户的身份或费率。请核对账户后重新测试。',
    'WORKSPACE_EXISTING_GROUP':'这两个账户还有未结束的交易组。请在原组核对委托和成交。',
    'WORKSPACE_ROTATION_BLOCKED':'换绑需要本人先暂停原策略，确认尚无委托，并保留原账户、市场及额度。',
}


def _reason(error):
    message = str(error)
    return message if re.fullmatch('[A-Z][A-Z0-9_]{1,95}',message) else 'WINDOWS_NATIVE_SERVICE_UNAVAILABLE'


def _state(code):
    return dict(code=code,message=MESSAGES.get(code,'本机后台正在重新核对已保存的账户与原单。'))


def _preparation_failure(stage, error, *, market=None):
    if isinstance(error, PreparationFailure):
        return error
    if isinstance(error, Problem):
        return PreparationFailure(stage,error,code='PREPARATION_ACCOUNT_BLOCKED',message=str(error))
    if isinstance(error, (ProductionBlocked,OnceBlocked,MarketPause,BookUnavailable,ExecutionBlocked)):
        from experiments.dashboard_v2.live_strategy_driver import MESSAGES as review_messages
        code = _reason(error)
        if isinstance(error,MarketPause) and market:
            venue = code.partition('_')[0].lower()
            issues = market.get('markets',{}).get(venue,{}).get('errors',())
            for issue in issues:
                ahead = issue.get('aheadMs')
                if venue in ('bitget','gate') and issue.get('code')=='CLOCK_SKEW_FUTURE' and type(ahead) is int and ahead>0:
                    failure = PreparationFailure(stage,error,code='WORKSPACE_MARKET_CLOCK_SKEW',
                        message=f'{venue.capitalize()} 行情时间比本机快 {ahead/1000:.2f} 秒。请在 Windows「日期和时间」同步时钟，工作台会自动复核。')
                    failure.details.update(venue=venue,marketCode=issue['code'],aheadMs=ahead)
                    return failure
        message = MESSAGES.get(code) or review_messages.get(code)
        failure = PreparationFailure(stage,error,code=code,message=message or '执行服务未通过启动核验。本次原因已记录。')
        if isinstance(error,VenueRequestUnconfirmed):
            failure.details.update({key:error.evidence.get(key) for key in ('venue','method','httpStatus','failure')})
        return failure
    return PreparationFailure(stage,error)


def _markets(resources, stop):
    feed = resources.enter_context(GateFeed())
    return ExecutionMarketReader(feed,stop),feed


def _replacement(store,spec):
    fields = store.load()
    state = replacement_state(store,spec)
    if state=='UNSTARTED' and not fields.get(WINDOWS_GRANT):
        return state
    if state=='DECLINED_EMPTY' or state=='PAUSED_EMPTY' and fields.get(WINDOWS_GRANT):
        return state
    return 'IN_USE'


class WindowsWorkspace:
    def __init__(self, directory, accounts, package, *, record_preparation=None, portfolio=None):
        from experiments.dashboard_v2.live_strategy_driver import LiveStrategyDriver
        self.package = verified_package(package)
        self.private = PrivateState(directory)
        self.anchor = self.private
        self.directory = self.private.directory
        self.accounts = accounts
        self.portfolio = portfolio
        self.record_preparation = record_preparation
        self.stop = Event()
        self.work_stop = Event()
        self.lock = RLock()
        self.switching = False
        self.guard = None
        self.engine = self.observer = self.worker = None
        self.marker = None
        self.prepared = False
        self.failure = None
        self.failure_message = None
        self.driver = LiveStrategyDriver(accounts,self.request,self.authorize,self.installation_state,self.prepare)
        self.dashboard = DashboardLedger(self.directory,private_file=lambda path: private_path(path,self.private.sid))

    @property
    def installation_id(self):
        with self.lock:
            return self.marker['id'] if self.marker and self.prepared else None

    def start(self):
        with self.lock:
            if self.driver.workers:
                return
            if long_io(self.directory).exists():
                try:
                    self._restore()
                except ERRORS as error:
                    self.failure = _reason(error)
            self.driver.start()
        return self

    def _restore(self):
        root = self.anchor.directory
        private_path(root,self.anchor.sid,directory=True)
        self.anchor.file(SELECTION)
        if self.guard is None:
            guard = instance_lock(long_io(root/'workspace-owner.lock'))
            try:
                guard.__enter__()
            except ValueError:
                raise ProductionBlocked('WINDOWS_ACCOUNT_WORKER_BUSY') from None
            self.guard = guard
        selection = self.anchor.load(SELECTION)
        slot = selection['slot']
        require(type(slot) is str and (slot == '.' or re.fullmatch('scope-[0-9a-f]{32}',slot)),
                'WINDOWS_WORKSPACE_SCOPE_INVALID')
        self.private = self.anchor if slot=='.' else PrivateState(root/slot)
        self.directory = self.private.directory
        self.dashboard = DashboardLedger(self.directory,private_file=lambda path: private_path(path,self.private.sid))
        private_path(self.directory,self.private.sid,directory=True)
        record = self.private.load(INSTALL)
        require(type(record) is dict and record['schema']==1 and type(record['id']) is str
                and re.fullmatch('[a-f0-9]{32}',record['id']) and record['id']==selection['id'],
                'WINDOWS_WORKSPACE_SCOPE_INVALID')
        spec = specification(record['strategy'])
        require(self.portfolio is None or self is self.portfolio.primary or root.name==spec['id'],
                'WINDOWS_WORKSPACE_BINDING_CHANGED')
        require(record['scope']==challenge(spec),'WINDOWS_WORKSPACE_BINDING_CHANGED')
        self.private.file(SIGNERS)
        db = self.private.file(DATABASE)
        with closing(DurableNativeStore(db,read_only=True)) as native:
            fields = native.load()
            self.prepared = bool(fields.get('openai:opening') and
                (not record.get('rotates') or fields.get(ROTATION_VERIFIED)==record['id'].encode('ascii')))
        self.marker = record
        require(record['build']==build_identity(self.package) or accepts_previous_build(record['build'],self.package),
                'WINDOWS_WORKSPACE_BUILD_CHANGED')
        self.work_stop = Event()
        self.failure = None
        self.failure_message = None
        self.worker = Thread(target=self._run,name='windows-native-strategy',daemon=True)
        self.worker.start()

    def installation_state(self, spec):
        from experiments.dashboard_v2.workspace_install import _needs_preparation
        with self.lock:
            if self.stop.is_set():
                return _state('INSTALL_INCOMPLETE')
            if self.switching:
                return _state('PREPARING')
            if self.marker is None:
                if self.failure or long_io(self.directory).exists():
                    return _state(self.failure or 'INSTALL_INCOMPLETE')
                return _state('INSTALL_REQUIRED')
            prior = self.marker['strategy']
            if spec and spec['id']==prior['id'] and spec['revision']<prior['revision']:
                return _state('WORKSPACE_BINDING_CHANGED')
            implicit_upgrade = (spec and spec['id']==prior['id'] and spec['revision']==prior['revision']
                                and challenge(spec)!=self.marker['scope'])
            if implicit_upgrade:
                expected = deepcopy(prior)
                expected['hedgePolicy'] = DEPTH_FIRST_HEDGE
                settings = expected['settings']
                if 'hedgeFloorBp' in spec['settings'] and 'hedgeFloorBp' not in settings:
                    settings['hedgeFloorBp'] = hedge_floor_bp()
                    if 'riskLimits' in settings:
                        settings['riskLimits']['maxExposureUsdt'] = settings['maxLegUsdt']
                if expected != spec:
                    return _state('WORKSPACE_BINDING_CHANGED')
            changed_build = (self.marker['build'] != build_identity(self.package)
                             and not accepts_previous_build(self.marker['build'],self.package))
            if spec and (changed_build or implicit_upgrade or _needs_preparation(prior,spec)):
                try:
                    with closing(DurableNativeStore(self.private.file(DATABASE),read_only=True)) as store:
                        state = _replacement(store,spec)
                        if implicit_upgrade and state != 'UNSTARTED':
                            return _state('WORKSPACE_BINDING_CHANGED')
                        if state in ('UNSTARTED','PAUSED_EMPTY','DECLINED_EMPTY'):
                            result = _state('INSTALL_REQUIRED')
                            if state!='UNSTARTED':
                                result['rotation'] = True
                            result['message'] = ('请重新准备尚未开启的服务，核对本次选定的账户、运行版本及额度。'
                                if state=='UNSTARTED' else '原策略已暂停且没有委托。请准备新凭据，核对原账户与账本后重新确认。')
                            if state=='DECLINED_EMPTY':
                                result['message'] = '上次开启因资金上限被拒绝，未产生委托。请准备修改后的总额度，再重新确认开启。'
                            return result
                        if changed_build:
                            return dict(code='WINDOWS_WORKSPACE_BUILD_CHANGED',
                                        message='当前版本无法核实原安装的执行授权。请用原先已核验的工作台查看原委托并处置。原账本与授权已保留。')
                        group = ProductionJournal(store).active()
                        if group:
                            return dict(_state('WORKSPACE_EXISTING_GROUP'),actionHref='#group/'+group_alias(group['group']))
                        return _state('WORKSPACE_ROTATION_BLOCKED')
                except ERRORS:
                    return _state('INSTALL_INCOMPLETE')
            if changed_build:
                return _state('WINDOWS_WORKSPACE_BUILD_CHANGED')
            if spec and spec['id']!=prior['id']:
                return _state('WORKSPACE_BINDING_CHANGED')
            if not self.prepared or self.engine is None or not self.engine.startup_complete:
                if self.failure_message and self.worker and not self.worker.is_alive():
                    return dict(code='WORKSPACE_START_RETRY',message=self.failure_message)
                return (dict(code=self.failure,message=self.failure_message) if self.failure_message and self.failure
                        else _state(self.failure or 'PREPARING'))
            if self.engine.authority.upgraded:
                from .production_controls import read_control
                fields = self.engine.store.load()
                binding = read_control(fields,BINDING) or {}
                if binding.get('phase')=='ACTIVE' and self.engine.authority.owner_grant is None:
                    result = _state('WORKSPACE_ORIGINAL_APPROVAL_UNVERIFIED')
                    group = self.engine.journal.active(fields=fields)
                    if group:
                        result['actionHref'] = '#group/'+group_alias(group['group'])
                    return result
            return {'code':'INSTALLED'}

    def prepare(self, raw):
        spec = specification(raw)
        with self.lock:
            self.package.assert_execution_process()
            self.package.assert_current()
            state = self.installation_state(spec)
            if state['code']=='WORKSPACE_START_RETRY':
                try:
                    self._restore()
                except ERRORS as error:
                    raise _preparation_failure('startup',error) from error
                return dict(status='PREPARING',**_state('PREPARING'))
            if state['code'] != 'INSTALL_REQUIRED':
                return dict(state,status='READY' if state['code']=='INSTALLED' else
                            'PREPARING' if state['code']=='PREPARING' else 'BLOCKED')
            replacing = self.marker is not None
            self.switching = True
            previous = self.worker
            if replacing:
                self.work_stop.set()
        try:
            replacement = 'UNSTARTED'
            if replacing:
                if previous:
                    previous.join(12)
                require(not previous or not previous.is_alive(),'WINDOWS_ACCOUNT_WORKER_BUSY')
                with closing(DurableNativeStore(self.private.file(DATABASE),read_only=True)) as store:
                    replacement = _replacement(store,spec)
                    require(replacement in ('UNSTARTED','PAUSED_EMPTY','DECLINED_EMPTY'),'WORKSPACE_WORKER_BUSY')
            if replacement=='UNSTARTED':
                limits_for(spec)
            root = self.anchor.directory
            target = root/('scope-'+token_hex(16)) if replacing else root
            try:
                self.accounts.handoff_live_legs(spec['legs'],challenge=challenge(spec),
                    install=lambda keys,uids:self._prepare_slot(spec,keys,uids,target,replacement))
            except (OSError, sqlite3.Error, Problem) as error:
                raise _preparation_failure('accounts',error) from error
            with self.lock:
                require(not self.stop.is_set(),'WORKSPACE_WORKER_UNAVAILABLE')
                try:
                    self._restore()
                except ERRORS as error:
                    raise _preparation_failure('startup',error) from error
            return dict(status='PREPARING',**_state('PREPARING'))
        except ProductionBlocked as error:
            if not hasattr(error,'preparation_failure'):
                error.preparation_failure = _preparation_failure('prepare',error)
            raise
        finally:
            with self.lock:
                self.switching = False
                if replacing and not self.stop.is_set() and (not self.worker or not self.worker.is_alive()):
                    try:
                        self._restore()
                    except ERRORS as error:
                        self.failure = _reason(error)

    def _prepare_slot(self, spec, credentials, accounts, target, replacement):
        # Publish one complete installation atomically. An existing directory (even an incomplete one)
        # never becomes a fresh ledger after a failed restore, missing file, or concurrent first prepare.
        from .production_local import credential_message
        require(credential_message(credentials) and set(accounts)=={'gate','bitget'} and
                all(type(v) is str and re.fullmatch('[0-9]{1,32}',v) for v in accounts.values()),
                'WINDOWS_WORKSPACE_SIGNERS_UNVERIFIED')
        staged = target.parent / ('.native-prepare-'+token_hex(16))
        stage = 'workspace'
        owns_stage = False
        try:
            state = PrivateState(staged,binding_directory=target)
            state.directory_ready()
            owns_stage = True
            stage = 'signers'
            installation, scope = token_hex(16), challenge(spec)
            state.save(SIGNERS,dict(install=installation,scope=scope,credentials=credentials,accounts=accounts))
            marker = dict(schema=1,build=build_identity(self.package),id=installation,scope=scope,strategy=spec)
            if replacement in ('PAUSED_EMPTY','DECLINED_EMPTY'):
                stage = 'ledger'
                with closing(DurableNativeStore(self.private.file(DATABASE),read_only=True)) as old:
                    require(_replacement(old,spec)==replacement,'WORKSPACE_ROTATION_BLOCKED')
                    seed = json.loads(old.load()['openai:opening'])['opening']
                    require({v:r['account_id'] for v,r in seed.items()}==accounts,'WORKSPACE_SIGNER_MISMATCH')
                    # The confirmed revision may use the limits of its original installation.
                    prior = self.private.load(INSTALL)
                    require(prior==self.marker,'WINDOWS_WORKSPACE_BINDING_CHANGED')
                    previous_limits = limits_for(specification(prior['strategy']),prior.get('sealedRiskLimits') if prior.get('rotates') else None)
                    marker['sealedRiskLimits'] = {key:previous_limits[key] for key in RISK_LIMITS}
                    limits_for(spec,marker['sealedRiskLimits'])
                    old.backup(staged/DATABASE)
                marker['rotates'] = self.marker['id']
            stage = 'signers'
            state.save(INSTALL,marker)
            selection = dict(id=installation,slot='.' if target==self.anchor.directory else target.name)
            if target==self.anchor.directory:
                state.save(SELECTION,selection)
            stage = 'ledger'
            with closing(DurableNativeStore(staged / DATABASE,initialize=replacement=='UNSTARTED')) as store:
                if replacement!='UNSTARTED':
                    with store.transaction():
                        controls = (STRATEGY_SETTINGS, STRATEGY_TEST, BUDGET_EPOCH) if replacement=='DECLINED_EMPTY' else (
                            BINDING, COMMAND, STRATEGY_SETTINGS, STRATEGY_TEST)
                        for control in controls:
                            store.add(control,b'null')
                        if replacement=='DECLINED_EMPTY':
                            bounds = ApprovedLimits.parse(limits_for(spec,marker['sealedRiskLimits']))
                            ProductionJournal(store).bind_budget_epoch(bounds)
                        store.add(WINDOWS_GRANT,b'')
                        action = 'workspace_capital_reprepared' if replacement=='DECLINED_EMPTY' else 'workspace_credentials_rotated'
                        store.audit(action,dict(prior=marker['rotates'],installation=installation))
                else:
                    require(not store.intentions() and not store.load_accounts() and not store.load(), 'WORKSPACE_EMPTY_STORE_REQUIRED')
            stage = 'publish'
            os.rename(long_io(staged),long_io(target))
            owns_stage = False
            if target!=self.anchor.directory:
                self.anchor.save(SELECTION,selection,replace=True)
        except BaseException as error:
            failure = _preparation_failure(stage,error) if isinstance(error,ERRORS) else None
            if owns_stage:
                try:
                    for name in (SELECTION,INSTALL,SIGNERS,DATABASE,DATABASE+'-wal',DATABASE+'-shm',
                                 DATABASE+'-journal',DATABASE+'.writer.lock',DATABASE+'.alerts.jsonl'):
                        long_io(staged/name).unlink(missing_ok=True)
                    long_io(staged).rmdir()
                except OSError as cleanup:
                    if failure:
                        failure.details['cleanupErrno'] = cleanup.errno
            if isinstance(error,ProductionBlocked):
                error.preparation_failure = failure
                raise
            if failure:
                raise failure from error
            raise

    def _worker_failure(self, error, stage, engine):
        with self.lock:
            failure = _preparation_failure(stage,error,market=engine.workspace_market if engine else None)
            preparing = not self.prepared or engine is None or not engine.startup_complete
            code = failure.result['code'] if preparing else _reason(error)
            record = preparing and code != self.failure and self.marker and not self.stop.is_set()
            self.failure = code
            self.failure_message = failure.result['message'] if preparing else None
            spec = self.marker['strategy'] if record else None
        if spec and self.record_preparation:
            self.record_preparation(spec,failure.result,failure.details)
        return code

    def _withdraw_engine(self):
        # Wait for active workspace requests before the worker releases the engine and its ledger.
        with self.lock:
            self.engine = self.observer = None

    def _run(self):
        stopped = self.work_stop
        stage = 'ledger'
        reported_ready = False
        engine = None
        try:
            with ExitStack() as resources:
                resources.enter_context(instance_lock(long_io(self.directory/'execution.lock')))
                db = self.private.file(DATABASE)
                store = resources.enter_context(closing(DurableNativeStore(db)))
                stage = 'accounts'
                authority = WindowsProductionAuthority(self.private,self.package,stopped,self.accounts)
                resources.callback(authority.close)
                while not stopped.is_set():
                    self.accounts.refresh_live_legs(self.marker['strategy']['legs'])
                    try:
                        bridges = authority.connect()
                        break
                    except ProductionBlocked as error:
                        retry_after = {'WORKSPACE_PERMISSION_UNVERIFIED':15, 'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED':15,
                                       'WORKSPACE_LEASE_EXPIRED':2}.get(str(error))
                        if retry_after is None:
                            raise
                        self._worker_failure(error,stage,engine)
                        stopped.wait(retry_after)
                else:
                    return
                for venue, uid in sorted(authority.grant['accounts'].items()):
                    writer = self.portfolio.writer if self.portfolio else account_writer
                    resources.enter_context(writer(venue,uid))
                stage = 'startup'
                market,feed = _markets(resources,stopped)
                funnel = OpportunityFunnel(self.directory,self.package.revision,private_file=self.dashboard.private_file)
                engine = ProductionExecution(store,bridges,market.read_fresh,authority=authority,
                                             account_read_wait=stopped.wait,funnel=funnel)
                if self.portfolio:
                    from .portfolio_accounts import PeerAccounts
                    engine.portfolio = PeerAccounts(engine.ids, lambda: self.portfolio.peer_ledgers(self))
                root = self.portfolio.directory if self.portfolio else self.anchor.directory
                engine.pair_reservation_path = root / 'pair-reservations.sqlite3'
                resources.callback(engine.close)
                import nautilus_trader
                observer = Observer(self.package.revision,nautilus_trader.__version__,None,mode='protected-managed')
                with self.lock:
                    resources.callback(self._withdraw_engine)
                    self.engine,self.observer = engine,observer
                last_refresh = monotonic()
                last_equity = 0
                check_rotation = self.marker.get('rotates') and not self.prepared
                while not stopped.is_set():
                    started = monotonic()
                    try:
                        if not engine.startup_complete:
                            try:
                                engine.startup()
                            except ProductionBlocked as error:
                                if str(error) != ACCOUNT_LEDGER_HALT or check_rotation:
                                    raise
                                engine.freeze(ACCOUNT_LEDGER_HALT)
                                engine.startup_complete = True
                        if check_rotation:
                            engine._reconcile_idle()
                            engine._verify_gate()
                            require(not engine.journal.halt_reason() and engine.exposure==0,'WORKSPACE_ROTATION_BLOCKED')
                            store.add(ROTATION_VERIFIED,self.marker['id'].encode('ascii'))
                            check_rotation = False
                        with self.lock:
                            self.prepared,self.failure,self.failure_message = True,None,None
                        if self.record_preparation and not reported_ready:
                            self.record_preparation(self.marker['strategy'],dict(status='READY',code='INSTALLED',
                                                    message='本机执行服务已准备好。'),{'stage':'startup'})
                            reported_ready = True
                        snapshot = market.sample()
                        engine.tick(snapshot)
                        observer.observe(snapshot,execution=engine.projection(snapshot),
                                         strategy_choices=engine.observed_opportunities(snapshot))
                        if started-last_equity>=60:
                            last_equity = started
                            try:
                                self.dashboard.sample_equity(observer.status())
                            except ERRORS:
                                pass
                        _wait_for_market(stopped,feed,POLL_SECONDS,started,observer.status())
                    except ERRORS as error:
                        code = self._worker_failure(error,stage,engine)
                        # The original engine retains the source order, journals and risk constraints.
                        # Never retry a write here; its normal tick decides whether an original can be reconciled.
                        if engine.startup_complete and not stopped.is_set():
                            engine.tick({'execution_fresh':False,'execution_samples':[{'execution_blockers':[code]}]})
                        projection = engine.projection()
                        projection.update(liveEnabled=False,writeEnabled=False,orderChannel='DISABLED')
                        observer.update(state='MARKET_FROZEN',reason=code,execution=projection)
                        stopped.wait(2)
                    if started-last_refresh>=15:
                        last_refresh = started
                        if self.driver.selected is None:
                            self.accounts.refresh_live_legs(self.marker['strategy']['legs'])
        except ERRORS as error:
            self._worker_failure(error,stage,engine)
        finally:
            with self.lock:
                if self.stop.is_set() and self.guard:
                    self.guard.__exit__(None,None,None)
                    self.guard = None

    def request(self, row):
        with self.lock:
            engine = self.engine
            if not engine or self.stop.is_set() or self.switching:
                if row=={'action':'workspace-current'}:
                    return 200,{'status':'CURRENT','spec':None,'id':None,'ownerReview':None}
                raise OSError('WORKSPACE_WORKER_UNAVAILABLE')
            return engine.operator.workspace.request(row)

    def authorize(self, review, identifier):
        with self.lock:
            try:
                require(self.engine and not self.stop.is_set() and not self.switching,'WORKSPACE_WORKER_UNAVAILABLE')
                return self.engine.authority.authorize(review,identifier)
            except ERRORS as error:
                return {'status':'BLOCKED','reason':_reason(error)}

    def operator(self, row):
        if not validate_action(row):
            return 400,{'status':'BLOCKED','reason':'INVALID_REQUEST'}
        with self.lock:
            if self.engine is None or self.stop.is_set() or self.switching:
                return 503,{'status':'BLOCKED','reason':'WORKSPACE_WORKER_UNAVAILABLE'}
            if row['action'] not in GROUP_ACTIONS | {'pause','accept-balance'}:
                bound = self.engine.operator.workspace.current(self.engine.store.load())
                if (row['action']!='continue' or not bound or bound['phase']!='ACTIVE'
                        or row.get('strategyVersion')!=bound['decision'] or 'previousJob' not in row):
                    return 409,{'status':'BLOCKED','reason':'WORKSPACE_BOUND_SETTINGS_REQUIRED'}
            return self.engine.operator.request(row)

    def receipt(self, identifier):
        require(type(identifier) is str and re.fullmatch('[a-f0-9]{32}',identifier),'INVALID_REQUEST')
        with self.lock:
            if self.engine is None or self.stop.is_set():
                raise OSError('WORKSPACE_WORKER_UNAVAILABLE')
            result = self.engine.operator.receipt(identifier)
            return dict(id=identifier,state='RECORDED' if result else 'NOT_FOUND',receipt=result)

    def status(self):
        with self.lock:
            if self.observer is not None:
                return deepcopy(self.observer.status())
            reason = self.failure or ('PREPARING' if self.marker else 'INSTALL_REQUIRED')
            return dict(schema=1,source='M4_SIGNED_SPOT_RUNTIME',sourceRevision=self.package.revision,
                        mode='PROTECTED_READ_ONLY',state='STOPPED' if self.stop.is_set() or not self.marker else 'STARTING',
                        executionState='UNAVAILABLE',executionReason=reason,liveEnabled=False,writeEnabled=False,
                        orderChannel='DISABLED',orders=None,accounts=None,exposureUsdt=None,unfinishedPair=None,
                        lastSampleAtMs=time_ns()//1_000_000)

    def ledger(self):
        if not self.installation_id:
            return dict(schema=1,source='M4_PROTECTED_NATIVE_DASHBOARD',sourceRevision=self.package.revision,
                        ledgerScope='CURRENT_WORKSPACE',production=None,acceptance=None,reservedUsdt=None,equity=[])
        return self.dashboard.snapshot(self.status())

    def original_read(self, group, revision, request=None):
        from experiments.dashboard_v2.m4_original_reads import active_read_group
        from experiments.dashboard_v2.m4_original_read_worker import bind_group,inspect_venues
        if request is not None and (type(request) is not str or not re.fullmatch('[a-f0-9]{32}',request)):
            return dict(status='UNAVAILABLE',reason='GROUP_CHANGED')
        with self.lock:
            engine = self.engine
            if not engine or self.stop.is_set() or active_read_group(self.status())!=(group,revision):
                return dict(status='UNAVAILABLE',reason='GROUP_CHANGED')
            try:
                with closing(DurableNativeStore(self.private.file(DATABASE),read_only=True)) as store:
                    bound = bind_group(store,group,engine.ids)
            except ERRORS as error:
                reason = 'GROUP_CHANGED' if str(error)=='GROUP_CHANGED' else 'NATIVE_LEDGER_REQUIRED'
                return dict(status='UNAVAILABLE',reason=reason)
            bridges, principals = engine.bridges,dict(engine.ids)
        venues = inspect_venues(bridges,principals,bound)
        if active_read_group(self.status()) != (group,revision):
            return dict(status='UNAVAILABLE',reason='GROUP_CHANGED')
        return dict(status='OBSERVED',group=group,sourceRevision=revision,venues=venues)

    def close(self):
        self.stop.set()
        self.work_stop.set()
        self.driver.close()
        if self.worker is not None:
            self.worker.join(12)
        with self.lock:
            if self.guard and not (self.worker and self.worker.is_alive()):
                self.guard.__exit__(None,None,None)
                self.guard = None
