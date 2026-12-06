"""Owner actions and durable run preference for the protected OpenAI worker."""
from decimal import Decimal
from hashlib import sha256
import json
import re
from threading import Lock

from .production_journal import COMPLETED, HEDGE_TERMS_HALT, RECOVERED
from .production_remainder import READ_ONLY_REASONS
from .production_policy import MARKETS, MAX_LEG, MIN_LEG
from .production_risk import ApprovedLimits, DEPTH_FIRST_HEDGE, hedge_floor_bp, require, within_cap


PREFERENCE = 'openai:production:operator-preference'
COMMAND = 'openai:production:operator-command'
RECEIPT = 'openai:production:operator-receipt:'
MANUAL_GROUP = 'openai:production:manual-group'
STRATEGY_SETTINGS = 'openai:production:strategy-settings'
STRATEGY_TEST = 'openai:production:strategy-test'
PAIR_HALTS = frozenset((HEDGE_TERMS_HALT, 'PRODUCTION_ORIGINAL_EXPOSURE_REMAINS',
                       'PRODUCTION_FIRST_LEG_EXPOSURE_UNVERIFIED', 'PRODUCTION_SECOND_LEG_EXPOSURE_REMAINS',
                       'PRODUCTION_HEDGE_EXACT_QUANTITY_UNAVAILABLE'))
GROUP_ACTIONS = {'check-original', 'take-over', 'cancel-hedge', 'recover', 'resume-hedge'}
START_ACTIONS = {'continue', 'test-strategy'}
BALANCE_ACTIONS = {'inspect-balance', 'dismiss-balance', 'record-external-balance'}
OWNER_ACTIONS = BALANCE_ACTIONS | {'retain-exposure','finish-hedge'}
ACTIONS = {'pause', 'accept-balance', 'configure-strategy'} | START_ACTIONS | GROUP_ACTIONS | OWNER_ACTIONS
RECOVERY_RETRY_MS = 60_000
READ_RETRY = frozenset(('BITGET_SNAPSHOT_TOO_OLD','BITGET_TIMING_UNVERIFIED','PAIR_UNSYNCHRONIZED',
    'LIVE_BOOK_TIMING_UNVERIFIED','LIVE_BOOK_LEASE_EXPIRED','PRODUCTION_FINAL_BOOK_EXPIRED',
    'PRODUCTION_FINAL_BOOK_RECHECK_EXHAUSTED','PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED',
    'PRODUCTION_RECOVERY_BUY_ACCOUNT_EXPIRED','FEE_MARK_EXPIRED','FEE_MARK_UNAVAILABLE'))


def canonical(row):
    return json.dumps(row, ensure_ascii=True, separators=(',', ':'), sort_keys=True).encode('ascii')


def read_control(fields, key):
    return json.loads(fields.get(key, b'null'))


def require_current_remainder_consent(accepted_at, now):
    require(type(accepted_at) is int and 0<=now-accepted_at<RECOVERY_RETRY_MS,
            'PRODUCTION_REMAINDER_CONFIRMATION_EXPIRED')


def group_alias(group):
    return 'grp-'+sha256(('production:grp:'+group).encode()).hexdigest()[:20]


def order_alias(order):
    return 'ord-'+sha256(('production:ord:'+str(order.client_order_id)).encode()).hexdigest()[:20]


def grant_review(installed, proposed_limits):
    limits = dict(proposed_limits)
    limits.pop('replaceUnusedBudget', None)
    approved = ApprovedLimits.parse(limits)
    return dict(strategy='OPENAI_PREMARKET_SPOT', scope=MARKETS, accounts=installed['accounts'],
                limits=limits, recovery=approved.hedge_policy or 'ORIGINAL_LIMIT_ONE_FOK')


def approval_proposal(installed, proposed_limits):
    review = grant_review(installed, proposed_limits)
    return dict(id=sha256(canonical(review)).hexdigest(), scope=review['scope'],
                accountSuffixes={v:str(identifier)[-4:] for v,identifier in review['accounts'].items()},
                limits=review['limits'])


def strategy_scope(installed):
    return sha256(canonical(dict(environment='PRODUCTION', markets=MARKETS, accounts=installed['accounts']))).hexdigest()


