"""A workspace strategy uses the existing protected operator, journal and final order writer."""
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
import re

from .production_controls import (COMMAND, RECEIPT, approval_proposal, canonical, read_control, strategy_scope,
                                  strategy_settings)
from .production_risk import ApprovedLimits, ProductionBlocked, bounded_hedge_rules, require
from .workspace_binding import BINDING, LEASE_MS, PAIR_TEMPLATE, challenge, lease_challenge, native_settings, specification

BIND_ACTIONS = {'workspace-bind','paired-bind'}


class WorkspaceOperator:
    def __init__(self, operator):
        self.operator = operator
        self.execution = operator.execution
        self.lease = None
        self.lease_binding = None

    def current(self, fields):
        return read_control(fields, BINDING)

    def request(self, row):
        """Called only by the authenticated worker control listener, independently of the public data projection."""
        if not isinstance(row, dict):
            return 400, {'status':'BLOCKED','reason':'INVALID_REQUEST'}
        op, execution = self.operator, self.execution
        # An owner can follow a previous control while the command worker is running.
        # This receipt uses a single integrity-checked snapshot and changes no operator state.
        snapshot_receipt = row.keys()=={'action','id'} and row['action'] in (
            'paired-control-receipt', 'workspace-receipt', 'paired-receipt')
        if not snapshot_receipt and not op.lock.acquire(timeout=.5):
            return 409, {'status':'BLOCKED','reason':'ACTION_IN_PROGRESS'}
        try:
            action = row.get('action')
            if action in ('workspace-trade-denials','workspace-denial-recorded'):
                from .trade_denials import relay
                return relay(op.store,row)
            if action == 'workspace-lease' and row.keys() == {'action','spec','proofs','expiresAtMs'}:
                spec = specification(row['spec'])
                bound = self.lease_binding
                require(bound and bound['spec'] == spec, 'WORKSPACE_BINDING_CHANGED')
                expires = row['expiresAtMs']
                require(type(expires) is int and 0 < expires-execution.clock() <= LEASE_MS, 'WORKSPACE_LEASE_EXPIRED')
                self._check_keys(spec, row['proofs'], lease_challenge(spec, expires))
                self.lease = (bound['decision'], expires)
                return 200, {'status':'LEASED'}
            if action in {'workspace-receipt','paired-receipt'} and row.keys() == {'action','id'}:
                require(type(row['id']) is str and re.fullmatch('[a-f0-9]{32}',row['id']), 'INVALID_REQUEST')
                fields = op.store.load()
                saved = read_control(fields, RECEIPT + row['id'])
                result = None
                if saved:
                    request = saved['request']
                    expected_action = 'paired-bind' if action=='paired-receipt' else 'workspace-bind'
                    require(request.get('action') == expected_action and request.get('id') == row['id'],
                            'WORKSPACE_RECEIPT_UNVERIFIED')
                    result = op._receipt_result(saved,fields)
                    if result.get('status') == 'DONE':
                        facts = result.get('evidence') or {}
                        require(facts.get('strategyId') == request['spec']['id']
                                and type(facts.get('strategyRevision')) is int and facts['strategyRevision'] == request['spec']['revision']
                                and facts.get('strategyVersion') == request['id'], 'WORKSPACE_RECEIPT_UNVERIFIED')
                    if action=='paired-receipt':
                        result = self.paired_result(result,request['spec'])
                return 200, dict(id=row['id'], state='RECORDED' if result else 'NOT_FOUND', receipt=result)
            fields = op.store.load()
            bound = self.current(fields)
            if row.get('action') == 'workspace-reconfiguration' and row.keys() == {'action', 'spec'}:
                from .workspace_reconfiguration import replacement_state
                from .production_controls import group_alias
                spec = specification(row['spec'])
                group = execution.journal.active(fields=fields)
                if group:
                    return 200, dict(state='IN_USE', group=group_alias(group['group']))
                return 200, dict(state=replacement_state(op.store, spec))
            if row == {'action':'workspace-current'}:
                job = read_control(fields, COMMAND) or {}
                pending = bool(bound and job.get('id') == bound['decision'] and op.has_job(fields=fields)
                               and 0 <= execution.clock() - job['createdAtMs'] < 60_000)
                resuming = bool(bound and job.get('action') == 'continue' and job.get('strategyVersion') == bound['decision']
                                and op.has_job(fields=fields) and 0 <= execution.clock() - job['createdAtMs'] < 60_000)
                running = bool(bound and bound['phase'] == 'ACTIVE' and (op.preference(fields=fields) == 'RUN' or resuming))
                self.lease_binding = bound if pending or running else None
                return 200, dict(status='CURRENT', spec=bound['spec'] if pending or running else None,
                         id=bound['decision'] if pending or running else None,
                         ownerReview=bound['review'] if pending and execution.authority.owner_grant is None else None)
            if action in {'paired-status','paired-history','paired-close-review','paired-close','paired-close-receipt',
                          'paired-control','paired-control-receipt','paired-owner-balance'}:
                from .paired_workflow import query
                return query(self,row,fields,bound)
            if action in {'workspace-inspect','paired-inspect'} and row.keys() == {'action','spec','proofs'}:
                spec = specification(row['spec'])
                require((action=='paired-inspect')==(spec['templateId']==PAIR_TEMPLATE),'WORKSPACE_SPEC_INVALID')
                return 200, dict(status='READY', **self.review(spec,row['proofs'],fields,price_capital=True))
            if (action not in BIND_ACTIONS or row.keys() != {'action','spec','proofs','id','scopeToken'}
                    or not isinstance(row['id'],str) or not re.fullmatch('[a-f0-9]{32}',row['id'])
                    or not isinstance(row['scopeToken'],str) or not re.fullmatch('[a-f0-9]{64}',row['scopeToken'])):
                return 400, {'status':'BLOCKED','reason':'INVALID_REQUEST'}
            spec = specification(row['spec'])
            require((action=='paired-bind')==(spec['templateId']==PAIR_TEMPLATE),'WORKSPACE_SPEC_INVALID')
            respond = lambda result: self.paired_result(result,spec) if action=='paired-bind' else result
            previous = read_control(fields,RECEIPT+row['id'])
            if previous:
                require(previous['request'] == row, 'ACTION_ID_CONFLICT')
                return 200, respond(op._receipt_result(previous, fields))
            try:
                approval = self.review(spec,row['proofs'],fields)
                require(approval['scopeToken'] == row['scopeToken'], 'WORKSPACE_BINDING_CHANGED')
                require(not op.busy and not op.has_job(fields=fields), 'ACTION_IN_PROGRESS')
            except ProductionBlocked as error:
                result = dict(id=row['id'], action=action, status='BLOCKED',reason=str(error))
                with op.store.transaction():
                    op.store.add(RECEIPT+row['id'],canonical(dict(request=row,result=result)))
                    op.store.audit('production_workspace_rejected',result)
                return 409, respond(result)
            job = dict(row, spec=spec, status='CHECKING', reason=None,
                       createdAtMs=execution.clock(),nextAtMs=execution.clock())
            accepted = dict(spec=spec,decision=row['id'],phase='PENDING',scopeToken=row['scopeToken'],review=approval['review'])
            with op.store.transaction():
                op._record(job)
                op.store.add(BINDING,canonical(accepted))
                op.store.audit('production_workspace_requested',
                               dict(strategyId=spec['id'],revision=spec['revision'],decision=row['id']))
            self.lease_binding = accepted
            return 202, respond(op._result(job))
        except (ProductionBlocked, ValueError) as error:
            reason = str(error)
            return 409, {'status':'BLOCKED','reason':reason if re.fullmatch('[A-Z][A-Z_0-9]{1,90}',reason) else 'WORKSPACE_SPEC_INVALID'}
        finally:
            if not snapshot_receipt:
                op.lock.release()

    @staticmethod
    def paired_result(result,spec):
        return dict(id=result['id'],strategyId=spec['id'],strategyRevision=spec['revision'],
                    status={'DONE':'ACTIVE','BLOCKED':'BLOCKED','INTERRUPTED':'BLOCKED','FAILED':'BLOCKED'}.get(result['status'],'PENDING'),
                    code=result.get('reason'))

    def _check_keys(self, spec, proofs, digest):
        e = self.execution
        require(isinstance(proofs, dict) and proofs.keys() == {'bitget','gate'}
                and e.ids == e.authority.grant['accounts'] and e.ids.keys() == proofs.keys(),
                'WORKSPACE_SIGNER_MISMATCH')
        for leg in spec['legs']:
            venue = leg['venue']
            signer = getattr(e.bridges[venue], 'workspace_signer', None)
            require(signer and signer.matches(digest, e.ids[venue], proofs[venue]), 'WORKSPACE_SIGNER_MISMATCH')

    @contextmanager
    def grant_permit(self, row):
        op, e = self.operator, self.execution
        require(type(row) is dict and row.keys() == {'action','id','review','source','revision','runtime'}
                and row['action'] == 'workspace-grant-check', 'WORKSPACE_GRANT_UNVERIFIED')
        require(op.lock.acquire(timeout=.5), 'ACTION_IN_PROGRESS')
        try:
            fields = op.store.load()
            bound, job = self.current(fields), read_control(fields, COMMAND)
            require(bound and job and op.has_job(fields=fields) and bound['phase'] == 'PENDING'
                    and bound['decision'] == row['id'] == job['id'] and job['action'] in BIND_ACTIONS
                    and job['spec'] == bound['spec'] and bound['review'] == row['review']
                    and 0 <= e.clock() - job['createdAtMs'] < 60_000 and op.preference(fields=fields) == 'PAUSED'
                    and self.lease and self.lease[0] == job['id'] and 0 < self.lease[1]-e.clock() <= LEASE_MS,
                    'WORKSPACE_GRANT_UNVERIFIED')
            grant = e.authority.grant
            require(all(grant[key] == row[key] for key in ('source','revision','runtime')), 'WORKSPACE_GRANT_UNVERIFIED')
            approved = self.review(job['spec'],job['proofs'],fields,decision=job['id'])
            require(approved['scopeToken'] == job['scopeToken'] and approved['review'] == row['review'],
                    'WORKSPACE_GRANT_UNVERIFIED')
            yield dict(id=job['id'],review=approved['review'],status='PERMITTED',
                       until=min(self.lease[1],job['createdAtMs']+60_000))
        finally:
            op.lock.release()

    def review(self, spec, proofs, fields, *, decision=None, price_capital=False):
        op,e = self.operator,self.execution
        require(e.authority is not None and e.startup_complete, 'WORKSPACE_WORKER_NOT_READY')
        e.authority.check_managed_build(require_grant=False)
        marker = getattr(e.authority, 'workspace_install', None)
        if marker:
            require(marker.get('strategyId') == spec['id'] and marker.get('strategyRevision') <= spec['revision'],
                    'WORKSPACE_BINDING_CHANGED')
            if marker['strategyRevision'] == spec['revision']:
                require(marker['scopeDigest'] == challenge(spec), 'WORKSPACE_BINDING_CHANGED')
        require(op.preference(fields=fields)=='PAUSED' and not e.journal.active(fields=fields)
                and not e.journal.halt_reason(fields=fields) and not op.manual_group(fields=fields), 'WORKSPACE_WORKER_BUSY')
        if op.has_job(fields=fields):
            current_job = read_control(fields, COMMAND)
            require(current_job['action'] in BIND_ACTIONS and current_job['id'] == decision, 'WORKSPACE_WORKER_BUSY')
        bound = self.current(fields)
        require(not bound or bound['spec']['id']==spec['id'] and
                (bound['spec']['revision']<spec['revision'] or bound['spec']==spec), 'WORKSPACE_BINDING_CHANGED')
        self._check_keys(spec, proofs, challenge(spec))
        raw = e.authority.operating_limits
        selected = native_settings(spec)
        settings = {k:v for k,v in selected.items() if k!='riskLimits'}
        settings = strategy_settings(settings,raw)
        limits = ApprovedLimits.parse(raw)
        hedge = None
        if 'hedgePolicy' in spec or spec['templateId']==PAIR_TEMPLATE:
            from .production_risk import DEPTH_FIRST_HEDGE
            require(limits.hedge_policy == DEPTH_FIRST_HEDGE and
                    limits.close_at_first_venue == (spec['templateId']==PAIR_TEMPLATE)
                    and e._depth_first_enabled(), 'WORKSPACE_HEDGE_POLICY_MISMATCH')
            hedge = bounded_hedge_rules(settings)
        risks = dict(maxExposureUsdt=str(limits.max_exposure), maxRoundLossUsdt=str(limits.max_round_loss),
                     maxDailyLossUsdt=str(limits.max_daily_loss))
        requested = selected.get('riskLimits',risks)
        require(all(Decimal(risks[k])==Decimal(requested[k]) for k in risks), 'WORKSPACE_SEALED_LIMITS_CHANGED')
        preview = None
        if price_capital:
            e.review_workspace_capital(settings, limits, spec=spec)
            snapshot = e.workspace_market
            if hedge and snapshot:
                try:
                    rows = e.observed_opportunities(snapshot, settings=settings) if spec['templateId']!=PAIR_TEMPLATE else []
                    if rows:
                        preview = dict(observedAtMs=snapshot['received_at_ms'], directions=rows)
                except (ValueError, ArithmeticError, KeyError, ProductionBlocked):
                    pass  # Missing estimates cannot change the owner's reviewed trading policy.
        grant = e.authority.grant
        approval = approval_proposal(grant,raw)['id']
        current = (op.configured(fields=fields) or {}).get('version')
        token = sha256(canonical([challenge(spec),grant['source'],grant['runtime'],grant['revision'],approval,current])).hexdigest()
        if bound and decision==bound['decision'] and current==decision:
            # A crash after saving the new settings must resume precisely that same protected decision.
            require(bound.get('configurationReview') == [grant['source'],grant['runtime'],grant['revision'],approval],
                    'WORKSPACE_BINDING_CHANGED')
            token = bound['scopeToken']
        return dict(scopeToken=token,review=approval,ownerGrant=bool(e.authority.owner_grant),limits=risks,
                    hedge=hedge, quotePreview=preview)

    def run(self, job):
        op,e = self.operator,self.execution
        spec = job['spec']
        require(0 <= e.clock()-job['createdAtMs'] < 60_000,'PRODUCTION_START_REQUEST_EXPIRED')
        with op.lock,op.store.transaction():
            fields=op.store.load()
            bound=self.current(fields)
            require(bound and bound['decision']==job['id'] and read_control(fields,COMMAND)['id']==job['id'],
                    'WORKSPACE_BINDING_CHANGED')
            approval=self.review(spec,job['proofs'],fields,decision=job['id'])
            require(approval['scopeToken']==job['scopeToken'],'WORKSPACE_BINDING_CHANGED')
            selected = {k:v for k,v in native_settings(spec).items() if k!='riskLimits'}
            op.save_settings(job['id'],strategy_scope(e.authority.grant),strategy_settings(selected,e.authority.operating_limits))
            grant=e.authority.grant
            op.store.add(BINDING,canonical(dict(bound,configurationReview=[
                grant['source'],grant['runtime'],grant['revision'],approval['review']])))
        if e.authority.owner_grant is None:
            try:
                e.authority.load_managed_grant()
            except ProductionBlocked as error:
                if str(error) == 'PRODUCTION_MANAGED_GRANT_UNVERIFIED':
                    raise ProductionBlocked('WORKSPACE_AWAITING_OWNER_GRANT') from error
                raise
        e._revalidate_operator_start()
        self.require_current_permissions()
        with op.lock,op.store.transaction():
            fields=op.store.load()
            bound=self.current(fields)
            require(bound and bound['decision']==job['id'] and read_control(fields,COMMAND)['id']==job['id']
                    and op.preference(fields=fields)=='PAUSED' and not e.journal.active(fields=fields),
                    'WORKSPACE_BINDING_CHANGED')
            require(self.entry_allowed(fields),'WORKSPACE_LEASE_EXPIRED')
            finished=e.finished_exposure
            e.record_round_opening(job,bound['decision'],e.accounts)
            op.store.add(BINDING,canonical(dict(bound,phase='ACTIVE')))
            op.set_preference('RUN','WORKSPACE_OWNER_CONFIRMED')
            facts=dict(strategyId=spec['id'],strategyRevision=spec['revision'],strategyVersion=job['id'],runPreference='RUN')
            op._record(dict(job,status='DONE',reason=None,nextAtMs=None,evidence=facts))
            e.arm,e.resume_check_required=True,False
        with op.lock:
            if e.finished_exposure is finished:
                e.finished_exposure=None
        e._transition('WAITING',None)
        return facts

    def require_current_permissions(self):
        execution = self.execution
        for venue in ('bitget','gate'):
            identity, item = execution.key_scope_checks.get(venue, (None,{}))
            reusable = getattr(execution.authority, 'workspace_install', None) and item.get('state') == 'UNVERIFIED'
            require(identity==execution.ids[venue] and (item.get('state')=='VERIFIED' or reusable)
                    and 0 <= execution.clock()-item.get('checkedAtMs',0) <= 30_000, 'WORKSPACE_PERMISSION_UNVERIFIED')

    def entry_allowed(self, fields):
        bound = self.current(fields)
        if not bound:
            return not getattr(self.execution.authority, 'workspace_install', None)
        selected = self.operator.configured(fields=fields)
        return bool(selected and selected['version']==bound['decision'] and self.lease
                    and self.lease[0]==bound['decision'] and 0 < self.lease[1]-self.execution.clock() <= LEASE_MS)

    def check_outbound(self, plan, order, fields, *, cancel=False):
        bound = self.current(fields)
        if not bound:
            require(not getattr(self.execution.authority, 'workspace_install', None), 'WORKSPACE_BINDING_CHANGED')
            return
        require(plan and plan.get('strategyVersion') == bound['decision'], 'WORKSPACE_BINDING_CHANGED')
        request = (read_control(fields, RECEIPT + bound['decision']) or {}).get('request') or {}
        require(request.get('action') in BIND_ACTIONS and request.get('spec') == bound['spec'],
                'WORKSPACE_BINDING_CHANGED')
        if cancel:
            require(str(order.client_order_id) in plan['ids'] and any(o.client_order_id==order.client_order_id for o in self.execution.journal.recovery_orders()),
                    'PRODUCTION_HEDGE_CANCEL_UNVERIFIED')
            self._check_keys(bound['spec'],request.get('proofs'),challenge(bound['spec']))
            return
        settings = native_settings(bound['spec'])
        if 'hedgeFloorBp' in settings:
            require(plan.get('plannedHedge',{}).get('floorBp') == settings['hedgeFloorBp'],
                    'WORKSPACE_HEDGE_POLICY_MISMATCH')
        if bound['spec']['templateId']==PAIR_TEMPLATE or plan.get('pairedAction')=='CLOSE':
            from .paired_workflow import CLOSE, policy
            rules = policy(self,fields,bound)
            command = read_control(fields,CLOSE+bound['decision']) if rules['action']=='CLOSE' else bound['decision']
            require(plan.get('pairedAction')==rules['action'] and plan.get('pairedCommand')==command
                    and plan['firstVenue']==rules['first'] and (plan['buy'],plan['sell'])==(rules['buy'],rules['sell']),
                    'PAIRED_OWNERSHIP_UNVERIFIED')
            if str(order.client_order_id)==plan['ids'][0]:
                from .paired_sizing import authorized_first
                allowed=(authorized_first(rules,plan['pairedSizing'],plan['firstVenue'],order.quantity.as_decimal(),order.price.as_decimal())
                         if 'pairedSizing' in plan else order.quantity.as_decimal()==rules['quantity'])
                require(rules['canEnter'] and allowed,
                        'PAIRED_OWNERSHIP_UNVERIFIED')
        self._check_keys(bound['spec'], request.get('proofs'), challenge(bound['spec']))
        if str(order.client_order_id) == plan['ids'][0]:
            require(self.entry_allowed(fields), 'WORKSPACE_LEASE_EXPIRED')
