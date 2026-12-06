import {badge, empty, esc, fmt, heading, link, panel, time, urlId} from "./ui.mjs";
import {details, facts, sourceLabel} from "./market-views.mjs";

const status = {OPEN:"待处理", RECOVERED:"已恢复", ACCEPTED:"渠道已接收", FAILED:"失败", RETRY:"重试等待",
  UNKNOWN:"未确认", UNAVAILABLE:"渠道未配置 / 不可用", SIMULATED:"模拟", CANCELED:"已取消", PENDING:"排队",
  HEALTHY:"健康", DEGRADED:"降级", UNREACHABLE:"失联", OPENED:"首次告警", UPGRADED:"升级", WORSENED:"恶化",
  ACKNOWLEDGED:"已知悉", RECLASSIFIED:"等级变化", REMINDER:"催告"};
const types = {EXPOSURE:"全平台未配平敞口", ORDER_UNKNOWN:"订单结果待核实", CORE_UNAVAILABLE:"主机或核心服务失联",
  PROTECTION:"核心保护异常", DATA_DEGRADED:"关键数据链路降级", CONTROLLED:"已受控低影响事件"};
const protect = {ACTIVE:"权威来源确认有效", FAILED:"保护失效", UNKNOWN:"未知"};
const localTime = value => value ? time(value) + " 北京时间" : "未知";
const safeLink = url => typeof url === "string" && (/^https:\/\/[A-Za-z0-9.-]+(?::[0-9]+)?\//.test(url)
  || /^http:\/\/127\.0\.0\.1:[0-9]+\//.test(url)) ? url : null;
const tone = severity => severity === "P0" ? "CRITICAL" : severity === "P1" ? "WARNING" : "INFO";
const fold = (id,title,body) => `<details class="ops-disclosure" data-market-disclosure="${id}"><summary>${esc(title)}</summary>
  <div class="ops-disclosure-body">${body}</div></details>`;

function health(data) {
  const h = data.health;
  return fold("service-health","服务健康", facts([["外部健康监测",status[h.gorkbot] ?? "未知"],["交易服务最近响应",localTime(h.last_m4)],
    ["上次巡检",localTime(h.watch_tick_at)]]) +
    (h.targets?.length ? `<ul class="ops-list">${h.targets.map(row => `<li><div><strong>${esc(row.target)}</strong>
    <small>状态变更 ${esc(localTime(row.changed_at))}</small></div>${badge(row.status,status[row.status])}</li>`).join("")}</ul>`
    : empty("看门狗状态尚不可用")) +
    (h.incidents?.length ? `<ul class="ops-list">${h.incidents.map(row => `<li><div><strong>${esc(types[row.type] ?? "服务健康事件")}</strong>
      <small>${esc(status[row.status])} · ${esc(localTime(row.observed_at))}</small></div>
      ${safeLink(row.link) ? link("看门狗详情",row.link,"button") : ""}</li>`).join("")}</ul>` : ""));
}

function ledger(data) {
  const row = data.ledger;
  const known = v => v === null || v === undefined ? "待核算" : v;
  return fold("period-ledger","本期成交与费用", facts([["报告区间",localTime(data.from) + " 至 " + localTime(data.to)],
    ["风控日界",data.risk_daily_boundary],["账本",row ? "已收到本期记录" : "待接入"],
    ["派单尝试 / 订单 / 成交 / 配平",[row?.attempts,row?.orders,row?.fills,row?.paired].map(known).join(" / ")],
    ["已实现净收益 USDT",known(row?.net_usdt)],["费用 USDT",known(row?.fees_usdt)],["费用口径",known(row?.fee_basis)]]));
}

export function operations(data, inReport=false) {
  const mode = data.platform;
  const risk = data.risk;
  return `${inReport ? "" : heading("监控总览", sourceLabel(data.mode))}
    <div class="market-summary">
    ${panel("量化运行模式", `<strong class="market-mode">${esc(mode.mode === "UNKNOWN" ? "量化状态未知" : mode.mode)}</strong>
      ${facts([["来源可信度",mode.quality === "SIMULATED" ? "离线模拟" : mode.quality === "AUTHORITATIVE" ? "量化权威事件" : "待核实"],
      ["状态时间",localTime(mode.observed_at)],["原因",mode.reason]])}${link("既有策略工作台","#strategies","text-link")}`)}
    ${panel("市场监控", facts([["运行 / 暂停",data.monitors.active + " / " + data.monitors.paused],
      ["当前发现候选",data.market.candidate_count],["最后完整扫描",localTime(data.market.last_full)],
      ["扫描降级",data.market.degraded ?? "暂无记录"]]) + link("查看机会","#opportunities","text-link"))}
    ${panel("待处理风险", facts([["紧急 P0",data.open_counts.P0 ?? 0],["重要 P1",data.open_counts.P1 ?? 0],
      ["已核验未配平金额（USDT）",risk.quality === "VERIFIED" ? risk.amount_usdt : null],["观测时间",localTime(risk.observed_at)]]) +
      link("事件与通知","#monitor-events","text-link"))}
    </div>
    ${mode.strategies ? fold("strategy-modes","策略运行方式", mode.strategies.length
      ? facts(mode.strategies.map(s => [s.id,s.mode + " · " + s.reason])) : empty("当前无策略实例")) : ""}
    <div class="market-columns">${health(data)}${ledger(data)}</div>
    ${inReport ? "" : panel("最近一次运营日报", data.last_report ? facts([
      ["统计截止",localTime(data.last_report.to)],["生成",localTime(data.last_report.as_of)],
      ["生成状态",status[data.last_report.delivery_window]],["待人工介入",data.last_report.needs_attention ? "是" : "本地记录中暂无"],
      ["此前缺报",data.last_report.missed_previous_days]]) : empty("尚无日报记录"),
      {action:link("查看日报详情","#monitor-report","button")})}`;
}

export function reportDetail(current) {
  const data = current.last_report;
  return `${heading("运营日报", "北京时间每日 12:00 · 最近一次生成记录。",link("返回总览","#monitor-overview","button"))}
    ${data ? operations(data,true) + panel("报告期风险与通知", facts([
      ["生成状态",status[data.delivery_window]],["生成时间",localTime(data.as_of)],
      ["仍待处理的重要事件",(data.open_counts.P0 ?? 0)+(data.open_counts.P1 ?? 0)],
      ["TG / Bark 未确认尝试",(data.failed_attempts.telegram ?? 0) + " / " + (data.failed_attempts.bark ?? 0)],
      ["通知送达",status[current.report_delivery?.state] ?? "未知"]]) + (data.open_incidents.length
        ? fold("report-open","查看待处理事件",`<ul class="ops-list">${data.open_incidents.map(row=>`<li>${link(types[row.type] ?? "风险事件",details("monitor-event",row.id))} ${badge(tone(row.level),row.level)}</li>`).join("")}</ul>`) : "") +
        (data.resolved_incidents.length ? fold("report-recovered","查看本期恢复记录",`<ul class="ops-list">${data.resolved_incidents.map(row=>`<li>${link("已恢复事件 · "+localTime(row.at),details("monitor-event",row.id))}</li>`).join("")}</ul>`) : "")) : empty("尚未生成日报")}`;
}

function opportunityNotices(rows) {
  return panel("机会提醒", rows.length ? `<ul class="ops-list">${rows.map(row => `<li>
    <div><strong>${link(row.name,details("watch-detail",row.monitor_id))}</strong>
      <small>监控条件命中 · ${esc(localTime(row.at))}</small></div>
    <div>${Object.entries(row.channels).map(([channel, state]) => badge("INFO",
      (channel === "telegram" ? "Telegram" : "Bark") + " · " + (status[state] ?? "待核实"))).join(" ")}</div></li>`).join("")}</ul>`
    : empty("暂无机会提醒","可在监控条件中开启静默提醒。"));
}

function simulatedPlan(row, origin) {
  if (row.status !== "OPEN" || row.source !== "phase3-local-simulation" ||
      !["ORDER_UNKNOWN", "PROTECTION"].includes(row.type)) return null;
  const match = /^phase3-(order_unknown|protection)-([a-f0-9]{32})$/.exec(row.id);
  return match?.[1] === row.type.toLowerCase() ? details("trade-plan",match[2],origin) : null;
}

function incidentRows(rows) {
  const priority = {P0:0, P1:1, P2:2};
  const sorted = rows.slice().sort((a, b) => (priority[a.level] ?? 3) - (priority[b.level] ?? 3) ||
    b.observed_at - a.observed_at);
  return `<ul class="ops-list">${sorted.map(row => {
    const evidence = details("monitor-event",row.id);
    const plan = simulatedPlan(row,"#monitor-events");
    return `<li><div><strong>${esc(types[row.type] ?? "事件")}</strong>
      <small>${esc(localTime(row.observed_at))} · ${esc(row.body?.service ?? row.source)}</small></div>
      <div>${badge(tone(row.level),row.level)} ${badge(row.status,status[row.status])}
        ${row.ack_at ? badge("INFO","已知悉") : ""}
        ${plan ? link("查看模拟计划",plan,"button") + " " : ""}
        ${link("详情",evidence,"button")}</div></li>`;
  }).join("")}</ul>`;
}

export function eventList(data, summary, tradingAlerts = null) {
  const pending = data.rows.filter(row => row.status === "OPEN");
  const history = data.rows.filter(row => row.status !== "OPEN");
  return `${heading("事件与通知")}
    ${tradingAlerts ? `<div data-trading-alerts>${tradingAlerts()}</div>` : ""}
    ${panel("待处理事件",pending.length ? incidentRows(pending) : empty("当前无待处理监控事件"))}
    ${history.length ? `<details class="ops-disclosure" data-market-disclosure="incident-history">
      <summary>历史事件 · ${history.length} 项</summary>
      <div class="ops-disclosure-body">${incidentRows(history)}</div></details>` : ""}
    ${opportunityNotices(data.opportunity_notifications ?? [])}
    ${health(summary)}`;
}

export function eventDetail(row, at, sourceMode) {
  const data = row.body;
  const age = at - row.observed_at;
  const verified = data.quality === "VERIFIED" && Number.isSafeInteger(row.observed_at) && age >= 0 && age <= 300000;
  const amount = verified && data.amount_usdt !== undefined && data.amount_usdt !== null
    ? data.amount_usdt + " USDT" : "未知";
  const plan = simulatedPlan(row,details("monitor-event",row.id));
  return `${heading(types[row.type] ?? "事件详情",localTime(row.observed_at),link("返回事件","#monitor-events","button"))}
    <div class="market-strip">${badge(tone(row.level),row.level)} ${badge(row.status,status[row.status])}
      ${plan ? link("查看模拟计划",plan,"button") : ""}
      ${row.ack_at ? badge("INFO","已知悉") : row.status === "OPEN" ?
        `<button class="button" data-event-ack="${esc(row.id)}" data-revision="${row.revision}" type="button">我已知悉</button>` : ""}
      <output data-event-message aria-live="polite"></output></div>
    ${panel("当前影响与处理",facts([
      ...(data.service ? [["受影响服务",data.service],["最近可信心跳",localTime(data.last_heartbeat)]] : []),
      ["影响",amount + (data.strategy_count ? " · " + data.strategy_count + " 个策略" : "")],
      ["保护",verified ? (sourceMode === "FIXTURE" ? "模拟 · " : "") + protect[data.protection] : "当前状态待核实"],["可信程度",verified ? (sourceMode === "FIXTURE" ? "模拟权威事件" : "权威证据") : "未知 / 过期"],
      ["下一步",row.status === "RECOVERED" ? "事件已恢复，可查看状态变化。" : plan ? "打开对应模拟计划，核对原单与敞口。" :
        data.intervention ? "请核对账户与当前交易组。知悉仅记录你已看到这次提醒。" : "等待下一次状态更新。"]]))}
    ${fold("incident-timeline","状态变化",row.timeline.length ? `<ul class="ops-list">${row.timeline.map(v => `<li><div>
      <strong>${esc(status[v.phase] ?? "状态更新")}</strong><small>${esc(localTime(v.at))}</small></div></li>`).join("")}</ul>` : empty("暂无变更"))}
    ${fold("incident-delivery","通知送达",row.deliveries.length ? `<ul class="ops-list">${row.deliveries.map(d => `<li><div>
      <strong>${d.channel === "telegram" ? "Telegram" : "Bark"} · ${esc(status[d.phase] ?? d.phase)}</strong>
      <small>${esc(localTime(d.created_at))}</small></div>
      ${badge(d.state,status[d.state] ?? "待核实")}</li>`).join("")}</ul>` : empty("此事件暂无通知记录"))}`;
}
