"""Discoverable product operations shared by the Dashboard and its MCP adapter."""

from dataclasses import dataclass
import re
from types import SimpleNamespace

from experiments.strategy_platform.contracts import canonical_json, load_json
from monitoring.contracts import Problem, fields

from .fixtures import EXAMPLES, package_report, sample_package
from .operations_live_schema import ACCOUNT_ID, CREDENTIAL_ID, GENERATION, LIVE_DRAFT, LIVE_ID, SAVED_REQUEST, record
from .proposal_schema import INTENT, SIGNAL
from .strategy_catalogue import strategy_catalogue


@dataclass(frozen=True)
class Tool:
    scope: str
    description: str
    properties: dict
    required: tuple
    readonly: bool = True
    account_data: str | None = None
    constraints: dict | None = None

    def permitted(self, actor):
        if self.scope not in actor.scopes:
            return False
        return (actor.owner or self.account_data is None or
                (actor.account_verification if self.account_data == "verification" else actor.account_assets))

    def descriptor(self, name):
        return {"name": name, "description": self.description,
                "inputSchema": {"type": "object", "properties": self.properties,
                                "required": list(self.required), "additionalProperties": False, **(self.constraints or {})},
                "annotations": {"readOnlyHint": self.readonly, "openWorldHint": False}}


IDENTIFIER = {"type": "string", "minLength": 1, "maxLength": 120}
OBJECT = {"type": "object"}
REQUEST_ID = {"type": "string", "description": "One stable ID per intent. Reuse on retry."}
PACKAGE = {"type": "object", "description": "Full declarative strategy package; start from get_strategy_template."}
INSTANCE_ARGS = {"strategy_id": IDENTIFIER, "version": IDENTIFIER, "name": {"type": "string"},
                 "params": OBJECT, "budget_usdt": {"type": "string", "description": "Owner-selected simulated budget, decimal USDT."},
                 "request_id": REQUEST_ID}
SIM_ARGS = {"id": IDENTIFIER, "action": {"type": "string",
            "enum": ["START", "PAUSE", "STOP", "RECONCILE", "END_OPEN", "CLOSE", "TARGET"]},
            "request_id": REQUEST_ID, "quantity": {"type": "string", "description": "Base units for TARGET."},
            "edge_bp": {"type": "string", "description": "业主设定的配对模拟平仓目标，单位 BP。"},
            "floor_bp": {"type": "string", "description": "业主设定的配对模拟平仓底线，单位 BP。"}}