def strategy_settings(raw, limits):
    """Limit strategy choices to the current installed account and execution scope."""
    required = {'buyOn','maxLegUsdt','quoteByVenue','totalCapitalUsdt'}
    require(type(raw) is dict and required <= raw.keys() <= required | {'hedgeFloorBp'},
            'PRODUCTION_STRATEGY_SETTINGS_INVALID')
    directions, pools = raw['buyOn'], raw['quoteByVenue']
    require(type(directions) is list and 1 <= len(directions) <= len(MARKETS)
            and all(type(venue) is str and venue in MARKETS for venue in directions)
            and len(set(directions))==len(directions) and type(pools) is dict and pools.keys()==MARKETS.keys(),
            'PRODUCTION_STRATEGY_SETTINGS_INVALID')

    def amount(value):
        require(type(value) is str and re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?',value),
                'PRODUCTION_STRATEGY_SETTINGS_INVALID')
        return Decimal(value)

    total = None if raw['totalCapitalUsdt'] == '' else amount(raw['totalCapitalUsdt'])
    leg = amount(raw['maxLegUsdt'])
    quote = {venue:None if value == '' else amount(value) for venue,value in pools.items()}
    ceiling = ApprovedLimits.parse(limits)
    require(MIN_LEG <= leg <= MAX_LEG
            and (total is None or max(leg, sum(v for v in quote.values() if v is not None)) <= total and within_cap(total, ceiling.total_capital))
            and all(v is None or v > 0 for v in quote.values())
            and within_cap(quote['bitget'], ceiling.bitget_quote) and within_cap(quote['gate'], ceiling.gate_quote),
            'PRODUCTION_STRATEGY_SETTINGS_OUTSIDE_SCOPE')
    result = dict(buyOn=sorted(directions), maxLegUsdt=str(leg), totalCapitalUsdt='' if total is None else str(total),
                  quoteByVenue={venue:'' if value is None else str(value) for venue,value in quote.items()})
    if 'hedgeFloorBp' in raw:
        require(ceiling.hedge_policy == DEPTH_FIRST_HEDGE, 'WORKSPACE_HEDGE_POLICY_MISMATCH')
        result['hedgeFloorBp'] = hedge_floor_bp(raw)
    return result


def recovery_plan(execution, active=None, *, fields=None):
    journal = execution.journal
    active = journal.active(fields=fields) if active is None else active
    if not active:
        return None
    alias = group_alias(active['group'])
    manual = execution.operator.manual_group(fields=fields) == alias
    hedge_mode = execution.operator_hedge_mode(active, fields=fields)
    progress = execution.hedge_progress or {}
    controls = dict(group=alias, canCheckOriginal=True,
                    canTakeOver=not manual, canResumeHedge=hedge_mode is not None,
                    controlledBy='USER' if manual else 'SYSTEM' if hedge_mode and
                    execution.operator.preference(fields=fields) == 'RUN' else 'WAITING')
    if manual and hedge_mode == 'bounded' and progress.get('state') == 'WORKING' and progress.get('orderId'):
        controls['cancelOrder'] = progress['orderId']
    if hedge_mode == 'ended':
        return dict(controls, action='REVIEW_ENDED_HEDGE', canTakeOver=False, endedOrder=progress['endedOrder'])
    if active.get('hedgePolicy') == DEPTH_FIRST_HEDGE:
        return dict(controls, action='AUTOMATIC')
    intents = {row['client_order_id']:row for row in execution.store.intentions()}
    attempted = [cid for cid in active['ids'] if intents[cid]['dispatch_attempted']]
    recovery = active.get('coverBuy') or active.get('recoveryBuy')
    envelope = active.get('hedgeEnvelope')
    if envelope is None:
        return dict(controls, action='REVIEW_REQUIRED')
    facts = dict(id=sha256(('recovery:'+active['group']).encode()).hexdigest()[:32], groupAlias=alias,
                 quantity=envelope['quantity'], limit=envelope['limit'])
    state = 'CHECK'
    detail = {}
    if recovery is not None and recovery['orderId'] in attempted:
        order = journal._native(recovery['orderId'])
        state = 'ATTEMPT_CONSUMED' if order.is_closed and not order.filled_qty.as_decimal() else 'QUERY_ONLY'
        if recovery.get('review'):
            controls['canTakeOver'] = False
            detail['remainderAttempted'] = True
            if recovery.get('dispatchBlocked'):
                detail['remainderDispatchBlocked'] = recovery['dispatchBlocked']
                if journal.halt_reason(fields=fields) in PAIR_HALTS:
                    terms = execution.fok_remainder(active,journal.recovery_orders()[:2],fields=fields)
                    if terms and terms.get('review'):
                        return dict(controls,action='CHECK',venue=active['buy'],symbol=MARKETS[active['buy']],
                                    **terms,**detail)
            elif order.venue_order_id is not None:
                detail['remainderSubmitted'] = True
            if order.is_closed:
                detail['remainderFilled'] = str(order.filled_qty)
    elif len(attempted)>1:
        state = 'QUERY_ONLY'
        if (len(attempted)==2 and journal.halt_reason(fields=fields) in PAIR_HALTS
               
                and (recovery is None or recovery.get('review'))):
            terms = execution.fok_remainder(active, journal.recovery_orders(), fields=fields)
            if terms:
                if terms.get('reason') in READ_ONLY_REASONS:
                    controls['canTakeOver'] = False
                return dict(controls, action='CHECK' if terms.get('review') else 'REVIEW_REQUIRED',
                            venue=active['buy'], symbol=MARKETS[active['buy']], **terms)
    elif journal.halt_reason(fields=fields) not in PAIR_HALTS:
        state = 'REVIEW_REQUIRED'
    elif (getattr(execution.authority,'workspace_install',None) and
          (execution.orders_uncertain or execution.exposure is None)):
        state = 'QUERY_ONLY'
    venue = facts.get('venue',active['buy'])
    if state=='QUERY_ONLY' and getattr(execution.authority,'workspace_install',None):
        return dict(controls,action=state,venue=venue,symbol=MARKETS[venue],**detail)
    return dict(controls, action=state, venue=venue, symbol=MARKETS[venue],
                quantity=active.get('firstFilled') or facts['quantity'], limit=facts['limit'], **detail)


