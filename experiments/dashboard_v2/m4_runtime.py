"""Serve protected M4 status and owner-only controls to Dashboard V2."""

from contextlib import closing, nullcontext
from hashlib import sha256
from hmac import compare_digest
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic, time_ns
from urllib.parse import parse_qsl

from .m4_launch_owner import DURATIONS, OWNER_UID
from .m4_launch_policy import launch_readiness
from .m4_strategy_evidence import scope_checks
from .m4_original_reads import API as ORIGINAL_READS_API, OriginalReads
from .m4_read_observation import DeviceReadReceipts, receipt_scope
from .m4_group_ledger import DeviceGroupLedger, native_group_records
from .operations_state import original_read_failure
from .m4_observation_export import ObservationFailure, observation_projection
from .m4_native_launch import (start_with_macos, install_with_macos, update_with_macos, update_depth_first_with_macos,
                               update_first_venue_close_with_macos)
from experiments.openai_arbitrage.production_local import CONTROL, operator_rpc
from monitoring.api import PREFIX as MONITOR_PREFIX
from monitoring.auth import Principal
from monitoring.contracts import Problem
from monitoring.runtime import from_args as monitor_runtime

from .m4_arguments import PORT, argument_parser
from .server import LoopbackPreviewServer, MIME_TYPES, PREVIEW_READS, PreviewHandler, STATIC, STATIC_PATH
from .native_workspace import attach_workspace, installed_runtime, serve_workspace
from .strategy_catalogue import strategy_catalogue
from .frontend_delivery import FrontendDelivery, shell_pages


RELEASE_FILE = '.m4-dashboard-release.json'
MAX_STATUS_BYTES = 131_072
MAX_LEDGER_BYTES = 524_288
OWNER_ACCESS = Path('/Library/AlphaExecutionCommunity/openai-dashboard-owner.access')
RECOVERY_EVIDENCE = Path.home() / 'Library/Application Support/AlphaExecutionCommunity/OpenAIRecoveryEvidence'
FIELDS = {
    'schema', 'source', 'mode', 'sourceRevision', 'state', 'executionState', 'durableHalt',
    'executionReason', 'lastSampleAtMs', 'liveEnabled', 'writeEnabled', 'orderChannel',
    'strategy', 'accountObservedAtMs', 'accounts', 'balances', 'orders', 'fills',
    'recentFills', 'exposureUsdt', 'exposureQuantity', 'unfinishedPair', 'todayPnlUsdt', 'todayPnlTimezone',
    'realizedPnlUsdt', 'fees', 'markets', 'opportunities', 'events', 'gateKeyScope', 'keyScopeChecks',
    'rules', 'approvedCapitalUsdt', 'approvedDailyLossUsdt', 'approvedExposureUsdt',
    'approvedRoundLossUsdt', 'approvedQuoteByVenue', 'nativeStartup', 'startedAtMs',
    'nautilusVersion', 'pid', 'supervisorPid', 'samples', 'validSamples', 'blockers',
    'nextReadRetryAtMs', 'sampleIntervalMs', 'invalidSampleReasons', 'marketRetryMaxSeconds',
    'opportunityFunnel', 'lossPauseUntilMs',
    'executionExpected', 'orderChannelAlert', 'orderChannelAlertHistory', 'balanceMismatch',
    'operator', 'authorization', 'balanceReview',
    'hedgeProfitShortfallLimitUsdt', 'hedgeProfitShortfallRemainingUsdt',
}


class StatusUnavailable(ValueError):
    pass


class StatusTimeout(StatusUnavailable):
    pass


class StatusMissing(StatusUnavailable):
    pass


class StatusForbidden(StatusUnavailable):
    pass


def update_ready(status, *, depth_first=False):
    status = status or {}
    now = time_ns()//1_000_000
    for key,age in (('lastSampleAtMs',15_000),('accountObservedAtMs',30_000)):
        stamp = status.get(key)
        if type(stamp) is not int or not 0<=now-stamp<=age:
            return False
    operator = status.get('operator') or {}
    job = operator.get('job') or {}
    quantity = status.get('exposureQuantity')
    flat = (status.get('unfinishedPair') is None and not status.get('durableHalt')
            and isinstance(quantity,str) and re.fullmatch(r'0(?:\.0+)?',quantity) is not None)
    pair = status.get('unfinishedPair') or {}
    recovery = operator.get('recovery') or {}
    stopped_pair = (depth_first and status.get('mode')=='PROTECTED_READ_ONLY'
                    and status.get('executionState')=='FROZEN' and status.get('writeEnabled') is False
                    and status.get('durableHalt')=='PRODUCTION_HEDGE_TERMS_REJECTED'
                    and operator.get('preference')=='PAUSED' and recovery.get('action')=='CHECK'
                    and pair.get('state')=='RECOVERY_REQUIRED' and pair.get('failedChecks')==['DEPTH_INSUFFICIENT']
                    and pair.get('sell')=='bitget' and pair.get('buy')=='gate' and recovery.get('venue')=='gate'
                    and isinstance(quantity,str) and re.fullmatch(r'-[0-9]+\.[0-9]{4}',quantity) is not None
                    and quantity[1:]==recovery.get('quantity')==pair.get('confirmedFirstFill'))
    return (operator.get('technicalReady') is True and job.get('status') not in ('CHECKING','WAITING')
            and type(status.get('orders')) is int and status['orders']==0
            and (flat or stopped_pair) and not status.get('balanceMismatch')
            and status.get('accounts')=={'bitget':'已核对','gate':'已核对'})


def reject_constant(_value):
    raise StatusUnavailable


def _read_observer(path, authorization, limit):
    connection = HTTPConnection('127.0.0.1', 8803, timeout=2)
    try:
        connection.request('GET', path, headers={'Accept': 'application/json',
                                                           'Authorization': authorization})
        response = connection.getresponse()
        if response.status == 401:
            return None
        if response.status == 403:
            raise StatusForbidden
        if response.status == 404:
            raise StatusMissing
        if response.status == 504:
            raise StatusTimeout
        if response.status != 200 or response.headers.get_content_type() != 'application/json':
            raise StatusUnavailable
        payload = response.read(limit + 1)
        if len(payload) > limit:
            raise StatusUnavailable
        return json.loads(payload, parse_constant=reject_constant)
    except StatusUnavailable:
        raise
    except TimeoutError:
        raise StatusTimeout from None
    except (OSError, HTTPException, ValueError):
        raise StatusUnavailable from None
    finally:
        connection.close()


def _verified_source(status, source):
    return (type(status) is dict and type(status.get('schema')) is int and status['schema'] == 1
            and status.get('source') == source and isinstance(status.get('sourceRevision'), str)
            and re.fullmatch(r'[0-9a-f]{40}', status['sourceRevision']))