TOOLS = {
    "list_risk_incidents": Tool("incidents.read","分页读取本工作区已记录的风险事件、知悉状态及前端入口。",
        {"offset":{"type":"integer","minimum":0,"maximum":1000000},"limit":{"type":"integer","minimum":1,"maximum":100}},()),
    "get_risk_incident": Tool("incidents.read","读取精确事件的状态变化、通知渠道回执、发送尝试和原因代码。使用 nextOffset 继续，不发送通知。",
        {"id":{"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,119}$"},
         "offset":{"type":"integer","minimum":0,"maximum":1000000},"limit":{"type":"integer","minimum":1,"maximum":100}},("id",)),
    "list_market_monitors": Tool("markets.read", "分页查看当前工作区自选监控及最近触发结果。用 nextOffset 继续读取。",
        {"offset": {"type": "integer", "minimum": 0, "maximum": 1500},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ()),
    "get_market_monitor": Tool("markets.read", "读取指定自选监控的条件、可确认的数据、最近触发和本人处理入口。",
        {"id": {"type": "string", "pattern": "^m-[0-9a-f]{32}$"}}, ("id",)),
    "list_live_strategies": Tool("live-strategies.read", "列出本次安装可用的实盘模板、脱敏账户与凭据版本、策略和草稿。", {}, ()),
    "list_live_markets": Tool("live-strategies.read","搜索工作区已接入的公开市场并取得 marketId。返回的目录只证明市场已接入，实际下单能力见策略的 execution 核验。",
        {"q":{"type":"string","maxLength":120},"venue":{"type":"string","maxLength":32},
         "product":{"type":"string","enum":["SPOT","PERPETUAL"]},"offset":{"type":"integer","minimum":0,"maximum":1000000},
         "limit":{"type":"integer","minimum":1,"maximum":100}},()),
    "list_live_trades": Tool("operations.read","读取工作区归属于实盘策略的交易。scope 可填 all 或明确的实盘策略 ID，将同一查询返回的 next 作为 cursor 继续。",{
        "scope":{"type":"string","pattern":"^(?:all|ls-[a-f0-9]{32})$"},"cursor":{"type":"string","pattern":"^[0-9]{1,16}-grp-[a-f0-9]{20}$"},
        "group":{"type":"string","pattern":"^grp-[a-f0-9]{20}$"}},(),constraints={"not":{"required":["group","cursor"]}}),
    "get_live_strategy": Tool("live-strategies.read", "读取已选额度、库存入场门槛、补腿底线和本机核验结果。quotePreview 是按已保存配置估算的盘口快照。本人在前端确认开启。",
                              {"id": IDENTIFIER}, ("id",)),
    "get_live_strategy_progress": Tool("live-strategies.read", "读取工作台同源阶段、原因、价差和两腿成交量。超过 progress.validUntilMs 后，只有未过期的 progress.activity 可以说明执行服务仍在运行。",
                              {"id": LIVE_ID}, ("id",)),
    "get_live_strategy_save_receipt": Tool("live-strategies.draft", "按本连接的 requestId 只读查找一次保存结果。"
        "SAVED 返回原策略的 strategyId，NOT_RECORDED 表示尚未查到。可用原标识和原内容重试同一次保存。",
        {"requestId": SAVED_REQUEST}, ("requestId",)),
    "save_live_strategy_draft": Tool("live-strategies.draft", "保存或编辑实盘草稿。用 list_live_strategies 取得模板。未指定账户时沿用该市场唯一适用的已存凭据。"
        "创建时省略 id 和 revision。编辑时传 id 及 draft.revision，复制所需保留的 legs 和 settings。每个保存意图使用独立 requestId，"
        "回复丢失时先用 get_live_strategy_save_receipt 查询，重试沿用原值。过期版本用 get_live_strategy 重新读取。",
        {"id": LIVE_ID, "draft": LIVE_DRAFT},
        ("draft",), False, constraints={"if":{"required":["id"]},
            "then":{"properties":{"draft":{"required":["revision"]}}},
            "else":{"properties":{"draft":{"not":{"required":["revision"]}}}}}),
    "get_trading_status": Tool("operations.read",
        "读取交易进度、敞口和需本人处理的事项。executionProgress 与策略详情同源，成交和报价到期后仅使用仍有效的 activity 显示运行状态。strategyEvidence.inventoryOpportunities 提供本轮方向、拟成交量、扣费净价差和库存门槛。attentionItems 提供原任务入口。使用 nextTaskOffset 或 nextAttentionOffset 分页，核对 asOf 和来源。", {
            "task_offset": {"type":"integer", "minimum":0, "maximum":10000000},
            "attention_offset": {"type":"integer", "minimum":0, "maximum":10000000}}, ()),
    "get_trading_plan": Tool("operations.read",
        "按交易进度的 detailArguments 读取计划。原生原组使用 grp- 开头的 id 和同次返回的 source_revision，"
        "仅含本组本地记录的发送尝试、原单关联、成交及本人处理入口。未收录、来源变更和证据缺失分别标明。"
        "订单尝试和关联仅为本地记录。策略级 m4-openai 保留策略级 fills。",
        {"id": IDENTIFIER, "source_revision": {"type": "string", "pattern": "^[a-f0-9]{40}$"}}, ("id",),
        constraints={"if":{"properties":{"id":{"pattern":"^grp-[a-f0-9]{20}$"}}},
                     "then":{"required":["source_revision"]}, "else":{"not":{"required":["source_revision"]}}}),
    "list_accounts": Tool("accounts.read",
        "读取本工作区账户目录。已授予余额与持仓时附带资产状态和已确认估值。仅授予凭据核验时返回账户引用。用 nextOffset 继续。",
        {"offset": {"type":"integer","minimum":0,"maximum":10000000}, "limit": {"type":"integer","minimum":1,"maximum":100}}, ()),
    "get_account_snapshot": Tool("accounts.read",
        "分页查看已保存的余额、持仓、来源和历史标记。使用 nextOffset 继续，同一快照的 observed_at 相同。",
        {"id": IDENTIFIER, "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ("id",),
        account_data="assets"),
    "get_account_verification": Tool("accounts.read", "传账户 id 取得本账户凭据目录。带 credential_id 和 generation 读取此版本"
        "已保存的认证、权限、余额及持仓核验。market 可检查具体品种。freshness 是核验时间，market.trade 与 market.ready 单独说明交易能力。"
        "ownerAction 指向本人复测入口。读取使用工作台缓存。", {
        "id": ACCOUNT_ID, "credential_id": CREDENTIAL_ID, "generation": GENERATION,
        "market": record({"product": {"type": "string", "enum": ["spot", "perpetual"]},
                          "symbol": {"type": "string", "pattern": "^[A-Z0-9]{1,30}(?:[/_][A-Z0-9]{1,30})?$"}}, ("product", "symbol")),
        "offset": {"type": "integer", "minimum": 0, "maximum": 10000000},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ("id",), account_data="verification",
        constraints={"dependentRequired":{"credential_id":["generation"],"generation":["credential_id"],
                                          "market":["credential_id","generation"]}}),
    "list_strategies": Tool("strategies.read",
        "查看持久化策略版本和实例。catalogue 是已有策略资料，运行状态请查实例或交易状态。", {}, ()),
    "get_strategy": Tool("strategies.read", "取回指定版本的完整策略定义及摘要。",
        {"id": IDENTIFIER, "version": IDENTIFIER}, ("id", "version")),
    "get_strategy_instance": Tool("strategies.read", "查看实例固定版本、参数、模拟运行状态及可用操作。",
        {"id": IDENTIFIER}, ("id",)),
    "get_strategy_template": Tool("strategies.read",
        "取得可编辑的本机模拟策略包。managed_inventory 由后台按固定 interval_seconds 检查、达到 max_rounds 后停止，"
        "实例必须明确设置 max_qty 与 min_net_bp。其余样例沿用各自固定信号来源。",
        {"kind": {"type": "string", "enum": list(EXAMPLES)}}, ("kind",)),
    "validate_strategy": Tool("strategies.read", "校验策略包契约、风险边界和测试向量并返回结果。",
        {"package": PACKAGE}, ("package",)),
    "register_strategy": Tool("strategies.create", "保存不可变的策略版本。相同内容可重试，创建不启动交易。",
        {"package": PACKAGE}, ("package",), False),
    "create_strategy_instance": Tool("strategies.create", "按指定版本、参数和额度创建停用的策略实例。",
        INSTANCE_ARGS, tuple(INSTANCE_ARGS), False),
    "manage_simulation": Tool("simulation.run",
        "在本机模拟环境操作一个策略实例。先读实例可用动作，重试保持原 request_id。",
        SIM_ARGS, ("id", "action", "request_id"), False),
    "submit_simulation_proposal": Tool("simulation.run",
        "向已启动的本机模拟实例提交外部信号。先读固定版本及策略参数，再从 get_strategy_instance 同次复制 "
        "snapshotId、observedAt（Unix 秒）、实例及版本。首提须在 signalInput.maxAgeSeconds 内；重试原样重发整份参数。",
        {"id": IDENTIFIER, "signal": SIGNAL, "intent": INTENT}, ("id", "signal", "intent"), False),
}


def descriptors(actor):
    return [tool.descriptor(name) for name, tool in TOOLS.items() if tool.permitted(actor)]


def call(server, actor, name, arguments):
    if type(name) is not str or name not in TOOLS:
        raise Problem("未找到这个工作台工具。", 404)
    tool = TOOLS[name]
    actor.require(tool.scope)
    if not tool.permitted(actor):
        if tool.account_data == "assets":
            raise Problem("此连接仅可查看凭据核验。如需余额与持仓，请本人在「系统 → Agent 接入」授权。", 403)
        raise Problem("此连接可读取原有账户资产。如需核验结果，请本人在「系统 → Agent 接入」新建账户读取连接。", 403)
    fields(arguments, tool.required, tuple(tool.properties))
    for key, value in arguments.items():
        schema = tool.properties[key]
        expected = {"string": str, "object": dict, "integer": int}[schema["type"]]
        if type(value) is not expected or ("enum" in schema and value not in schema["enum"]):
            raise Problem(f"参数 {key} 的格式或选项无效。")
        if "maxLength" in schema and not 1 <= len(value) <= schema["maxLength"]:
            raise Problem(f"标识 {key} 的长度无效。")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise Problem(f"参数 {key} 的标识格式无效。")
        if expected is int and (value < schema["minimum"] or ("maximum" in schema and value > schema["maximum"])):
            raise Problem(f"参数 {key} 超出可用范围。")

    if name == "list_live_markets":
        from .custom_live_strategy import market_catalogue
        return market_catalogue(getattr(server,'monitoring',None),**arguments)
    if name == "list_live_trades":
        from .trade_history import history
        if 'cursor' in arguments and 'group' in arguments:
            raise Problem('请按组查询，或按游标翻页。')
        runtime = server.operations.native_runtime
        if not actor.owner and (runtime is None or actor.local_installation != runtime.installation_id):
            raise Problem("此连接未获当前工作区实盘记录的读取权限。",403)
        return history(server,**arguments)
    if name == "get_live_strategy_save_receipt":
        return server.operations.live_strategies.save_receipt(actor.id, arguments["requestId"])
    if name in {"list_live_strategies", "get_live_strategy", "get_live_strategy_progress", "save_live_strategy_draft"}:
        live = server.operations.live_strategies
        native = server.operations.native_runtime
        paired = getattr(server,'paired_strategy_driver',None)
        needs_access = not actor.owner and (native is not None and actor.local_installation != native.installation_id
                                            or native is None and paired is not None)
        if needs_access:
            server = SimpleNamespace(account_center=server.account_center,monitoring=getattr(server,'monitoring',None),live_strategy_driver=None)
        if name == "get_live_strategy_progress":
            result = live.progress(server, arguments["id"])
            if needs_access:
                result["localExecutionAccess"] = _local_read_required()
            return result
        if name == "list_live_strategies":
            return live.catalog(server)
        elif name == "get_live_strategy":
            result = live.detail(server, arguments["id"])
        else:
            if 'origin' in arguments["draft"] and not actor.owner:
                actor.require('markets.read')
            result = live.save(server, arguments["draft"], actor.id, arguments.get("id"))
        strategy = result["strategy"]
        href = "#live-strategies/" + strategy["id"]
        if needs_access:
            result["localExecutionAccess"] = _local_read_required()
        for check in result["checks"]:
            if check["state"] == "BLOCKED" and not check.get("href"):
                check["href"] = href + "/edit" if check["id"] == "settings" and strategy["status"] == "DRAFT" else href
        label = "查看实盘确认单" if result.get("canViewConfirmation") else "查看草稿待办" if strategy["status"] == "DRAFT" else "查看策略进度"
        return {**result, "ownerAction": {"kind": "OPEN_LIVE_STRATEGY", "label": label, "href": href}}
    if name in {"get_trading_status", "get_trading_plan"}:
        from .operations_state import M4_PLAN, operations_plan, operations_status
        runtime = server.operations.native_runtime
        permitted = runtime is not None and (actor.owner or actor.local_installation == runtime.installation_id)
        args = {"terminal": server.trade_terminal, "native_runtime": runtime if permitted else None,
                "live_strategies": getattr(server.operations,"live_strategies",None)}
        if name == "get_trading_status":
            live = args['live_strategies']
            read_active = (lambda:live.active_executions(server)) if permitted and live is not None else None
            result = operations_status(monitoring=server.monitoring, strategy_workspace=server.operations.workspace,
                                       read_active_strategies=read_active, **arguments, **args)
            if runtime is not None and not permitted:
                result["localExecutionAccess"] = _local_read_required()
            for task in result.get("tasks", []):
                detail = TOOLS.get(task.get("detailTool"))
                if detail is not None and detail.scope not in actor.scopes:
                    task.pop("detailTool", None)
                    task.pop("detailArguments", None)
        else:
            if runtime is not None and (arguments["id"] == M4_PLAN or arguments["id"].startswith("grp-")) and not permitted:
                raise Problem("这个连接未获当前工作区实盘记录的读取权限。", 403)
            live = args['live_strategies']
            read_progress = (lambda sid:live.progress(server,sid)) if permitted and live is not None and arguments["id"]==M4_PLAN else None
            result = operations_plan(arguments["id"], source_revision=arguments.get("source_revision"),
                                     read_strategy_progress=read_progress, **args)
        return result
    if name in {"list_accounts", "get_account_snapshot", "get_account_verification"}:
        from .operations_accounts import cached_accounts, cached_snapshot, cached_verification
        runtime = server.account_center
        if runtime is None:
            raise Problem("账户中心尚未接入此工作台。", 503)
        if name == "list_accounts":
            return cached_accounts(runtime, include_assets=actor.owner or actor.account_assets, **arguments)
        read = cached_verification if name == "get_account_verification" else cached_snapshot
        return read(runtime, arguments["id"], **{key: value for key, value in arguments.items() if key != "id"})
    if name in {"list_market_monitors", "get_market_monitor"}:
        from .operations_watches import cached_monitor, cached_monitors
        if name == "list_market_monitors":
            return cached_monitors(server.monitoring, **arguments)
        return cached_monitor(server.monitoring, arguments["id"])
    if name in {"list_risk_incidents","get_risk_incident"}:
        from .operations_incidents import incident_detail, incident_list
        return (incident_list if name=="list_risk_incidents" else incident_detail)(server,**arguments)
    workspace = server.operations.workspace
    if name == "list_strategies":
        result = workspace.list_strategies()
        try:
            catalogue = strategy_catalogue()
        except (OSError, ValueError, KeyError, TypeError, SyntaxError, StopIteration):
            catalogue = None
        return {**result, "catalogue": [{key: row.get(key) for key in
                ("id", "name", "kind", "definitionId", "version", "environment")} for row in catalogue]
                if catalogue is not None else None}
    if name == "get_strategy":
        return workspace.get_strategy(arguments["id"], arguments["version"])
    if name == "get_strategy_instance":
        return workspace.get_instance(arguments["id"])
    if name == "get_strategy_template":
        return {"kind": arguments["kind"], "package": load_json(sample_package(arguments["kind"]))}
    if name == "validate_strategy":
        return package_report(canonical_json(arguments["package"]))
    if name == "register_strategy":
        return workspace.register(arguments["package"], actor=actor.id)
    if name == "create_strategy_instance":
        return workspace.create_instance(arguments, actor=actor.id)
    body = {key: value for key, value in arguments.items() if key != "id"}
    if name == "manage_simulation":
        return workspace.simulate(arguments["id"], body, actor=actor.id)
    return workspace.submit_proposal(arguments["id"], body, actor=actor.id)


def _local_read_required():
    return dict(state="OWNER_GRANT_REQUIRED", ownerAction=dict(href="#agent-access",
                label="在原 Agent 连接上允许查看实盘进度"))
