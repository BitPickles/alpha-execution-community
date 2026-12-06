(() => {
  "use strict";
  const $ = selector => document.querySelector(selector);
  const query = new URLSearchParams(location.search);
  const prototype = query.get("prototype") === "1";
  const fixture = window.strategyPlatformPrototype;
  const screen = $("#screen");
  const feedback = $("#feedback");
  const dialog = $("#confirm-dialog");
  const confirmForm = $("#confirm-form");
  let state = null;
  let busy = false;
  let pendingAction = null;
  let wizard = null;
  let recordFilter = "";
  const canOperate = () => prototype || state?.operator_authorized === true;
  const roleLabel = () => prototype ? "可点击原型" : canOperate() ? "模拟操作员" : "只读模拟";
  const tabs = [["overview", "系统总览", "overview"], ["strategies", "我的策略", "stack"],
    ["funds", "资金与风险", "shield"], ["records", "交易记录", "records"], ["system", "系统", "settings"]];
  const icons = {
    overview: "<rect x='3' y='3' width='7' height='7' rx='1'/><rect x='14' y='3' width='7' height='7' rx='1'/><rect x='3' y='14' width='7' height='7' rx='1'/><rect x='14' y='14' width='7' height='7' rx='1'/>",
    stack: "<path d='m3 8 9-5 9 5-9 5-9-5Zm0 4 9 5 9-5M3 16l9 5 9-5'/>",
    shield: "<path d='m12 3 8 3v5c0 5-4 8-8 10-4-2-8-5-8-10V6l8-3Zm-3 9 2 2 4-4'/>",
    records: "<path d='M5 4h14v16H5zM8 8h8m-8 4h8m-8 4h5'/>",
    settings: "<circle cx='12' cy='12' r='3'/><path d='M12 2v4m0 12v4M2 12h4m12 0h4M5 5l3 3m8 8 3 3M5 19l3-3m8-8 3-3'/>",
    directional: "<path d='m3 17 6-6 4 4 7-8m-5 0h5v5'/>",
    paired: "<path d='M3 8h17l-3-3M21 16H4l3 3m13-11-3 3m-13 5 3-3'/>",
    inventory: "<rect x='3' y='4' width='7' height='16' rx='1'/><rect x='14' y='4' width='7' height='16' rx='1'/><path d='M5 9h3m8 0h3'/>",
    warning: "<path d='M12 3 2 20h20L12 3Zm0 6v5m0 3v.5'/>",
    check: "<circle cx='12' cy='12' r='9'/><path d='m8 12 3 3 5-6'/>",
    arrow: "<path d='m9 5 7 7-7 7'/>",
    back: "<path d='m14 5-7 7 7 7'/>",
    plus: "<path d='M12 5v14M5 12h14'/>"
  };
  const icon = key => `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">${icons[key] ?? icons.stack}</svg>`;
  const esc = value => String(value ?? "").replace(/[&<>"']/g, char => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[char]);
  const missing = "数据待核对";
  const present = value => value !== null && value !== undefined && value !== "";
  const read = (value, ...keys) => keys.map(key => value?.[key]).find(present);
  const rows = value => Array.isArray(value) ? value : Object.values(value ?? {});
  const route = () => location.hash.slice(1).split("/").map(part => { try { return decodeURIComponent(part); } catch { return ""; } });
  const href = (page, id) => `#${page}${present(id) ? "/" + encodeURIComponent(id) : ""}`;
  const get = (collection, id) => rows(state[collection]).find(row => row.id === id);
  const go = (page, id) => { location.hash = href(page, id); };
  const money = value => present(value) ? `${number(value, 4)} USDT` : missing;
  const bp = value => present(value) ? `${Number(value) > 0 ? "+" : ""}${number(value, 4)} BP` : missing;
  const number = (value, digits = 8) => present(value) && Number.isFinite(Number(value))
    ? new Intl.NumberFormat("zh-CN", {maximumFractionDigits: digits, useGrouping: false}).format(Number(value)) : missing;
  const time = value => {
    if (!present(value)) return "时间待核对";
    const timestamp = typeof value === "number" ? value * (value < 100000000000 ? 1000 : 1) : value;
    const date = new Date(timestamp);
    return Number.isNaN(date.valueOf()) ? "时间待核对" : new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai", hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit"
    }).format(date);
  };
  const stateNames = {DISABLED:"禁用", REGISTERED:"已注册", DRAFT:"草稿", RUNNING:"运行中", ACTIVE:"执行中", WAITING:"等待机会",
    HOLDING:"持仓", PAUSED:"已暂停", STOPPED:"已停止", COMPLETED:"已完成", COMPLETE:"已完成", FILLED:"已成交",
    PARTIAL:"部分成交", PARTIALLY_FILLED:"部分成交", CANCELED:"已撤销", CANCELLED:"已撤销", TERMINAL:"已终结",
    UNKNOWN:"状态未知", RECOVERY:"待对账", FROZEN:"已冻结", REJECTED:"已拒绝", PENDING:"待处理",
    EXPIRED:"已过期", FAILED:"失败", OPEN:"开仓", CLOSE:"平仓", WORKING:"待成交", CLOSED:"已结束",
    WAIT_OPEN:"等待开仓", OPENING:"开仓中", WAIT_HEDGE:"等待配平", WAIT_CLOSE:"等待平仓", CLOSING:"平仓中",
    DISPATCH_PENDING:"等待原生回报", SUPERSEDED:"被新目标替换", ABSENT:"核对无此委托"};
  const scenarioNames = {normal:"正常盘口", stale:"盘口过期", thin:"深度不足", disconnect:"模拟断线", unknown:"回报未知",
    partial:"部分成交", mismatch:"余额不一致", incomparable:"标的不可比", reverse:"反向模拟盘口"};
  const alertNames = {RECOVERY_REQUIRED:"恢复对账尚未完成", UNPAIRED:"双腿尚未配平", WAITING:"执行暂停等待条件", STALE_MARKET:"模拟盘口已过期"};
  const statusLabel = value => stateNames[value] ?? (present(value) ? String(value) : "待核对");
  const tone = value => ["RUNNING","COMPLETE","COMPLETED","FILLED","HOLDING","CLOSED"].includes(value) ? "green" :
    ["FROZEN","FAILED","REJECTED","UNKNOWN"].includes(value) ? "red" :
    ["PAUSED","WAITING","WAIT_HEDGE","WAIT_OPEN","WAIT_CLOSE","RECOVERY","PARTIAL","PARTIALLY_FILLED","PENDING","EXPIRED"].includes(value) ? "amber" : "";
  const badge = (value, color = tone(value), label = statusLabel(value)) => `<span class="badge ${color}"><i></i>${esc(label)}</span>`;
  const done = value => ["COMPLETE","COMPLETED","CLOSED"].includes(value);
  const ref = (label, page, id) => `<a class="text-link" href="${href(page,id)}">${esc(label)}</a>`;
  const button = (label, action, css = "", id = "") => `<button class="button ${css}" type="button" data-action="${action}" data-id="${esc(id)}">${esc(label)}</button>`;
  const linkButton = (label, page, id, css = "") => `<a class="button ${css}" href="${href(page,id)}">${esc(label)}</a>`;
  const block = (title, text, extra = "") => `<div class="empty"><span class="tile-icon">${icon("records")}</span><h3>${esc(title)}</h3><p>${esc(text)}</p>${extra}</div>`;
  const heading = (meta, title, description, actions = "") => `<header class="heading"><div><div class="eyebrow">${esc(meta)}</div><h1>${esc(title)}</h1><p>${esc(description)}</p></div>${actions ? `<div class="actions">${actions}</div>` : ""}</header>`;
  const metric = (label, value, note = "", color = "") => `<div class="metric"><span>${esc(label)}</span><strong class="numeric ${color}">${esc(value)}</strong><small>${esc(note)}</small></div>`;
  const metrics = (...items) => `<div class="metric-band">${items.join("")}</div>`;
  const definitions = () => rows(state.definitions).map(def => ({...def.manifest, ...def}));
  const definitionFor = item => definitions().find(def => def.strategy_id === item.strategy_id &&
    (def.version ?? def.strategy_version) === item.version) ?? {};
  function strategyType(item) {
    const definition = item.manifest ?? definitionFor(item);
    const model = read(item, "execution_model") ?? definition.execution_model;
    const mode = read(item, "run_mode") ?? definition.run_mode;
    if (item.strategy_id === "openai-inventory" || model === "inventory_spread" ||
        definition.exposure_class === "inventory_spread") return {key:"inventory", title:"持续运营 · 库存价差", group:"库存跨所"};
    if (model === "multi_leg") return {key:"paired", title:"通用多腿 · 待验收", group:"通用多腿", pending:true};
    if (["paired_legs","multi_leg"].includes(model) || item.strategy_id === "two-leg-v1")
      return {key:"paired", title:"双腿 · 相对价值", group:"双腿配平"};
    return {key:"directional", title:mode === "continuous" ? "主动型 · 持续运行" : "主动型 · 目标仓位", group:"主动仓位"};
  }
  const instanceName = id => get("instances", id)?.name ?? "未归属策略";
  const marketLabel = row => [read(row,"venue","market"),read(row,"product"),read(row,"instrument","symbol")].filter(present).join(" · ");
  const scopeLabels = item => rows(item.markets ?? definitionFor(item).markets).map(marketLabel).filter(present).join(" / ");
  const list = entries => `<dl class="line-list">${entries.map(([key, value]) => `<div><dt>${esc(key)}</dt><dd>${esc(value ?? missing)}</dd></div>`).join("")}</dl>`;
  const section = (title, subtitle, content) => `<section class="section"><div class="section-title"><h2>${esc(title)}</h2>${subtitle ? `<p>${esc(subtitle)}</p>` : ""}</div>${content}</section>`;
  const table = (headers, data) => `<div class="sheet table-scroll"><table><thead><tr>${headers.map(h => `<th scope="col">${esc(h)}</th>`).join("")}</tr></thead><tbody>${data.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  const details = (title, value) => `<details><summary>${esc(title)}</summary><pre>${esc(JSON.stringify(value, null, 2))}</pre></details>`;
  const routeButton = (label, page, id) => `<a class="back" href="${href(page,id)}">${icon("back")}${esc(label)}</a>`;
  const groupName = group => read(group, "label", "name") ?? `执行组 ${String(group.id).slice(0, 12)}`;
  const eventTime = event => read(event, "time", "timestamp", "ts", "at", "observed_at", "created_at");
  const groupIdOf = row => read(row, "group_id", "group");
  const orderIdOf = row => read(row, "order_id", "client_order_id");
  const eventLine = event => `<li><time>${esc(time(eventTime(event)))}</time><strong>${esc(read(event,"type","action","kind","code") ?? "审计事件")}</strong><p>${esc(read(event,"message","detail","reason") ?? "查看原始审计记录。")}</p></li>`;
  const timeline = (events, blank = "暂无审计事件") => events.length ? `<ol class="timeline">${events.map(eventLine).join("")}</ol>` : `<p class="muted">${esc(blank)}</p>`;

  function alertsFor(id) {
    const alerts = rows(state.alerts).filter(row => !id || !row.instance_id || row.instance_id === id);
    const instance = id && get("instances", id);
    if (instance) alerts.push(...rows(instance.alerts));
    if (state.recovery_required && !alerts.some(row => read(row, "kind", "code") === "RECOVERY_REQUIRED")) {
      alerts.unshift({severity:"critical", title:"恢复对账尚未完成", message:"停止新增风险。核对订单、成交和账户后再继续。"});
    }
    if (state.market_scenario === "stale" && !alerts.some(row => read(row,"code","kind") === "STALE_MARKET")) {
      alerts.unshift({severity:"warning", title:"模拟盘口已过期", message:"需要新鲜报价才可创建新风险。"});
    }
    return alerts;
  }

  function alertPanel(alert, showLink = true) {
    const message = typeof alert === "string" ? alert : read(alert, "message", "detail", "reason");
    const critical = ["critical","error","danger","red"].includes(String(alert.severity ?? "").toLowerCase());
    const code = read(alert,"code","kind");
    return `<aside class="alert ${critical ? "critical" : ""}">${icon("warning")}<div><strong>${esc(alert.title ?? alertNames[code] ?? code ?? "待处理异常")}</strong><p>${esc(message ?? "查看策略和对账状态。")}</p></div>${showLink ? ref("查看异常", "exceptions") : ""}</aside>`;
  }

  function strategyRows(items) {
    if (!items.length) return block("暂无策略实例", "从已验证的策略定义创建一份禁用配置。",
      canOperate() ? linkButton("创建策略", "create", null, "primary") : ref("查看策略库","strategies"));
    return `<div class="strategy-row header" aria-hidden="true"><span>策略实例</span><span>状态</span><span class="small-hide">重点指标</span><span class="optional">策略预算</span><span></span></div>` +
      items.map(item => {
        const kind = strategyType(item);
        const values = item.metrics ?? {};
        const focus = kind.key === "directional" ? ["实际 / 目标数量", `${number(values.actual_qty)} / ${number(values.target_qty)}`] :
          kind.key === "paired" ? ["开仓已配平", money(values.matched_open_usdt)] : ["已完成轮次", number(values.rounds,0)];
        const current = done(values.plan_status) ? values.plan_status : item.status;
        return `<a class="strategy-row" href="${href("strategy",item.id)}"><span class="name"><span class="tile-icon">${icon(kind.key)}</span><span><strong>${esc(item.name)}</strong><small>${esc(kind.title)} · v${esc(item.version)}</small>${scopeLabels(item) ? `<small>${esc(scopeLabels(item))}</small>` : ""}</span></span>${badge(current)}<span class="stat small-hide"><strong>${esc(focus[1])}</strong><small>${esc(focus[0])}</small></span><span class="stat optional">${esc(money(item.budget_usdt))}<small>${esc(present(values.realized_pnl) ? `已实现 ${money(values.realized_pnl)}` : "收益待核对")}</small></span><span class="row-arrow">${icon("arrow")}</span></a>`;
      }).join("");
  }

  function overview() {
    const instances = rows(state.instances);
    const active = instances.filter(item => item.id === state.active_instance);
    const alerts = alertsFor();
    const summary = state.summary ?? {};
    return heading("OPERATIONS OVERVIEW", "系统总览", "查看策略状态、资金占用与待处理异常。", canOperate() ? linkButton("创建策略","create",null,"primary") : "") +
      `<div class="state-line">${badge(null,"amber", roleLabel())}<strong>NOT READY / LIVE DISABLED</strong><span>更新时间 ${esc(time(read(state,"as_of","updated_at")))}</span></div>` +
      (alerts.length ? alerts.slice(0,3).map(row => alertPanel(row)).join("") : `<aside class="alert ok">${icon("check")}<div><strong>当前无待处理告警</strong><p>本页仅显示此本机模拟工作区内的状态。</p></div></aside>`) +
      metrics(metric("运行与持仓", `${active.length} / ${state.policy?.active_limit ?? 1}`, "同时运行上限"),
        metric("已配置实例", instances.length, `${instances.filter(row => row.status === "PAUSED").length} 个已暂停`),
        metric("已预留资金", money(read(summary,"reserved_usdt","locked_usdt")), "模拟账户"),
        metric("已确认价格盈亏", money(summary.realized_pnl), "模拟价格盈亏，费用另列")) +
      section("策略实例", "状态与关键指标", `<div class="sheet">${strategyRows(instances)}</div>`) +
      `<div class="split"><section class="panel"><h2>最新执行</h2>${timeline(rows(state.events).slice(-4).reverse(),"暂无执行记录。")}</section><section class="panel"><h2>执行边界</h2>${list([["交易所写入","关闭"],["单笔订单上限",money(state.policy?.order_limit_usdt ?? 200)],["有效杠杆",`${state.policy?.leverage_max ?? 1} 倍`],["并发限制","单活跃计划"]])}</section></div>`;
  }

  function strategies() {
    const packages = definitions();
    return heading("STRATEGY LIBRARY", "我的策略", "从固定版本创建实例，独立管理配置、预算与运行状态。", (canOperate() ? linkButton("创建策略","create",null,"primary") : "") + linkButton("导入策略包","import")) +
      section("运行实例", "创建后默认禁用", `<div class="sheet">${strategyRows(rows(state.instances))}</div>`) +
      section("策略定义与版本", "标准 Manifest", `<div class="sheet">${packages.length ? packages.map(def => {
        const kind = strategyType(def);
        return `<a class="list-row" href="${href("create",def.strategy_id + "@" + (def.version ?? def.strategy_version))}"><span class="name"><span class="tile-icon">${icon(kind.key)}</span><span><strong>${esc(def.name ?? def.title ?? def.strategy_id)}</strong><span class="caption">${esc(kind.title)} · ${esc(def.strategy_id)}</span></span></span><span class="right">${badge(null,"",`v${def.version ?? def.strategy_version}`)} ${icon("arrow")}</span></a>`;
      }).join("") : block("暂无策略定义","可从外部 Agent 导入纯 JSON 策略包。",ref("导入策略包","import"))}</div>`);
  }

  function actionButtons(instance, kind) {
    const id = instance.id;
    const status = instance.status;
    if (!canOperate() || kind.pending || done(status)) return "";
    const flags = state.active_instance;
    const active = flags === id;
    if (active && (state.recovery_required || ["RECOVERY","FROZEN","UNKNOWN"].includes(status))) {
      return button("先核对订单与账户","RECONCILE","primary",id);
    }
    if (!active && ["DISABLED","REGISTERED","DRAFT","STOPPED"].includes(status)) {
      return button(status === "STOPPED" ? "重新启动模拟" : "启动模拟", "START","primary",id);
    }
    if (active) {
      const pair = itemPairState(instance);
      const funding = kind.key === "paired" ? Number(pair.position_base?.B) !== 0 && present(pair.position_base?.B)
        : kind.key === "directional" && present(pair.actual_qty) && Number(pair.actual_qty) !== 0;
      const unwind = kind.key === "inventory" && present(pair.exposure_usdt) && Number(pair.exposure_usdt) > 0 &&
        Number(pair.unpaired_qty) === 0 && !instance.unwind_requested;
      return (status === "PAUSED" ? button("恢复模拟","START","primary",id) : button("推进一轮模拟","STEP","primary",id)) +
        (kind.key === "directional" && status === "RUNNING" ? button("提交目标信号","SIGNAL","",id) : "") +
        (kind.key === "paired" && pair.phase === "OPEN" && !["HOLDING","COMPLETE","CLOSING","WAIT_CLOSE"].includes(pair.plan_status) && !pair.closing
          ? button("结束开仓","END_OPEN","",id) : "") +
        (kind.key === "inventory" ? (unwind ? button("恢复归属库存","CLOSE","",id) : "") : button("手动平仓","CLOSE","",id)) +
        (funding && !prototype ? button("回放资金费","FUNDING","quiet",id) : "") +
        (status === "RUNNING" ? button("暂停新机会","PAUSE","quiet",id) : "") +
        (status === "STOPPED" ? "" : button("停止运行","STOP","quiet",id));
    }
    return button("启动模拟","START","primary",id);
  }
  const itemPairState = instance => instance.metrics ?? {};
  const phaseLimit = (item, phase) => {
    const key = phase === "OPEN" ? "opening_rescue_limit_usdt" : "closing_rescue_limit_usdt";
    return Math.min(Number(item.params?.[key] ?? 0), Number(item.budget_usdt ?? 0) / 2);
  };
  const phaseName = phase => phase === "OPEN" ? "开仓" : "平仓";

  function pairBudgetSummary(item, finished) {
    const m = item.metrics ?? {};
    const phase = m.phase;
    const allowed = canOperate() && state.active_instance === item.id && !state.recovery_required && !finished &&
      ["OPEN","CLOSE"].includes(phase) && Boolean(m.budgets?.[phase]) &&
      (phase !== "OPEN" || (!m.closing && m.plan_status !== "HOLDING")) && phaseLimit(item,phase) > 0;
    return `<h3 class="budget-label">阶段补救预算</h3><p class="caption">两阶段分别批准，不继承。限额只适用于补救。</p>` +
      list(["OPEN","CLOSE"].flatMap(key => {
        const label = phaseName(key);
        const budget = m.budgets?.[key];
        return [[`${label}固定上限`,money(phaseLimit(item,key))],
          [`${label}已批准`,money(budget?.cap)],
          [`${label}已用 / 已预留`,`${money(budget?.used)} / ${money(budget?.reserved)}`]];
      })) +
      (allowed ? `<div class="actions budget-actions">${button(`调整${phaseName(phase)}补救预算`,"PAIR_BUDGET","quiet",item.id)}</div>` : "");
  }

  function directionalDetail(item) {
    const m = item.metrics ?? {};
    const unresolved = state.recovery_required && state.active_instance === item.id;
    return metrics(metric("策略目标仓位",number(m.target_qty),"目标数量"),
      metric(unresolved ? "最近已核对仓位" : "当前实际仓位",number(m.actual_qty),unresolved ? "最新状态等待对账" : "模拟已对账数量"),
      metric("已实现收益",money(m.realized_pnl),"逐笔已确认结果"),
      metric("未实现盈亏",money(unresolved ? null : m.unrealized_pnl),unresolved ? "仓位未核对" : "以可用行情估值")) +
      `<section class="panel section"><h2>目标和风险</h2>${list([["市场",scopeLabels(item) || read(item.params,"market","instrument","symbol")],["最近信号",read(m,"signal","signal_reason","reason") ?? statusLabel(item.intent_status)],["止损状态",read(m,"stop_status") ?? "由受限退出信号触发"],["反向", "先归零并核对。新增反向风险需明确授权。"],["手续费",money(m.fees)],["已确认资金费",money(m.actual_funding)],["预测资金费",money(m.predicted_funding)]])}</section>`;
  }

  function pairedDetail(item) {
    const m = item.metrics ?? {};
    const a = m.position_base?.A;
    const b = m.position_base?.B;
    const target = read(m,"target_usdt") ?? item.params?.target_usdt;
    const progress = Number(target) > 0 && present(m.matched_open_usdt) ? Math.min(1, Number(m.matched_open_usdt) / Number(target)) : null;
    const matched = money(m.matched_open_usdt);
    const caption = `<div class="bar-pair"><div class="label"><span>已配平开仓</span><strong class="numeric">${esc(matched)} / ${esc(money(target))}</strong></div>${present(progress) ? `<progress max="1" value="${progress}" aria-label="已配平开仓比例"></progress>` : ""}</div>`;
    const pairedRules = m.opening ?? item.params?.opening ?? item.params;
    const finished = done(item.status) || done(m.plan_status);
    const exit = finished ? [] : [
      ["退出估算覆盖",present(m.exit_coverage) ? `${number(Number(m.exit_coverage) * 100,2)}%` : missing],
      ["覆盖部分估算毛额",money(m.exit_gross)],["覆盖部分估算费用",money(m.exit_fee)],["退出估算净额",money(m.exit_net)]
    ];
    return `<div class="split section"><section class="panel"><h2>双腿配平</h2>${caption}${list([["当前阶段",statusLabel(read(m,"phase","paired_status"))],["计划状态",statusLabel(m.plan_status)],["腿 A 实际仓位",number(a)],["腿 B 实际仓位",number(b)],["未配平数量",number(read(m,"unpaired_qty","residual_qty"))],["已配平平仓",money(m.matched_close_usdt)]])}${pairBudgetSummary(item,finished)}</section><section class="panel"><h2>阶段授权与费用</h2>${list([["开仓 E / F",`${bp(pairedRules?.edge_bp)} / ${bp(pairedRules?.floor_bp)}`],["平仓 E / F",present(m.closing?.edge_bp) ? `${bp(m.closing.edge_bp)} / ${bp(m.closing.floor_bp)}` : "待手动确认"],["已确认资金费",money(read(m,"actual_funding","funding_actual"))],["预测资金费",money(read(m,"predicted_funding","funding_predicted"))],["已结算手续费",money(m.fees)],...exit])}</section></div>`;
  }

  function accountTable(accounts) {
    if (!accounts.length) return `<div class="sheet">${block("暂无模拟账户余额", "开始离线回放后，独立显示账户的可用、锁定与策略归属。")}</div>`;
    return table(["市场 / 账户", "标的", "可用库存", "归属净变动", "可用报价币", "预留 / 锁定"], accounts.map(row => [
      esc([read(row,"venue","market"),read(row,"account","id")].filter(present).join(" / ") || "待核对"), esc(read(row,"instrument","symbol","asset") ?? missing),
      esc(number(read(row,"available_base","free_base","base","qty"))), esc(number(row.net_qty)),
      esc(money(read(row,"available_quote","free_quote","cash_usdt","quote"))),
      esc(money(read(row,"reserved_usdt","locked_usdt","locked_quote","reserved_quote")))
    ]));
  }

  function inventoryDetail(item) {
    const m = item.metrics ?? {};
    return `${item.unwind_requested ? `<aside class="alert">${icon("warning")}<div><strong>正在恢复归属库存</strong><p>新机会已停。按两个市场各自的限价和余额独立处置。</p></div></aside>` : ""}<div class="strip"><b>模拟产品可比假设</b><span>Bitget 与 Gate 保持各自库存。不可划转，真实产品条款待验收。</span></div>` +
      metrics(metric("已完成轮次",number(m.rounds,0),"实例可持续运行"), metric(item.status === "STOPPED" ? "末次已核对价差" : "可执行净价差",bp(m.spread_bp),"模拟深度及手续费"),
        metric("累计价差毛额",money(m.spread_capture_usdt),"费用另列"), metric("本轮残余",number(read(m,"unpaired_qty","residual_qty")),"待配平库存")) +
      section("两地库存", "账户分别对账", accountTable(rows(m.inventory))) +
      `<section class="panel section"><h2>收益与当前约束</h2>${list([["库存已实现价格盈亏",money(m.realized_pnl)],["手续费",money(m.fees)],["当前等待原因",read(m,"reason","pause_reason") ?? item.reason],["每轮上限",number(item.params?.max_qty)],["交易触发",bp(item.params?.min_net_bp)],["转账与借币","关闭"]])}</section>`;
  }

  function strategy(id) {
    const item = get("instances", id);
    if (!item) return heading("STRATEGY", "策略详情", "此策略实例不存在于当前工作区。") + `<div class="sheet">${block("暂无详情","选择已创建的策略实例。",ref("返回我的策略","strategies"))}</div>`;
    const kind = strategyType(item);
    const groups = rows(state.groups).filter(row => row.instance_id === id);
    const related = rows(state.events).filter(row => row.instance_id === id);
    const versions = definitions().filter(def => def.strategy_id === item.strategy_id && (def.version ?? def.strategy_version) !== item.version);
    const active = state.active_instance === id;
    const phase = item.metrics?.plan_status;
    const runState = done(phase) ? badge(phase,"green","计划已完成") + badge(item.status) : badge(item.status);
    return routeButton("我的策略","strategies") + heading(kind.title,item.name,`v${item.version} · 本机模拟实例`, actionButtons(item,kind)) +
      `<div class="state-line">${runState}<span>预算 ${esc(money(item.budget_usdt))}</span>${active ? "<strong>占用唯一活跃名额</strong>" : ""}</div>` +
      (kind.pending ? `<aside class="alert">${icon("warning")}<div><strong>多腿执行待验收</strong><p>当前实例仅用于验证注册、参数和意图结构。</p></div></aside>` : "") +
      alertsFor(id).slice(0,4).map(row => alertPanel(row)).join("") +
      (kind.key === "directional" ? directionalDetail(item) : kind.key === "paired" ? pairedDetail(item) : inventoryDetail(item)) +
      section("执行组", "点击查看订单及成交", groupList(groups)) +
      `<div class="split"><section class="panel"><h2>近期审计</h2>${timeline(related.slice(-7).reverse())}</section><section class="panel"><h2>策略版本与配置</h2>${list([["策略定义",item.strategy_id],["锁定版本",item.version],["运行方式",kind.key === "inventory" ? "持续运营" : "单次任务"],["最近心跳",time(item.heartbeat_at)],["当前行情",scenarioNames[state.market_scenario] ?? missing]])}${canOperate() && !active && versions.length ? button("升级或回滚","MIGRATE","",id) : ""}${details("展开当前配置",item.params ?? {})}</section></div>`;
  }

  function funds() {
    const items = rows(state.instances);
    const summary = state.summary ?? {};
    return heading("CAPITAL & RISK", "资金与风险", "模拟账户余额和策略归属分开核对。未知费用和仓位保持待核对。") +
      alertsFor().slice(0,4).map(row => alertPanel(row)).join("") +
      metrics(metric("账户数",rows(state.accounts).length,"本机模拟账户"),metric("已预留",money(read(summary,"reserved_usdt","locked_usdt")),"避免重复占用"),
        metric("全局杠杆上限",`${state.policy?.leverage_max ?? 1} 倍`,"已有可用资金"),metric("活跃计划上限",state.policy?.active_limit ?? 1,"禁止共享资金并发")) +
      section("模拟账户事实", "余额和库存按账户归属", accountTable(rows(state.accounts))) +
      section("策略归属", "预算与账户余额为不同口径", items.length ? table(["策略","批准预算","资金占用","已实现","未实现","状态"],items.map(row => [
        ref(row.name,"strategy",row.id),esc(money(row.budget_usdt)),esc(money(row.metrics?.reserved_usdt)),
        esc(money(row.metrics?.realized_pnl)),esc(money(row.metrics?.unrealized_pnl)),badge(row.status)
      ])) : `<div class="sheet">${block("暂无策略归属","创建策略后可查看批准预算和模拟资金预留。")}</div>`);
  }

  function groupList(groups) {
    return `<div class="sheet">${groups.length ? groups.slice().reverse().map(group => `<a class="list-row" href="${href("group",group.id)}"><span><strong>${esc(groupName(group))}</strong><p class="caption">${esc(instanceName(group.instance_id))} · ${esc(time(eventTime(group)))}</p></span><span class="right">${badge(group.status ?? group.state)} ${icon("arrow")}</span></a>`).join("") : block("暂无执行组","受限模拟订单及状态变化会记录在这里。")}</div>`;
  }

  function records() {
    const instances = rows(state.instances);
    const allGroups = rows(state.groups);
    const groups = recordFilter ? allGroups.filter(row => row.instance_id === recordFilter) : allGroups;
    return heading("EXECUTION RECORDS", "交易记录", "按策略实例逐层查看执行组、订单、成交及相关的审计事件。", linkButton("历史报告","report")) +
      `<div class="chipbar" aria-label="筛选策略"><button class="button quiet" type="button" data-filter="" aria-pressed="${!recordFilter}">全部</button>${instances.map(row => `<button class="button quiet" type="button" data-filter="${esc(row.id)}" aria-pressed="${recordFilter === row.id}">${esc(row.name)}</button>`).join("")}</div>` +
      groupList(groups);
  }

  function group(id) {
    const item = get("groups",id);
    if (!item) return routeButton("交易记录","records") + heading("EXECUTION GROUP","执行组详情","该执行组不存在于当前工作区。");
    const orders = rows(state.orders).filter(row => groupIdOf(row) === id || (item.order_ids ?? item.orders ?? []).includes(row.id));
    const events = rows(state.events).filter(row => groupIdOf(row) === id);
    return routeButton("交易记录","records") + heading("EXECUTION GROUP",groupName(item),`${instanceName(item.instance_id)} · 本机模拟`) +
      `<div class="state-line">${badge(item.status ?? item.state)}${ref("返回策略详情","strategy",item.instance_id)}</div>` +
      alertsFor(item.instance_id).slice(0,3).map(row => alertPanel(row)).join("") +
      `<div class="split section"><section class="panel"><h2>组内时间线</h2>${timeline(events.slice().reverse(),"等待新的执行或回报事件。")}</section><section class="panel"><h2>信号与意图</h2>${list([["阶段",statusLabel(item.phase)],["信号 ID",item.signal_id],["意图 ID",item.intent_id],["备注",read(item,"detail","reason")]])}${details("展开原始执行组",item)}</section></div>` +
      section("组内订单", "逐笔核对", orders.length ? table(["订单","方向","委托数量","已成交","状态"],orders.map(order => [
        ref(order.id,"order",order.id),esc(order.side ?? missing),esc(number(read(order,"quantity","qty"))),
        esc(number(read(order,"filled_qty","filled_quantity"))),badge(order.status ?? order.state)
      ])) : `<div class="sheet">${block("尚无组内订单","先保留意图和风险决定，原生订单回报到达后才显示。")}</div>`);
  }

  function order(id) {
    const item = get("orders",id);
    if (!item) return routeButton("交易记录","records") + heading("ORDER & FILLS","订单与成交","该订单不存在于当前工作区。");
    const fills = rows(state.fills).filter(row => orderIdOf(row) === id);
    const back = groupIdOf(item);
    return routeButton(back ? "返回执行组" : "交易记录",back ? "group" : "records",back) +
      heading("ORDER & FILLS",`订单 ${item.id}`,`${instanceName(item.instance_id)} · 模拟回报`) +
      `<div class="state-line">${badge(item.status ?? item.state)}<span>${esc(item.side ?? missing)} · ${esc(item.instrument ?? item.symbol ?? missing)}</span></div>` +
      `<section class="panel section"><h2>订单事实</h2>${list([["客户端订单号",item.id],["模拟交易所订单号",item.venue_order_id],["委托数量",number(read(item,"quantity","qty"))],["成交数量",number(read(item,"filled_qty","filled_quantity"))],["限价",number(item.limit_price)],["回报时间",time(eventTime(item))]])}${details("展开原始订单",item)}</section>` +
      section("成交回报", "以已确认事实计入策略账本", fills.length ? table(["成交号","数量","价格","手续费","流动性","时间"],fills.map(fill => [
        esc(fill.trade_id ?? fill.id),esc(number(fill.qty ?? fill.quantity)),esc(number(fill.price)),
        esc(present(fill.fee) && present(fill.fee_currency) ? `${number(fill.fee)} ${fill.fee_currency}` : missing),
        esc(fill.liquidity ?? missing),esc(time(eventTime(fill)))
      ])) : `<div class="sheet">${block("暂无已确认成交","订单状态未知或未成交时，保留待核对状态。")}</div>`);
  }

  function exceptions() {
    const alerts = alertsFor();
    const active = state.active_instance;
    return heading("EXCEPTION QUEUE","异常处理","先核对未决订单、成交和仓位，再决定后续动作。",
      active && canOperate() ? button("核对活跃实例","RECONCILE","primary",active) : linkButton("查看策略","strategies")) +
      (alerts.length ? alerts.map(row => alertPanel(row,false)).join("") : `<div class="sheet">${block("当前无异常告警","仅反映本机模拟工作区。历史事件可在报告中查看。",ref("历史报告","report"))}</div>`) +
      `<section class="panel section"><h2>停机与风险处置</h2>${list([["暂停","停止新机会，保留当前仓位"],["停止实例","停止生成信号，继续核对在途订单"],["平仓","单独确认并按限价约束执行"],["未知回报","先核对原订单"]])}</section>`;
  }

  function report() {
    const events = rows(state.events);
    const versions = [...new Set(events.map(row => row.version).filter(present))];
    const groups = rows(state.groups);
    return routeButton("交易记录","records") + heading("AUDIT REPORTS","历史与审计","记录策略版本、执行组和操作结果，支持回放核对。") +
      `<section class="panel"><h2>最近审计事件</h2><div class="fields">${field("report-version","策略版本","",{enum:["",...versions]})}${field("report-group","执行组","",{enum:["",...groups.map(row => row.id)]})}</div><div id="report-results">${reportEvents(events)}</div></section>`;
  }
  function reportEvents(events) {
    return timeline(events.slice(-60).reverse(),"没有符合条件的审计事件。") +
      (events.length ? details("展开原始事件",events.slice(-60)) : "");
  }

  function system() {
    return heading("SYSTEM STATUS","系统","查看本机回放、权限边界与测试场景。",linkButton("异常处理","exceptions") + linkButton("历史报告","report")) +
      `<div class="split"><section class="panel"><h2>运行权限</h2>${list([["运行模式",prototype ? "高保真原型" : "离线模拟"],["当前会话",roleLabel()],["生产", "NOT READY / LIVE DISABLED"],["连接器订单权限", "默认拒绝"],["策略包输入","纯 JSON"],["外部人类安全审查","PENDING"],["界面设计确认","PENDING"],["当前盘口场景",scenarioNames[state.market_scenario] ?? missing]])}</section><section class="panel"><h2>确定性故障场景</h2><p class="caption">${canOperate() ? "场景仅写入当前本机回放。" : "只有获授权的本机操作员可以切换回放场景。"}</p>${canOperate() ? `<div class="chipbar">${Object.entries(scenarioNames).map(([key,label]) => `<button class="button quiet" type="button" data-scenario="${key}" aria-pressed="${state.market_scenario === key}">${label}</button>`).join("")}</div>` : ""}</section></div>`;
  }

  function schemaOf(definition) {
    return definition.config_schema?.properties ?? definition.config_schema?.fields ?? {};
  }

  function selectDefinition(id) {
    const all = definitions();
    const selected = all.find(def => id === def.strategy_id + "@" + (def.version ?? def.strategy_version)) ?? all[0];
    wizard = {step:0, def:selected, name:selected?.name ?? selected?.title ?? "", budget_usdt:"400", params:{}};
    for (const [name, spec] of Object.entries(schemaOf(selected ?? {}))) {
      if (spec.default !== undefined) wizard.params[name] = structuredClone(spec.default);
    }
  }

  function field(id, title, value, options = {}) {
    const attrs = options.required ? " required" : "";
    const desc = options.description ? `<small>${esc(options.description)}</small>` : "";
    let input;
    if (options.enum?.length) {
      input = `<select name="${esc(id)}"${attrs}>${options.enum.map(choice => `<option value="${esc(choice)}"${String(choice) === String(value) ? " selected" : ""}>${esc(choice === "" ? "全部" : choice)}</option>`).join("")}</select>`;
    } else if (options.type === "boolean") {
      return `<label class="check"><input type="checkbox" name="${esc(id)}"${value === true || value === "true" ? " checked" : ""}>${esc(title)}${desc}</label>`;
    } else if (["object","array"].includes(options.type)) {
      input = `<textarea name="${esc(id)}" spellcheck="false"${attrs}>${esc(present(value) ? JSON.stringify(value,null,2) : "")}</textarea>`;
    } else {
      const numeric = ["decimal","number","integer"].includes(options.type);
      input = `<input name="${esc(id)}" ${numeric ? 'inputmode="decimal"' : 'type="text"'} value="${esc(value)}"${attrs}>`;
    }
    return `<label class="field${["object","array"].includes(options.type) ? " full" : ""}"><span>${esc(title)}</span>${input}${desc}</label>`;
  }

  function paramGroup(key) {
    if (/account|market|venue|instrument|symbol|product|legs/.test(key)) return 0;
    if (/budget|rescue_limit|tranche|max_qty|risk|target_usdt|inventory|leverage/.test(key)) return 1;
    return 2;
  }

  function wizardPreview() {
    const type = strategyType(wizard.def);
    return `<h2>策略说明预览</h2><p class="caption">${esc(wizard.name || "未命名策略")} · ${esc(type.title)}</p>${list([["模拟预算",money(wizard.budget_usdt)],["实例版本",wizard.def.version ?? wizard.def.strategy_version],["运行方式",type.key === "inventory" ? "持续等待并按轮执行" : "单次计划"],["提交后","禁用配置"],["实盘权限","关闭"],["安全停止","数据过期、订单未知或资金不足"]])}`;
  }

  function create(id) {
    if (!canOperate()) return routeButton("我的策略","strategies") +
      heading("NEW STRATEGY","创建策略","只读会话可查看策略库。创建实例需要已授权的本机操作员。");
    if (!wizard) selectDefinition(id);
    if (!wizard.def) return heading("NEW STRATEGY","创建策略","请先导入可用的策略定义。",linkButton("导入策略包","import"));
    const labels = ["市场与模型","预算与规模","执行条件","风险预览"];
    const {def,step,params} = wizard;
    const schema = schemaOf(def);
    const required = def.config_schema?.required ?? [];
    const definitionsPicker = step === 0 ? `<div class="pick-grid">${definitions().map(definition => {
      const type = strategyType(definition);
      const key = definition.strategy_id + "@" + (definition.version ?? definition.strategy_version);
      return `<button class="pick" data-definition="${esc(key)}" type="button" aria-pressed="${definition.strategy_id === def.strategy_id && (definition.version ?? definition.strategy_version) === (def.version ?? def.strategy_version)}"><strong>${esc(definition.name ?? definition.title ?? type.group)}</strong><span>${esc(type.title)}</span></button>`;
    }).join("")}</div>` : "";
    const configured = Object.entries(schema).filter(([name]) => paramGroup(name) === step).map(([name,spec]) =>
      field("param:" + name, spec.title ?? spec.label ?? name,params[name], {...spec,required:required.includes(name)})).join("");
    const controls = step === 0 ? field("name","策略实例名称",wizard.name,{required:true}) :
      step === 1 ? field("budget_usdt","策略预算（USDT）",wizard.budget_usdt,{type:"decimal",required:true}) : "";
    const markets = step === 0 && rows(def.markets).length ? list(rows(def.markets).map(row => [marketLabel(row),row.account])) : "";
    const fields = step === 3 ? `<div class="alert ok">${icon("shield")}<div><strong>即将创建禁用的模拟配置</strong><p>启动、暂停、停止与处置敞口各有独立入口。存在活跃计划时会拒绝新增风险。</p></div></div>${details("展开待提交配置",params)}` :
      `${definitionsPicker}${markets}<div class="fields">${controls}${configured}</div>${!configured && step === 2 ? '<p class="caption">此定义没有额外执行参数，使用固定版本声明的规则。</p>' : ""}`;
    return routeButton("我的策略","strategies") + heading("NEW STRATEGY","创建策略","根据 Manifest 配置模拟实例，审核预算和执行边界。") +
      `<ol class="wizard-steps">${labels.map((label,index) => `<li${index === step ? ' aria-current="step"' : ""}>${index+1} · ${label}</li>`).join("")}</ol><div class="wizard-layout"><section class="panel"><h2>${labels[step]}</h2><form id="wizard-form">${fields}<div class="actions wizard-actions">${step ? '<button class="button quiet" type="button" data-back-step>上一步</button>' : ""}<button class="button primary" type="submit">${step === 3 ? "创建禁用实例" : "下一步"}</button></div></form></section><aside class="panel" id="wizard-preview">${wizardPreview()}</aside></div>`;
  }

  function importer() {
    return routeButton("我的策略","strategies") + heading("AGENT PACKAGE","导入策略包","粘贴由外部 Agent 交付的纯 JSON。服务端检查结构、权限声明和固定版本。") +
      `<div class="split"><section class="panel"><h2>策略包内容</h2><form id="import-form"><label class="field"><span>策略包 JSON</span><textarea name="package" spellcheck="false" required></textarea></label><div class="actions wizard-actions"><button class="button primary" type="submit">校验并注册</button></div></form></section><aside class="panel"><h2>注册前检查</h2>${list([["策略定义","Manifest 与参数约束"],["版本","不可变、可追踪"],["运行权限","新注册版本默认禁用"],["文件边界","不执行导入的代码"]])}</aside></div>`;
  }

  const pages = {overview,strategies,funds,records,system,strategy,group,order,exceptions,report,create,import:importer};
  function render() {
    if (!state) return;
    let [page,id] = route();
    if (!Object.hasOwn(pages,page)) page = "overview";
    const key = ["create","import","strategy"].includes(page) ? "strategies" : ["group","order","report"].includes(page) ? "records" : page === "exceptions" ? "system" : page;
    $("#navigation").innerHTML = tabs.map(([name,label,symbol]) =>
      `<a class="nav-link" href="${href(name)}"${name === key ? ' aria-current="page"' : ""}>${icon(symbol)}${label}${name === "system" && alertsFor().length ? `<span class="count">${alertsFor().length}</span>` : ""}</a>`).join("");
    $("#page-label").textContent = tabs.find(row => row[0] === key)?.[1] ?? "工作台";
    $("#top-state").innerHTML = badge(null,"amber",roleLabel()) + '<span class="disabled-live">LIVE DISABLED</span>';
    screen.innerHTML = pages[page](id);
  }

  function say(message, error = false) {
    feedback.hidden = !message;
    feedback.textContent = message ?? "";
    feedback.classList.toggle("error", error);
  }

  async function requestState() {
    if (prototype) return state ?? fixture.state(query.get("empty") === "1");
    const response = await fetch("/api/state", {cache:"no-store"});
    if (!response.ok) throw new Error("无法加载本机模拟状态。");
    const value = await response.json();
    if (value.mode !== "OFFLINE_REPLAY" || (value.live_enabled !== false && value.policy?.live_enabled !== false)) throw new Error("当前响应缺少离线及实盘禁用标记。");
    if (value.live_enabled === true || value.policy?.live_enabled === true) throw new Error("此工作台只接受离线模拟响应。");
    return value;
  }

  async function action(request) {
    if (busy) return;
    if (!canOperate() && !["IMPORT","IMPORT_TEXT","SUBMIT"].includes(request.action)) {
      say("该操作仅限已授权的本机操作员。", true);
      return;
    }
    busy = true;
    say("正在处理本机模拟操作…");
    for (const control of screen.querySelectorAll("button")) control.disabled = true;
    try {
      let result;
      if (prototype) {
        result = {id:fixture.apply(state,request)};
      } else {
        const response = await fetch("/api/action", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(request)});
        result = await response.json();
        if (!response.ok || result.ok === false) throw new Error(result.error?.message ?? result.error ?? "本机模拟操作未通过校验。");
        state = await requestState();
      }
      say("本机工作区已更新。");
      return result;
    } catch (error) {
      say(error.message, true);
      return null;
    } finally {
      busy = false;
      render();
    }
  }

  const actions = {
    START:["启动模拟","使用固定版本和批准的模拟预算进入运行状态。当前最多一个活跃计划。"],
    PAUSE:["暂停新机会","停止创建新的风险。保留仓位并继续核对已在途订单。"],
    STOP:["停止运行","退出实例的信号循环并保留历史。现有仓位需要独立处置。"],
    RECONCILE:["核对订单和账户","仅使用当前本机模拟事实核对未决订单、成交和仓位。"],
    END_OPEN:["结束开仓","停止新增开仓。处理已成交和未决委托，保留配平后的持仓。"],
    PAIR_BUDGET:["确认阶段补救预算","只调整当前双腿阶段。金额不得低于已用与预留合计，也不得超过该阶段固定上限。"],
    FUNDING:["回放资金费","将模拟已结算资金费和下一次预测分别记账。"],
    CLOSE:["手动发起平仓","按当前已对账仓位，受限价和本阶段预算约束退出。"],
    SIGNAL:["提交模拟目标","填写带符号目标。负数表示空头，零表示清仓。反向授权仍受独立风控门限制。"],
    MIGRATE:["升级或回滚","只能在允许变更的状态切换到另一已注册版本。历史事件保持原有版本。"],
    SCENARIO:["切换回放场景","仅改变当前本机回放输入。未确认订单将先进入对账流程。"]
  };

  function ask(name,id,extra = {}) {
    if (!canOperate()) return;
    const item = id && get("instances",id);
    const kind = item && strategyType(item);
    const phase = name === "PAIR_BUDGET" ? item?.metrics?.phase : null;
    if (name === "PAIR_BUDGET" && !["OPEN","CLOSE"].includes(phase)) return;
    pendingAction = {action:name, ...(id ? {instance_id:id} : {}), ...(phase ? {phase} : {}), ...extra};
    const [title,description] = name === "PAIR_BUDGET"
      ? [`确认${phaseName(phase)}补救预算`,actions.PAIR_BUDGET[1]]
      : name === "CLOSE" && kind?.key === "inventory"
      ? ["确认恢复归属库存","停止新的价差机会。按两个独立市场的限价及可用资金分别恢复归属库存。此操作不划转资产。"]
      : actions[name];
    $("#confirm-title").textContent = title;
    $("#confirm-description").textContent = description;
    $("#confirm-submit").textContent = title;
    confirmForm.reset();
    let fields = "";
    if (name === "SIGNAL") fields = `<div class="fields">${field("qty","目标","0",{required:true,type:"decimal"})}${field("unit","计量","base",{enum:["base","notional","weight"]})}${field("reason","信号类型","SIGNAL",{enum:["SIGNAL","STOP","TAKE","TIME"]})}${field("allow_reverse","允许反向开仓",false,{type:"boolean"})}</div>`;
    if (name === "CLOSE" && kind?.key === "paired") fields = `<div class="fields">${field("edge_bp","平仓门槛 E（BP）","-300",{required:true,type:"decimal"})}${field("floor_bp","平仓最低配平线 F（BP）","-350",{required:true,type:"decimal"})}${field("rescue_usdt","平仓补救预算（USDT）","0",{required:true,type:"decimal",description:`本阶段上限 ${money(phaseLimit(item,"CLOSE"))}，不继承开仓额度。`})}${field("floor_enabled","启用平仓最低配平线",true,{type:"boolean"})}</div>`;
    if (name === "PAIR_BUDGET") fields = `<div class="fields">${field("rescue_usdt","阶段补救预算（USDT）",item.metrics.budgets[phase].cap,{required:true,type:"decimal",description:`本阶段上限 ${money(phaseLimit(item,phase))}`})}</div>`;
    if (name === "MIGRATE") fields = `<div class="fields">${field("version","目标版本","",{enum:definitions().filter(def => def.strategy_id === item.strategy_id && (def.version ?? def.strategy_version) !== item.version).map(def => def.version ?? def.strategy_version),required:true})}</div>`;
    if (name === "SCENARIO") fields = `<p class="strip">${esc(scenarioNames[extra.scenario] ?? "")}</p>`;
    $("#confirm-fields").innerHTML = fields;
    dialog.showModal();
  }

  function storeFields(form) {
    const config = schemaOf(wizard.def);
    for (const item of form.elements) {
      if (!(item instanceof HTMLInputElement || item instanceof HTMLSelectElement || item instanceof HTMLTextAreaElement) || !item.name) continue;
      const {name,value} = item;
      if (name === "name" || name === "budget_usdt") wizard[name] = value.trim();
      if (!name.startsWith("param:")) continue;
      const key = name.slice(6);
      const spec = config[key];
      if (spec.type === "boolean") wizard.params[key] = item.checked;
      else if (["object","array"].includes(spec.type)) wizard.params[key] = value ? JSON.parse(value) : undefined;
      else if (["integer","number"].includes(spec.type)) {
        const numeric = Number(value);
        if (value && !Number.isFinite(numeric)) throw new Error(`参数 ${spec.title ?? key} 需要有限数字。`);
        wizard.params[key] = value ? numeric : undefined;
      } else wizard.params[key] = value || undefined;
    }
  }

  document.addEventListener("click", async event => {
    if (!(event.target instanceof Element)) return;
    const control = event.target.closest("button");
    if (!control) return;
    const data = control.dataset;
    if (Object.hasOwn(data,"cancel")) dialog.close();
    if (Object.hasOwn(data,"filter")) { recordFilter = data.filter; render(); }
    if (data.definition) { selectDefinition(data.definition); render(); }
    if (Object.hasOwn(data,"backStep")) { wizard.step--; render(); }
    if (data.scenario) ask("SCENARIO",null,{scenario:data.scenario});
    if (data.action === "STEP") await action({action:"STEP",instance_id:data.id,confirm:true});
    else if (Object.hasOwn(actions,data.action)) ask(data.action,data.id);
  });

  document.addEventListener("submit", async event => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (!["wizard-form","import-form","confirm-form"].includes(form.id)) return;
    event.preventDefault();
    const values = new FormData(form);
    try {
      if (form.id === "confirm-form") {
        if (!values.has("confirm") || !pendingAction) return;
        const request = {...pendingAction,confirm:true};
        for (const [key,value] of values) {
          if (key !== "confirm") request[key] = value;
        }
        if (request.action === "SIGNAL") request.allow_reverse = values.has("allow_reverse");
        if (values.has("floor_bp")) request.floor_enabled = values.has("floor_enabled");
        dialog.close();
        pendingAction = null;
        await action(request);
      } else if (form.id === "import-form") {
        const source = String(values.get("package"));
        const result = await action({action:"IMPORT_TEXT",package_text:source});
        if (result) go("strategies");
      } else {
        storeFields(form);
        if (wizard.step < 3) { wizard.step++; render(); return; }
        const def = wizard.def;
        const known = new Set(rows(state.instances).map(row => row.id));
        const result = await action({action:"CREATE",strategy_id:def.strategy_id,version:def.version ?? def.strategy_version,
          name:wizard.name,params:wizard.params,budget_usdt:wizard.budget_usdt});
        if (!result) return;
        const created = read(result,"id","instance_id") ?? result.result?.id ?? rows(state.instances).find(row => !known.has(row.id))?.id;
        wizard = null;
        go(created ? "strategy" : "strategies",created);
      }
    } catch (error) {
      say(error.message,true);
    }
  });

  document.addEventListener("input", event => {
    if (!(event.target instanceof Element) || !event.target.closest("#wizard-form") || !wizard) return;
    try {
      storeFields($("#wizard-form"));
      $("#wizard-preview").innerHTML = wizardPreview();
    } catch { /* The current draft input can be incomplete while typing. */ }
  });
  document.addEventListener("change", event => {
    if (!(event.target instanceof HTMLSelectElement) || !event.target.name.startsWith("report-")) return;
    const version = $('[name="report-version"]').value;
    const group = $('[name="report-group"]').value;
    $("#report-results").innerHTML = reportEvents(rows(state.events).filter(row =>
      (!version || row.version === version) && (!group || groupIdOf(row) === group)));
  });
  window.addEventListener("hashchange", () => {
    if (route()[0] !== "create") wizard = null;
    say("");
    render();
    window.scrollTo(0,0);
  });
  requestState().then(result => { state = result; render(); }).catch(error => {
    say(error.message,true);
    screen.innerHTML = `<div class="sheet">${block("本机模拟服务未就绪","确认本机服务已运行后刷新页面。",'<a class="button" href="?prototype=1#overview">查看独立设计原型</a>')}</div>`;
  });
})();
