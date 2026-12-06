import { badge, empty, esc, fmt, kindLabel, link, meta, orderedStrategies, time } from "./ui.mjs";
import { balanceBars, fillRail, icon, reading, signedValue } from "./visuals.mjs";
import { demoFrames, equityStats, equityWindow, monitorData, realizedDisplay } from "./monitor-data.mjs";
import { bindMonitor, performanceCurve, profit } from "./monitor.mjs";
import { bindFillTimeline, fillTimeline } from "./fill-timeline.mjs";

const tradingDay = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", dateStyle: "short" });

function overviewHealth(snapshot) {
  const { health, source, asOf } = snapshot;
  return `<section class="health-strip" aria-label="系统健康">
    <div class="health-primary">${badge(health.status)}</div>
    <details class="health-source" data-home-detail="health"><summary>同步与对账 ${icon("chevron")}</summary>
      <div class="health-times"><span>有效数据 <b>${esc(time(health.dataAt))}</b></span>
        <span>最近对账 <b>${esc(time(health.reconciledAt))}</b></span>${meta(source, asOf)}
        ${health.blockedReason ? `<span class="home-block-reason">${esc(health.blockedReason)}</span>` : ""}</div>
    </details>
  </section>`;
}

function kpi(label, value, id, symbol, extra = "") {
  return `<div class="kpi" data-testid="${id}"><span>${icon(symbol)}${esc(label)}</span><strong>${value}</strong>${extra}</div>`;
}

function countRing(current, limit, { label, note, id, warnWhenFull = false }) {
  const count = reading(current), total = reading(limit);
  const known = count !== null && count >= 0 && total !== null && total > 0;
  return `<div class="slot-summary" data-testid="${id}">
    <div class="slot-ring${warnWhenFull && known && count >= total ? " is-full" : ""}">
      ${known ? `<svg viewBox="0 0 100 100" aria-hidden="true" focusable="false">
        <circle cx="50" cy="50" r="44"/>
        <circle class="slot-fill" cx="50" cy="50" r="44" pathLength="100" stroke-dasharray="${Math.min(100, 100 * (count / total))} 100"/>
      </svg>` : ""}
      <strong>${known ? `${fmt(count)} / ${fmt(total)}` : "待核对"}</strong>
    </div>
    <span>${esc(label)}</span>
    <small>${esc(note)}</small>
  </div>`;
}

function riskDrawdown(series) {
  const { drawdown, drawdowns } = equityStats(equityWindow(series, "7D"));
  const start = drawdowns[0]?.at;
  const duration = drawdowns.at(-1)?.at - start;
  const depth = Math.max(.05, drawdown);
  const line = duration > 0 ? drawdowns.map(({ at, value }, i) =>
    `${i ? "L" : "M"}${(240 * (at - start) / duration).toFixed(2)} ${(3 - 31 * value / depth).toFixed(2)}`).join(" ") : "";
  const magnitude = drawdown === null ? signedValue(null, "%") : fmt(drawdown, "%", 3);
  return `<div class="risk-drawdown-label"><span title="按策略权益估值计算，从区间高点回落的最大幅度">最大回撤 · 7D</span><strong>${magnitude}</strong></div>
    ${line ? `<svg class="risk-drawdown-plot" viewBox="0 0 240 38" preserveAspectRatio="none" role="img"
      aria-label="近七天各时点权益相对当时区间高点的回撤">
      <path class="risk-drawdown-area" d="${line} L240 3 H0 Z"/>
      <path class="risk-drawdown-zero" d="M0 3 H240"/>
      <path class="risk-drawdown-line" d="${line}"/>
    </svg>` : '<span class="risk-drawdown-empty">暂无回撤曲线</span>'}`;
}

function overviewMetrics(snapshot, series) {
  const { health, production, strategies, summary } = snapshot;
  const running = production
    ? countRing(summary.running, strategies.length, { label: "已确认下单开启", note: "开启 / 已接入策略", id: "running-count" })
    : countRing(summary.activeSlots, health.activeLimit, { label: "执行名额", note: health.slotReason || "占用原因待核对",
      id: "slot-count", warnWhenFull: true }) +
      kpi("运行中策略", fmt(summary.running), "running-count", "activity");
  const slots = summary.activeSlots == null || health.activeLimit == null
    ? "待核对" : `${fmt(summary.activeSlots)} / ${fmt(health.activeLimit)}`;
  return `
    <section class="overview-runtime" aria-label="运行状态">
      <div class="monitor-section-head"><h2>资金与风险</h2>${link("查看详情", "#funds", "monitor-more")}</div>
      <div class="risk-summary">
        <div class="risk-execution">${running}</div>
        <div class="overview-breakdown">
          ${kpi(production ? "未对冲敞口" : "风险敞口", fmt(summary.exposureUsdt, "USDT"), "exposure-total", "shield")}
          ${kpi("实际预留", fmt(summary.reservedUsdt, "USDT"), "reserved-total", "wallet",
            fillRail(summary.reservedUsdt, summary.approvedBudgetUsdt, "实际预留占获批预算"))}
          ${production ? `<div class="risk-execution-group">${kpi("在途双腿执行组", slots, "slot-count", "orders",
            `<small>${esc(health.slotReason || "执行组状态待核对")}</small>`)}</div>`
            : `<div class="risk-drawdown" data-testid="home-drawdown">${riskDrawdown(series)}</div>`}
        </div>
      </div>
    </section>`;
}

