"""Local product workspace for browser owners and explicitly scoped MCP clients."""

from contextlib import contextmanager
from hashlib import sha256
from os.path import abspath, normcase
from pathlib import Path
import re
from shutil import which

from account_center.runtime import account_directory
from monitoring.contracts import Problem, dump, fields, load
from monitoring.http_io import body_bytes
from monitoring.process import instance_lock

from .agent_access import Actor, AgentConnections, SCOPES
from .operations_source import LocalExecutionRuntime


PREFIX = "/api/operations/v1/"
MCP_ROOT = Path(__file__).resolve().parents[2] / "integrations" / "operations-mcp"
BODY_LIMIT = 80 * 1024  # The underlying strategy contract enforces its 64 KiB package limit.


class Operations:
    def __init__(self, directory, *, native_runtime=None, audience=None):
        from .strategy_workspace import StrategyWorkspace
        from .live_strategies import LiveStrategies
        if native_runtime is not None and not isinstance(native_runtime, LocalExecutionRuntime):
            raise ValueError("本机执行服务必须来自本次安装。")
        self.native_runtime = native_runtime
        self.connections = AgentConnections(directory, audience=audience,
            local_installation=native_runtime.installation_id if native_runtime is not None else None)
        self.workspace = StrategyWorkspace(directory)
        self.live_strategies = LiveStrategies(self.connections.path.parent)

    def attach_native(self,runtime):
        if not isinstance(runtime,LocalExecutionRuntime):
            raise ValueError('无法核实本机执行服务。')
        # Existing grants keep their scope until the owner confirms this installation.
        self.native_runtime = runtime
        self.connections.local_installation = runtime.installation_id

    def detach_native(self):
        self.connections.local_installation = None
        self.native_runtime = None


def _source_id(paths):
    # Old launch profiles included the observation filename in the authority-store address.
    # Keep that address without opening, resolving symlinks, or probing the historical path.
    names = {}
    for key, path in paths.items():
        if path is not None:
            absolute = abspath(path) if key == "m4" else str(Path(path).resolve())
            path = normcase(absolute)
        names[key] = path
    return sha256(dump(names).encode("utf-8")).hexdigest()[:32]


def default_workspace(terminal, accounts, monitoring):
    """Derive a stable local ledger from the actual enabled data stores, independent of the listener port."""
    identity = _source_id(dict(terminal=terminal, accounts=accounts, monitoring=monitoring))
    first = terminal or accounts or monitoring
    base = Path(first).parent if first is not None else Path("tmp")
    return base / "workspaces" / identity


def runtime_storage(args):
    """Resolve the strategy ledger and the actual authority store used by this configuration."""
    terminal = args.trade_terminal_dir / "simulation" if args.trade_terminal_mode else None
    accounts = account_directory(args.account_center_mode, args.account_center_dir)
    monitoring = args.monitor_dir / args.monitor_mode if args.monitor_mode else None
    directory = args.operations_dir or default_workspace(terminal, accounts, monitoring)
    # Even deliberately sharing a strategy ledger cannot transfer a private-data grant to another source.
    audience = _source_id(dict(terminal=terminal, accounts=accounts, monitoring=monitoring,
                               m4=getattr(args, "operations_m4_status_file", None)))
    return directory, audience


@contextmanager
def runtime(args, mode, *, native_runtime=None):
    if mode != "local":
        yield None
        return
    directory, audience = runtime_storage(args)
    with instance_lock(directory / "operations.lock") as lock:
        operations = Operations(directory, native_runtime=native_runtime, audience=audience)
        operations.instance_file = lock
        with operations.workspace.workers():
            yield operations


def _actor(handler, operations):
    if handler.headers.get_all("Authorization"):
        return operations.connections.authenticate(handler.headers)
    access = handler.server.dashboard_access
    identity = access.authorize(handler, None)
    if identity.principal.role != "owner":
        raise Problem("这个工作台仅供已授权的本机所有者或 Agent 使用。", 403)
    return Actor(identity.principal.id, SCOPES, owner=True)


def _client_config(port):
    node = which("node")
    script = MCP_ROOT / "server.mjs"
    installed = (MCP_ROOT / "node_modules/@modelcontextprotocol/sdk/package.json").is_file()
    return {"ready": bool(node and script.is_file() and installed), "transport": "stdio",
            "command": node, "args": [str(script), "--port", str(port)]}


