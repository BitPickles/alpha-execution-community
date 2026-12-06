"""One prepared Windows owner/workspace, using the same native operator and final writer."""
from hashlib import sha256
import json
import os
import re
import sys
from threading import Lock
from time import monotonic, time, time_ns

from account_center.vault import VaultError
from lib.local_paths import long_io
from monitoring.contracts import Problem
from .mac_readonly import _uid
from .production_authority import ProductionAuthority
from .production_controls import COMMAND, canonical, grant_review, read_control, require_current_remainder_consent
from .production_local import credential_message
from .production_policy import MARKETS
from .production_risk import ApprovedLimits, ProductionBlocked, require
from .windows_signed_transport import SignedWindowsCurl
from .windows_upgrade_scope import accepts_previous_build, original_approval
from .workspace_binding import BINDING, PAIR_TEMPLATE, NativeSigner, challenge, lease_challenge, native_settings, specification


WINDOWS_GRANT = 'openai:windows:workspace-owner-grant:v1'
INSTALL = 'workspace.dpapi'
SIGNERS = 'signers.dpapi'


def verified_package(package):
    from experiments.dashboard_v2.windows_launch_identity import ordinary_user
    from scripts.windows_workspace_release import WindowsExecutionPackage
    require(sys.platform == 'win32' and ordinary_user() and type(package) is WindowsExecutionPackage,
            'WINDOWS_EXECUTION_PACKAGE_REQUIRED')
    package.assert_execution_process()
    package.assert_current()
    return package


def build_identity(package):
    return dict(revision=package.revision,source=package.source_digest,runtime=package.runtime_digest,
                technical=package.technical_digest)


RISK_LIMITS = ('maxExposureUsdt','maxDailyLossUsdt','maxRoundLossUsdt')


def limits_for(spec, sealed_risks=None):
    settings = native_settings(spec)
    requested = settings.get('riskLimits')
    if sealed_risks is not None:
        require(type(sealed_risks) is dict and set(sealed_risks)==set(RISK_LIMITS) and
                (requested is None or requested==sealed_risks),'WORKSPACE_SEALED_LIMITS_CHANGED')
    risks = sealed_risks if sealed_risks is not None else requested
    require(risks is not None, 'WORKSPACE_INITIAL_LIMITS_REQUIRED')
    result = dict(risks,totalCapitalUsdt=settings['totalCapitalUsdt'],quoteByVenue=settings['quoteByVenue'])
    if 'hedgePolicy' in spec:
        result['hedgePolicy'] = spec['hedgePolicy']
    if spec.get('templateId') == PAIR_TEMPLATE:
        from .production_risk import DEPTH_FIRST_HEDGE
        result.update(hedgePolicy=DEPTH_FIRST_HEDGE,closeAtFirstVenue=True)
    ApprovedLimits.parse(result)
    return result


