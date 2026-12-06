"""One local host, one independently authorized native workspace per strategy."""
from contextlib import contextmanager
from pathlib import Path
import re
from threading import Event, RLock, Thread

from lib.local_paths import long_io
from lib.workspace_trades import arguments, history_groups, merge_filled_groups, merge_fills, page
from .production_controls import OWNER_ACTIONS, group_alias, validate_action
from .production_risk import ProductionBlocked, require
from .windows_private import PrivateState, account_writer, private_path
from .windows_workspace import DATABASE, ERRORS, SELECTION, WindowsWorkspace
from .workspace_binding import specification


class AccountOwners:
    """Keep Windows' cross-process, cross-session account mutex, shared only within this host."""
    def __init__(self):
        self.lock, self.accounts = RLock(), {}

    @contextmanager
    def hold(self, venue, uid):
        key = (venue,uid)
        with self.lock:
            held = self.accounts.get(key)
            if held is None:
                ready, release, errors = Event(), Event(), []
                def own():
                    try:
                        with account_writer(venue,uid):
                            ready.set()
                            release.wait()
                    except BaseException as error:
                        errors.append(error)
                    finally:
                        ready.set()
                thread = Thread(target=own, name='windows-account-owner', daemon=True)
                thread.start()
                ready.wait()
                if errors:
                    raise errors[0]
                held = self.accounts[key] = dict(count=0, release=release, thread=thread)
            held['count'] += 1
        try:
            yield
        finally:
            with self.lock:
                held['count'] -= 1
                if not held['count']:
                    held['release'].set()
                    held['thread'].join()
                    del self.accounts[key]


class StrategyDrivers:
    isolated = False

    def __init__(self, host):
        self.host = host

    def for_strategy(self, raw):
        from experiments.dashboard_v2.live_strategy_driver import LiveStrategyDriver
        spec = specification(raw)
        # A read of an unprepared draft never creates a process or claims the primary workspace.
        def request(row):
            worker = self.host.for_strategy(spec)
            response = worker.request(row)
            if row.get('action') in ('workspace-bind','paired-bind') or row.get('operation') in ('RESUME','CHECK_RESUME','FREEZE','FINISH'):
                worker.driver.wake.set()
            return response
        return LiveStrategyDriver(self.host.accounts, request,
                                  lambda review, decision:self.host.for_strategy(spec).authorize(review,decision),
                                  lambda _:self.host.for_strategy(spec).installation_state(spec), self.host.prepare)

    def installation_blocker(self):
        return self.host.primary.driver.installation_blocker()

    def inspect(self, spec):
        return self.for_strategy(spec).inspect(spec)

    def prepare(self, spec):
        return self.for_strategy(spec).prepare(spec)

    def confirm(self, spec, decision, token):
        return self.for_strategy(spec).confirm(spec, decision, token)

    def lookup_for(self,spec,command):
        return self.for_strategy(spec).lookup(command)

    def lookup(self, identifier):
        from experiments.dashboard_v2.live_strategy_driver import _receipt
        code, result = self.request(dict(action='workspace-receipt',id=identifier))
        require(code == 200, 'WORKSPACE_RECEIPT_UNVERIFIED')
        return _receipt(result['receipt'], identifier) if result['state'] == 'RECORDED' else None

    def workspace_observation(self, raw):
        from experiments.dashboard_v2.m4_runtime import public_ledger, public_status
        spec=specification(raw)
        worker=self.host.for_strategy(spec)
        with worker.lock:
            if not worker.marker or worker.marker['strategy']['id']!=spec['id']:
                return None
            status=public_status(worker.status())
            binding=(status.get('operator') or {}).get('workspaceStrategy') if status else None
            if (not binding or (binding.get('id'),binding.get('revision'))!=(spec['id'],spec['revision'])):
                return None
            return dict(status=status,ledger=public_ledger(worker.ledger()))

    def strategy_balance(self, raw, command=None):
        spec = specification(raw)
        worker = self.host.for_strategy(spec)
        with worker.lock:
            engine = worker.engine
            require(engine and worker.marker and not worker.switching and not worker.stop.is_set()
                    and worker.marker['strategy']['id'] == spec['id'], 'WORKSPACE_WORKER_UNAVAILABLE')
            fields = engine.store.load()
            bound = engine.operator.workspace.current(fields)
            require(bound and bound['phase'] == 'ACTIVE' and bound['spec'] == spec, 'WORKSPACE_BINDING_CHANGED')
            if command is not None:
                require(command.get('action') in OWNER_ACTIONS and validate_action(command)
                        and (command['strategy'],command['revision']) == (spec['id'],spec['revision']), 'INVALID_REQUEST')
                return engine.operator.request(command)
            return engine.owner_balance(bound,fields)

    def request(self, row):
        if row.get('spec'):
            return self.for_strategy(row['spec']).request(row)
        if row.get('action') in ('paired-receipt','paired-close-receipt','workspace-receipt'):
            return self.host.find_receipt(row)
        return self.host.primary.request(row)