function overviewStrategies(snapshot, data, stream) {
  const ranked = data.strategies.filter(row => row.pnl !== null).slice(0, 4);
  const contribution = balanceBars(ranked.map(item => ({ label: item.name, value: item.pnl, signed: true, instanceId: item.id })),
    "USDT", "策略今日净盈亏", { zeroCentered: true });
  const header = `<div class="monitor-section-head"><h2>${stream ? "运行策略" : "今日策略表现"}</h2>
    <a class="monitor-more" href="#strategies">查看全部 ${icon("chevron")}</a></div>`;
  const performance = contribution && !stream ? `<div class="overview-contribution">${contribution}</div>` : "";
  if (snapshot.production) return `<section class="home-strategies">${header}
    ${performance || empty("今日净盈亏待核对")}</section>`;
  const ordered = orderedStrategies(snapshot.strategies, snapshot.incidents).slice(0, 4);
  const rows = ordered.map(item => `<li><button type="button" class="overview-strategy" data-open-strategy="${esc(item.id)}">
      <span class="overview-strategy-name"><span class="viz-tile">${icon(item.kind)}</span><span>
        <strong>${esc(item.name)}</strong><small>${esc(kindLabel(item.kind))}</small></span></span>
      <span class="overview-run">${badge(item.runStatus, item.runStatus === "RUNNING" && item.readOnly ? "运行中 · 只读" : null)}</span>
      <span class="overview-risk">${badge(item.riskStatus)}</span>
      <span class="overview-exposure"><small>实际敞口</small><b>${fmt(item.exposureUsdt, "USDT")}</b></span>
      <span class="row-arrow">${icon("chevron")}</span>
    </button></li>`).join("");
  const status = rows ? `<ul class="overview-strategies">${rows}</ul>` :
    empty("暂无运行实例", "可在策略库查看已校验的定义。");
  return `<section class="home-strategies">${header}
    ${performance}
    ${contribution || stream ? `<details class="visual-disclosure" data-home-detail="strategy-status"><summary>${icon("activity")}运行状态与敞口${icon("chevron")}</summary><div>${status}</div></details>` : status}
  </section>`;
}

function demoControls(demo) {
  if (!demo) return "";
  return `<div class="home-demo" role="group" aria-label="模拟变化演示">
    <span class="home-demo-label">${icon("activity")} 动效演示</span>
    <button type="button" data-demo-play>${demo.playing ? "暂停" : "播放演示"}</button>
    <button type="button" data-demo-frame="up" aria-pressed="${demo.frame === "up"}">上涨</button>
    <button type="button" data-demo-frame="down" aria-pressed="${["down", "loss"].includes(demo.frame)}">下跌</button>
    <button type="button" data-demo-frame="alert" aria-pressed="${demo.frame === "alert"}"${demo.alert ? "" : " disabled"}>严重告警</button>
    ${link("退出演示", "?scenario=normal#overview", "monitor-more")}
    ${demo.unavailable ? '<span class="home-demo-error" role="status">告警样例读取失败</span>' : ""}
  </div>`;
}

const streamLabels = {
  connecting: "正在连接", connected: "推送中 · 每秒更新",
  paused: "模拟断线 · 数据停更", reconnecting: "正在重连 · 数据停更", unavailable: "演示数据暂不可用",
};

function streamControls(stream) {
  return `<div class="home-demo stream-preview" aria-label="只读模拟推送">
    <span class="home-demo-label">${icon("activity")} 实时模拟</span>
    <span data-stream-status role="status" data-status="${stream.status}">${streamLabels[stream.status]}</span>
    <time data-stream-at${stream.at ? ` datetime="${new Date(stream.at).toISOString()}"` : ""}>${stream.at ? esc(time(stream.at)) : "等待估值"}</time>
    <button type="button" data-stream-toggle${!stream.alert || stream.status === "unavailable" ? " disabled" : ""}>${stream.status === "paused" ? "恢复连接" : "模拟断线"}</button>
    <button type="button" data-stream-restart>重播演示</button>
    ${link("退出演示", "?scenario=normal#overview", "monitor-more")}
  </div>`;
}

