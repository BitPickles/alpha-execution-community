import { badge, empty, esc, fmt, meta, panel, time } from "./ui.mjs";
import { balanceBars, icon } from "./visuals.mjs";
import { M4_RUNTIME_POLL_MS, currentM4Runtime, m4Access, m4ExecutionBadge, m4Snapshot, readOrderAlerts, storeOrderAlerts } from "./m4-source.mjs";
import { watchM4Runtime } from "./m4-feed.mjs";
import { marketDepth, marketSampling } from "./m4-market.mjs";
import { opportunityFunnel } from "./m4-funnel.mjs";
import { p1Marker } from "./incidents.mjs";
import { dailyPnlDayLabel, realizedDisplay } from "./monitor-data.mjs";
import { bindPerformanceCurve, performanceCurve, returnSource } from "./monitor.mjs";
import { bindTradeGlow, fillTimeline } from "./fill-timeline.mjs";
import { celebrateDailyProfit } from "./daily-celebration.mjs";
import { bindM4Launch } from "./m4-launch.mjs";

const main = document.getElementById("main");
const header = document.getElementById("global-status");
const nav = document.getElementById("primary-nav");
const access = m4Access();
let productionFeed;
const liveControl = bindM4Launch(header, access, () => productionFeed?.publish());
document.title = "Alpha Execution · OpenAI 策略详情";
document.querySelector(".brand").href = "/#overview";

const sections = [["overview", "总览", "chart"], ["strategies", "我的策略", "inventory"],
  ["funds", "资金与风险", "wallet"], ["records", "交易记录", "orders"], ["system", "系统", "shield"]];
const workspace = document.documentElement.hasAttribute("data-local-workspace");
const destinations = workspace ? [
  ["/#overview", "工作台", "chart"], ["/#strategies", "策略", "inventory"],
  ["/#strategy/m4-openai-spot/rules", "当前策略配置", "shield"],
  ["/#account-center", "资产与账户", "wallet"], ["/#records", "交易记录", "orders"],
  ["/#agent-access", "Agent 接入", "lock"],
] : [["/#overview", "返回运营总览", "chart"], ...sections.map(([id, name, symbol]) => ["#" + id, name, symbol])];
nav.innerHTML = destinations.map(([href, name, symbol]) =>
  `<a href="${href}">${icon(symbol)}<span>${name}</span></a>`).join("");
main.innerHTML = `<div class="monitor home-dashboard m4-runtime-detail">${sections.map(([id]) =>
  `<section id="${id}" class="overview-details"></section>`).join("")}</div>`;
const section = id => document.getElementById(id);
let renderedRecords;
let fundingWarnings = [];
let orderAlerts = access ? readOrderAlerts() : {};
let monitorPeriod = "7D";
let returnSnapshot = null;
let returnDisplay = null;
const realizedChart = { demo: false, realized: true };

header.innerHTML = '<span class="mode-badge">实盘运行数据</span><span data-global-execution></span>' +
  liveControl.trigger + '<span data-global-inbox hidden></span>';

function showHeader(data, snapshot) {
  const { executionStatus, lastHeartbeatAt } = snapshot.health;
  liveControl.update(data, executionStatus);
  const status = header.querySelector("[data-global-execution]");
  const markup = m4ExecutionBadge(executionStatus, lastHeartbeatAt);
  if (status.innerHTML !== markup) status.innerHTML = markup;
  const active = snapshot.incidents.filter(row => row.priority === "P0" && row.status === "OPEN");
  const inbox = header.querySelector("[data-global-inbox]");
  const alerts = active.length ? `<a class="inbox-trigger inbox-urgent" href="/#incidents" aria-label="查看 P0 告警">
    <b>P0 ${active.length}</b><span class="inbox-headline">${esc(active[0].title)}</span></a>` : fundingWarnings.length
    ? `<a class="inbox-trigger" href="/#incidents" aria-label="查看 P1 资金警告">${p1Marker(fundingWarnings)}</a>` : "";
  if (inbox.innerHTML !== alerts) inbox.innerHTML = alerts;
  inbox.hidden = !alerts;
}

function value(raw, unit = "") {
  return typeof raw === "string" && raw !== "" || typeof raw === "number" && Number.isFinite(raw)
    ? `${esc(raw)}${unit ? ` <span class="unit">${esc(unit)}</span>` : ""}` : "待核对";
}

