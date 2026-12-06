"""Service lifecycle and local dashboard for continuous OpenAI spot execution."""
from argparse import ArgumentParser
from contextlib import ExitStack, closing, contextmanager
import json
import os
from pathlib import Path
import re
from random import uniform
import signal
import sqlite3
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from time import monotonic, time

from .gate_book import BookUnavailable
from .gate_feed import GateFeed
from .market import BITGET_CANDIDATE_MAX_AGE_MS, ExecutionMarketReader, capture_execution_books
from .production_policy import MARKETS, POLL_SECONDS, declared_rules, public_choices


DASHBOARD_BOOK_LEVELS = 20
MAX_MARKET_RETRY_SECONDS = 15
GATE_DECISION_INTERVAL_S = 0.25


def _safe_reason(value):
    return value if isinstance(value, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,95}', value) else 'OBSERVATION_UNAVAILABLE'


def _alerts_projection(status):
    return {key: status.get(key) for key in (
        'schema', 'source', 'mode', 'executionExpected', 'state', 'lastSampleAtMs', 'executionState', 'executionReason',
        'liveEnabled', 'writeEnabled', 'orderChannel', 'durableHalt', 'orderChannelAlert', 'orderChannelAlertHistory',
        'hedgeInProgress',
    )}


def _atomic_json(path, facts):
    with NamedTemporaryFile(dir=path.parent, prefix='.observer-', delete=False) as output:
        name = Path(output.name)
        try:
            output.write((json.dumps(facts, ensure_ascii=True, allow_nan=False, sort_keys=True)+'\n').encode())
            output.flush()
            os.fsync(output.fileno())
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def _lifecycle_event(directory, *, event, status=None):
    """Private structured event stream for a notification consumer."""
    record = dict(schema=1,event=event,atMs=int(time()*1000),supervisorPid=os.getpid(),exitStatus=status)
    path = directory/'production-lifecycle.jsonl'
    fd = os.open(path,os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,0o600)
    with os.fdopen(fd,'ab') as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
                or info.st_nlink!=1 or stat.S_IMODE(info.st_mode)!=0o600):
            raise RuntimeError('PRODUCTION_LIFECYCLE_LOG_UNVERIFIED')
        file.write((json.dumps(record,sort_keys=True)+'\n').encode())
        file.flush()
        os.fsync(file.fileno())


def supervise(args, stop):
    from .production_authority import HANDOFF, _keychain_handoff

    managed = args.mode=='protected-managed'
    credentials = None
    if not managed:
        try:
            credentials = _keychain_handoff(HANDOFF,os.getgid())
        except (OSError,RuntimeError,ValueError):
            pass
    bootstrap = ('import sys;sys.path.insert(0,sys.argv.pop(1));'
                 'from experiments.openai_arbitrage.production_observer import main; main()')
    command = [sys.executable,'-I','-B','-c',bootstrap,str(Path(__file__).resolve().parents[2]),
               '--mode',args.mode,'--state-dir',str(args.state_dir),'--revision',args.revision,
               '--port',str(args.port),'--supervisor-pid',str(os.getpid())]
    first = True
    while not stop.is_set():
        if managed:
            from .production_local import credential_message, operator_rpc
            grant_present = os.path.lexists(args.state_dir.parent/'owner-grant.json')
            try:
                values = operator_rpc({'action':'worker-credentials'})
                credentials = values if credential_message(values) else None
            except (OSError,ValueError):
                credentials = None
        payload = json.dumps(credentials,ensure_ascii=True).encode()
        restart_read_only = not managed and (not first or credentials is None)
        options = ['--read-only-restart'] if restart_read_only else []
        _lifecycle_event(args.state_dir,event='READ_ONLY_WORKER_START' if restart_read_only or args.mode=='protected-preflight'
                         else 'PRODUCTION_WORKER_START')
        with subprocess.Popen(command+options,stdin=subprocess.PIPE,stderr=subprocess.DEVNULL) as worker:
            try:
                worker.stdin.write(payload)
            except BrokenPipeError:
                pass
            finally:
                try:
                    worker.stdin.close()
                except BrokenPipeError:
                    pass
            retry_at = monotonic()+15
            while worker.poll() is None and not stop.wait(0.25):
                if managed and monotonic()>=retry_at:
                    retry_at = monotonic()+15
                    try:
                        source = operator_rpc({'action':'worker-credentials'})
                        latest = source if credential_message(source) else None
                        if latest!=credentials or os.path.lexists(args.state_dir.parent/'owner-grant.json')!=grant_present:
                            worker.terminate()
                            break
                    except (OSError,ValueError):
                        pass
            if stop.is_set() and worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    worker.kill()
            try:
                status = worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                status = worker.wait(timeout=5)
        _lifecycle_event(args.state_dir,event='WORKER_STOPPED' if stop.is_set() else 'WORKER_EXITED',status=status)
        first = False
        stop.wait(5)


