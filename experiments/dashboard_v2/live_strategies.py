"""Persist first-run live strategy drafts and reconcile each owner decision with the local worker."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import logging
import re
import sqlite3
from threading import Event, RLock, Thread
from time import monotonic
from uuid import uuid4
from lib.preparation import PreparationFailure

from monitoring.contracts import Problem, dump, fields, integer, load, now_ms
from monitoring.storage import Database

from .access import CONFIRM_SECONDS
from .custom_live_strategy import CUSTOM_ID, CUSTOM_TEMPLATE, check_sources
from . import live_strategy_close, live_strategy_controls
from .strategy_progress import describe_execution, present_progress
from .live_strategy_checks import (UNAVAILABLE, assessment, catalog_accounts, current_binding, digest,
                                   driver_for, execution_for, installation_blocker)
from .live_strategy_spec import (STRATEGY_ID, TEMPLATE, bounded_hedge_rules, credential_replacement,
                                 draft_source, draft_spec, editable_settings, request_id)


SCHEMA = """
CREATE TABLE IF NOT EXISTS live_strategies (
    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, spec TEXT NOT NULL, status TEXT NOT NULL,
    created INTEGER NOT NULL, updated INTEGER NOT NULL, review_id TEXT, review_ends INTEGER,
    fingerprint TEXT, native_scope TEXT, command_id TEXT, receipt TEXT
);
CREATE TABLE IF NOT EXISTS draft_requests (
    actor TEXT NOT NULL, request_id TEXT NOT NULL, digest TEXT NOT NULL, strategy_id TEXT NOT NULL,
    PRIMARY KEY(actor,request_id)
);
CREATE TABLE IF NOT EXISTS prepared_scopes (scope TEXT PRIMARY KEY, spec TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS strategy_archives (strategy_id TEXT PRIMARY KEY, archived_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS strategy_preparation_events (
    seq INTEGER PRIMARY KEY, strategy_id TEXT NOT NULL, revision INTEGER NOT NULL, at INTEGER NOT NULL,
    status TEXT NOT NULL, code TEXT, message TEXT, details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS strategy_preparation_scope ON strategy_preparation_events(strategy_id,revision,seq);
"""


def _use_saved_accounts(server, legs):
    missing = [leg for leg in legs if not leg['credentialId']]
    if server is None or not missing:
        return
    accounts, _ = catalog_accounts(server, missing)
    for leg in missing:
        matches = [a for a in accounts if a['venue'] == leg['venue'] and a['state'] == 'ACTIVE'
                   and (not leg['accountId'] or a['accountId'] == leg['accountId'])]
        if len(matches) > 1:
            market = dict(product=leg['product'], symbol=leg['symbol'])
            matches = [a for a in matches if market in a['applicableMarkets']]
        if len(matches) == 1:
            leg.update({k:matches[0][k] for k in ('accountId','credentialId','generation')})


def _public(row, server=None):
    spec = load(row['spec'])
    if row['status'] == 'DRAFT' and not spec.get('source') and ('archived_at' not in row.keys() or row['archived_at'] is None):
        _use_saved_accounts(server, spec['legs'])
    if row['status'] == 'DRAFT' and spec.get('templateId') == TEMPLATE['id'] and not spec.get('source'):
        spec['hedgePolicy'] = TEMPLATE['entryPolicy']['hedge']['policy']
        spec['settings'] = editable_settings(spec['settings'])
    return dict(spec, id=row['id'], revision=row['revision'], status=row['status'])


def _scope(strategy_id, revision, review):
    return f'live-strategy/{strategy_id}/{revision}/{review}'


def _receipt(value, row):
    if (type(value) is not dict or value.get('status') not in ('ACTIVE', 'PENDING', 'BLOCKED')
            or value.get('id') != row['command_id']):
        raise ValueError('实盘执行服务未返回可核对的回执。')
    result = {k: value[k] for k in ('id', 'status')}
    if result['status']=='ACTIVE':
        if (value.get('strategyId')!=row['id'] or type(value.get('strategyRevision')) is not int
                or value['strategyRevision']!=row['revision']):
            raise ValueError('开启回执与当前策略版本不符。')
        result.update(strategyId=row['id'],strategyRevision=row['revision'])
    for key in ('message', 'code'):
        if isinstance(value.get(key), str):
            result[key] = value[key][:240]
    if type(value.get('atMs')) is int:
        result['atMs'] = value['atMs']
    return result


class LiveStrategies:
    def __init__(self, directory, *, clock=now_ms):
        self.db = Database(Path(directory) / 'live-strategies.sqlite3',
                           schema=SCHEMA+live_strategy_close.SCHEMA+live_strategy_controls.SCHEMA)
        self.clock = clock
        self.lock = RLock()
        self.wakeup = Event()

    def _row(self, strategy_id, db=None):
        if type(strategy_id) is not str or not STRATEGY_ID.fullmatch(strategy_id):
            raise Problem('找不到这个实盘策略。', 404)
        if db is None:
            with self.db.connect() as conn:
                return self._row(strategy_id, conn)
        row = db.execute('''SELECT s.*, a.archived_at FROM live_strategies s
                            LEFT JOIN strategy_archives a ON a.strategy_id=s.id WHERE s.id=?''', (strategy_id,)).fetchone()
        if row is None:
            raise Problem('找不到这个实盘策略。', 404)
        return row

    def catalog(self, server):
        templates = [TEMPLATE, CUSTOM_TEMPLATE]
        accounts, message = catalog_accounts(server, [leg for template in templates for leg in template['legs']])
        with self.db.connect() as db:
            rows = db.execute('''SELECT s.id,s.revision,s.spec,s.status,a.archived_at FROM live_strategies s
                LEFT JOIN strategy_archives a ON a.strategy_id=s.id ORDER BY s.updated DESC,s.id''').fetchall()
        sample = current_binding(server) if any(row['status']=='ACTIVE' for row in rows) else None
        now = self.clock()
        items, archived = [], []
        for row in rows:
            item = _public(row)
            item['execution'] = self._observed_execution(server,item,sample,now) if row['status']=='ACTIVE' else None
            item.update(archivedAt=row['archived_at'],tradesHref='#trades/'+row['id'])
            (archived if row['archived_at'] is not None else items).append(item)
        return dict(templates=templates, accounts=accounts, strategies=items, archivedStrategies=archived, accountsMessage=message,
                    installationBlocker=installation_blocker(getattr(server, 'live_strategy_driver', None)))

    def save(self, server, body, actor, strategy_id=None):
        fields(body, ('requestId', 'name', 'templateId') + (('revision',) if strategy_id else ()), ('legs', 'settings', 'source','origin'))
        return self.detail(server, self._save(body, actor, strategy_id, server=server))

    def active_executions(self, server):
        with self.db.connect() as db:
            rows = db.execute("""SELECT s.id,s.revision,s.status,s.spec FROM live_strategies s
                LEFT JOIN strategy_archives a ON a.strategy_id=s.id
                WHERE s.status='ACTIVE' AND a.archived_at IS NULL ORDER BY s.id""").fetchall()
        binding = current_binding(server) if rows else None
        observations = []
        for row in rows:
            spec = _public(row)
            execution = self._observed_execution(server,spec,binding,self.clock())
            observations.append((spec['id'],spec['revision'],spec['name'],execution))
        return observations

    def save_receipt(self, actor, key):
        with self.db.connect() as db:
            saved = db.execute('SELECT strategy_id FROM draft_requests WHERE actor=? AND request_id=?',
                               (actor, request_id(key))).fetchone()
        return dict(state='SAVED', strategyId=saved['strategy_id']) if saved else dict(state='NOT_RECORDED')

    def _save(self, body, actor, strategy_id, *, server=None):
        spec = draft_spec(body)
        if 'source' in body:
            spec['source'] = draft_source(body['source'])
        key = request_id(body['requestId'])
        rev = integer(body['revision'], 1) if strategy_id else None
        signature = digest([strategy_id, rev, spec])
        now = self.clock()
        with self.lock, self.db.connect(write=True) as db:
            old = db.execute('SELECT * FROM draft_requests WHERE actor=? AND request_id=?', (actor, key)).fetchone()
            if old:
                if old['digest'] != signature:
                    raise Problem('该保存请求已用于其他内容，请重新保存。', 409)
                return old['strategy_id']
            row = self._row(strategy_id, db) if strategy_id else None
            prior = load(row['spec']) if row is not None else {}
            if row is not None:
                if row['status'] != 'DRAFT' or row['revision'] != rev or row['archived_at'] is not None:
                    raise Problem('策略状态或版本已变化，请打开当前版本。', 409)
                if spec['templateId'] != prior['templateId']:
                    raise Problem('已保存策略的模板不能更改。',409)
                source = prior.get('source')
                if 'source' in body and spec['source'] != source:
                    raise Problem('草稿所沿用的开启记录不能变更。', 409)
                if source:
                    spec['source'] = source
            if spec['templateId'] == CUSTOM_ID:
                if 'source' in spec:
                    raise Problem('该策略请在新草稿上选择凭据和执行规则。',409)
                check_sources(server,spec,prior)
                _use_saved_accounts(server,spec['legs'])
            elif 'source' in spec:
                source = spec['source']
                previous = self._row(source['id'], db)
                if previous['status'] != 'ACTIVE' or previous['revision'] != source['revision']:
                    raise Problem('原策略须有这一版本的本人开启回执。', 409)
                original = load(previous['spec'])
                # A credential rotation always retains the already-authorized limits and floor.
                previous_settings = original['settings']
                limits = spec['settings']['riskLimits']
                if not limits.get('maxExposureUsdt'):
                    limits['maxExposureUsdt'] = previous_settings.get('riskLimits', {}).get('maxExposureUsdt', '')
                if 'hedgeFloorBp' not in spec['settings'] and 'hedgeFloorBp' in previous_settings:
                    spec['settings']['hedgeFloorBp'] = previous_settings['hedgeFloorBp']
                if 'hedgeFloorBp' not in previous_settings and 'hedgePolicy' in original:
                    if spec['settings'].get('hedgeFloorBp') == bounded_hedge_rules()['floorBp']:
                        spec['settings'].pop('hedgeFloorBp')
                credential_replacement(original, spec)
                if 'hedgePolicy' in original:
                    spec['hedgePolicy'] = original['hedgePolicy']
            else:
                spec['settings'] = editable_settings(spec['settings'], prior.get('settings'))
                specified_venues = {leg['venue'] for leg in body.get('legs', [])}
                previous_legs = {leg['venue']:leg for leg in prior.get('legs', [])}
                for leg in spec['legs']:
                    if leg['venue'] not in specified_venues and leg['venue'] in previous_legs:
                        leg.update({k:previous_legs[leg['venue']][k] for k in ('accountId','credentialId','generation')})
                _use_saved_accounts(server, spec['legs'])
            if row is not None:
                if prior != spec:
                    db.execute("""UPDATE live_strategies SET spec=?,revision=revision+1,updated=?,review_id=NULL,
                        review_ends=NULL,fingerprint=NULL,native_scope=NULL,command_id=NULL,receipt=NULL WHERE id=?""",
                               (dump(spec), now, strategy_id))
            else:
                strategy_id = 'ls-' + uuid4().hex
                db.execute("""INSERT INTO live_strategies(id,revision,spec,status,created,updated)
                              VALUES (?,1,?,'DRAFT',?,?)""", (strategy_id, dump(spec), now, now))
            db.execute('INSERT INTO draft_requests VALUES (?,?,?,?)', (actor, key, signature, strategy_id))
        return strategy_id

    def _assessment(self, server, spec, now):
        source = spec.get('source')
        unchanged = bool(source and not credential_replacement(load(self._row(source['id'])['spec']), spec))
        return assessment(server, spec, now, needs_new_credential=unchanged)

    def _view(self, server, row, checked=None, strategy=None):
        if strategy is None:
            strategy = _public(row, server)
        if checked is None:
            checked, _ = self._assessment(server, strategy, self.clock())
        if row['status'] == 'ACTIVE':
            strategy['execution'] = self._execution(server, strategy)
        policy = {} if strategy['templateId'] == CUSTOM_ID else TEMPLATE['entryPolicy']
        if strategy.get('hedgePolicy'):
            policy = dict(policy, hedge=bounded_hedge_rules(strategy['settings']))
        else:
            policy = {k:v for k,v in policy.items() if k!='hedge'}
        strategy.update(archivedAt=row['archived_at'],tradesHref='#trades/'+row['id'])
        editable = row['status']=='DRAFT' and row['archived_at'] is None
        result = dict(checked, strategy=strategy, entryPolicy=policy,
                    canReview=editable and checked['canReview'],
                    canViewConfirmation=editable and checked['canViewConfirmation'],
                    receipt=load(row['receipt']) if row['receipt'] else None)
        if row['status']=='ACTIVE':
            result['close']=live_strategy_close.detail(self,server,strategy)
            result['balanceAvailable']=(callable(getattr(getattr(server,'live_strategy_driver',None),'strategy_balance',None)) or
                    bool(strategy['execution'].get('lifecycleSupported') and callable(getattr(getattr(server,'paired_strategy_driver',None),'strategy_balance',None))))
            result['control']=live_strategy_controls.latest(self,strategy)
            result['controlAvailable']=callable(getattr(getattr(server,'paired_strategy_driver',None),'control',None))
            driver=getattr(server,'paired_strategy_driver',None)
            result['startWithRemainderAvailable']=all(callable(getattr(driver,name,None))
                for name in ('control','strategy_balance','execution_for','lookup_control'))
        if row['status'] == 'DRAFT' and not result['canReview']:
            with self.db.connect() as db:
                previous = db.execute('''SELECT status,code,message FROM strategy_preparation_events
                    WHERE strategy_id=? AND revision=? ORDER BY seq DESC LIMIT 1''', (row['id'],row['revision'])).fetchone()
            execution = next((c for c in checked['checks'] if c['id']=='execution'), {})
            if previous and previous['status']=='BLOCKED' and (execution.get('action')=='prepare'
                    or execution.get('code') in ('PREPARING','INSTALL_INCOMPLETE',previous['code'])):
                result['preparation'] = dict(previous)
        return result

    def detail(self, server, strategy_id):
        return self._view(server, self._row(strategy_id))

    def close_review(self,server,strategy_id,body,identity):
        return live_strategy_close.review(self,server,_public(self._row(strategy_id)),body,identity)

    def balance(self,server,strategy_id,body=None,*,submit=False):
        row = self._row(strategy_id)
        strategy = _public(row)
        driver = getattr(getattr(server,'live_strategy_driver',None),'strategy_balance',None)
        if driver is None:
            driver=getattr(getattr(server,'paired_strategy_driver',None),'strategy_balance',None)
        if not driver or strategy['status'] != 'ACTIVE' or row['archived_at'] is not None:
            raise Problem('当前策略未连接可处理余额差异的执行服务。',409)
        try:
            if not submit:
                return driver(strategy)
            if (not isinstance(body,dict) or body.get('action') not in ('inspect-balance','dismiss-balance','record-external-balance','retain-exposure','finish-hedge')
                    or type(body.get('revision')) is not int or body['revision'] != strategy['revision']
                    or set(body) != ({'action','id','revision'} if body['action']=='inspect-balance' else {'action','id','revision','review'})):
                raise Problem('对账请求或策略版本已变，请重新打开差异。',409)
            status,result = driver(strategy,dict(body,strategy=strategy_id))
            if status not in (200,202):
                reasons={'PAIRED_ROUND_ALREADY_ENDED':'本轮已结束。下次开始时将读取两所的期初余额。',
                         'PRODUCTION_BALANCE_REVIEW_CHANGED':'余额差额已变化，请查看更新后的金额再决定。',
                         'ACTION_IN_PROGRESS':'上一项操作正在执行，请等待它的回执。',
                         'PRODUCTION_NATIVE_ORDER_REMAINS':'本组仍有挂单或在途交易，暂时无法确认余额。',
                         'PRODUCTION_MANUAL_BALANCE_REVIEW_UNAVAILABLE':'执行服务当前未处于可处理这笔余额差异的暂停状态。'}
                raise Problem(reasons.get(result.get('reason') or result.get('code'),'执行服务未受理本次对账，请重新读取策略状态。'),409)
            return result
        except UNAVAILABLE as error:
            raise Problem('无法读取这份策略的本机账本，请核对执行服务连接后重试。',409) from error

    def equity(self,server,strategy_id):
        strategy = _public(self._row(strategy_id))
        reader = getattr(getattr(server,'live_strategy_driver',None),'workspace_observation',None)
        curve = None
        if reader and strategy['status']=='ACTIVE':
            try:
                observed = reader(strategy)
                ledger = observed.get('ledger') if isinstance(observed,dict) else None
                curve = ledger.get('strategyEquity') if isinstance(ledger,dict) else None
            except (ValueError,Problem,*UNAVAILABLE):
                pass
        if not isinstance(curve,dict) or (curve.get('id'),curve.get('revision'))!=(strategy_id,strategy['revision']):
            curve = None
        return dict(id=strategy_id,revision=strategy['revision'],curve=curve)

    def close_confirm(self,server,strategy_id,body,handler,identity):
        return live_strategy_close.confirm(self,server,_public(self._row(strategy_id)),body,handler,identity)

    def control(self,server,strategy_id,body):
        row=self._row(strategy_id)
        if row['archived_at'] is not None:
            raise Problem('这份策略已经归档。',409)
        return live_strategy_controls.submit(self,server,_public(row),body)

    def _execution(self, server, strategy):
        sample = current_binding(server)
        return self._observed_execution(server,strategy,sample,self.clock())

    def _observed_execution(self,server, strategy, sample, now):
        return describe_execution(self._read_execution(server,strategy,sample,now))

    def _read_execution(self,server, strategy, sample, now):
        prior = execution_for(sample,strategy,now)
        observe = getattr(getattr(server,'paired_strategy_driver',None),'execution_for',None)
        if not observe:
            return prior
        try:
            observed = observe(strategy)
            now = self.clock()
        except (Problem,*UNAVAILABLE):
            observed = None
        if (not isinstance(observed,dict) or observed.get('strategyId')!=strategy['id']
                or type(observed.get('strategyRevision')) is not int or observed['strategyRevision']!=strategy['revision']
                or type(observed.get('observedAtMs')) is not int or type(observed.get('validUntilMs')) is not int
                or not 0<observed['observedAtMs']<=now<observed['validUntilMs']):
            return dict(state='UNKNOWN') if strategy['templateId']==CUSTOM_ID else prior
        observed = dict(observed)
        scoped = observed.get('progress') or {}
        original = prior.get('progress') or {}
        group = (scoped.get('group') or {}).get('group')
        same_group = (original.get('group') or {}).get('group') == group
        owner_group = group and same_group and scoped.get('stage')==original.get('stage')=='NEEDS_OWNER'
        # The bound primary has richer original-order receipts. Per-strategy control and halt
        # decisions take precedence, and a different strategy/group never supplies quantities.
        if (strategy['templateId']!=CUSTOM_ID and original and
                observed['state'] not in ('STOPPED','PAUSED','OWNER_PAUSED','UNKNOWN') and
                (owner_group or scoped.get('stage') not in ('NEEDS_OWNER','WAITING_CONNECTION','WAITING_FUNDS','UNKNOWN')) and
                not observed.get('canCheckResume') and not observed.get('lifecycle') and
                (not scoped or same_group)):
            scoped = original
            observed.update(state=prior['state'],observedAtMs=prior['observedAtMs'],
                            openingChannel=prior['openingChannel'],openingReason=prior['openingReason'],
                            runnerObservedAtMs=prior['runnerObservedAtMs'],
                            validUntilMs=min(prior['validUntilMs'],observed['validUntilMs']))
        if scoped and (scoped.get('strategyId'),scoped.get('strategyRevision')) == (strategy['id'],strategy['revision']):
            intent = observed.get('runIntent') or scoped.get('intent','UNKNOWN')
            observed['progress'] = present_progress(scoped,intent)
        else:
            observed.pop('progress',None)
        if observed.get('canArchive') and observed['state'] not in ('STOPPED','COMPLETED'):
            observed['canArchive'] = False
        return observed

    def archive(self,server,strategy_id,body):
        fields(body,('revision',))
        revision = integer(body['revision'],1)
        with self.lock, self.db.connect(write=True) as db:
            row = self._row(strategy_id,db)
            if row['revision'] != revision:
                raise Problem('策略版本已变化，请刷新状态。',409)
            if row['archived_at'] is None:
                strategy = _public(row)
                observed = self._execution(server,strategy) if row['status']=='ACTIVE' else {}
                stopped = observed.get('state') in ('STOPPED','COMPLETED') and observed.get('canArchive') is True
                if row['status'] != 'DRAFT' and not stopped:
                    raise Problem('请先停止策略，确认停止后可以归档。',409)
                db.execute('INSERT INTO strategy_archives VALUES(?,?)',(strategy_id,self.clock()))
                if row['status']=='DRAFT':
                    db.execute('UPDATE live_strategies SET review_id=NULL WHERE id=?',(strategy_id,))
        return self.detail(server,strategy_id)

    def current_operations(self, server):
        with self.db.connect() as db:
            rows=db.execute("""SELECT s.id,s.spec,c.command_id,c.action,c.status,c.created_at
                FROM live_strategies s LEFT JOIN strategy_operator_controls c ON c.rowid=(
                    SELECT max(t.rowid) FROM strategy_operator_controls t WHERE t.strategy_id=s.id AND t.revision=s.revision)
                LEFT JOIN strategy_archives a ON a.strategy_id=s.id WHERE s.status='ACTIVE' AND a.archived_at IS NULL""").fetchall()
        tasks=[]
        for row in rows:
            item=self.progress(server,row['id'])
            run=item.get('execution') or {}
            progress=run.get('progress') or {}
            stage=run.get('lifecycle')
            pending=row['status'] in ('SUBMITTING','PENDING')
            name=load(row['spec'])['name']
            if progress.get('reason')=='PRODUCTION_ACCOUNT_LEDGER_MISMATCH' and progress.get('stage')=='NEEDS_OWNER' and not stage:
                try:
                    balance=self.balance(server,row['id']) or {}
                except Problem:
                    balance={}
                if not balance.get('dismissed'):
                    checking=(balance.get('job') or {}).get('status') in ('WAITING','CHECKING')
                    tasks.append(dict(strategyId=row['id'],name=name,mode='BALANCE',phase='VERIFY' if checking else 'CHOICE'))
            if stage and (stage['id']==row['command_id'] or not pending):
                if stage['phase']!='DONE' or self.clock()-stage['atMs']<=15000:
                    tasks.append(dict(strategyId=row['id'],name=name,mode=stage['mode'],phase=stage['phase'],
                                      **{k:stage[k] for k in ('remaining','note') if k in stage}))
            elif pending and row['action'] in ('FREEZE','FINISH','RESUME','CHECK_RESUME','START_NEW_GROUP'):
                tasks.append(dict(strategyId=row['id'],name=name,mode=row['action'],
                                  phase='QUEUED' if row['status']=='SUBMITTING' else 'VERIFY'))
        return dict(operations=tasks)

    def progress(self, server, strategy_id):
        row = self._row(strategy_id)
        result = {key: row[key] for key in ('id', 'revision', 'status')}
        result['execution'] = self._execution(server, _public(row)) if row['status'] == 'ACTIVE' else None
        if row['status']=='ACTIVE':
            result['control']=live_strategy_controls.latest(self,result)
        return result

    def active_name(self, strategy_id, revision):
        with self.db.connect() as db:
            row = db.execute("SELECT spec FROM live_strategies WHERE id=? AND revision=? AND status='ACTIVE'",
                             (strategy_id,revision)).fetchone()
        return load(row['spec'])['name'] if row else None

    def verify_accounts(self, server, strategy_id, body, who):
        if who.role != 'owner':
            raise Problem('请在本机所有者工作台复测所选 API。', 403)
        fields(body, ('revision',))
        revision = integer(body['revision'], 1)
        strategy = self.spec_for_install(strategy_id, revision, server=server)
        accounts = server.account_center
        if accounts is None:
            raise Problem('账户中心暂时无法读取。', 503)
        legs = [leg for leg in strategy['legs'] if leg['credentialId']]
        if not legs:
            raise Problem('请先为策略选择账户与凭据。', 409)

        def verify(leg):
            try:
                accounts.verify_strategy_leg(who, leg)
            except Problem as exc:
                return leg['venue'], str(exc)
            except UNAVAILABLE:
                return leg['venue'], '本次未取得核验结果，请稍后复测。'
            return leg['venue'], None

        with ThreadPoolExecutor(max_workers=len(legs)) as pool:
            attempts = dict(pool.map(verify, legs))
        # Replacing a key discards its old response inside AccountCenter. An
        # edited draft must also never present another revision's batch result.
        current = self._row(strategy_id)
        if current['revision'] != revision or current['status'] != 'DRAFT':
            raise Problem('核验期间策略已变化，请刷新当前草稿。', 409)
        return self._view(server, current) | {'accountTests': attempts}

    def spec_for_install(self, strategy_id, revision, *, server=None):
        row = self._row(strategy_id)
        if row['status']!='DRAFT' or row['revision']!=revision or row['archived_at'] is not None:
            raise Problem('草稿已变化，请重新准备当前版本。',409)
        return _public(row, server)

    def installed_spec(self, marker):
        from experiments.openai_arbitrage.workspace_binding import challenge,specification
        with self.db.connect() as db:
            row = db.execute('SELECT spec FROM prepared_scopes WHERE scope=?',(marker.get('scopeDigest'),)).fetchone()
        if row is None:
            return None
        spec = specification(load(row['spec']))
        if (spec['id'],spec['revision'])!=(marker['strategyId'],marker['strategyRevision']):
            return None
        return spec if challenge(spec)==marker.get('scopeDigest') else None

    def has_owner_decision(self,strategy_id):
        return self._row(strategy_id)['status']!='DRAFT'

    def confirmed_spec(self, strategy_id):
        """Return the frozen specification only for a matching, completed native owner decision."""
        from experiments.openai_arbitrage.workspace_binding import specification
        try:
            row = self._row(strategy_id)
            if (row['status'] != 'ACTIVE' or not row['receipt'] or not isinstance(row['review_id'], str)
                    or not re.fullmatch('[a-f0-9]{32}', row['review_id'])
                    or row['command_id'] != digest([strategy_id, row['revision'], row['review_id']])[:32]):
                return None
            decision = _receipt(load(row['receipt']), row)
            return specification(_public(row)) if decision['status'] == 'ACTIVE' else None
        except (TypeError, ValueError, RuntimeError):
            return None

    def remember_preparation(self, spec, scope):
        with self.db.connect(write=True) as db:
            current = self._row(spec['id'],db)
            if current['revision']!=spec['revision'] or current['status']!='DRAFT' or current['archived_at'] is not None:
                raise Problem('草稿已变化，请重新核对。',409)
            db.execute('INSERT OR IGNORE INTO prepared_scopes(scope,spec) VALUES(?,?)',(scope,dump(spec)))

    def review(self, server, strategy_id, body, identity):
        fields(body, ('revision',))
        rev = integer(body['revision'], 1)
        with self.lock:
            row = self._row(strategy_id)
            if rev != row['revision'] or row['status'] != 'DRAFT' or row['archived_at'] is not None:
                raise Problem('当前策略已变化，请重新打开再核对。', 409)
            now = self.clock()
            strategy = _public(row, server)
            checked, bound = self._assessment(server, strategy, now)
            result = self._view(server, row, checked, strategy) | {'review': None}
            with self.db.connect(write=True) as db:
                current = self._row(strategy_id,db)
                if current['revision']!=rev or current['status']!='DRAFT':
                    raise Problem('策略已变化，请重新核对当前版本。',409)
                if not bound:
                    db.execute('UPDATE live_strategies SET review_id=NULL WHERE id=?', (strategy_id,))
                    if result['canViewConfirmation']:
                        result['sheetExpiresAt'] = now + CONFIRM_SECONDS * 1000
                    return result
                review = current['review_id']
                if not review or current['fingerprint'] != bound['fingerprint'] or current['review_ends'] <= now:
                    review = uuid4().hex
                until = min(bound['validUntilMs'], now + CONFIRM_SECONDS * 1000)
                db.execute("""UPDATE live_strategies SET review_id=?,review_ends=?,fingerprint=?,native_scope=?
                              WHERE id=?""", (review, until, bound['fingerprint'], bound['scopeToken'], strategy_id))
            confirmation = server.dashboard_access.issue_confirmation(identity, _scope(strategy_id, rev, review))
            result['review'] = dict(id=review, expiresAt=until, confirmation=confirmation)
            return result

    def record_preparation(self, spec, result, details):
        try:
            with self.db.connect(write=True) as db:
                db.execute('''INSERT INTO strategy_preparation_events(strategy_id,revision,at,status,code,message,details)
                    VALUES(?,?,?,?,?,?,?)''', (spec['id'],spec['revision'],self.clock(),result['status'],
                                               result.get('code'),result.get('message'),dump(details)))
        except (OSError,sqlite3.Error):
            logging.getLogger(__name__).error('preparation_log_unavailable strategy=%s revision=%s status=%s code=%s details=%s',
                spec['id'],spec['revision'],result['status'],result.get('code'),dump(details))

    def prepare(self, server, strategy_id, body):
        fields(body, ('revision',))
        rev = integer(body['revision'], 1)
        with self.lock:
            row = self._row(strategy_id)
            if rev != row['revision'] or row['status'] != 'DRAFT' or row['archived_at'] is not None:
                raise Problem('策略已变化，请重新打开当前草稿。', 409)
            result = self._view(server, row)
            if not any(c.get('action') == 'prepare' for c in result['checks']):
                execution = next(c for c in result['checks'] if c['id']=='execution')
                if result['canReview'] or execution.get('code')=='PREPARING':
                    return dict(result,preparation=dict(status='READY' if result['canReview'] else 'PREPARING',
                                                       code=execution['code'],message=execution['message']))
                raise Problem('当前策略没有可执行的本机准备操作，请重新核对。', 409)
            strategy = result['strategy']
            self.record_preparation(strategy, {'status':'PREPARING'}, {'stage':'prepare'})
            try:
                reply = driver_for(server,strategy).prepare(strategy)
                if type(reply) is not dict or reply.get('status') not in ('PREPARING', 'READY', 'BLOCKED'):
                    raise ValueError('invalid preparation reply')
            except (ValueError, KeyError, *UNAVAILABLE) as error:
                failure = error if isinstance(error, PreparationFailure) else getattr(error,'preparation_failure',None)
                if not isinstance(failure, PreparationFailure):
                    failure = PreparationFailure('prepare',error)
                self.record_preparation(strategy, failure.result, failure.details)
                reply = failure.result
            else:
                if reply['status'] in ('READY','BLOCKED'):
                    self.record_preparation(strategy, reply, {'stage':'prepare'})
            result['preparation'] = {k:reply[k][:240] for k in ('status','code','message') if type(reply.get(k)) is str}
            return result

    def _record(self, row, receipt):
        status = 'DRAFT' if receipt['status'] == 'BLOCKED' else receipt['status']
        with self.db.connect(write=True) as db:
            changed = db.execute("""UPDATE live_strategies SET status=?,receipt=?,updated=? WHERE id=? AND command_id=?
                                    AND status IN ('SUBMITTING','PENDING')""",
                                 (status, dump(receipt), self.clock(), row['id'], row['command_id']))
            if changed.rowcount and status == 'DRAFT':
                db.execute('UPDATE live_strategies SET review_id=NULL WHERE id=? AND command_id=?',
                           (row['id'], row['command_id']))

    def _send(self, server, row):
        try:
            command = row['command_id']
            strategy = _public(row)
            driver = driver_for(server,strategy)
            if driver is None:
                raise RuntimeError('执行通道暂不可读。')
            receipt = _receipt(driver.confirm(strategy, command, row['native_scope']), row)
        except (Problem, ValueError, *UNAVAILABLE):
            # Sending may already have succeeded. Only the worker can settle this original request.
            receipt = dict(id=row['command_id'], status='PENDING', message='正在核对原启用请求。')
        self._record(row, receipt)

    def confirm(self, server, strategy_id, body, handler, identity):
        fields(body, ('revision', 'reviewId'))
        rev = integer(body['revision'], 1)
        review = body['reviewId']
        if type(review) is not str or not re.fullmatch(r'[a-f0-9]{32}', review):
            raise Problem('本次确认已失效，请重新核对。', 409)
        with self.lock:
            row = self._row(strategy_id)
            if row['revision'] != rev or row['review_id'] != review:
                raise Problem('确认与当前策略不一致，请重新核对。', 409)
            if row['status'] != 'DRAFT':
                return self._view(server, row)
            server.dashboard_access.require_confirmation(handler, identity, _scope(strategy_id, rev, review))
            now = self.clock()
            if row['review_ends'] <= now:
                raise Problem('本次确认已过期，请重新核对。', 409)
            planned = _public(row, server)
            assessed, bound = self._assessment(server, planned, now)
            if not bound or bound['fingerprint'] != row['fingerprint']:
                with self.db.connect(write=True) as db:
                    db.execute("UPDATE live_strategies SET review_id=NULL WHERE id=? AND review_id=? AND status='DRAFT'",
                               (strategy_id,review))
                raise Problem('账户权限、策略或本机执行条件已变化，请重新核对。', 409)
            command = digest([strategy_id, rev, review])[:32]
            with self.db.connect(write=True) as db:
                frozen = load(row['spec'])
                frozen['legs'] = planned['legs']
                if 'hedgePolicy' in planned:
                    frozen['hedgePolicy'] = planned['hedgePolicy']
                    frozen['settings'] = planned['settings']
                changed = db.execute("""UPDATE live_strategies SET status='SUBMITTING', command_id=?, updated=?, spec=?
                    WHERE id=? AND revision=? AND status='DRAFT' AND review_id=? AND fingerprint=? AND review_ends>?""",
                    (command, now, dump(frozen), strategy_id,rev,review,bound['fingerprint'],self.clock()))
                if not changed.rowcount:
                    raise Problem('策略或本次确认已变化，请刷新状态。',409)
            self._send(server, self._row(strategy_id))
            self.wakeup.set()
            return self._view(server, self._row(strategy_id), assessed)

    def reconcile(self, server):
        """Recover only locally persisted owner confirmations. No discovery of previous trades."""
        live_strategy_close.reconcile(self,server,_public)
        live_strategy_controls.reconcile(self,server,_public)
        with self.lock:
            with self.db.connect() as db:
                rows = db.execute("SELECT * FROM live_strategies WHERE status IN ('SUBMITTING','PENDING')").fetchall()
            for row in rows:
                strategy = _public(row)
                driver = driver_for(server,strategy)
                if driver is None:
                    continue
                try:
                    lookup = getattr(type(driver),'lookup_for',None)
                    value = lookup(driver,strategy,row['command_id']) if lookup else driver.lookup(row['command_id'])
                    if value is not None:
                        self._record(row, _receipt(value, row))
                        continue
                    now = self.clock()
                    _, bound = self._assessment(server, _public(row), now)
                    if bound and bound['fingerprint'] == row['fingerprint'] and row['review_ends'] > now:
                        self._send(server, row)
                    else:
                        self._record(row, dict(id=row['command_id'], status='BLOCKED',
                                     message='执行服务确认未受理原请求。请重新核对当前策略。'))
                except (Problem, ValueError, *UNAVAILABLE):
                    continue

    @contextmanager
    def workers(self, server):
        stop = Event()

        def run():
            next_restore = 0
            while not stop.is_set():
                try:
                    self.reconcile(server)
                except UNAVAILABLE:
                    pass
                if monotonic()>=next_restore:
                    from .workspace_install import restore_credentials
                    next_restore = monotonic()+12
                    try:
                        if getattr(server, 'workbench_platform', None) is None:
                            restore_credentials(server,self)
                        else:
                            server.refresh_installed_runtime()
                    except (Problem,ValueError,*UNAVAILABLE):
                        pass
                self.wakeup.wait(3)
                self.wakeup.clear()

        worker = Thread(target=run, name='live-strategy-receipts', daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            self.wakeup.set()
            worker.join(timeout=12)