def validate_action(row):
    if (type(row) is not dict or type(row.get('action')) is not str or row['action'] not in ACTIONS
            or type(row.get('id')) is not str or not re.fullmatch('[a-f0-9]{32}', row['id'])):
        return False
    action = row['action']
    if action in OWNER_ACTIONS:
        keys = {'id', 'action', 'strategy', 'revision'}
        if action != 'inspect-balance':
            keys.add('review')
        return (row.keys() == keys and isinstance(row['strategy'],str)
                and re.fullmatch('ls-[a-f0-9]{32}',row['strategy']) is not None
                and type(row['revision']) is int and row['revision'] > 0
                and ('review' not in keys or isinstance(row['review'],str)
                     and re.fullmatch('[a-f0-9]{64}',row['review']) is not None))
    if action == 'configure-strategy':
        return (row.keys()=={'id','action','version','settings'} and type(row['settings']) is dict
                and (row['version'] is None or type(row['version']) is str and re.fullmatch('[a-f0-9]{32}',row['version'])))
    if action == 'test-strategy' or action == 'continue' and 'strategyVersion' in row:
        return (row.keys()=={'id','action','strategyVersion','previousJob'}
                and type(row['strategyVersion']) is str and re.fullmatch('[a-f0-9]{32}',row['strategyVersion'])
                and (row['previousJob'] is None or type(row['previousJob']) is str
                     and re.fullmatch('[a-f0-9]{32}',row['previousJob'])))
    fields = {'id', 'action'} | (
        {'group'} if action in GROUP_ACTIONS else {'review'} if action == 'accept-balance' else set())
    if action == 'recover' and 'review' in row:
        fields.add('review')
    if action == 'cancel-hedge' or action == 'resume-hedge' and 'order' in row:
        fields.add('order')
    return (row.keys()==fields and (action not in GROUP_ACTIONS or type(row['group']) is str
                and re.fullmatch('grp-[a-f0-9]{20}',row['group']))
            and ('order' not in fields or type(row['order']) is str
                and re.fullmatch('ord-[a-f0-9]{20}',row['order']))
            and ('review' not in fields or type(row['review']) is str
                and re.fullmatch('[a-f0-9]{64}',row['review'])))