export function updateStreamStatus(root, stream) {
  const status = root.querySelector("[data-stream-status]");
  if (!status) return;
  if (status.dataset.status !== stream.status) {
    status.dataset.status = stream.status;
    status.textContent = streamLabels[stream.status];
    const toggle = root.querySelector("[data-stream-toggle]");
    toggle.textContent = stream.status === "paused" ? "恢复连接" : "模拟断线";
    toggle.disabled = !stream.alert || stream.status === "unavailable";
  }
  const stamp = root.querySelector("[data-stream-at]");
  if (stream.at) stamp.dateTime = new Date(stream.at).toISOString();
  stamp.textContent = stream.at ? time(stream.at) : "等待估值";
}

export const views = { overview(ctx) {
  const { snapshot } = ctx;
  const { demo, stream, error, fillPreview } = ctx.state;
  const marketSnapshot = stream?.base ?? demo?.base ?? snapshot;
  const frame = stream?.frame ?? demo?.marketFrame;
  const data = monitorData(marketSnapshot, frame);
  const period = ctx.state.monitorPeriod ?? "7D";
  const realized = marketSnapshot.mode === "PRODUCTION";
  const display = realized ? realizedDisplay(marketSnapshot, period, ctx.state.returnDisplay) : null;
  if (display) ctx.state.returnDisplay = display;
  const points = error ? [] : display?.points ?? equityWindow(data.equity, period);
  const at = Date.parse(marketSnapshot.asOf);
  const day = Number.isFinite(at) ? tradingDay.format(at) : "";
  const feed = `${marketSnapshot.mode}:${marketSnapshot.scenario}:${day}:${stream ? "stream-" + (stream.connection?.start ?? "") : demo ? "motion" : "default"}`;
  const stop = snapshot.incidents.find(row => row.priority === "P0" && row.status === "OPEN");
  return `<div class="monitor home-dashboard" data-home-feed="${esc(feed)}">
    <header class="home-heading"><h1>运营总览</h1>${snapshot.production ? '<span class="data-meta">已接入范围 · OpenAI</span>' : ""}${overviewHealth(snapshot)}
      ${ctx.nativeWorkspace && ctx.workspaceWritable ? link("新建实盘策略","#live-strategies/new","button") : ""}</header>
    ${stop ? `<aside class="monitor-p0" role="alert">${icon("alert")}
      <div><strong>紧急 · ${esc(stop.title)}</strong><span>${esc(stop.reason)}。${esc(stop.residualRisk)}</span></div>
      ${snapshot.production ? '<button class="button" type="button" data-open-live>打开恢复操作</button>' : ""}
      ${link("查看事件", `#incident/${encodeURIComponent(stop.id)}`)}</aside>` : ""}
    ${error ? '<p class="monitor-notice" role="alert">同步失败，保留最近的风险记录。<button type="button" data-refresh>重新读取</button></p>' : ""}
    ${demoControls(demo)}
    ${stream ? streamControls(stream) : ""}
    <div class="monitor-upper">${profit(error ? null : data.daily, marketSnapshot.asOf, demo?.frame === "alert")}${performanceCurve(points, period,
      { demo: Object.hasOwn(demoFrames, frame), realized, display })}</div>
    ${error ? "" : `<div class="monitor-lower">${overviewStrategies(snapshot, data, stream)}${overviewMetrics(snapshot, data.equity)}</div>`}
    <details class="visual-disclosure overview-details" data-home-detail="evidence"><summary>${icon("orders")}最近事件与执行边界${icon("chevron")}</summary><div>
      <ul>${snapshot.events.slice(-4).reverse().map(event => `<li>${esc(time(event.at))} · ${esc(event.summary || event.title || event.type)}</li>`).join("")}</ul>
      <p>${snapshot.production ? "已接入 OpenAI 盘前库存套利。总览数值仅覆盖已接入范围。" : "单活跃执行名额。执行和账户权限沿用既有底座。本页仅查看离线数据。"}</p>
      ${link("打开执行记录", "#records", "text-link")} ${link("查看系统边界", "#system", "text-link")}
    </div></details>
    ${error ? "" : fillTimeline(fillPreview, snapshot)}
  </div>`;
} };

export function bind(ctx, root, previous) {
  const { demo, stream, error } = ctx.state;
  if (stream) stream.update = null;
  if (!root.querySelector(".home-dashboard")) return;
  bindFillTimeline(root, ctx.state.fillPreview);
  const frame = stream?.frame ?? demo?.marketFrame;
  const marketSnapshot = stream?.base ?? demo?.base ?? ctx.snapshot;
  const realized = marketSnapshot.mode === "PRODUCTION";
  const period = ctx.state.monitorPeriod ?? "7D";
  const points = error ? [] : realized ? ctx.state.returnDisplay.points :
    equityWindow(monitorData(marketSnapshot, frame).equity, period);
  const update = bindMonitor(ctx, root, points, { demo: Object.hasOwn(demoFrames, frame), realized }, previous);
  if (stream && !error) stream.update = () => {
    const data = monitorData(marketSnapshot, stream.frame);
    update(data.daily);
    root.querySelector('[data-testid="home-drawdown"]').innerHTML = riskDrawdown(data.equity);
    updateStreamStatus(root, stream);
  };
}