class WindowsProductionAuthority(ProductionAuthority):
    def __init__(self, private, package, stop, accounts):
        self.package = verified_package(package)
        self.private, self.stop = private, stop
        self.state = private.directory
        record = private.load(INSTALL)
        self.install_build = record['build']
        self.upgraded = accepts_previous_build(self.install_build,package)
        require(self.install_build==build_identity(package) or self.upgraded, 'WINDOWS_WORKSPACE_BUILD_CHANGED')
        spec = specification(record['strategy'])
        self.accounts,self.spec = accounts,spec
        self._lease_until,self._lease_lock = 0,Lock()
        self._lease_deadline = 0.
        self.signers = {}
        self.identity = record['id']
        require(record['schema']==1 and isinstance(self.identity,str) and re.fullmatch('[a-f0-9]{32}',self.identity)
                and record['scope']==challenge(spec), 'WINDOWS_WORKSPACE_SCOPE_INVALID')
        self.operating_limits = limits_for(spec,record.get('sealedRiskLimits') if record.get('rotates') else None)
        self.limits = ApprovedLimits.parse(self.operating_limits)
        self.workspace_install = dict(schema=1, source=package.source_digest, strategyId=spec['id'],
                                     strategyRevision=spec['revision'], scopeDigest=record['scope'])
        self.config_hash = sha256(long_io(private.file(INSTALL)).read_bytes()).digest()
        self.revision, self.pid = package.revision, os.getpid()
        self.wall, self.monotonic = time(), monotonic()
        self.grant = dict(build_identity(package),scope=MARKETS)
        self.live = self.managed = self.preflight = True
        self.closed = self.claimed = self.restart_read_only = self.close_only = False
        self.recovery_buy = self.operator = None
        self._stored_grant = None
        self._grant_blob = None

    def connect(self):
        from .venue_execution import SignedSpotBridge
        digest = challenge(self.spec)
        try:
            # A copied, revoked, or replaced account record cannot restore the native signers after restart.
            with self.accounts.hold_live_legs(self.spec['legs'],challenge=digest) as proofs:
                sealed = self.private.load(SIGNERS)
                require(sealed['install']==self.identity and sealed['scope']==self.workspace_install['scopeDigest']
                        and credential_message(sealed['credentials']) and sealed['accounts'].keys()==MARKETS.keys()
                        and all(_uid(uid)==uid for uid in sealed['accounts'].values()), 'WINDOWS_WORKSPACE_SIGNERS_UNVERIFIED')
                self.grant['accounts'] = sealed['accounts'].copy()
                self.signers = {v:NativeSigner(v,creds) for v,creds in sealed['credentials'].items()}
                self._check_proofs(digest,proofs)
        except (Problem,VaultError):
            raise ProductionBlocked('WORKSPACE_PERMISSION_UNVERIFIED') from None
        exchange = self.package.exchange()
        return {v:SignedSpotBridge(v,exchange,creds,authority=self,production=True)
                for v,creds in sealed['credentials'].items()}

    def transport_diagnostics(self):
        return SignedWindowsCurl(self.package, before_send=self._signer_at_dispatch)

    def remainder_transport_diagnostics(self):
        approval = self.recovery_buy
        def verify_dispatch():
            execution = self.operator.execution
            try:
                fields = self.operator.store.load()
                job = read_control(fields,COMMAND) or {}
                binding = self.operator.workspace.current(fields) or {}
                group = execution.journal.active(fields=fields) or {}
                sent = group.get('recoveryBuy') or {}
                require(self.recovery_buy is approval and self.owner_grant is not None
                        and job.get('action')=='recover' and job.get('status') in ('CHECKING','WAITING')
                        and job.get('id')==sent.get('requestId')==approval['requestId']
                        and job.get('review')==sent.get('review')==approval['review']
                        and group.get('group')==approval['group'] and binding.get('phase')=='ACTIVE'
                        and binding['decision']==group.get('strategyVersion') and
                        self.operator.preference(fields=fields)=='PAUSED','PRODUCTION_HEDGE_REVIEW_CHANGED')
                now = execution.clock()
                require_current_remainder_consent(job['createdAtMs'],now)
                window = approval.get('dispatchWindow')
                require(window and window[0]<=now<=window[1],'PRODUCTION_FINAL_BOOK_EXPIRED')
                self._signer_at_dispatch()  # Do not renew after the wire attempt was recorded.
            except ProductionBlocked as error:
                execution.journal.block_remainder_dispatch(approval,str(error))
                raise ProductionBlocked('PRODUCTION_REMAINDER_DISPATCH_STOPPED') from None
        return SignedWindowsCurl(self.package,before_send=verify_dispatch)

    def require_current_credentials(self):
        self._account_lease()

    def _signer_at_dispatch(self):
        require(not self.closed and not self.stop.is_set() and 0 < self._lease_until-time_ns()//1_000_000 <= 1600
                and monotonic()<self._lease_deadline,'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED')

    def _check_proofs(self, digest, proofs):
        require(self.signers.keys()==proofs.keys()==MARKETS.keys() and all(
            signer.matches(digest,self.grant['accounts'][v],proofs[v]) for v,signer in self.signers.items()),
            'WORKSPACE_SIGNER_MISMATCH')

    def _account_lease(self):
        require(not self.stop.is_set() and not self.closed,'PRODUCTION_AUTHORITY_CLOSED')
        with self._lease_lock:
            now = time_ns()//1_000_000
            if 200 < self._lease_until-now <= 1600 and monotonic()<self._lease_deadline:
                return
            expires = now+1600
            deadline = monotonic()+1.6
            digest = lease_challenge(self.spec,expires)
            try:
                with self.accounts.hold_live_legs(self.spec['legs'],challenge=digest,lease_until_ms=expires) as proofs:
                    self._check_proofs(digest,proofs)
            except (Problem,VaultError):
                raise ProductionBlocked('WORKSPACE_CREDENTIAL_SIGNING_REQUIRED') from None
            require(time_ns()//1_000_000 < expires,'WORKSPACE_LEASE_EXPIRED')
            self._lease_until = expires
            self._lease_deadline = deadline

    def check_managed_build(self, *, require_grant):
        require(not self.closed and not self.stop.is_set() and os.getpid()==self.pid
                and abs((time()-self.wall)-(monotonic()-self.monotonic))<2, 'PRODUCTION_RUNTIME_IDENTITY_CHANGED')
        self.package.assert_current()
        require(sha256(long_io(self.private.file(INSTALL)).read_bytes()).digest()==self.config_hash,
                'WINDOWS_WORKSPACE_BINDING_CHANGED')
        if require_grant:
            require(self.owner_grant is not None, 'PRODUCTION_MANAGED_GRANT_UNVERIFIED')

    @property
    def owner_grant(self):
        if self.operator is None:
            return None
        fields = self.operator.store.load()
        bound = read_control(fields, BINDING)
        blob = fields.get(WINDOWS_GRANT)
        if not blob or not bound:
            return None
        if blob != self._grant_blob:
            try:
                self._stored_grant = json.loads(self.private.vault.unseal(blob, self.private._binding(self.identity+'-owner-grant')))
            except (ValueError,VaultError):
                if not self.upgraded:
                    raise
                self._stored_grant = None
            self._grant_blob = blob
        record = self._stored_grant
        if not isinstance(record,dict):
            return None
        if not isinstance(bound,dict) or not isinstance(bound.get('spec'),dict):
            return None
        expected = dict(installation=self.identity,build=build_identity(self.package),review=bound.get('review'),
                        decision=bound.get('decision'),strategyId=bound['spec'].get('id'),revision=bound['spec'].get('revision'))
        if record==expected:
            return record
        if self.upgraded and record==dict(expected,build=self.install_build):
            try:
                if original_approval(self,fields,bound):
                    return record
            except (KeyError,TypeError,ValueError,ProductionBlocked):
                return None  # Preserve access to the native ledger when the old approval cannot be authenticated.
        return None

    def load_managed_grant(self):
        self.check_managed_build(require_grant=True)

    def authorize(self, review, identifier):
        require(self.operator is not None and type(identifier) is str and re.fullmatch('[a-f0-9]{32}',identifier)
                and type(review) is str and re.fullmatch('[a-f0-9]{64}',review), 'WORKSPACE_GRANT_UNVERIFIED')
        self.check_managed_build(require_grant=False)
        current = sha256(canonical(grant_review(self.grant,self.operating_limits))).hexdigest()
        require(review==current,'AUTHORIZATION_REVIEW_CHANGED')
        request = dict(action='workspace-grant-check',id=identifier,review=review,
                       **{k:self.grant[k] for k in ('source','runtime','revision')})
        with self.operator.workspace.grant_permit(request) as permit:
            bound = self.operator.workspace.current(self.operator.store.load())
            record = dict(installation=self.identity,build=build_identity(self.package),review=review,decision=identifier,
                          strategyId=bound['spec']['id'],revision=bound['spec']['revision'])
            blob = self.private.vault.seal(canonical(record),self.private._binding(self.identity+'-owner-grant'))
            with self.operator.store.transaction():
                require(self.operator.execution.clock()<permit['until'], 'WORKSPACE_GRANT_UNVERIFIED')
                if self.owner_grant is None:
                    self.operator.store.add(WINDOWS_GRANT,blob)
        return {'status':'AUTHORIZED'}

    def read_recovery_request(self):
        # Windows recovery has its own durable, group-scoped operator requests.
        return None

    def require(self, action):
        require(action in ('read','submit','cancel') and not self.closed and not self.stop.is_set()
                and self.pid==os.getpid(), 'PRODUCTION_AUTHORITY_CLOSED')
        if action=='read':
            self.package.assert_current()
            self._account_lease()
            return
        self._account_lease()
        self.check_managed_build(require_grant=True)
        if action=='cancel':
            self.require_strategy_cancel()
        elif self.recovery_buy is not None:
            self._require_recovery_buy()
        else:
            require(self.operator.preference()=='RUN','PRODUCTION_OPERATOR_PAUSED')