function metrics(rows) {
  return `<dl class="monitor-profit-breakdown">${rows.map(([label, raw, unit]) =>
    `<div><dt>${esc(label)}</dt><dd>${value(raw, unit)}</dd></div>`).join("")}</dl>`;
}

function renderReturnCurve(upper) {
  const display = realizedDisplay(returnSnapshot, monitorPeriod, returnDisplay);
  returnDisplay = display;
  const curve = upper.querySelector("[data-return-key]");
  if (curve?.dataset.returnKey === display.key) {
    const note = curve.querySelector("[data-return-source]");
    const source = returnSource(display);
    if (note.textContent !== source) note.textContent = source;
    return;
  }
  const focus = curve?.contains(document.activeElement) ? document.activeElement.dataset.monitorPeriod ?? "plot" : null;
  const options = { ...realizedChart, display };
  const markup = performanceCurve(display.points, monitorPeriod, options);
  if (curve) curve.outerHTML = markup;
  else upper.insertAdjacentHTML("beforeend", markup);
  bindPerformanceCurve(upper, display.points, monitorPeriod, options, selected => {
    monitorPeriod = selected;
    renderReturnCurve(upper);
  });
  if (focus) upper.querySelector(focus === "plot" ? ".monitor-plot-link" : `[data-monitor-period="${focus}"]`)?.focus({ preventScroll: true });
}

function renderRecords(markup) {
  if (markup === renderedRecords) return;
  const target = section("records");
  const open = new Set(Array.from(target.querySelectorAll("[data-runtime-detail][open]"), row => row.dataset.runtimeDetail));
  const focused = document.activeElement?.closest(".trade-group-details > summary")?.parentElement.dataset.runtimeDetail;
  target.innerHTML = markup;
  bindTradeGlow(target);
  for (const row of target.querySelectorAll("[data-runtime-detail]")) {
    if (open.has(row.dataset.runtimeDetail)) row.open = true;
    if (row.dataset.runtimeDetail === focused) row.querySelector("summary").focus({ preventScroll: true });
  }
  renderedRecords = markup;
}

function showUnavailable(message, snapshot) {
  returnSnapshot = null;
  const overview = section("overview");
  const upper = overview.querySelector(".monitor-upper");
  const unavailable = empty(message, "收到有效的生产快照后自动恢复。");
  if (upper) {
    overview.querySelector(".home-heading").innerHTML = '<h1>OpenAI 盘前套利 · 生产详情</h1>' + badge("UNAVAILABLE");
    upper.firstElementChild.innerHTML = unavailable;
    renderReturnCurve(upper);
    overview.querySelector("[data-m4-market]").replaceChildren();
  } else {
    overview.innerHTML = panel("运营总览", unavailable);
  }
  for (const [id, name] of sections.slice(1)) {
    if (id !== "records") section(id).innerHTML = panel(name, empty("数据暂不可用"));
  }
  renderRecords(fillTimeline(null, snapshot));
}

function table(headers, rows) {
  return `<div class="table-wrap"><table><thead><tr>${headers.map(label => `<th scope="col">${label}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}