class OperatorControls:
    """One operator job in the native store, served by the strategy tick."""

    def __init__(self, execution):
        from .workspace_operator import WorkspaceOperator

        self.execution = execution
        self.store = execution.store
        self.lock = Lock()
        self.busy = False
        self._recent_group_requests = (None, [])
        self.workspace = WorkspaceOperator(self)

    def preference(self, *, fields=None):
        return read_control(self.store.load() if fields is None else fields, PREFERENCE) or 'PAUSED'

    def set_preference(self,value,reason):
        if self.preference()!=value:
            with self.store.transaction():
                self.store.add(PREFERENCE,canonical(value))
                self.store.audit('production_operator_preference',dict(preference=value,reason=reason))

    def has_job(self, *, fields=None):
        job = read_control(self.store.load() if fields is None else fields, COMMAND)
        return job is not None and job['status'] in ('CHECKING','WAITING')

    def manual_group(self, *, fields=None):
        return read_control(self.store.load() if fields is None else fields, MANUAL_GROUP)

    def configured(self, *, fields=None):
        return read_control(self.store.load() if fields is None else fields, STRATEGY_SETTINGS)

    def save_settings(self, version, scope, settings):
        self.store.add(STRATEGY_SETTINGS,canonical(dict(version=version, scope=scope, settings=settings)))

    def test_run(self, *, fields=None):
        return read_control(self.store.load() if fields is None else fields, STRATEGY_TEST)

    def begin_test(self, job):
        self.store.add(STRATEGY_TEST,canonical(dict(id=job['id'], version=job['strategyVersion'],
                                                  group=None,status='WAITING')))

    def bind_test_group(self, group, version):
        test = self.test_run()
        if test and test['status'] in ('WAITING','PROCESSING'):
            require(test['status']=='WAITING' and test['version']==version, 'PRODUCTION_STRATEGY_TEST_PENDING')
            require(self.preference()=='RUN', 'PRODUCTION_OPERATOR_PAUSED')
            self.store.add(STRATEGY_TEST,canonical(dict(test,group=group,status='PROCESSING')))

    def finish_test(self, test, result):
        with self.store.transaction():
            self.pause('DASHBOARD_TEST_FINISHED')
            self.store.add(STRATEGY_TEST,canonical(dict(test,status='DONE' if result else 'UNVERIFIED',
                                                       outcome=result['outcome'] if result else None)))

    def take_over(self, group):
        self.pause('DASHBOARD_TAKE_OVER')
        self.store.add(MANUAL_GROUP,canonical(group))

    def release_group(self):
        if self.manual_group() is not None:
            self.store.add(MANUAL_GROUP,b'null')

    def pause(self, reason):
        self.set_preference('PAUSED',reason)
        test = self.test_run()
        if test and test['status']=='WAITING':
            self.store.add(STRATEGY_TEST,canonical(dict(test,status='STOPPED')))
        self.execution.arm = False
        self.execution.resume_check_required = True

    def status(self, *, fields=None):
        fields = self.store.load() if fields is None else fields
        job = read_control(fields,COMMAND)
        if job is not None:
            job = self._settled_result(self._result(job), job.get('nativeGroup'), fields)
        test = self.test_run(fields=fields)
        if test and test['group']:
            test = dict(test,group=group_alias(test['group']))
        binding = self.workspace.current(fields)
        installation = getattr(self.execution.authority, 'workspace_install', None)
        public_installation = None
        if (isinstance(installation, dict) and isinstance(installation.get('strategyId'), str)
                and re.fullmatch('ls-[0-9a-f]{32}', installation['strategyId'])
                and type(installation.get('strategyRevision')) is int and installation['strategyRevision'] > 0):
            public_installation = dict(id=installation['strategyId'], revision=installation['strategyRevision'])
        return dict(preference=self.preference(fields=fields), job=job,
                    workspaceInstallation=public_installation,
                    workspaceStrategy=(dict(id=binding['spec']['id'],revision=binding['spec']['revision'],
                                            strategyVersion=binding['decision']) if binding and binding['phase']=='ACTIVE' else None),
                    recentGroupRequests=self.recent_group_requests(fields, job),
                    recovery=recovery_plan(self.execution, fields=fields),
                    strategySettings=self.configured(fields=fields),
                    strategyScope=strategy_scope(self.execution.authority.grant),
                    strategySettingsValid=not self.execution.strategy_settings_invalid,
                    strategyMaxLegUsdt=str(MAX_LEG),
                    testRun=test,
                    needsRecoveryReview=self.execution.can_review_settlement(fields=fields))

    def request(self, row):
        if not validate_action(row):
            return 400,dict(status='BLOCKED',reason='INVALID_REQUEST')
        if not self.lock.acquire(timeout=.5 if row['action']=='pause' else 0):
            if row['action'] in GROUP_ACTIONS:
                recorded = self._recorded_request(row,self.store.load())
                if recorded is not None:
                    return recorded
            return 409,dict(status='BLOCKED',reason='ACTION_IN_PROGRESS')
        try:
            return self._request_locked(row)
        finally:
            self.lock.release()

    def receipt(self, identifier):
        """Read the original durable decision and any later settlement of its own native group."""
        if not isinstance(identifier, str) or not re.fullmatch('[a-f0-9]{32}', identifier):
            raise ValueError('INVALID_REQUEST')
        fields = self.store.load()
        previous = read_control(fields, RECEIPT + identifier)
        if previous is None:
            return None
        return self._receipt_result(previous, fields)

    def recent_group_requests(self, fields, latest):
        """Index one accepted request per group by native audit sequence, including pre-upgrade receipts."""
        anchor = (latest or {}).get('id')
        cached_at, rows = self._recent_group_requests
        if anchor == cached_at:
            return rows
        groups = {}
        with self.store.newest_audit_details('production_operator_action') as records:
            for record in records:
                action, identifier = record.get('action'), record.get('id')
                if action not in GROUP_ACTIONS or not isinstance(identifier,str) or not re.fullmatch('[a-f0-9]{32}',identifier):
                    continue
                receipt = read_control(fields,RECEIPT+identifier)
                request = (receipt or {}).get('request') or {}
                group = request.get('group')
                if (request.get('id') == identifier and request.get('action') == action and isinstance(group,str)
                        and re.fullmatch('grp-[a-f0-9]{20}',group) and group not in groups):
                    groups[group] = dict(id=identifier, group=group, action=action)
                    if len(groups) == 32:
                        break
        rows = list(groups.values())
        self._recent_group_requests = (anchor, rows)
        return rows

    def _receipt_result(self, previous, fields):
        result = previous['result']
        current = read_control(fields, COMMAND)
        if result['status'] in ('CHECKING', 'WAITING') and current and current['id'] != result['id']:
            # A pause may replace a running job. Its previous receipt cannot establish which exchange effects occurred.
            result = dict(result, status='INTERRUPTED', reason='PRODUCTION_OPERATOR_PAUSED', nextAtMs=None)
        return self._settled_result(result, previous.get('nativeGroup'), fields)

    def _recorded_request(self,row,fields):
        previous = read_control(fields,RECEIPT+row['id'])
        if previous is None:
            return None
        if previous['request']!=row:
            return 409,dict(status='BLOCKED',reason='ACTION_ID_CONFLICT')
        return 200,self._receipt_result(previous, fields)

    def _request_locked(self,row):
        fields = self.store.load()
        recorded = self._recorded_request(row,fields)
        if recorded is not None:
            return recorded
        running = read_control(fields,COMMAND)
        if 'previousJob' in row and row['previousJob'] != (running or {}).get('id'):
            return 409,dict(status='BLOCKED',reason='PRODUCTION_CONTROL_STATE_CHANGED')
        if running and running['status'] in ('CHECKING','WAITING') and row['action']!='pause':
            return 409,dict(status='BLOCKED',reason='ACTION_IN_PROGRESS')
        if self.busy:
            if row['action']!='pause':
                return 409,dict(status='BLOCKED',reason='ACTION_IN_PROGRESS')
        reason = self.execution.operator_blocker(row)
        if reason:
            return 409,dict(status='BLOCKED',reason=reason)
        now = self.execution.clock()
        job = dict(row,status='CHECKING',reason=None,createdAtMs=now,nextAtMs=now)
        if row['action']=='recover' and row.get('review'):
            active = self.execution.journal.active(fields=fields)
            if not active or group_alias(active['group'])!=row['group']:
                return 409,dict(status='BLOCKED',reason='PRODUCTION_RECOVERY_BUY_GROUP_CHANGED')
            job['nativeGroup'] = active['group']
        # Older continue jobs could mean either idle startup or active hedge resumption.
        if row['action'] in START_ACTIONS:
            job['idleStart'] = True
        if row['action']=='pause':
            job.update(status='DONE')
        with self.store.transaction():
            if row['action'] in ('pause','recover'):
                self.pause('DASHBOARD_'+row['action'].upper())
            self._record(job)
            self.store.audit('production_operator_action',dict(id=row['id'],action=row['action']))
        return 202 if job['status']=='CHECKING' else 200,self._result(job)

    def tick(self):
        from .paired_workflow import apply_pending_controls
        with self.lock:
            fields = self.store.load()
            apply_pending_controls(self.execution,fields)
            job = read_control(fields,COMMAND)
            if not job or job['status'] not in ('CHECKING','WAITING') or self.execution.clock()<job['nextAtMs']:
                return False
            self.busy = True
        try:
            try:
                facts = self.execution.operator_action(job)
            except Exception as error:
                code = str(error)
                if not re.fullmatch('[A-Z][A-Z0-9_]{1,95}',code):
                    self.store.audit('production_operator_unverified',dict(action=job['action'],
                        errorType=type(error).__name__,location=__import__('traceback').extract_tb(error.__traceback__)[-1].name))
                    code = 'PRODUCTION_OPERATOR_ACTION_UNVERIFIED'
                wait = self.execution.operator_retry(job,error,code)
                elapsed = self.execution.clock()-job['createdAtMs']
                job.update(status='WAITING' if wait else 'BLOCKED', reason=code,
                           nextAtMs=self.execution.clock()+(30_000 if elapsed>=RECOVERY_RETRY_MS else 5_000) if wait else None)
            else:
                job.update(status='DONE',reason=None,nextAtMs=None,evidence=facts)
            with self.lock,self.store.transaction():
                latest = read_control(self.store.load(),COMMAND)
                if latest and latest['id']==job['id']:
                    if latest['status']=='DONE':
                        job = latest
                    else:
                        self._record(job)
                if job['status']!='WAITING':
                    self.store.audit('production_operator_result',self._result(job))
            return True
        finally:
            with self.lock:
                self.busy = False

    @staticmethod
    def _result(job):
        return {k:v for k,v in job.items() if k in ('id','action','group','status','reason','nextAtMs','evidence')}

    @staticmethod
    def _settled_result(result, native_group, fields):
        if native_group and result['action']=='recover':
            closed = read_control(fields, COMPLETED+native_group) or {}
            record = closed.get('recoveryBuy') or {}
            if (closed.get('outcome')=='PAIRED' and record.get('review')
                    and record.get('requestId')==result['id']):
                evidence = dict(result.get('evidence') or {},pairPending=False,quantity=record['quantity'],
                                priceLimit=record['limit'],originalSecondFilled=record['originalSecondFilled'],
                                exposureQuantity='0',outcome='PAIRED',reconciledAtMs=closed['atMs'])
                if read_control(fields, RECOVERED+record['approval']):
                    # Older writers only kept the final dispatch checks on the job. Let an active
                    # old job publish its receipt before presenting that result as complete.
                    command = read_control(fields, COMMAND)
                    if ('dispatchChecks' not in record and result['status'] in ('CHECKING','WAITING')
                            and command and command['id']==result['id']):
                        return dict(result,evidence=evidence)
                    evidence.update(record.get('dispatchChecks',{}),status='RECOVERY_BUY_RECONCILED',
                                    writeEnabled=False,openOrders=0,realizedPnlUsdt=closed['realizedPnlUsdt'])
                    return dict(result,status='DONE',reason=None,nextAtMs=None,evidence=evidence)
                return dict(result,evidence=evidence)
        if not native_group or result['status'] != 'DONE' or result['action'] != 'resume-hedge':
            return result
        closed = read_control(fields, COMPLETED + native_group)
        if closed is None:
            return result
        return dict(result, evidence=dict(result.get('evidence') or {}, pairPending=False,
                                          outcome=closed['outcome'], reconciledAtMs=closed['atMs']))

    def _record(self,job):
        public = self._result(job)
        request = {k:v for k,v in job.items() if k in ('id','action','group','order','review','version',
                                                    'settings','strategyVersion','previousJob','strategy','revision')}
        if job['action'] in ('workspace-bind','paired-bind'):
            request.update({key: job[key] for key in ('spec', 'proofs', 'scopeToken')})
        self.store.add(COMMAND,canonical(job))
        receipt = dict(request=request,result=public)
        if 'nativeGroup' in job:
            receipt['nativeGroup'] = job['nativeGroup']
        self.store.add(RECEIPT+job['id'],canonical(receipt))
