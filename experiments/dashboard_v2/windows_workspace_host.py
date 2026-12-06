"""Host the complete workbench on the sealed Windows runtime under its logged-in owner."""
from contextlib import closing, nullcontext
from pathlib import Path
import sys
from time import time_ns

from account_center.runtime import from_args as account_runtime
from experiments.two_leg.runtime import from_args as terminal_runtime
from monitoring.process import configure_local_node
from monitoring.runtime import from_args as monitor_runtime
from . import m4_runtime, operations_api, windows_owner
from .m4_group_ledger import DeviceGroupLedger, native_group_records
from .m4_observation_export import ObservationFailure, observation_projection
from .m4_original_reads import OriginalReads
from .m4_read_observation import DeviceReadReceipts, receipt_scope
from .operations_groups import CompletedGroups
from .operations_source import LocalExecutionRuntime
from .server import STATIC, account_strategy_choices
from .windows_manual import running_workbench
from .windows_startup import WindowsStartup, require_existing_stores


class WindowsHost:
    def __init__(self, package, workspace, directory, fingerprint):
        from experiments.openai_arbitrage.windows_private import create_private_directory, private_path
        self.package = package
        self.workspace = workspace
        self.driver = workspace.driver
        self.directory = directory
        self.fingerprint = fingerprint
        def protect_reads(path, read_only):
            if read_only:
                private_path(path, workspace.private.sid, directory=True)
            else:
                create_private_directory(path, workspace.private.sid)

        self.reads = OriginalReads(workspace.directory / 'original-order-reads', directory_guard=protect_reads,
            runner=lambda revision, group: workspace.original_read(group, revision),
            inspect_component=lambda: 'READY' if workspace.installation_id else 'UNAVAILABLE')
        self.read_receipts = DeviceReadReceipts(self.reads)
        self.group_ledger = DeviceGroupLedger(self._group_records)

    def frontend(self, revision):
        if revision != self.package.revision:
            raise ValueError('工作台版本和执行服务版本不一致。')
        # The release verifier has checked these exact source and asset bytes before constructing this host.
        return m4_runtime.frontend_bundle(STATIC)

    def _workspace_owner_access(self, authorization):
        return windows_owner.verify_owner(self.directory, authorization)

    _owner_control_access = _workspace_owner_access

    def launcher_identity(self, challenge, port):
        # The running service retains the verified bundle's file handles and change notification.
        self.package.assert_current()
        return windows_owner.launcher_identity(self.directory, challenge, self.package.revision, self.fingerprint, port)

    def read_status(self, authorization):
        if self._workspace_owner_access(authorization):
            return m4_runtime.public_status(self.workspace.status())
        return None

    def read_ledger(self, authorization):
        if self._workspace_owner_access(authorization):
            return m4_runtime.public_ledger(self.workspace.ledger())
        return None

    def read_group_status(self,authorization,group):
        if not self._workspace_owner_access(authorization):
            return None
        locate = getattr(self.workspace,'group_workspace',None)
        try:
            worker = locate(group) if locate else self.workspace
            status = m4_runtime.public_status(worker.status())
            scope = receipt_scope(status)
            return status if scope and scope[0]==group else None
        except (OSError,RuntimeError,ValueError):
            return None

    def read_operator_receipt(self, authorization, identifier):
        if self._workspace_owner_access(authorization):
            try:
                return self.workspace.receipt(identifier)
            except (OSError, RuntimeError, ValueError):
                raise m4_runtime.StatusUnavailable from None
        return None

    def dispatch_operator(self, authorization, data):
        if not self._workspace_owner_access(authorization):
            return 401, {'status': 'LOCAL_OWNER_REQUIRED'}
        try:
            return self.workspace.operator(data)
        except (OSError, RuntimeError, ValueError):
            raise m4_runtime.StatusUnavailable from None

    def original_order_audit(self, status):
        # This field describes a legacy macOS evidence file. Current group reads use OriginalReads on both platforms.
        return None

    def _group_records(self, scope):
        ledger = m4_runtime.public_ledger(self.workspace.ledger())
        if not ledger or ledger.get('sourceRevision') != scope[1] or receipt_scope(self.workspace.status()) != scope:
            return None
        return native_group_records(ledger, scope, time_ns() // 1_000_000)

    def observation(self, installation):
        if self.workspace.installation_id != installation:
            raise ObservationFailure(403)
        try:
            status = m4_runtime.public_status(self.workspace.status())
            if status is None:
                raise ObservationFailure(503)
            receipt = self.read_receipts.latest(status)
            if receipt is not None:
                status['originalReadReceipt'] = receipt
            records = self.group_ledger.latest(status)
            if records is not None:
                status['groupLedger'] = records
            public = observation_projection(status)
            if self.workspace.installation_id != installation:
                raise ObservationFailure(403)
            return public
        except (OSError, ValueError):
            raise ObservationFailure(503) from None

    def attach(self, operations):
        installation = self.workspace.installation_id
        current = operations.native_runtime
        if installation and (current is None or current.installation_id != installation):
            ledger = getattr(self.workspace, 'ledger', None)
            receipts = CompletedGroups(ledger) if callable(ledger) else None
            def settled(group, revision):
                if revision != self.package.revision or self.workspace.installation_id != installation:
                    return None
                receipt = receipts.lookup(group, revision)
                return receipt if self.workspace.installation_id == installation else None
            def trades(scope,cursor,group):
                if self.workspace.installation_id != installation:
                    raise ObservationFailure(403)
                read = getattr(self.workspace,'trade_history',None) or self.workspace.dashboard.trades
                page = read(scope,cursor,group)
                if self.workspace.installation_id != installation:
                    raise ObservationFailure(403)
                return page
            operations.attach_native(LocalExecutionRuntime(installation, lambda: self.observation(installation),
                                                          settled if receipts is not None else None,
                                                          trades if hasattr(self.workspace,'dashboard') or
                                                          hasattr(self.workspace,'trade_history') else None))
        elif installation is None and current is not None:
            operations.detach_native()


def run_windows(args):
    from experiments.openai_arbitrage.windows_workspaces import WindowsWorkspaces
    from scripts.windows_workspace_release import verify_execution_bundle, workspace_fingerprint

    root = Path(__file__).resolve().parents[2]
    package = verify_execution_bundle(root, expected_revision=args.revision)
    package.assert_execution_process()
    if not args.revision or not 1 <= args.port <= 65535 or args.operator_stage is not None:
        raise ValueError('请从完整安装的工作台入口打开。')
    if args.windows_background:
        require_existing_stores(args)
    directory = operations_api.runtime_storage(args)[0].resolve()
    fingerprint = workspace_fingerprint(dict(monitor=args.monitor_dir, terminal=args.trade_terminal_dir,
                                             accounts=args.account_center_dir, operations=directory))
    windows_owner.workspace_access(directory, create=True)
    configure_local_node()
    with (
        monitor_runtime(args) as monitoring,
        account_runtime(args, monitoring, account_strategy_choices) as accounts,
        terminal_runtime(args, monitoring, accounts) as terminal,
        operations_api.runtime(args, 'local') as operations,
        closing(WindowsWorkspaces(directory / 'protected-execution', accounts, package,
                record_preparation=operations.live_strategies.record_preparation)) as workspace,
    ):
        host = WindowsHost(package, workspace, directory, fingerprint)
        with (
            closing(host.group_ledger),
            m4_runtime.make_m4_runtime_server(args.port, revision=args.revision, monitoring=monitoring,
                operations=operations, account_center=accounts, trade_terminal=terminal,
                workbench_platform=host, original_reads=host.reads) as server,
            terminal.workers() if terminal is not None else nullcontext(),
        ):
            workspace.start()
            host.attach(operations)
            server.refresh_installed_runtime = lambda: host.attach(operations)
            server.windows_startup = WindowsStartup.for_server(server, args)
            manual = running_workbench(server) if server.windows_startup.profile is not None else nullcontext()
            with manual, operations.live_strategies.workers(server):
                if sys.stdout is not None:
                    print(f'http://127.0.0.1:{server.server_port}/', flush=True)
                server.serve_forever()