function showRuntime(data, snapshot) {
  const execution = snapshot.health.executionStatus;
  const heartbeat = data.lastSampleAtMs;
  const status = execution.label;
  const health = execution.tone === "danger" ? badge("BLOCKED", "风控冻结")
    : data.unfinishedPair || data.executionState === "ORDER_RECOVERY" ? badge("BLOCKED", "原单待恢复")
    : snapshot.health.status === "HEALTHY"
      ? badge("HEALTHY", "生产快照正常") : badge("DEGRADED", "生产数据降级");
  const recentAccount = snapshot.health.accountAt;
  const ledger = recentAccount ? data : {};
  const venueLabel = { bitget: "Bitget", gate: "Gate" };
  const overview = section("overview");
  returnSnapshot = snapshot;
  if (!overview.querySelector("[data-m4-market]")) {
    overview.innerHTML = '<header class="home-heading"></header><div class="monitor-upper"></div><div data-m4-market></div>';
  }
  const heading = overview.querySelector(".home-heading");
  const upper = overview.querySelector(".monitor-upper");
  heading.innerHTML = `<h1>OpenAI 盘前套利 · 生产详情</h1>${health}`;
  const summary = `
    <section class="monitor-profit" aria-label="账本盈亏"><h2>今日已实现净盈亏</h2>
      <p class="monitor-hero-number"><strong>${fmt(ledger.todayPnlUsdt, "", 8)}</strong><span>USDT</span></p>
      ${metrics([["累计已实现净盈亏", ledger.realizedPnlUsdt, "USDT"], ["执行状态", status],
        ["持久冻结", data.durableHalt === null ? "无" : data.durableHalt]])}
      <p class="monitor-day">生产账本 · ${dailyPnlDayLabel(snapshot.production.dailyPnlTimezone)}</p></section>`;
  if (upper.firstElementChild) upper.firstElementChild.outerHTML = summary;
  else upper.innerHTML = summary;
  renderReturnCurve(upper);
  overview.querySelector("[data-m4-market]").innerHTML = marketDepth(data.markets) + meta("交易后台", heartbeat);

  const opportunities = Array.isArray(data.opportunities) ? data.opportunities : [];
  const qualified = opportunities.filter(row => row?.estimateSource === "RECONCILED_ACCOUNT_PROJECTION");
  section("strategies").innerHTML = panel("我的策略", metrics([["当前策略", data.strategy], ["执行状态", status],
    ["执行原因", execution.reason], ["订单通道", snapshot.health.orderChannel]]) + (qualified.length ?
    `<div class="monitor-lower">${qualified.map(row => {
      const title = `${venueLabel[row.buy_venue]} 买 / ${venueLabel[row.sell_venue]} 卖`;
      return `<section><h3>${esc(title)}</h3>${balanceBars([
        { label: "预计净价差", value: row.netEdgeBp },
        { label: "库存门槛", value: row.inventoryThresholdBp, tone: "flat" },
      ], "BP", title, { zeroCentered: true }) || empty("暂无可核验估算")}</section>`;
    }).join("")}</div>` : empty("暂无经账户核对的套利估算"))) + opportunityFunnel(data.opportunityFunnel);

  const balances = ["bitget", "gate"].flatMap(venue => Object.entries(ledger.balances?.[venue] ?? {}).map(([asset, balance]) =>
    [venueLabel[venue], esc(asset), value(balance?.total), value(balance?.available), value(balance?.locked)]));
  section("funds").innerHTML = panel("资金与风险", metrics([["风险敞口", ledger.exposureUsdt, "USDT"],
    ["敞口数量", data.exposureQuantity], ["Bitget 账户", ledger.accounts?.bitget], ["Gate 账户", ledger.accounts?.gate],
    ["最近账户快照", recentAccount ? time(data.accountObservedAtMs) : null],
    ["待核对交易对", data.unfinishedPair?.state ?? (ledger.orders == null ? null : "无")]]) + (balances.length
    ? table(["交易所", "资产", "总量", "可用", "冻结"], balances) : empty("账户余额待核对")));

  const records = panel("交易记录", metrics([["未完成订单", ledger.orders], ["生产账本成交笔数", ledger.fills],
    ["Bitget 实际手续费", ledger.fees?.bitget ?? (ledger.fills === 0 ? "暂无成交" : null)],
    ["Gate 实际手续费", ledger.fees?.gate ?? (ledger.fills === 0 ? "暂无成交" : null)]]));
  renderRecords(records + fillTimeline(null, returnSnapshot));

  const events = Array.isArray(data.events) ? [...data.events].reverse() : [];
  section("system").innerHTML = marketSampling(data, M4_RUNTIME_POLL_MS) + panel("系统", metrics([["运行版本", data.sourceRevision], ["运行模式", data.mode],
    ["最近心跳", time(heartbeat)]]) + (events.length
    ? table(["北京时间", "状态", "原因"], events.map(event => [esc(time(event.atMs)), value(event.state), value(event.reason)]))
    : empty("暂无状态事件")));
  main.setAttribute("aria-busy", "false");
  celebrateDailyProfit(returnSnapshot);
}

productionFeed = watchM4Runtime(access, (data, now, error, checking) => {
  const snapshot = m4Snapshot(data, now, error, fundingWarnings, orderAlerts, { pendingPause: liveControl.pausePending, checking });
  if (access) storeOrderAlerts(snapshot.orderAlerts, orderAlerts);
  orderAlerts = snapshot.orderAlerts;
  fundingWarnings = snapshot.fundingWarnings;
  showHeader(data, snapshot);
  if (currentM4Runtime(data, now)) showRuntime(data, snapshot);
  else showUnavailable(snapshot.health.executionStatus.reason, snapshot);
  main.setAttribute("aria-busy", "false");
});