class WindowsWorkspaces:
    def __init__(self, directory, accounts, package, *, record_preparation=None):
        self.directory, self.accounts = Path(directory), accounts
        self.package, self.record = package, record_preparation
        self.lock, self.preparing = RLock(), RLock()
        self.extra, self.primary_id = {}, None
        self.started = False
        self.writers = AccountOwners()
        self.writer = self.writers.hold
        self.primary = self._new(self.directory)
        self.private = self.primary.private
        self.driver = StrategyDrivers(self)

    def _new(self, path):
        return WindowsWorkspace(path, self.accounts, self.package, record_preparation=self.record, portfolio=self)

    def members(self):
        with self.lock:
            return [self.primary, *self.extra.values()]

    @property
    def installation_id(self):
        return self.primary.installation_id

    @property
    def dashboard(self):
        return self.primary.dashboard

    def start(self):
        with self.lock:
            if self.started:
                return self
            if long_io(self.directory).exists():
                private_path(self.directory, self.private.sid, directory=True)
                for child in long_io(self.directory).iterdir():
                    if re.fullmatch('ls-[0-9a-f]{32}', child.name):
                        self.extra[child.name] = self._new(self.directory / child.name)
            for worker in self.members():
                worker.start()
            if self.primary.marker:
                self.primary_id = self.primary.marker['strategy']['id']
            self.started = True
        return self

    def for_strategy(self, raw):
        sid = specification(raw)['id']
        with self.lock:
            if sid in self.extra:
                return self.extra[sid]
            if self.primary_id is None or sid == self.primary_id:
                return self.primary
            # Inspection alone is stateless. Only prepare() registers and starts a new member.
            return self._new(self.directory / sid)

    def prepare(self, raw):
        spec = specification(raw)
        sid = spec['id']
        with self.preparing:
            with self.lock:
                if self.primary_id is None:
                    self.primary_id = sid
                worker = self.for_strategy(spec)
                if worker is not self.primary:
                    self.extra[sid] = worker
            if not worker.driver.workers:
                worker.start()
            try:
                return worker.prepare(spec)
            finally:
                # A failed initial prepare can be retried by any strategy if nothing was published.
                with self.lock:
                    if worker is self.primary and not long_io(self.directory).exists():
                        self.primary_id = None

    def peer_ledgers(self, member):
        paths = []
        for worker in self.members():
            if worker is member or not long_io(worker.anchor.directory).exists():
                continue
            if worker.marker:
                paths.append(worker.private.file(DATABASE))
            else:
                # On restart a child may need its peer's ledger before that peer's worker thread starts.
                selection = worker.anchor.load(SELECTION)
                slot = selection['slot']
                require(slot == '.' or re.fullmatch('scope-[0-9a-f]{32}',slot), 'WINDOWS_WORKSPACE_SCOPE_INVALID')
                private = worker.anchor if slot == '.' else PrivateState(worker.anchor.directory / slot)
                paths.append(private.file(DATABASE))
        return paths

    def find_receipt(self, row):
        require(type(row['id']) is str and re.fullmatch('[0-9a-f]{32}',row['id']), 'INVALID_REQUEST')
        match, unavailable = None, False
        for worker in self.members():
            if not worker.marker:
                continue
            try:
                code, receipt = worker.request(row)
                if code != 200:
                    unavailable = True
                elif receipt.get('state') == 'RECORDED':
                    require(match is None, 'WORKSPACE_RECEIPT_UNVERIFIED')
                    match = receipt
            except OSError:
                unavailable = True
        if match:
            return 200, match
        require(not unavailable, 'WORKSPACE_WORKER_UNAVAILABLE')
        return 200, dict(id=row['id'], state='NOT_FOUND', receipt=None)

    def trade_history(self, scope, cursor=None, group=None):
        arguments(scope,cursor,group)
        rows, missing, more, returns = {}, False, False, []
        fills, groups = [], []
        for worker in self.members():
            if not long_io(worker.anchor.directory).exists():
                continue
            if worker.marker and scope not in ('all',worker.marker['strategy']['id']):
                continue
            try:
                data = worker.dashboard.trades(scope,cursor,group)
                missing |= data.get('coverage') != 'AVAILABLE'
                returns.append(data.get('performance'))
                fills.append(data.get('recentFills'))
                if scope=='all' and not cursor and not group:
                    groups.append(history_groups(data))
                more |= bool(data.get('next'))
                for row in data['rows']:
                    require(row['id'] not in rows and (scope == 'all' or row.get('strategyId') == scope),
                            'WORKSPACE_RECEIPT_UNVERIFIED')
                    rows[row['id']] = row
            except ERRORS:
                missing = True
        result = page(rows.values(),cursor,more=more)
        if scope=='all' and not cursor and not group:
            result['recentFills'] = merge_fills(fills)
            result['recentGroups'] = merge_filled_groups(groups)
        if scope=='all' and not cursor and not group and not missing:
            from lib.settled_returns import combine
            result['performance'] = combine(returns)
        return dict(result,coverage='UNAVAILABLE' if missing else 'AVAILABLE')

    def group_workspace(self, group):
        found = []
        for worker in self.members():
            with worker.lock:
                if worker.engine:
                    active = worker.engine.journal.active()
                    if active and group_alias(active['group']) == group:
                        found.append(worker)
        require(len(found) == 1, 'WORKSPACE_EXISTING_GROUP')
        return found[0]

    def original_read(self, group, revision, request=None):
        return self.group_workspace(group).original_read(group, revision, request)

    def operator(self, row):
        if isinstance(row, dict) and 'group' in row:
            return self.group_workspace(row['group']).operator(row)
        return self.primary.operator(row)

    def receipt(self, identifier):
        found = []
        for worker in self.members():
            if worker.marker:
                receipt = worker.receipt(identifier)
                if receipt['state'] == 'RECORDED':
                    found.append(receipt)
        require(len(found) <= 1, 'WORKSPACE_RECEIPT_UNVERIFIED')
        return found[0] if found else dict(id=identifier, state='NOT_FOUND', receipt=None)

    def status(self):
        return self.primary.status()

    def ledger(self):
        return self.primary.ledger()

    def close(self):
        for worker in self.members():
            worker.close()