def read_status(authorization):
    """Forward only the browser's access token to the fixed local observer."""
    return public_status(_read_observer('/api/runtime', authorization, MAX_STATUS_BYTES))


def public_status(status):
    if status is None:
        return None
    if (not _verified_source(status, 'M4_SIGNED_SPOT_RUNTIME')
                or status.get('mode') not in ('PROTECTED_READ_ONLY', 'PROTECTED_EXECUTION')
                or type(status.get('lastSampleAtMs')) is not int
                or type(status.get('liveEnabled')) is not bool or type(status.get('writeEnabled')) is not bool
                or (status['writeEnabled'] and not status['liveEnabled'])
                or (status['mode'] == 'PROTECTED_READ_ONLY' and (status['liveEnabled'] or status['writeEnabled']))):
        raise StatusUnavailable
    public = {key: value for key, value in status.items() if key in FIELDS}
    if 'keyScopeChecks' in public:
        public['keyScopeChecks'] = scope_checks(status)
    failure = status.get('lastRequestFailure')
    if (type(failure) is dict and failure.get('venue') in ('bitget', 'gate')
            and failure.get('method') == 'GET' and type(failure.get('atMs')) is int
            and 0 < failure['atMs'] <= status['lastSampleAtMs']):
        http = failure.get('httpStatus')
        public['lastReadFailure'] = dict(venue=failure['venue'], atMs=failure['atMs'],
                                         httpStatus=http if type(http) is int and 400 <= http <= 599 else None)
        original = original_read_failure(status)
        if original:
            public['lastReadFailure'] = original
    return public


def read_local_observation(read_receipts=None, group_ledger=None):
    """Read the local worker using the installation's owner identity and fixed loopback address."""
    from scripts.open_openai_production_dashboard_m4 import owner_access

    try:
        status = read_status('Bearer ' + owner_access())
    except (StatusForbidden, PermissionError, SystemExit):
        raise ObservationFailure(403) from None
    except (StatusMissing, FileNotFoundError):
        raise ObservationFailure(404) from None
    except StatusTimeout:
        raise ObservationFailure(504) from None
    except (StatusUnavailable, OSError):
        raise ObservationFailure(503) from None
    if status is None:
        raise ObservationFailure(403)
    if read_receipts is not None:
        receipt = read_receipts.latest(status)
        if receipt is not None:
            status['originalReadReceipt'] = receipt
    if group_ledger is not None:
        records = group_ledger.latest(status)
        if records is not None:
            status['groupLedger'] = records
    return observation_projection(status)


def read_operator_receipt(authorization, identifier):
    if not isinstance(identifier, str) or not re.fullmatch('[a-f0-9]{32}', identifier):
        raise ValueError('INVALID_REQUEST')
    data = _read_observer('/api/operator-receipts/' + identifier, authorization, 4096)
    if data is None:
        return None
    # A worker without receipt support can return a generic 404. Only a verified lookup can establish absence.
    if type(data) is not dict or data.keys() != {'id', 'state', 'receipt'} or data['id'] != identifier:
        raise StatusUnavailable
    result = data['receipt']
    if data['state'] == 'NOT_FOUND' and result is None:
        return data
    if (data['state'] != 'RECORDED' or type(result) is not dict or result.get('id') != identifier
            or result.get('status') not in ('CHECKING', 'WAITING', 'DONE', 'BLOCKED', 'INTERRUPTED')
            or not isinstance(result.get('action'), str)):
        raise StatusUnavailable
    return data


def read_ledger(authorization):
    return public_ledger(_read_observer('/api/ledger', authorization, MAX_LEDGER_BYTES))