@contextmanager
def instance_lock(directory):
    import fcntl

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError('OBSERVER_STATE_DIRECTORY_UNVERIFIED')
    fd = os.open(directory/'observer.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'r+b') as lock:
        file = os.fstat(lock.fileno())
        if (not stat.S_ISREG(file.st_mode) or file.st_uid != os.getuid()
                or file.st_nlink != 1 or stat.S_IMODE(file.st_mode) != 0o600):
            raise RuntimeError('OBSERVER_LOCK_UNVERIFIED')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('OBSERVER_ALREADY_RUNNING') from None
        yield


class Observer:
    def __init__(self, revision, sdk, status_file, *, mode='public', supervisor_pid=None, execution_expected=None):
        self._lock = Lock()
        self._file = status_file
        self._schedule_rules = (dict(gateWakeMinIntervalMs=int(GATE_DECISION_INTERVAL_S * 1000),
                                     bitgetCandidateMaxAgeMs=BITGET_CANDIDATE_MAX_AGE_MS)
                                if mode == 'protected-managed' else {})
        self._snapshot = dict(
            schema=1, source='M4_PUBLIC_EXCHANGE_OBSERVATION' if mode=='public' else 'M4_SIGNED_SPOT_RUNTIME',
            mode={'public':'OBSERVE_ONLY','account':'AUTHENTICATED_READ_ONLY','protected':'PROTECTED_EXECUTION',
                  'protected-managed':'PROTECTED_READ_ONLY',
                  'protected-preflight':'PROTECTED_READ_ONLY'}[mode],
            executionExpected=(mode == 'protected' if execution_expected is None else execution_expected),
            sourceRevision=revision, nautilusVersion=sdk, pid=os.getpid(), startedAtMs=int(time()*1000),
            supervisorPid=supervisor_pid,
            state='STARTING', liveEnabled=False, writeEnabled=False, orderChannel='DISABLED',
            strategy='OpenAI 盘前库存套利', rules=declared_rules() | self._schedule_rules, samples=0, validSamples=0,
            sampleIntervalMs=None, invalidSampleReasons={}, marketRetryMaxSeconds=MAX_MARKET_RETRY_SECONDS,
            markets={}, opportunities=[], accounts=None, orders=None, inventory=None, exposureUsdt=None,
            realizedPnlUsdt=None, todayPnlUsdt=None, fees=None, fills=None,
            approvedCapitalUsdt=None, approvedDailyLossUsdt=None, approvedExposureUsdt=None,
            blockers=['PRODUCTION_WRITE_DISABLED', 'PRIVATE_ACCOUNT_UNAVAILABLE'], events=[],
        )

    def status(self):
        with self._lock:
            return dict(self._snapshot)

    def update(self, *, state, markets=None, choices=(), reason=None, sample=True, execution=None,
               sample_reason=None):
        now = int(time()*1000)
        with self._lock:
            previous = self._snapshot
            execution = execution or {}
            reason = reason or execution.get('executionReason')
            event = dict(state=state, atMs=now, reason=reason)
            events = previous['events']
            changed = not events or (state, reason) != (events[-1]['state'], events[-1]['reason'])
            if changed:
                events = (events+[event])[-12:]
            self._snapshot = dict(previous,**execution)
            if 'rules' in execution:
                self._snapshot['rules'] = execution['rules'] | self._schedule_rules
            blocked = ([] if self._snapshot['writeEnabled'] else ['PRODUCTION_WRITE_DISABLED'])
            if not self._snapshot['accounts']:
                blocked.append('PRIVATE_ACCOUNT_UNAVAILABLE')
            if sample:
                previous_at = previous['lastSampleAtMs'] if previous['samples'] else None
                self._snapshot['sampleIntervalMs'] = now - previous_at if previous_at is not None and now >= previous_at else None
                if state != 'WAITING':
                    invalid = previous['invalidSampleReasons'].copy()
                    code = _safe_reason(sample_reason or reason)
                    invalid[code] = invalid.get(code, 0) + 1
                    self._snapshot['invalidSampleReasons'] = invalid
            self._snapshot.update(state=state, lastSampleAtMs=now,
                                  markets={} if markets is None else markets, opportunities=list(choices),
                                  samples=previous['samples']+int(sample),
                                  validSamples=previous['validSamples']+int(sample and state=='WAITING'),
                                  blockers=blocked+([reason] if reason else []), events=events)
            facts = self._snapshot
        if self._file is not None:
            _atomic_json(self._file, facts)
        if changed:
            # The supervisor records only state transitions, never raw books
            # or account data.
            print(json.dumps(dict(source='OPENAI_OBSERVER_TRANSITION',**event)),flush=True)

    def observe(self, snapshot, *, execution=None, strategy_choices=None):
        markets = {}
        for venue, symbol in MARKETS.items():
            row = snapshot['markets'][venue]
            markets[venue] = dict(symbol=symbol, state=row['state'],
                                  sourceAtMs=row['source_at_ms'], observedAtMs=row.get('observed_at_ms'),
                                  receivedAtMs=row['received_at_ms'], lastChangeAtMs=row['last_change_at_ms'],
                                  sequence=row['book_id'], bid=row['bids'][0][0] if row['bids'] else None,
                                  ask=row['asks'][0][0] if row['asks'] else None)
        if not snapshot['execution_fresh']:
            errors = snapshot['execution_samples'][-1]['execution_blockers']
            reason = _safe_reason(next(iter(errors), None))
            # Prefer the specific venue check for the count while preserving
            # the existing state transition and its recovery reason.
            sample_reason = next((code for code in errors if code != 'PAIR_UNSYNCHRONIZED'), reason)
            for row in markets.values():
                row.update(bid=None, ask=None)
            self.update(state='MARKET_FROZEN', markets=markets, reason=reason, execution=execution,
                        sample_reason=sample_reason)
            return
        for venue, row in markets.items():
            book = snapshot['markets'][venue]
            row.update(bids=book['bids'][:DASHBOARD_BOOK_LEVELS], asks=book['asks'][:DASHBOARD_BOOK_LEVELS])
        try:
            choices = public_choices(snapshot) if strategy_choices is None else strategy_choices
        except (ValueError, ArithmeticError):
            self.update(state='MARKET_FROZEN', reason='MARKET_ESTIMATE_UNVERIFIED',execution=execution)
            return
        self.update(state='WAITING', markets=markets, choices=choices,execution=execution)


def _wait_for_market(stop, feed, delay, iteration_at, status):
    alert = status.get('orderChannelAlert')
    if (status['state'] == 'WAITING' and status['writeEnabled']
            and not status.get('unfinishedPair') and (not alert or alert['resolvedAtMs'] is not None)):
        return feed.wait_update(stop, delay, not_before=iteration_at + GATE_DECISION_INTERVAL_S)
    if (status.get('executionState') == 'MARKET_PAUSED' and status.get('executionExpected')
            and not status.get('unfinishedPair') and (status.get('executionReason') or '').startswith('GATE_')):
        # Reconnection can interrupt a market-only backoff. Recovery needs a fresh REST read.
        feed.wait_update(stop, delay, not_before=iteration_at + GATE_DECISION_INTERVAL_S)
    else:
        hedge = (status.get('unfinishedPair') or {}).get('hedge') or {}
        deadline = hedge.get('reevaluateAtMs')
        if type(deadline) is int and (remaining := deadline/1000-time()) > 0:
            delay = min(delay, remaining)
        stop.wait(delay)
    return False


def run(port, directory, revision, stop, *, mode='public', signer=None, supervisor_pid=None,
        handoff=None, restart_read_only=False):
    import nautilus_trader
    from experiments.dashboard_v2.server import make_observer_server

    managed = mode=='protected-managed'
    protected = mode in ('protected','protected-preflight','protected-managed')
    access = None
    if protected:
        from .once_authority import _no_acl, _read
        from .production_authority import ROOT

        token = ROOT/'dashboard.access'
        _no_acl([token])
        raw = _read(token,mode=0o440,limit=65)
        if not re.fullmatch(rb'[a-f0-9]{64}\n',raw):
            raise RuntimeError('PRODUCTION_DASHBOARD_ACCESS_UNVERIFIED')
        access = raw[:-1].decode('ascii')

    with instance_lock(directory):
        observer_mode = 'protected-preflight' if protected and restart_read_only else mode
        observer = Observer(revision,nautilus_trader.__version__,directory/'status.json',mode=observer_mode,
                            supervisor_pid=supervisor_pid,execution_expected=mode=='protected')
        observer.update(state='STARTING', sample=False)
        ledger = None
        if protected:
            from .once_authority import ROOT as ONCE_ROOT
            from .production_dashboard import DashboardLedger

            ledger = DashboardLedger.for_installation(directory, ROOT, ONCE_ROOT / 'state' / 'native.sqlite3')
        ledger_status = None if ledger is None else lambda: ledger.snapshot(observer.status())
        alerts_status = (lambda: _alerts_projection(observer.status())) if protected else None
        execution = None
        def operator_request(request):
            if execution is None:
                return 503,dict(status='BLOCKED',reason='PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED')
            return execution.operator.request(request)
        def operator_receipt(identifier):
            if execution is None or execution.operator is None:
                raise RuntimeError('PRODUCTION_OPERATOR_UNAVAILABLE')
            return execution.operator.receipt(identifier)
        with make_observer_server(port, observer.status,access=access,ledger_status=ledger_status,
                                  trade_reader=ledger.trades if ledger is not None else None,
                                  alerts_status=alerts_status,operator_request=operator_request if managed else None,
                                  operator_receipt=operator_receipt if managed else None) as dashboard:
            thread = Thread(target=dashboard.serve_forever, name='openai-observer-dashboard', daemon=True)
            thread.start()
            degraded = None
            market_failures = 0
            try:
                with ExitStack() as resources:
                    if ledger is not None:
                        valuation_stop = Event()
                        valuation = Thread(target=ledger.collect, args=(valuation_stop, observer.status),
                                           name='openai-dashboard-equity', daemon=True)
                        valuation.start()
                        resources.callback(valuation.join, timeout=2)
                        resources.callback(valuation_stop.set)
                    feed = resources.enter_context(GateFeed())
                    market_reader = ExecutionMarketReader(feed, stop) if managed and not restart_read_only else None
                    read_book = lambda: capture_execution_books(feed)
                    if market_reader is not None:
                        read_book = market_reader.read_fresh
                    if mode!='public':
                        from integrations.nautilus.phase2.persistence import DurableNativeStore, PersistenceError
                        from .production_authority import ProductionAuthority
                        from .production_run import ProductionExecution

                        authority = (ProductionAuthority.open(preflight=managed or mode=='protected-preflight',
                                     restart_read_only=restart_read_only,supervisor_pid=supervisor_pid,managed=managed) if protected
                                     else ProductionAuthority.observe(signer))
                        if protected and (directory!=authority.state or revision!=authority.revision):
                            raise RuntimeError('PRODUCTION_PROTECTED_STATE_REQUIRED')
                        path = directory/'openai-production-native.sqlite3'
                        try:
                            store = resources.enter_context(closing(DurableNativeStore(path,initialize=not protected
                                                                                      and not path.exists())))
                        except (OSError,sqlite3.Error,PersistenceError):
                            if not (protected and (mode=='protected-preflight' or restart_read_only)):
                                raise
                            degraded = dict(executionState='READ_ONLY_DEGRADED',
                                            executionReason='PRODUCTION_PROTECTED_LEDGER_UNVERIFIED')
                        if degraded is None and protected and supervisor_pid is not None and handoff is None:
                            from .production_alerts import WriteAlert
                            from .production_journal import ProductionJournal

                            journal = ProductionJournal(store)
                            active = journal.active()
                            degraded = dict(executionState='READ_ONLY_DEGRADED',durableHalt=journal.halt_reason(),
                                executionReason='PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED',
                                unfinishedPair=None if not active else {'state':'RECOVERY_REQUIRED'},
                                liveEnabled=False,writeEnabled=False,orderChannel='DISABLED')
                            alerts = WriteAlert(store)
                            if mode == 'protected':
                                alerts.stop(degraded['executionReason'], int(time()*1000))
                            degraded.update(orderChannelAlert=alerts.record, orderChannelAlertHistory=alerts.recent)
                        elif degraded is None:
                            bridges = authority.connect() if handoff is None else authority.connect(handoff=handoff)
                            from .production_funnel import OpportunityFunnel

                            funnel = OpportunityFunnel(directory,revision) if protected else None
                            execution = ProductionExecution(store,bridges,read_book,authority=authority,funnel=funnel,
                                                            account_read_wait=None if market_reader is None else stop.wait)
                            resources.callback(execution.close)
                            if managed and authority.workspace_install:
                                from .mac_workspaces import BASE, MacWorkspace, attach_accounts
                                # Legacy single-worker installations may predate the shared wallet directory.
                                if MacWorkspace.from_file(__file__).sid or (BASE/'workspace-funds').exists():
                                    attach_accounts(execution,authority)
                            if managed:
                                from .workspace_channel import workspace_listener
                                from .mac_workspaces import reporting_channel
                                resources.enter_context(workspace_listener(execution.operator.workspace,
                                    observer_request=reporting_channel(execution,observer,ledger)))
                        if managed:
                            from .production_controls import approval_proposal
                            from .production_local import operator_rpc
                            proposal = approval_proposal(authority.grant,authority.operating_limits)
                            authorization = dict(state='ACTIVE' if authority.owner_grant else 'REVIEW',review=proposal)
                            observer.update(state='STARTING',sample=False,execution={'authorization':authorization})
                    sealed, gate_wake = False, False
                    while not stop.is_set() and (supervisor_pid is None or os.getppid()==supervisor_pid):
                        iteration_at = monotonic()
                        if market_reader is not None:
                            feed.clear_updates()
                        try:
                            snapshot = market_reader.sample() if gate_wake else read_book()
                            market_failures = 0 if snapshot['execution_fresh'] else market_failures+1
                            strategy_choices = None
                            if execution is not None:
                                execution.tick(snapshot)
                                try:
                                    strategy_choices = execution.observed_opportunities(snapshot)
                                except (ArithmeticError,ValueError,RuntimeError):
                                    # A public fee estimate remains labeled as such when no account BP is verifiable.
                                    pass
                            observer.observe(snapshot,execution=degraded if execution is None else execution.projection(snapshot),
                                             strategy_choices=strategy_choices)
                            if managed and execution is not None and not sealed:
                                facts = observer.status()
                                from .mac_workspaces import gate_scope_observed
                                if (gate_scope_observed(facts,authority.workspace_install) and facts.get('orders')==0
                                        and facts.get('accounts')=={'bitget':'已核对','gate':'已核对'}):
                                    try:
                                        evidence = operator_rpc({'action':'worker-evidence'}).get('status')
                                        if evidence=='RESTART_CHECK':
                                            return
                                        sealed = evidence=='VERIFIED'
                                    except (OSError,ValueError):
                                        pass
                        except BookUnavailable as error:
                            market_failures += 1
                            reason = _safe_reason(str(error))
                            if execution is not None:
                                execution.tick(dict(execution_fresh=False,
                                                    execution_samples=[dict(execution_blockers=[reason])]))
                            observer.update(state='MARKET_FROZEN',reason=reason,
                                            execution=degraded if execution is None else execution.projection())
                        except (KeyError, TypeError, ValueError, OSError):
                            market_failures += 1
                            if execution is not None:
                                execution.tick({'execution_fresh':False})
                            observer.update(state='MARKET_FROZEN',reason='OBSERVATION_UNAVAILABLE',
                                            execution=degraded if execution is None else execution.projection())
                        delay = POLL_SECONDS if not market_failures else min(MAX_MARKET_RETRY_SECONDS, POLL_SECONDS*2**min(market_failures-1,4)
                                                                             +uniform(0,0.5))
                        if market_reader is not None and execution is not None:
                            gate_wake = _wait_for_market(stop, feed, delay, iteration_at, observer.status())
                        else:
                            stop.wait(delay)
            finally:
                observer.update(state='STOPPED',sample=False,execution={'liveEnabled':False,'writeEnabled':False,
                                                                       'orderChannel':'DISABLED'})
                dashboard.shutdown()
                thread.join(timeout=5)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--mode', choices=('public','account','protected','protected-preflight','protected-managed'), default='public')
    parser.add_argument('--signer-dir',type=Path)
    lifecycle = parser.add_mutually_exclusive_group()
    lifecycle.add_argument('--supervise',action='store_true')
    lifecycle.add_argument('--supervisor-pid',type=int)
    parser.add_argument('--read-only-restart',action='store_true')
    args = parser.parse_args()
    from .mac_workspaces import MacWorkspace
    private_port = args.port==0 and args.mode.startswith('protected') and MacWorkspace.from_file(__file__).sid
    if not (private_port or 1024 <= args.port <= 65535) or not args.state_dir.is_absolute() or not re.fullmatch('[0-9a-f]{40}',args.revision):
        parser.error('expected a loopback user port, absolute state directory and exact revision')
    os.umask(0o077)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    if (args.mode=='account') != (args.signer_dir is not None):
        parser.error('account mode requires an installed signer directory')
    if (args.supervise or args.supervisor_pid is not None) and not args.mode.startswith('protected'):
        parser.error('supervision requires protected mode')
    if args.read_only_restart and args.supervisor_pid is None:
        parser.error('read-only restart requires a supervisor')
    if args.supervise:
        supervise(args,stop)
        return
    handoff = None
    if args.supervisor_pid is not None:
        if args.supervisor_pid!=os.getppid():
            raise RuntimeError('PRODUCTION_SUPERVISOR_EXITED')
        raw = sys.stdin.buffer.read(8193)
        if len(raw)>8192:
            raise RuntimeError('PRODUCTION_CREDENTIAL_HANDOFF_UNVERIFIED')
        handoff = json.loads(raw)
    run(args.port,args.state_dir,args.revision,stop,mode=args.mode,signer=args.signer_dir,
        supervisor_pid=args.supervisor_pid,handoff=handoff,restart_read_only=args.read_only_restart)


if __name__ == '__main__':
    main()