def dispatch(handler, target):
    from .operations_tools import call, descriptors
    server = handler.server
    operations = server.operations
    if operations is None or server.dashboard_access.mode != "local":
        raise Problem("这个入口尚未接入本机策略工作台。", 404)
    if target.query:
        raise Problem("工作台使用固定路径。", 400)
    refresh = getattr(server, 'refresh_installed_runtime', None)
    if refresh is not None:
        refresh()
    actor = _actor(handler, operations)
    parts = target.path[len(PREFIX):].split("/")
    get = handler.command == "GET"
    if parts[0] == "sources" or (len(parts) == 3 and parts[0] == "connections" and parts[2] not in ("revoke", "local-execution")):
        raise Problem("找不到这个工作台操作。", 404)
    if not get and handler.command != "POST":
        raise Problem("请求方法无效。", 405)
    if parts == ["research-catalogue"]:
        if not actor.owner:
            raise Problem("只有本机所有者可以查看这个策略研究目录。", 403)
        if not get:
            raise Problem("策略研究目录支持读取。", 405)
        from .strategy_catalogue import strategy_catalogue
        return {"strategyCatalogue": strategy_catalogue()}
    if parts in (["startup"], ["start-menu"]) and not actor.owner:
        raise Problem("只有本机所有者可以管理工作台启动设置。", 403)
    if parts[0] == 'live-strategies' and not actor.owner:
        raise Problem('实盘设置在本机所有者工作台办理。', 403)
    body = None if get else load(body_bytes(handler, maximum=BODY_LIMIT).decode("utf-8"))
    if parts[0] == 'live-strategies':
        live = operations.live_strategies
        if get and len(parts) == 3 and parts[1] == 'save-receipts':
            return live.save_receipt(actor.id, parts[2])
        if get and parts==['live-strategies','current-operations']:
            return live.current_operations(server)
        if len(parts) == 1:
            return live.catalog(server) if get else live.save(server, body, actor.id)
        if len(parts) == 2:
            return live.detail(server, parts[1]) if get else live.save(server, body, actor.id, parts[1])
        if get and len(parts) == 3 and parts[2] == 'progress':
            return live.progress(server, parts[1])
        if get and len(parts)==3 and parts[2]=='equity':
            return live.equity(server,parts[1])
        if len(parts)==3 and parts[2]=='balance':
            return live.balance(server,parts[1],body,submit=not get)
        if len(parts) == 3 and not get:
            if parts[2] == 'control':
                return live.control(server,parts[1],body)
            if parts[2] == 'archive':
                return live.archive(server,parts[1],body)
            if parts[2] == 'prepare':
                return live.prepare(server, parts[1], body)
            identity = server.dashboard_access.authorize(handler, None)
            if parts[2]=='close-review':
                return live.close_review(server,parts[1],body,identity)
            if parts[2]=='close-confirm':
                return live.close_confirm(server,parts[1],body,handler,identity)
            if parts[2] == 'verify-accounts':
                return live.verify_accounts(server, parts[1], body, identity.principal)
            if parts[2] == 'review':
                return live.review(server, parts[1], body, identity)
            if parts[2] == 'confirm':
                return live.confirm(server, parts[1], body, handler, identity)
        raise Problem('找不到这个实盘策略操作。', 404)
    if parts == ["startup"]:
        from .windows_startup import WindowsStartup
        startup = server.windows_startup or WindowsStartup()
        return startup.read() if get else startup.configure(body)
    if parts == ["start-menu"]:
        menu = getattr(server, 'windows_menu', None)
        if not get:
            fields(body)
        if menu is None:
            if not get:
                raise Problem("请从本机所有者工作台添加入口。", 409)
            return dict(state='UNAVAILABLE')
        return menu.read() if get else menu.install()
    if parts[0] == "connections":
        if not actor.owner:
            raise Problem("只有本机所有者可以管理 Agent 连接。", 403)
        if parts == ["connections"]:
            if get:
                return {"connections": operations.connections.list(), "client": _client_config(server.server_port)}
            return {"connection": operations.connections.create(body)}
        if not get and len(parts) == 3 and re.fullmatch("[0-9a-f]{32}", parts[1]):
            if parts[2] == "local-execution":
                return {"connection": operations.connections.allow_local_execution(parts[1], body)}
            if parts[2] == "revoke":
                fields(body)
                return operations.connections.revoke(parts[1])
    if get:
        if parts[0] == 'trade-history':
            if not actor.owner:
                raise Problem('请使用已获准读取实盘的 Agent 工具。',403)
            from lib.workspace_trades import parse
            from .trade_history import history
            try:
                scope,cursor,group = parse(parts[1:])
            except ValueError as error:
                raise Problem(str(error),400) from None
            return history(server,scope,cursor,group)
        if parts == ["tools"]:
            return {"tools": descriptors(actor)}
        if parts == ["status"]:
            return call(server, actor, "get_trading_status", {})
        if len(parts) == 3 and parts[:2] == ["status", "attention"] and re.fullmatch("[0-9]{1,8}", parts[2]):
            return call(server, actor, "get_trading_status", {"attention_offset":int(parts[2])})
        if len(parts) == 2 and parts[0] == "plans":
            return call(server, actor, "get_trading_plan", {"id": parts[1]})
        if parts == ["strategies"]:
            return call(server, actor, "list_strategies", {})
        if len(parts) == 3 and parts[0] == "strategies":
            return call(server, actor, "get_strategy", {"id": parts[1], "version": parts[2]})
        if len(parts) == 2 and parts[0] == "instances":
            return call(server, actor, "get_strategy_instance", {"id": parts[1]})
    else:
        if parts == ["call"]:
            fields(body, ("name", "arguments"))
            return call(server, actor, body["name"], body["arguments"])
        if parts == ["strategies"]:
            return call(server, actor, "register_strategy", {"package": body})
        if parts == ["instances"]:
            return call(server, actor, "create_strategy_instance", body)
        if len(parts) == 3 and parts[0] == "instances" and parts[2] == "rescue-budget":
            if not actor.owner:
                raise Problem("模拟救援额度由所有者在实例详情设置。", 403)
            fields(body, ("phase", "rescue_usdt", "request_id"))
            return operations.workspace.set_rescue_budget(parts[1], body, actor=actor.id)
        if len(parts) == 3 and parts[0] == "instances" and parts[2] in {"simulation", "proposals"}:
            if type(body) is not dict or "id" in body:
                raise Problem("实例操作参数无效。", 400)
            name = "manage_simulation" if parts[2] == "simulation" else "submit_simulation_proposal"
            return call(server, actor, name, {**body, "id": parts[1]})
    raise Problem("找不到这个工作台操作。", 404)