def _curve_points(points):
    return [dict(atMs=p['atMs'], valueUsdt=p['valueUsdt']) for p in points[-721:]
            if isinstance(p, dict) and type(p.get('atMs')) is int and 0 < p['atMs'] < 2**53
            and isinstance(p.get('valueUsdt'), str) and len(p['valueUsdt']) <= 128
            and re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', p['valueUsdt'])]


def public_ledger(ledger):
    if ledger is None:
        return None
    if not _verified_source(ledger, 'M4_PROTECTED_NATIVE_DASHBOARD'):
        raise StatusUnavailable
    public = {key: ledger.get(key) for key in ('sourceRevision', 'production', 'acceptance', 'reservedUsdt', 'equity')}
    public['equityBasis'] = 'SHARED_ACCOUNT_REFERENCE'
    if ledger.get('ledgerScope') == 'CURRENT_WORKSPACE':
        public.update(ledgerScope='CURRENT_WORKSPACE', acceptance=None)
        curve = ledger.get('strategyEquity')
        if (isinstance(curve, dict) and isinstance(curve.get('id'), str)
                and re.fullmatch(r'ls-[0-9a-f]{32}', curve['id']) and type(curve.get('revision')) is int
                and curve['revision'] > 0 and isinstance(curve.get('points'), list)):
            basis = curve.get('basis', 'SHARED_ACCOUNT_REFERENCE')
            if basis in ('STRATEGY_NET_CHANGE','SHARED_ACCOUNT_REFERENCE'):
                scoped = dict(id=curve['id'], revision=curve['revision'], basis=basis, points=_curve_points(curve['points']))
                reference = curve.get('reference')
                if (basis=='STRATEGY_NET_CHANGE' and isinstance(reference,dict)
                        and reference.get('basis')=='SHARED_ACCOUNT_REFERENCE' and isinstance(reference.get('points'),list)):
                    scoped['reference'] = dict(basis=reference['basis'], points=_curve_points(reference['points']))
                if curve.get('waitingFor') in ('ACCOUNT','EXECUTION_OR_MARKET','OPENING_OR_FEES','ORIGINAL_OR_FEES','OPEN_GROUP'):
                    scoped['waitingFor'] = curve['waitingFor']
                public['strategyEquity'] = scoped
    return public


def read_active_group_ledger(scope):
    from scripts.open_openai_production_dashboard_m4 import owner_access

    authorization = 'Bearer ' + owner_access()
    ledger = read_ledger(authorization)
    if ledger is None or ledger.get('sourceRevision') != scope[1]:
        return None
    observed = time_ns() // 1_000_000
    if receipt_scope(read_status(authorization)) != scope:
        return None
    return native_group_records(ledger, scope, observed)


def _owner_order_receipt(group):
    if not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_NONBLOCK'):
        return None
    path = RECOVERY_EVIDENCE / f'{group}-latest-readonly.json'
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER_UID
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                return None
            raw = file.read(8193)
        if len(raw) > 8192:
            return None
        return json.loads(raw, parse_constant=reject_constant)
    except (OSError, ValueError):
        return None


def original_order_audit(status):
    """Show owner-local read evidence for the active group without changing activation checks."""
    recovery = (status.get('operator') or {}).get('recovery') or {}
    group = recovery.get('group')
    pending = status.get('unfinishedPair') or {}
    if (not isinstance(group, str) or not re.fullmatch(r'grp-[a-f0-9]{20}', group) or
            'group' in pending and pending['group'] != group):
        return None
    report = _owner_order_receipt(group)
    if (type(report) is not dict or report.get('group') != group or report.get('sourceRevision') != status['sourceRevision']
            or report.get('status') != 'BITGET_READONLY_CAPTURE' or type(report.get('endMs')) is not int
            or type(status.get('lastSampleAtMs')) is not int or not 0 < report['endMs'] <= status['lastSampleAtMs']
            or type(report.get('checks')) is not dict or type(report.get('details')) is not dict):
        return None
    checks = {}
    for name in ('open', 'history', 'fills', 'PREOPAI', 'USDT', 'BGB'):
        row = report['checks'].get(name)
        if type(row) is not dict or row.get('status') != 'PASS':
            continue
        if not all(type(row.get(key)) is int and row[key] >= 0 for key in ('pages', 'rows')):
            continue
        checks[name] = {key: row[key] for key in ('status', 'pages', 'rows')}
        if type(row.get('firstPageBlocksRecovery')) is bool:
            checks[name]['firstPageBlocksRecovery'] = row['firstPageBlocksRecovery']
        for key in ('pairRows', 'dealtInRows'):
            if type(row.get(key)) is int and 0 <= row[key] <= row['rows']:
                checks[name][key] = row[key]
        amount = row.get('tradedIn')
        if isinstance(amount, str) and re.fullmatch(r'[0-9]{1,20}(?:\.[0-9]{1,20})?', amount):
            checks[name]['tradedIn'] = amount
        if name == 'fills' and type(row.get('otherSymbols')) is dict:
            count = row['otherSymbols'].get('USDCUSDT')
            if type(count) is int and 0 <= count <= row['rows']:
                checks[name]['otherSymbols'] = {'USDCUSDT': count}
    details = report['details']
    business_code = details.get('businessCode')
    http_status = details.get('httpStatus')
    exposure = report.get('groupExposureQuantity')
    return dict(endMs=report['endMs'], checks=checks,
                gateOpenZero=report.get('gateOpenZero') is True,
                groupExposureQuantity=exposure if isinstance(exposure, str) and re.fullmatch(r'[0-9]{1,12}\.[0-9]{1,12}', exposure) else None,
                details=dict(httpStatus=http_status if type(http_status) is int and 400 <= http_status <= 599 else None,
                             found=details.get('status') == 'FOUND',
                             businessCode=business_code if isinstance(business_code, str) and re.fullmatch(r'[0-9]{5}', business_code) else None))


def dispatch_operator(authorization, data):
    live_action = data.get('action')
    if live_action in ('continue','test-strategy') and 'strategyVersion' in data:
        if (data.keys() != {'action','id','strategyVersion','previousJob'}
                or any(type(data[key]) is not str or not re.fullmatch('[a-f0-9]{32}',data[key])
                       for key in ('id','strategyVersion'))
                or data['previousJob'] is not None and (type(data['previousJob']) is not str
                     or not re.fullmatch('[a-f0-9]{32}',data['previousJob']))):
            return 400,dict(status='BLOCKED',reason='INVALID_REQUEST')
        status = read_status(authorization) or {}
        operator = status.get('operator') or {}
        latest = operator.get('job') or {}
        # The protected worker owns receipts, including retries after a lost HTTP response.
        if latest.get('id') != data['id']:
            settings = operator.get('strategySettings') or {}
            recorded = status.get('authorization') or {}
            review = recorded.get('review') or {}
            stamp = status.get('lastSampleAtMs')
            if (type(stamp) is not int or not 0<=time_ns()//1_000_000-stamp<=15_000
                    or settings.get('version') != data['strategyVersion']
                    or operator.get('strategySettingsValid') is not True
                    or not settings.get('scope') or settings['scope'] != operator.get('strategyScope')
                    or operator.get('technicalReady') is not True
                    or recorded.get('state') not in ('REVIEW','ACTIVE')):
                return 409,dict(status='BLOCKED',reason='PRODUCTION_STRATEGY_SETTINGS_CHANGED')
            if data['previousJob'] != latest.get('id'):
                return 409,dict(status='BLOCKED',reason='PRODUCTION_CONTROL_STATE_CHANGED')
            if status.get('unfinishedPair') is not None or operator.get('preference') != 'PAUSED':
                return 409,dict(status='BLOCKED',reason='PRODUCTION_ORIGINAL_RECOVERY_REQUIRED')
            if recorded.get('state') == 'REVIEW':
                if live_action == 'test-strategy':
                    return 409,dict(status='BLOCKED',reason='PRODUCTION_MANAGED_GRANT_UNVERIFIED')
                # Use the installed root broker and the verified binding already shown in the settings.
                try:
                    applied = operator_rpc(dict(action='authorize',review=review['id']))
                except (OSError,ValueError,KeyError):
                    raise StatusUnavailable from None
                if applied.get('status') != 'AUTHORIZED':
                    return 409,applied
    if data.get('action')=='authorize':
        if data.keys()!={'action','review'} or type(data['review']) is not str or not re.fullmatch('[a-f0-9]{64}',data['review']):
            return 400,{'status':'BLOCKED','reason':'INVALID_REQUEST'}
        status = read_status(authorization)
        proposal = (status or {}).get('authorization',{}).get('review',{})
        if proposal.get('id')!=data['review'] or not (status or {}).get('operator',{}).get('technicalReady'):
            return 409,{'status':'BLOCKED','reason':'AUTHORIZATION_REVIEW_CHANGED'}
        try:
            result = operator_rpc(data)
        except (OSError,ValueError):
            raise StatusUnavailable from None
        return (200 if result.get('status')=='AUTHORIZED' else 409),result
    connection = HTTPConnection('127.0.0.1',8803,timeout=4)
    try:
        connection.request('POST','/api/operator',body=json.dumps(data).encode(),headers={
            'Authorization':authorization,'Content-Type':'application/json'})
        response = connection.getresponse()
        raw = response.read(4097)
        if len(raw)>4096 or response.status not in (200,202,400,401,409,503):
            raise StatusUnavailable
        return response.status,json.loads(raw)
    except (OSError,HTTPException,ValueError):
        raise StatusUnavailable from None
    finally:
        connection.close()


def _owner_control_access(authorization):
    if sys.platform != 'darwin' or os.getuid() != os.geteuid() or os.getuid() != OWNER_UID:
        return False
    try:
        if os.stat('/dev/console').st_uid != OWNER_UID:
            return False
        with os.fdopen(os.open(OWNER_ACCESS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER_UID
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o400):
                return False
            token = file.read(66)
    except OSError:
        return False
    return (re.fullmatch(rb'[0-9a-f]{64}\n', token) is not None
            and compare_digest(authorization.encode('ascii'), b'Bearer ' + token[:-1]))


def _workspace_owner_access(authorization):
    if _owner_control_access(authorization):
        return True
    from scripts.open_openai_production_dashboard_m4 import workspace_access
    try:
        return compare_digest(authorization,'Bearer '+workspace_access())
    except (OSError,ValueError):
        return False


class M4RuntimeHandler(PreviewHandler):
    @property
    def execution(self):
        return self.server.workbench_platform or sys.modules[__name__]

    def _group_snapshot(self, authorization, group):
        if not isinstance(group,str) or not re.fullmatch(r'grp-[0-9a-f]{20}',group):
            return None
        lookup = getattr(self.execution,'read_group_status',None) or getattr(
            getattr(self.server,'live_strategy_driver',None),'read_group_status',None)
        snapshot = lookup(authorization,group) if lookup else self.execution.read_status(authorization)
        scope = receipt_scope(snapshot)
        return snapshot if scope and scope[0]==group else None

    def _authorization(self):
        headers = self.headers.get_all('Authorization') or []
        if len(headers) != 1 or not re.fullmatch(r'Bearer [0-9a-f]{64}', headers[0]):
            return None
        authorization = headers[0]
        if (self.server.workbench_platform is None and sys.platform == 'darwin' and self.server.native_launch
                and (self.server.workspace_bound is None or self.server.workspace_bound())
                and getattr(self.server, 'operations', None) is not None and not _owner_control_access(authorization)
                and _workspace_owner_access(authorization)):
            from scripts.open_openai_production_dashboard_m4 import owner_access
            try:
                return 'Bearer ' + owner_access()
            except (OSError, ValueError, SystemExit):
                pass
        return authorization

    def _market_monitor(self, target):
        if not self._same_origin():
            self._json(403, {'error': '仅允许本机 Dashboard 来源'})
            return
        authorization = self._authorization()
        try:
            principal = (Principal('3D', 'owner') if authorization and self.execution._owner_control_access(authorization)
                         else self.server.monitoring.auth.authenticate(self.headers))
        except Problem as error:
            self._json(error.status, {'error': str(error)})
            return
        self._monitoring(target, principal=principal)

    def do_GET(self):
        if not self._same_origin():
            self._json(403, {'error': '仅允许本机 Dashboard 来源'})
            return
        try:
            target = self._target()
            host = self.server.workbench_platform
            launch_identity = host.launcher_identity if host is not None else getattr(self.server, 'launcher_identity', None)
            if launch_identity is not None and target.path == '/api/operations/v1/launcher-identity':
                match = re.fullmatch('challenge=([0-9a-f]{64})', target.query)
                if match is None:
                    self._json(400, {'error': '启动身份查询无效。'})
                else:
                    self._json(200, launch_identity(match[1], self.server.server_port))
                return
            if host is not None and target.path == '/api/dashboard/v1/launch-identity' and not target.query:
                identity = getattr(self.server, 'windows_identity', None)
                self._json(200 if identity else 404, identity or {'error': '当前入口尚未登记。'})
                return
            bound = self.server.workspace_bound
            if (bound is not None and target.path.startswith('/api/live/') and not bound()
                    and target.path != '/api/live/control'):
                self._json(409, {'status': 'BLOCKED', 'reason': 'WORKSPACE_WORKER_UNAVAILABLE'})
                return
            if getattr(self.server, 'operations', None) is not None:
                if target.path == '/demo':
                    params = parse_qsl(target.query, keep_blank_values=True, max_num_fields=5)
                    allowed = {'scenario', 'demo', 'mode', 'fault', 'layout'}
                    if len(dict(params)) == len(params) and all(
                            k in allowed and re.fullmatch('[a-z0-9-]{1,32}', v) for k, v in params):
                        self._page('demo')
                    else:
                        self._json(400, {'error': '演示参数无效。'})
                    return
                if target.path in PREVIEW_READS:
                    return super().do_GET()
            if serve_workspace(self, target, self.execution._workspace_owner_access):
                return
            if target.path.startswith(MONITOR_PREFIX) and self.server.monitoring is not None:
                self._market_monitor(target)
            elif target.query:
                self._json(404, {'error': '无此运行监控路径'})
            elif target.path in ('/api/observation-devices', '/v1/observation'):
                self._json(404, {'error': '无此工作台路径'})
            elif self.server.native_launch and target.path.startswith('/api/live/groups/'):
                authorization = self._authorization()
                if not authorization or not self.execution._owner_control_access(authorization):
                    self._json(401,{'status':'LOCAL_OWNER_REQUIRED'})
                    return
                match = re.fullmatch(r'/api/live/groups/(grp-[0-9a-f]{20})/runtime',target.path)
                snapshot = self._group_snapshot(authorization,match[1]) if match else None
                self._json(200 if snapshot else 404,snapshot or {'status':'GROUP_NOT_CURRENT'})
            elif self.server.native_launch and target.path.startswith(ORIGINAL_READS_API + '/'):
                scope = re.fullmatch(r'(grp-[a-f0-9]{20})/([a-f0-9]{40})(?:/([a-f0-9]{32}))?',
                                     target.path.removeprefix(ORIGINAL_READS_API + '/'))
                authorization = self._authorization()
                if not authorization or not self.execution._owner_control_access(authorization):
                    self._json(401, {'status': 'LOCAL_OWNER_REQUIRED'})
                elif not scope:
                    self._json(400, {'status': 'INVALID_REQUEST'})
                else:
                    try:
                        self._json(200, {'receipt': self.server.original_reads.latest(*scope.groups()),
                                         'component': self.server.original_reads.component()})
                    except (OSError, sqlite3.Error):
                        self._json(503, {'status': 'ORIGINAL_READS_UNAVAILABLE'})
            elif self.server.native_launch and (match := re.fullmatch(r'/api/live/receipts/([a-f0-9]{32})', target.path)):
                authorization = self._authorization()
                if not authorization or not self.execution._owner_control_access(authorization):
                    self._json(401, {'status': 'LOCAL_OWNER_REQUIRED'})
                    return
                receipt_reader = self.execution.read_operator_receipt
                if self.server.workbench_platform is None:
                    receipt_reader = getattr(getattr(self.server,'live_strategy_driver',None),'read_operator_receipt',receipt_reader)
                result = receipt_reader(authorization,match[1])
                if result is None:
                    self._json(401, {'status': 'LOCAL_OWNER_REQUIRED'})
                else:
                    self._json(200, result)
            elif target.path in ('/api/runtime', '/api/ledger'):
                authorization = self._authorization()
                if bound is not None and not bound():
                    if not authorization or not self.execution._workspace_owner_access(authorization):
                        self._deny_control(401)
                        return
                    from .workspace_install import state as installation_state
                    reason = installation_state(self.server)['code']
                    revision = self.server.execution_revision
                    if target.path == '/api/runtime':
                        self._json(200, dict(schema=1, source='M4_SIGNED_SPOT_RUNTIME', sourceRevision=revision,
                            mode='PROTECTED_READ_ONLY', state='STOPPED', executionState='UNAVAILABLE',
                            executionReason=reason, liveEnabled=False, writeEnabled=False,
                            orderChannel='DISABLED', orders=None, accounts=None, exposureUsdt=None, unfinishedPair=None,
                            lastSampleAtMs=time_ns() // 1_000_000, strategyCatalogue=self.server.strategy_catalogue,
                            launchControl=self.server.launch_control(None)))
                    else:
                        self._json(200, dict(sourceRevision=revision, ledgerScope='CURRENT_WORKSPACE',
                            production=None, acceptance=None, reservedUsdt=None, equity=[]))
                    return
                status = None
                if authorization:
                    try:
                        status = (self.execution.read_status if target.path == '/api/runtime' else self.execution.read_ledger)(authorization)
                    except StatusUnavailable:
                        if target.path != '/api/runtime' or not self.server.update_in_progress():
                            raise
                        if not self.execution._owner_control_access(authorization):
                            self._json(401, {'status': 'LOCAL_OWNER_REQUIRED'})
                            return
                        self._json(200, {'launchControl': self.server.launch_control(None)})
                        return
                if status is None:
                    self._json(401, {'error': '请从本机工作台的所有者入口打开'})
                elif target.path == '/api/runtime':
                    public = dict(status, strategyCatalogue=self.server.strategy_catalogue)
                    if self.server.native_launch:
                        public['launchControl'] = self.server.launch_control(status)
                        audit = self.execution.original_order_audit(status)
                        if audit is not None:
                            public['originalOrderAudit'] = audit
                    self._json(200, public)
                else:
                    self._json(200, status)
            elif target.path == '/api/live/control' and self.server.native_launch:
                authorization = self._authorization()
                if bound is not None and not bound():
                    if authorization and self.execution._workspace_owner_access(authorization):
                        self._json(200, {'readiness': 'PREFLIGHT_PENDING', 'action': None})
                    else:
                        self._deny_control(401)
                    return
                if not authorization or not self.execution._owner_control_access(authorization):
                    self._json(401, {'status': 'LOCAL_OWNER_REQUIRED'})
                    return
                try:
                    status = self.execution.read_status(authorization)
                except StatusUnavailable:
                    self._json(200, self.server.launch_control(None))
                    return
                if status is None:
                    self._json(401, {'status': 'LOCAL_OWNER_REQUIRED'})
                    return
                self._json(200, self.server.launch_control(status))
            elif target.path == '/':
                self._page('runtime')
            elif target.path == '/openai':
                self._page('openai')
            elif target.path == '/favicon.ico':
                self._reply(204, b'')
            elif self.server.release_assets is not None:
                match = re.fullmatch(r'/ui/([a-f0-9]{40})/(.+)', target.path)
                asset = None
                if match and STATIC_PATH.fullmatch(match[2]):
                    revision, name = match.groups()
                    if revision == self.server.execution_revision:
                        asset = self.server.release_assets.get(name)
                    elif self.server.frontend_updates:
                        asset = self.server.frontend_updates.pinned(revision, name)
                if asset is None:
                    self._json(404, {'error': '此发布版本无该资源，请刷新 Dashboard'})
                else:
                    self._reply(200, asset, MIME_TYPES[Path(name).suffix])
            else:
                self._asset(target.path)
        except StatusUnavailable:
            self._json(503, {'error': '交易后台状态暂不可用'})
        except ValueError:
            self._json(400, {'error': '无效的本机观测请求'})
        except (ConnectionError, TimeoutError):
            pass

    def _page(self, name):
        update = self.server.frontend_updates.current() if self.server.frontend_updates else None
        if update is None:
            page = getattr(self.server, name + '_shell')
        else:
            revision, files = update
            page = shell_pages(files['index.html'], files, revision, self.server.execution_revision,
                               *self.server.page_features)[name]
        self._reply(200, page, MIME_TYPES['.html'])

    def _deny_control(self, status):
        self._json(status, {'status': 'LOCAL_OWNER_REQUIRED'})
        # A Windows TCP reset on close can discard a denial sent before the
        # client's small POST body arrived. Only drain the fixed control frame.
        lengths = self.headers.get_all('Content-Length') or []
        if len(lengths) == 1 and re.fullmatch(r'[1-9][0-9]{0,2}', lengths[0]) and not self.headers.get('Transfer-Encoding'):
            timeout = self.connection.gettimeout()
            try:
                self.connection.settimeout(0.2)
                self.rfile.read(int(lengths[0]))
            except OSError:
                pass
            finally:
                self.connection.settimeout(timeout)

    def do_POST(self):
        try:
            target = self._target()
            if target.path == '/api/validate-package' and getattr(self.server, 'operations', None) is not None:
                return super().do_POST()
            if serve_workspace(self, target, self.execution._workspace_owner_access):
                return
            if target.path in ('/api/observation-devices', '/v1/observation'):
                self._json(404, {'error': '无此工作台路径'})
                return
            if target.path.startswith(MONITOR_PREFIX) and self.server.monitoring is not None:
                self._market_monitor(target)
                return
            if target.path not in ('/api/live/start','/api/live/operator', ORIGINAL_READS_API, ORIGINAL_READS_API + '/component') or target.query or not self.server.native_launch:
                self._json(405, {'status': 'ACTION_UNAVAILABLE'})
                return
            if not self._same_origin() or self.headers.get_all('Origin') != [f'http://{self.headers["Host"]}']:
                self._deny_control(403)
                return
            authorization = self._authorization()
            if not authorization or not self.execution._owner_control_access(authorization):
                self._deny_control(401)
                return
            if self.server.workspace_bound is not None and not self.server.workspace_bound():
                self._json(409, {'status': 'BLOCKED', 'reason': 'WORKSPACE_WORKER_UNAVAILABLE'})
                return
            lengths = self.headers.get_all('Content-Length') or []
            if (len(lengths) != 1 or not re.fullmatch(r'[1-9][0-9]{0,2}', lengths[0])
                    or self.headers.get('Transfer-Encoding') is not None
                    or self.headers.get_all('Content-Type') != ['application/json']):
                self._json(400, {'status': 'INVALID_REQUEST'})
                return
            data = json.loads(self.rfile.read(int(lengths[0])), parse_constant=reject_constant)
            if target.path in (ORIGINAL_READS_API, ORIGINAL_READS_API + '/component'):
                try:
                    operation = (self.server.original_reads.request if target.path == ORIGINAL_READS_API
                                 else self.server.original_reads.request_install)
                    current = self._group_snapshot(authorization,data.get('group')) if isinstance(data,dict) else None
                    code, result = operation(data,current or {})
                    self._json(code, result)
                except (OSError, sqlite3.Error):
                    self._json(503, {'status': 'ORIGINAL_READS_UNAVAILABLE'})
                return
            if target.path=='/api/live/operator':
                if type(data) is not dict:
                    self._json(400,{'status':'BLOCKED','reason':'INVALID_REQUEST'})
                    return
                if data=={'action':'install'} and self.server.operator_stage is not None:
                    current = self.execution.read_status(authorization)
                    if current is None or current.get('authorization') is not None or CONTROL.exists():
                        self._json(409,{'status':'BLOCKED','reason':'PRODUCTION_OPERATOR_INSTALL_UNAVAILABLE'})
                        return
                    busy = self.server.start_launch('', 'install')
                    self._json(409 if busy else 202,{'status':busy or 'AUTHORIZING'})
                    return
                if data.get('action') == 'update':
                    if data != {'action': 'update'}:
                        self._json(400, {'status': 'INVALID_REQUEST'})
                        return
                    if self.server.operator_stage is None:
                        self._json(409, {'status': 'BLOCKED', 'reason': 'PRODUCTION_OPERATOR_UPDATE_UNVERIFIED'})
                        return
                    current = self.execution.read_status(authorization)
                    if not self.server.update_stage_ready(current):
                        self._json(409, {'status': 'BLOCKED', 'reason': 'PRODUCTION_UPDATE_ORDERS_PENDING'})
                        return
                    busy = self.server.start_launch(current['sourceRevision'], 'update')
                    self._json(409 if busy else 202,{'status':busy or 'AUTHORIZING'})
                    return
                if data.get('action') in ('continue','test-strategy'):
                    current = self.execution.read_status(authorization)
                    if current is None:
                        self._json(401, {'status': 'LOCAL_OWNER_REQUIRED'})
                        return
                    latest = (current.get('operator') or {}).get('job') or {}
                    if ('strategySettings' in (current.get('operator') or {}) and 'strategyVersion' not in data
                            and (latest.get('id'), latest.get('action')) != (data.get('id'), data['action'])):
                        self._json(409, {'status':'BLOCKED', 'reason':'PRODUCTION_STRATEGY_SETTINGS_CHANGED'})
                        return
                    if current.get('unfinishedPair') is not None and (
                            latest.get('action') != data['action'] or latest.get('id') != data.get('id')):
                        self._json(409, {'status': 'BLOCKED', 'reason': 'PRODUCTION_ORIGINAL_RECOVERY_REQUIRED'})
                        return
                dispatch = self.execution.dispatch_operator
                if self.server.workbench_platform is None and isinstance(data.get('group'),str):
                    dispatch = getattr(getattr(self.server,'live_strategy_driver',None),'dispatch_group_operator',dispatch)
                reply,result = dispatch(authorization,data)
                self._json(reply,result)
                return
            if (type(data) is not dict or set(data) != {'duration'} or type(data['duration']) is not str
                    or (data['duration'] not in DURATIONS and data['duration'] != 'monitor')):
                self._json(400, {'status': 'INVALID_REQUEST'})
                return
            duration = data['duration']
            if self.server.workbench_platform is not None:
                self._json(409, {'status': 'BLOCKED', 'reason': 'PRODUCTION_OPERATOR_REQUIRED'})
                return
            if duration == 'monitor':
                try:
                    existing = self.execution.read_status(authorization)
                except StatusUnavailable:
                    revision = '-'
                else:
                    if existing is None:
                        self._json(401, {'status': 'LOCAL_OWNER_REQUIRED'})
                        return
                    self._json(409, {'status': 'BLOCKED', 'reason': 'PRODUCTION_MONITOR_SUPERVISED'})
                    return
            else:
                status = self.execution.read_status(authorization)
                if self.server.operator_stage is not None or (status or {}).get('authorization') is not None:
                    self._json(409,{'status':'BLOCKED','reason':'PRODUCTION_OPERATOR_REQUIRED'})
                    return
                reason = launch_readiness(status)
                if reason != 'READY':
                    self._json(409, {'status': 'BLOCKED', 'reason': reason})
                    return
                revision = status['sourceRevision']
            busy = self.server.start_launch(revision, duration)
            if busy:
                self._json(409, {'status': busy})
                return
            self._json(202, {'status': 'AUTHORIZING'})
        except StatusUnavailable:
            self._json(503, {'status': 'BLOCKED', 'reason': 'STATUS_UNAVAILABLE'})
        except ValueError:
            self._json(400, {'status': 'INVALID_REQUEST'})
        except (ConnectionError, TimeoutError):
            pass


class M4RuntimeServer(LoopbackPreviewServer):
    # A cold owner dashboard requests the workspace and native modules on the same listener.
    request_queue_size = 64
    native_launch = False
    workbench_platform = None
    workspace_bound = None
    operator_stage = None
    operator_revision = None
    operator_depth_first = False
    operator_first_venue_close = False

    def __init__(self, address, original_reads=None):
        super().__init__(address, M4RuntimeHandler)
        self._launch_lock = Lock()
        self._launch_action = None
        self._start_requested_at = 0
        self.original_reads = original_reads if original_reads is not None else OriginalReads(RECOVERY_EVIDENCE.parent / 'OpenAIOriginalReads')

    def server_close(self):
        driver = getattr(self, 'live_strategy_driver', None)
        if self.workbench_platform is None and hasattr(driver, 'close'):
            driver.close()
        super().server_close()

    def update_in_progress(self):
        with self._launch_lock:
            action = self._launch_action or {}
            return action.get('action')=='update' and action.get('status') in (
                'AUTHORIZING','UPDATING','OPERATOR_UPDATED')

    def update_available(self, status):
        return (not getattr(self, 'operator_gate_exit', False) and self.operator_revision is not None and CONTROL.exists() and
                bool(status.get('operator')) and status.get('sourceRevision')!=self.operator_revision)

    def update_stage_ready(self, status):
        return (bool(status) and self.update_available(status)
                and update_ready(status, depth_first=self.operator_depth_first)
                and (not self.operator_depth_first or (status.get('authorization') or {}).get('state') == 'ACTIVE'))

    def launch_control(self, status):
        readiness = launch_readiness(status)
        with self._launch_lock:
            action = self._launch_action
            if action:
                if (readiness in ('ALREADY_RUNNING', 'RISK_FROZEN', 'PAIR_PENDING')
                        and action['status'] != 'AUTHORIZING' and self.operator_stage is None):
                    self._launch_action = action = None
                elif action['status'] == 'MONITOR_READY':
                    if readiness == 'READY':
                        self._launch_action = action = None
                    elif status is None and monotonic() - self._start_requested_at > 30:
                        self._launch_action = action = {'status': 'BLOCKED', 'reason': 'MONITOR_NOT_CONFIRMED'}
                elif (action['status'] == 'START_REQUESTED' and monotonic() - self._start_requested_at > 30
                      and readiness == 'READY'):
                    self._launch_action = action = {'status': 'BLOCKED', 'reason': 'START_NOT_CONFIRMED'}
            result = {'readiness': readiness, 'action': action}
            if self.operator_stage is not None:
                installed = (status or {}).get('authorization') is not None or CONTROL.exists()
                result['setupAvailable'] = not installed
                if status is not None:
                    result['updateAvailable'] = self.update_available(status)
                    result['updateReady'] = self.update_stage_ready(status)
                    if result['updateAvailable']:
                        result['targetRevision'] = self.operator_revision
                    if self.operator_depth_first:
                        result['depthFirstUpgrade'] = result['updateAvailable']
                    if self.operator_first_venue_close:
                        result['firstVenueCloseUpgrade'] = result['updateAvailable']
                    if action and action.get('status')=='OPERATOR_UPDATED' and status['sourceRevision']==self.operator_revision:
                        op = status.get('operator') or {}
                        limits = ((status.get('authorization') or {}).get('review') or {}).get('limits') or {}
                        policy_verified = (not self.operator_depth_first or limits.get('hedgePolicy')=='DEPTH_FIRST_BOUNDED_GTC')
                        policy_verified = policy_verified and (not self.operator_first_venue_close or limits.get('closeAtFirstVenue') is True)
                        if op.get('technicalReady') is True and policy_verified and (
                                op.get('preference')=='PAUSED' or status.get('writeEnabled') is True):
                            action['verified'] = True
                        result['updateVerified'] = policy_verified and action.get('verified') is True
            return result

    def start_launch(self, revision, duration):
        if duration not in (*DURATIONS, 'monitor', 'update', 'install'):
            return 'BLOCKED'
        with self._launch_lock:
            if self._launch_action:
                action = self._launch_action['status']
                if action in ('AUTHORIZING','UPDATING') or (
                        action in ('START_REQUESTED', 'MONITOR_READY') and monotonic() - self._start_requested_at < 30):
                    return action
            self._launch_action = {'status': 'AUTHORIZING'}
            if duration == 'update':
                self._launch_action.update(action='update')
            Thread(target=self._complete_launch, args=(revision, duration),
                   name='m4-dashboard-live-start', daemon=True).start()
            return None

    def _complete_launch(self, revision, duration):
        action = {'status': 'NATIVE_AUTHORIZATION_FAILED'}
        if duration == 'update':
            action.update(action='update')
        try:
            if duration=='install':
                action = install_with_macos(self.operator_stage)
            elif duration == 'update':
                def confirming():
                    with self._launch_lock:
                        self._launch_action = {'status': 'UPDATING', 'action': 'update'}
                update = update_depth_first_with_macos if self.operator_depth_first else update_with_macos
                if self.operator_first_venue_close:
                    update = update_first_venue_close_with_macos
                action = dict(update(self.operator_stage, revision, confirming), action='update')
            else:
                action = start_with_macos(revision, duration)
        finally:
            with self._launch_lock:
                self._launch_action = action
                if action['status'] in ('START_REQUESTED', 'MONITOR_READY'):
                    self._start_requested_at = monotonic()


def frontend_bundle(directory):
    return {path.relative_to(directory).as_posix(): path.read_bytes()
            for path in directory.rglob('*')
            if path.is_file() and (path.name == 'index.html'
                                  or STATIC_PATH.fullmatch(path.relative_to(directory).as_posix()))}


def verified_frontend(revision):
    root = STATIC.parents[2]
    if not re.fullmatch('[a-f0-9]{40}', revision) or root.name != revision:
        raise ValueError('M4 Dashboard 需要指定已封存的发布目录')
    manifest = json.loads((root / RELEASE_FILE).read_text(encoding='utf-8'))
    if (root/'workspace-operator').exists() or 'workspaceSource' in manifest:
        from .workspace_install import bundled
        stage = bundled(root,revision)
        if not stage or manifest.pop('workspaceSource',None)!=stage[1]:
            raise ValueError('工作台发布清单与执行组件不一致。')
    bundle = frontend_bundle(STATIC)
    if manifest != {'revision': revision, 'files': {name: sha256(data).hexdigest() for name, data in bundle.items()}}:
        raise ValueError('M4 Dashboard 发布文件校验失败')
    return bundle


def make_m4_runtime_server(port=PORT, *, revision=None, operator_stage=None, operator_depth_first=False,
                           operator_first_venue_close=False, operator_gate_exit=False, monitoring=None,
                           original_reads=None, operations=None, account_center=None, trade_terminal=None,
                           workbench_platform=None, workspace_bound=None):
    bundle = (workbench_platform.frontend(revision) if workbench_platform is not None
              else verified_frontend(revision) if revision else None)
    shell = bundle.pop('index.html') if bundle is not None else (STATIC / 'index.html').read_bytes()
    try:
        catalogue = strategy_catalogue()
    except (OSError, ValueError, KeyError, TypeError, SyntaxError, StopIteration):
        catalogue = None
    native_launch = bool(revision and (workbench_platform is not None or sys.platform == 'darwin'
                                       and (port == PORT or workspace_bound is not None)))
    control = b' data-m4-control' if native_launch else b''
    monitor_feature = b' data-m4-monitoring' if monitoring is not None else b''
    workspace = b' data-local-workspace' if operations is not None else b''
    features = (control, monitor_feature, workspace)
    pages = shell_pages(shell, bundle, revision if bundle is not None else None, revision, *features)
    server = M4RuntimeServer(('127.0.0.1', port), original_reads)
    server.workbench_platform = workbench_platform
    server.workspace_bound = workspace_bound
    server.monitoring = monitoring
    if operations is not None:
        attach_workspace(server, operations, account_center, trade_terminal)
    server.native_launch = native_launch
    from .workspace_install import bundled
    server.workspace_stage = bundled(STATIC.parents[2],revision) if native_launch and workbench_platform is None else None
    server.operator_stage = operator_stage if native_launch else None
    server.operator_depth_first = bool(operator_depth_first and server.operator_stage)
    server.operator_first_venue_close = bool(operator_first_venue_close and server.operator_depth_first)
    server.operator_gate_exit = bool(operator_gate_exit and server.operator_stage)
    if server.operator_stage is not None:
        target,digest = server.operator_stage
        receipt = json.loads((target/'stage.json').read_bytes())
        if receipt.get('source')!=digest or not re.fullmatch('[a-f0-9]{40}',receipt.get('revision','')):
            raise ValueError('M4 operator release receipt is invalid')
        server.operator_revision = receipt['revision']
    server.strategy_catalogue = catalogue
    server.release_assets = bundle
    server.execution_revision = revision
    server.page_features = features
    server.frontend_updates = (FrontendDelivery(operations.workspace.platform.directory.resolve(), revision)
                               if revision and bundle is not None and operations is not None else None)
    server.runtime_shell = pages['runtime']
    server.openai_shell = pages['openai']
    server.demo_shell = pages['demo']
    if operations is not None:
        from .adapter import ReplayUnavailable
        def demo_replay():
            raise ReplayUnavailable('演示中可查看样例场景。当前工作台没有导入回放。')
        server.replay_loader = demo_replay
        server.quote_port = None
        server.demo_connections = BoundedSemaphore(8)
        from .m4_original_reads import read_with_macos,read_workspace_with_macos
        if native_launch and workbench_platform is None and getattr(server.original_reads,'runner',None) is read_with_macos:
            def read_original(revision,group):
                def fallback(rev,requested):
                    return read_workspace_with_macos(operations.live_strategies,account_center,rev,requested)
                scoped=getattr(getattr(server,'live_strategy_driver',None),'read_original',None)
                return scoped(revision,group,fallback) if scoped else fallback(revision,group)
            server.original_reads.runner=read_original
        from .live_strategy_driver import installed_driver
        server.live_strategy_driver = workbench_platform.driver if workbench_platform is not None else installed_driver(server)
        from .paired_driver import PairedStrategyDriver
        server.paired_strategy_driver = PairedStrategyDriver(account_center,server.live_strategy_driver)
    return server


def main():
    if sys.platform != "win32":
        raise SystemExit("This release supports Windows x64.")
    from account_center.runtime import from_args as account_runtime
    from experiments.two_leg.runtime import from_args as terminal_runtime
    from monitoring.process import configure_local_node
    from . import operations_api
    from .server import account_strategy_choices
    parser = argument_parser()
    args = parser.parse_args()
    if args.port == PORT and not args.revision:
        parser.error('生产端口 8913 需要指定封存版本 --revision')
    if (args.operator_stage is None)!=(args.operator_source is None):
        parser.error('the operator package and digest are required together')
    if args.operator_depth_first and args.operator_stage is None:
        parser.error('thin-book priority requires a reviewed operator package')
    if args.operator_first_venue_close and not args.operator_depth_first:
        parser.error('first-venue closing requires the depth-first execution policy')
    if sys.platform == 'win32':
        from .windows_workspace_host import run_windows
        return run_windows(args)
    stage = None if args.operator_stage is None or args.operator_gate_exit else (args.operator_stage,args.operator_source)
    if sys.platform == 'darwin':
        os.umask(0o077)
    configure_local_node()
    from .workspace_install import installation_scope
    original_reads = OriginalReads(RECOVERY_EVIDENCE.parent / 'OpenAIOriginalReads')
    read_receipts = DeviceReadReceipts(original_reads)
    with (
        monitor_runtime(args) as monitoring,
        account_runtime(args, monitoring, account_strategy_choices) as accounts,
        terminal_runtime(args, monitoring, accounts) as terminal,
        closing(DeviceGroupLedger(read_active_group_ledger)) as group_ledger,
        operations_api.runtime(args, 'local') as operations,
        make_m4_runtime_server(args.port, revision=args.revision, operator_stage=stage,
                               operator_depth_first=args.operator_depth_first,
                               operator_first_venue_close=args.operator_first_venue_close, monitoring=monitoring,
                               operations=operations, account_center=accounts, trade_terminal=terminal,
                               original_reads=original_reads, workspace_bound=(
                                   lambda: installation_scope(operations.live_strategies)) if args.revision else None) as server,
        terminal.workers() if terminal is not None else nullcontext(),
        operations.live_strategies.workers(server),
    ):
        scope_lock = Lock()
        attached = None
        def attach_installed():
            nonlocal attached
            with scope_lock:
                current = installation_scope(operations.live_strategies)
                if current == attached:
                    return
                operations.detach_native()
                attached = None
                if current is None:
                    return
                def read():
                    if installation_scope(operations.live_strategies) != current:
                        raise ObservationFailure(403)
                    facts = read_local_observation(read_receipts,group_ledger)
                    if installation_scope(operations.live_strategies) != current:
                        raise ObservationFailure(403)
                    return facts
                def trades(scope,cursor,group):
                    from lib.workspace_trades import path
                    from scripts.open_openai_production_dashboard_m4 import owner_access
                    if installation_scope(operations.live_strategies) != current:
                        raise ObservationFailure(403)
                    def primary(selected,before,single):
                        return _read_observer('/api/trade-history/'+path(selected,before,single),
                                              'Bearer '+owner_access(),MAX_LEDGER_BYTES)
                    reader=getattr(server.live_strategy_driver,'trade_history',None)
                    value=reader(primary,scope,cursor,group) if reader else primary(scope,cursor,group)
                    if installation_scope(operations.live_strategies) != current:
                        raise ObservationFailure(403)
                    return value
                found = installed_runtime(read, scope=current, trade_reader=trades)
                if found is not None:
                    operations.attach_native(found)
                    attached = current
        server.refresh_installed_runtime = attach_installed
        attach_installed()
        if sys.platform == 'darwin' and server.native_launch and server.workspace_stage:
            from .macos_desktop import DesktopProfile, MacApplicationEntry, MacLoginStartup, fingerprint
            from .desktop_identity import identity
            from scripts.open_openai_production_dashboard_m4 import workspace_access
            profile = DesktopProfile(STATIC.parents[2], tuple(sys.argv[1:]), server.server_port,
                                     fingerprint(args), Path.home())
            server.windows_startup = MacLoginStartup(profile)
            server.windows_menu = MacApplicationEntry(profile)
            server.launcher_identity = lambda challenge, port: identity(workspace_access(), os.getpid(), port,
                                                                        args.revision, profile.workspace, challenge)
        print(f'http://127.0.0.1:{server.server_port}/', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
