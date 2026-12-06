import { dashboardFetch } from "./dashboard-auth.mjs";
import { badge, esc, heading, link, panel, time } from "./ui.mjs";
import {signedValue as signed} from "./trade-display.mjs";
import {details, venueName} from "./market-views.mjs";
import {strategyEvidenceSummary, strategyEvidenceDetails} from './m4-permissions.mjs';
import {originalReadFailureText, originalReadRows} from './m4-original-reads.mjs';
import {icon} from "./visuals.mjs";

const sources = {
  terminal: ["/api/trade-terminal/v1/state", data => data?.mode === "SIMULATION"
    && data.live_enabled === false && Array.isArray(data.plans) && Array.isArray(data.positions)
    && Array.isArray(data.risks) && Array.isArray(data.accounts)],
  monitoring: ["/api/monitoring/v1/summary", data => ["FIXTURE", "PUBLIC"].includes(data?.mode)],
  incidents: ["/api/monitoring/v1/incidents", data => Array.isArray(data?.rows)],
};

async function read(path, accepts, signal) {
  try {
    const response = await dashboardFetch(path,{signal});
    const data = response.ok ? await response.json() : null;
    return {status:response.status, data:accepts(data) ? data : null};
  } catch {
    return {status:0, data:null};
  }
}

export async function readHomeOpportunities(signal) {
  const {data} = await read("/api/monitoring/v1/opportunities?funding_view=single_period&mapped=yes&sort=settlement&settles_hours=8&limit=24",
    value => Array.isArray(value?.rows), AbortSignal.any([signal,AbortSignal.timeout(3500)]));
  return data;
}

export async function readOperationalState(signal, {attentionOffset = 0} = {}) {
  const deadline = AbortSignal.any([signal, AbortSignal.timeout(3500)]);
  const snapshot = await read("/api/operations/v1/status" + (attentionOffset ? "/attention/" + attentionOffset : ""),
    data => data?.sources?.terminal && data.sources.monitoring && Array.isArray(data.tasks) && Array.isArray(data.risks),deadline);
  const result = {operations:snapshot.data, statusUnavailable:!snapshot.data && snapshot.status !== 404,
    terminal:null, monitoring:null, incidents:null};
  // Standalone monitoring or terminal installations still serve their original views.
  if (snapshot.status === 404) {
    await Promise.all(Object.entries(sources).map(async ([key, [path, accepts]]) => {
      result[key] = (await read(path, accepts, deadline)).data;
    }));
  }
  return result;
}

const source = {
  terminal: "本机模拟执行",
  monitoring: "监控事件",
  fixture: "监控模拟事件",
};
const eventTitles = {
  EXPOSURE: "全平台未配平敞口",
  ORDER_UNKNOWN: "订单结果待核对",
  CORE_UNAVAILABLE: "核心服务失联",
  PROTECTION: "核心风险保护待核对",
  DATA_DEGRADED: "关键数据链路降级",
};
const at = value => value == null ? "时间待核对" : `${time(value)} 北京时间`;
const route = (page, id) => `#${page}/${encodeURIComponent(id)}`;
const note = text => `<p class="local-note">${esc(text)}</p>`;
export const localRoute = href => typeof href === "string" && /^#[a-z][\w-]*(?:\/[^\s#]*)?$/.test(href)
  && !/^#(?:runtime-source|observation-devices)(?:\/|$)/.test(href);
const riskLink = (row, className) => localRoute(row.href) ? link(row.title, row.href, className)
  : `<span class="${className}">${esc(row.title)}</span>`;
const riskState = row => row.quality === "STALE" ? (row.ack ? "已知悉，现状待核对" : "现状待核对") : row.ack ? "已知悉，待恢复"
  : {UNKNOWN:"待核对", SYSTEM:"系统处理中"}[row.actor] ?? "待处理";
const severityText = row => row.severity === "P0" ? "紧急" : "需关注";
const remainderTitles = {
  NO_EXACT_QUANTITY: "本组余量无法精确配平",
  BELOW_MINIMUM: "本组余量低于单笔最低金额",
  OWNER_REVIEW: "本组余量等待你确认",
};

export function operationalRisks(data) {
  if (data.operations) return data.operations.risks;
  const events = (data.incidents?.rows ?? []).filter(row =>
    row.status === "OPEN" && (row.level === "P0" || row.level === "P1"));
  const eventIds = new Set(events.map(row => row.id));
  const mode = data.monitoring?.mode;
  const incidentRows = events.map(row => ({
    severity: row.level,
    title: eventTitles[row.type] ?? "待处理风险事件",
    origin: row.source === "phase3-local-simulation" ? source.terminal
      : mode === "FIXTURE" ? source.fixture : source.monitoring,
    observed: row.observed_at,
    ack: row.ack_at != null,
    href: route("monitor-event", row.id),
  }));
  const planRows = (data.terminal?.risks ?? []).filter(row =>
    !eventIds.has(`phase3-${row.kind.toLowerCase()}-${row.plan_id}`)).map(row => ({
    severity: row.protection === "FAILED" ? "P0" : "P1",
    title: row.protection === "FAILED" ? "双腿配平保护失效"
      : row.kind === "ORDER_UNKNOWN" ? eventTitles.ORDER_UNKNOWN : "双腿配平待核对",
    origin: source.terminal,
    observed: row.observed_at,
    ack: false,
    href: route("trade-plan", row.plan_id),
  }));
  if (["DEGRADED","STALE"].includes(data.terminal?.worker?.status) && !eventIds.has("phase3-simulation-worker")) {
    planRows.push({severity:"P1",title:"模拟执行状态待核对",origin:source.terminal,
      observed:data.terminal.worker.last_tick,ack:false,href:"#trade-terminal"});
  }
  const accounts = data.terminal?.worker?.status === "RUNNING" ? data.terminal.accounts : [];
  const high = accounts.filter(row => row.status === "HIGH_RISK");
  const accountRows = high.map(row => ({
    severity: "P1", title: `${row.name ?? row.venue} 账户高风险`, origin: source.terminal,
    observed: row.observed_at, ack: false, href: "#trade-terminal/accounts",
  }));
  return [...incidentRows, ...planRows, ...accountRows].sort((left, right) =>
    left.severity.localeCompare(right.severity) || Number(left.ack) - Number(right.ack)
      || (right.observed ?? 0) - (left.observed ?? 0));
}

function platformReportIssue(monitoring) {
  if (monitoring?.quality !== "AVAILABLE") return "";
  const simulated = monitoring.mode === "FIXTURE";
  const quality = monitoring.platform?.quality;
  if (quality === (simulated ? "SIMULATED" : "AUTHORITATIVE")) return "";
  const source = simulated ? "模拟平台运行回报" : "平台运行回报";
  return source + (quality === "STALE" ? "已过期" : "待核对");
}

function unavailableSources(data) {
  if (data.operations) {
    const {terminal, monitoring, m4, strategies} = data.operations.sources;
    return [terminal.quality !== "FRESH" && terminal.label,
      monitoring.quality !== "AVAILABLE" && monitoring.label,
      platformReportIssue(monitoring) && "监控的平台状态",
      m4 && (m4.quality !== "FRESH" || m4.executionQuality !== "FRESH") && m4.label,
      strategies?.quality === "UNAVAILABLE" && strategies.label].filter(Boolean);
  }
  const rows = [];
  if (data.terminal?.worker?.status !== "RUNNING") rows.push("本机模拟执行");
  if (!data.incidents || !data.monitoring) rows.push("监控事件");
  return rows;
}

export function riskCoverageIncomplete(data) {
  if (data.loading && !data.operations) return false;
  const snapshot = data.operations;
  const execution = snapshot?.sources.m4;
  return Boolean(data.statusUnavailable || unavailableSources(data).length || snapshot && !snapshot.attentionComplete
    || execution && execution.accountQuality !== "FRESH");
}

export function riskBanner(data, {includeUnavailable = true} = {}) {
  const risks = operationalRisks(data);
  const first = risks[0];
  if (first) {
    let title = first.title;
    if (first.source === "m4") {
      const task = data.operations?.tasks?.find(item => item.id === first.planId);
      title = remainderTitles[task?.remainder?.state] ?? (task?.progress ? "本组订单与敞口待核对" : "本机实盘状态待核对");
    }
    return `<div class="local-risk-banner ${first.severity === "P0" ? "local-risk-critical" : ""}">
      ${badge(first.severity === "P0" ? "CRITICAL" : "WARNING", severityText(first))}
      ${riskLink({...first,title}, "local-risk-title")}
      <span>${esc(first.origin)} · ${riskState(first)}</span>
      ${risks.length > 1 ? link(`另有 ${risks.length - 1} 项`, "#risk-center", "local-risk-count") : ""}
    </div>`;
  }
  if (data.operations?.attentionCount > 0) return `<div class="local-risk-banner">
    ${icon("alert")}${link(`${data.operations.attentionCount} 项需要你处理`, "#risk-center", "local-risk-title")}</div>`;
  const unavailable = unavailableSources(data);
  if (data.loading || !includeUnavailable || !unavailable.length) return "";
  return `<div class="local-risk-banner">${badge("UNKNOWN", "待核对")}
    ${link("风险状态待核对", "#risk-center", "local-risk-title")}
    <span>${esc(unavailable.join("、"))}</span></div>`;
}

function risksList(risks) {
  return `<ul class="local-risk-list">${risks.map(row => `<li>
    ${badge(row.severity === "P0" ? "CRITICAL" : "WARNING", severityText(row))}
    <div>${riskLink(row, "text-link")}<small>${esc(row.origin)} · ${esc(at(row.observed))}</small></div>
    <span class="local-risk-state">${riskState(row)}</span>
  </li>`).join("")}</ul>`;
}

const sameMatter = (risk, item) => risk.planId === item.id || Boolean(risk.href && risk.href === item.action?.href);

function attentionRow(snapshot, item) {
  const task = snapshot.tasks.find(row => row.id === item.id);
  const href = item.action?.href;
  const matchingRisk = item.riskEvidence ?? snapshot.risks.find(row=>row.source === item.source && sameMatter(row,item));
  const source = snapshot.sources[item.source];
  const sourceLabel = matchingRisk?.source === item.source ? matchingRisk.origin
    : item.source === "monitoring" && source?.mode === "FIXTURE" ? "监控模拟事件" : source?.label;
  const state = matchingRisk?.ack || matchingRisk?.quality === "STALE" ? riskState(matchingRisk) : item.severity === "P0" ? "紧急" : "";
  const amount = matchingRisk?.exposureUsdt;
  const impact = item.source === "monitoring" && item.title === eventTitles.EXPOSURE
    ? (amount != null && Number.isFinite(Number(amount)) ? `未配平敞口 ${amount} USDT` : "当前敞口金额待核对") : "";
  const actionTitle = item.source === "terminal" && task?.progress ? "处理这笔计划" : item.action?.label;
  return `<li class="local-action-row" data-operation-id="${esc(item.id)}">
    <div class="local-action-heading"><strong>${esc(item.title)}</strong>${sourceLabel ? `<small>${esc(sourceLabel)}</small>` : ""}
      ${state ? badge(matchingRisk?.quality === "STALE" ? "UNKNOWN" : matchingRisk?.ack ? "INFO" : "CRITICAL",state) : ""}</div>
    ${item.reason && item.reason !== item.title ? `<p>${esc(item.reason)}</p>` : ""}
    ${!task && matchingRisk ? `<p>${esc([impact,at(matchingRisk.observed)].filter(Boolean).join(" · "))}</p>` : ""}
    ${task?.progress ? progressFacts(task) : ""}
    ${localRoute(href) ? link(actionTitle || "查看详情", href, "text-link local-action-link") : ""}
    ${task ? taskEvidence(snapshot,task) : ""}
  </li>`;
}

function attentionList(snapshot, pageOffset) {
  if (snapshot.attentionOffset !== pageOffset) return note("正在读取待办事项…");
  const entries = snapshot.attentionItems.map(item => attentionRow(snapshot,item)).join("");
  const nav = [[snapshot.previousAttentionOffset, "上一页"], [snapshot.nextAttentionOffset, "下一页"]]
    .filter(([offset]) => offset != null).map(([offset, title]) =>
      link(title, "#risk-center" + (offset ? "/" + offset : ""), "text-link")).join(" ");
  return (entries ? '<ul class="local-attention-list">' + entries + '</ul>' : note("本页暂无待办事项。")) +
    (nav ? '<nav class="local-attention-pages" aria-label="待办分页">' + nav + '</nav>' : "");
}

function statusLine(kind, title, detail = "") {
  const symbol = kind === "clear" ? "check" : "activity";
  return `<div class="local-status-line local-status-${kind}"><span class="local-status-symbol">${icon(symbol)}</span>
    <div><strong>${esc(title)}</strong>${detail ? `<p>${esc(detail)}</p>` : ""}</div></div>`;
}

function missingState(data) {
  const unavailable = unavailableSources(data);
  if (data.loading && !data.operations) return statusLine("unknown","正在读取工作台状态");
  if (!data.operations && data.statusUnavailable) return statusLine("unknown","运行状态暂时无法读取","可在风险与通知中重新核对。");
  if (unavailable.length) return statusLine("unknown","部分运行状态待核对",unavailable.join("、") + "的最新情况暂不可用。");
  if (data.operations && (!data.operations.attentionComplete || data.operations.attentionCount == null))
    return statusLine("unknown","部分运行状态待核对","有任务的最新进展仍待确认。");
  return "";
}

function ownerPanel(snapshot, {home = false, pageOffset = 0} = {}) {
  if (!Array.isArray(snapshot?.attentionItems) || (!snapshot.attentionCount && !pageOffset)) return "";
  const total = snapshot.attentionCount;
  const content = home && snapshot.attentionOffset === 0
    ? '<ul class="local-attention-list">' + snapshot.attentionItems.slice(0,2).map(item => attentionRow(snapshot,item)).join("") + '</ul>'
    : attentionList(snapshot,pageOffset);
  const action = home && total > 2 ? `<a class="text-link" href="#risk-center" data-attention-count="${esc(total)}">查看全部 ${esc(total)} 项</a>` : "";
  const critical = snapshot.attentionItems.some(item=>item.severity === "P0");
  return panel(total ? `${total} 项需要你处理` : "需要你处理",content,{action,className:critical ? "local-owner-attention local-owner-critical" : "local-owner-attention"});
}

function unverifiedAccountNotice(snapshot) {
  const execution = snapshot?.sources.m4;
  if (execution?.quality !== "FRESH" || execution.accountQuality === "FRESH") return "";
  return `<div data-risk-accounts>${statusLine("unknown","实盘订单与敞口待核对","最近的运行回报尚未确认交易所的订单和账户余额。")}
    ${link("查看持仓与风险","#account-center","text-link")}</div>`;
}

export function homeSourceIssues(sources) {
  return [
    ["platform", platformReportIssue(sources?.monitoring)],
    ["simulator", sources?.strategies?.quality === "UNAVAILABLE" ? "策略模拟状态读取失败" : ""],
  ].filter(([, title]) => title);
}

export function homeSystemHealth(data, {detail,online,catalogError,ledgerMissing,compact=false}, previous) {
  const snapshot=data.operations, sources=snapshot?.sources, execution=sources?.m4;
  const sourceIssues = online ? homeSourceIssues(sources).map(([, title]) => title) : [];
  let label="系统正常", kind="clear";
  if (!online) label="工作台连接中断";
  else if (!snapshot) label=data.statusUnavailable ? "运行状态暂时无法读取" : "正在读取系统状态";
  else if (detail) label="有事项待关注";
  else if (catalogError || sources.live?.quality==="UNAVAILABLE") label="策略状态待核对";
  else if (ledgerMissing) label="实盘账本待核对";
  else if (execution && (execution.quality!=="FRESH" || execution.executionQuality!=="FRESH" || execution.accountQuality!=="FRESH")) label="实盘连接待核对";
  else if (sources.monitoring?.quality==="UNAVAILABLE" || sources.monitoring?.platform?.quality==="STALE") label="市场监控待核对";
  else if (sourceIssues.length) label="部分运行状态待核对";
  else if (!execution && !snapshot.liveStrategySummary?.total) label="实盘尚未接入";
  if (label!=="系统正常") kind="unknown";
  if (compact) return `<strong class="board-health-${kind}${label === "有事项待关注" ? " monitor-sr" : ""}">${esc(label)}</strong>`;
  if (snapshot && previous.label && label!==previous.label && previous.label!=="正在读取系统状态") {
    previous.change={label:label==="系统正常" ? "系统已恢复正常" : label, at:Date.now()};
  }
  previous.label=label;
  const risk=(snapshot?.risks ?? []).filter(row=>row.source!=="terminal" && row.observed &&
    !(row.source==="monitoring" && sources.monitoring?.mode==="FIXTURE"))
    .sort((a,b)=>b.observed-a.observed)[0];
  const sessionChange=previous.change;
  const event=risk && (!sessionChange || risk.observed>sessionChange.at)
    ? {at:risk.observed,label:risk.title} : sessionChange;
  const note=event ? `${time(event.at)} · ${event.label}` : snapshot?.asOf ? "最近核对 "+time(snapshot.asOf) : "";
  return statusLine(kind,label,[...sourceIssues,note].filter(Boolean).join(" · "));
}

export function riskCenter(data, pageOffset = 0) {
  const snapshot = data.operations;
  const risks = operationalRisks(data);
  const unknown = missingState(data);
  const missingAccounts = unverifiedAccountNotice(snapshot);
  const attention = ownerPanel(snapshot,{pageOffset});
  const items = snapshot?.attentionOffset === pageOffset ? snapshot.attentionItems ?? [] : [];
  const otherRisks = risks.filter(risk => !items.some(item => sameMatter(risk,item)));
  const relatedRisks = risks.filter(risk => items.some(item => sameMatter(risk,item)));
  return `<div class="local-overview" data-local-risk>
    ${heading("风险与通知", "", '<button type="button" data-local-refresh>重新核对</button>')}
    ${attention}${unknown}
    ${missingAccounts}
    ${otherRisks.length ? panel("仍在跟踪的风险", risksList(otherRisks),{className:"local-risk-events"}) : ""}
    ${!attention && !risks.length && !unknown && !missingAccounts ? statusLine("clear", "当前无待处理风险") : ""}
    <div class="local-risk-reference">
    ${relatedRisks.length ? `<details class="local-secondary-fold" data-operation-fold="related-risks">
      <summary>待办关联的风险记录（${relatedRisks.length}）</summary>${risksList(relatedRisks)}</details>` : ""}
    ${snapshot?.moreRisks ? note("这里显示优先级最高的风险，其余可在事件记录中查看。") : ""}
    ${link("查看历史事件", "#monitor-events", "text-link")}
    ${snapshot ? `<details class="local-secondary-fold" data-operation-fold="sources">
      <summary>运行状态与更新时间</summary>${sourceDetails(snapshot)}</details>` : ""}</div>
  </div>`;
}

const executing = {
  EXECUTING:["INFO","执行中"], PARTIALLY_HEDGED:["WARNING","配平中"],
  WAITING:["INFO","条件等待"], PAUSED:["WARNING","已暂停"],
};

const qualities = {FRESH:"已连接", AVAILABLE:"记录可读", STALE:"观测已过期",
  UNKNOWN:"状态待核对", UNAVAILABLE:"读取失败", NOT_CONNECTED:"未连接"};
const responsibility = {
  SYSTEM:["INFO","系统处理中"], USER:["WARNING","需要你处理"], UNKNOWN:["UNKNOWN","状态待核对"], IDLE:["DISABLED","暂无待执行动作"],
};

function sourceDetails(snapshot) {
  return '<dl class="local-source-status">' + Object.entries(snapshot.sources).map(([id, row]) => {
    const when = row.observedAt ?? row.readAt;
    const reportIssue = id === "monitoring" ? platformReportIssue(row) : "";
    const detail = [row.mode === "FIXTURE" ? "模拟" : row.mode === "PUBLIC" ? "公开行情与已接收事件" : "",
      when == null ? "" : at(when)].filter(Boolean).join(" · ");
    return `<div><dt>${esc(row.label)}</dt><dd>${esc(qualities[row.quality] ?? "待核对")}${detail ? `<small>${esc(detail)}</small>` : ""}
      ${id === "m4" && row.quality === "FRESH" && row.executionQuality === "STALE" ? "<small>执行进度待更新</small>" : ""}
      ${id === "m4" && row.quality === "FRESH" && row.accountQuality !== "FRESH" ? "<small>订单及敞口仍待核对</small>" : ""}
      ${reportIssue ? `<small>${esc(row.platform?.quality === "STALE" ? "上次平台状态更新于 " + at(row.platform.observedAt) : reportIssue)}</small>` : ""}
      ${id === "strategies" && row.workerRunning === false ? "<small>模拟后台未运行</small>" : ""}</dd></div>`;
  }).join("") + '</dl>';
}

export function progressFacts(task,observations) {
  const p = task.progress;
  if (!p) return "";
  const quantity = (value,unit=p.unit) => value == null ? "待核对" : value + (unit ? " "+unit : "");
  const paired = Number(p.hedged);
  const target = p.hedgeUnit ? (p.remainingUnit===p.hedgeUnit && p.remaining!=null ? paired+Number(p.remaining) : NaN) : Number(p.firstFilled);
  const comparable = p.reconciled && p.hedged != null && Number.isFinite(target) && target > 0
    && Number.isFinite(paired) && paired >= 0 && paired <= target;
  let ratio = comparable ? {value:paired/target,label:`已配平 ${quantity(p.hedged,p.hedgeUnit)}，首腿已成交 ${quantity(p.firstFilled,p.firstUnit)}`,at:p.observedAtMs} : null;
  if (ratio && Number.isSafeInteger(ratio.at)) observations?.set("ratio",ratio);
  ratio ??= observations?.get("ratio");
  const ratioLabel = comparable ? "配平进度" : "上次配平进度";
  const progress = ratio ? `<div class="local-progress-label">${ratioLabel}<strong>${Math.floor(ratio.value*100)}%</strong></div>
    <progress aria-label="${ratioLabel}" aria-valuetext="${esc(ratio.label)}" title="${esc(time(ratio.at))}" max="1" value="${ratio.value}"></progress>` : "";
  const reported = p.reportedFirstFill;
  const venue = {gate:"Gate",bitget:"Bitget"}[reported?.venue], side = {BUY:"买入",SELL:"卖出"}[reported?.side];
  const firstReport = venue && side ? `${venue} ${side} ${reported.quantity} ${reported.venue === 'gate' ? 'OPENAI' : 'PREOPAI'}` : null;
  const reading = (key,unit,report) => {
    unit ??= p.unit;
    const previous=observations?.get(key), at=p.observedAtMs;
    if (p[key]!=null && (!previous || !at || at>=previous.at)) {
      if (Number.isSafeInteger(at)) observations?.set(key,{value:p[key],unit,at});
      return [quantity(p[key],unit)];
    }
    if (report) return [report];
    if (previous && (!unit || unit===previous.unit)) return [quantity(previous.value,previous.unit),previous.at];
    return [quantity(null)];
  };
  const quantities = [[firstReport && p.firstFilled == null ? "首腿已报成交" : "首腿成交", ...reading("firstFilled",p.firstUnit,firstReport)],
    ["已配平", ...reading("hedged",p.hedgeUnit)], [p.reconciled ? "尚未配平" : "当前差额", ...reading("remaining",p.remainingUnit)]];
  if (p.reconciled && Number(p.firstVenueClosed)>0) quantities.push(["首腿原市场已平回",quantity(p.firstVenueClosed,p.firstUnit)]);
  const history = [firstReport && `首腿观测 ${time(reported.observedAtMs)}`,
    task.originalReadFailure && `原单查询 ${time(task.originalReadFailure.atMs)}`].filter(Boolean);
  return `<div class="local-task-progress">${progress}<dl>${quantities.map(([label,value,heldAt]) =>
    `<div><dt>${label}</dt><dd${heldAt ? ' data-held title="上次有效 · '+esc(time(heldAt))+' 北京时间"' : ""}>${esc(value)}</dd></div>`).join("")}</dl>${history.length ?
      `<small>${esc(history.join(" · "))}（北京时间）</small>` : ""}</div>`;
}

export function readReceiptDetails(task) {
  if (!Object.hasOwn(task,"originalReadReceipt")) return "";
  const receipt = task.originalReadReceipt;
  if (!receipt) return `<details class="local-more-tasks" data-m4-read-receipt="${esc(task.progress.group)}"><summary>原单只读核验</summary>
    <p>本组尚无当前可用的只读核验记录。</p></details>`;
  const state = {CHECKING:"核验中",INTERRUPTED:"上次核验中断",CANCELLED:"已取消",UNAVAILABLE:"未取得回执",OBSERVED:"已收到查询结果"}[receipt.status];
  if (!state) return "";
  const last = receipt.finishedAtMs ?? receipt.startedAtMs;
  const rows = originalReadRows(receipt);
  return `<details class="local-more-tasks" data-m4-read-receipt="${esc(receipt.id)}"><summary>原单只读核验 · ${state}</summary>
    <p>${receipt.finishedAtMs ? "结束" : "发起"}于 ${esc(time(last))} 北京时间</p>
    ${receipt.status === "UNAVAILABLE" ? `<p>${esc(originalReadFailureText(receipt.reason))}</p>` : ""}
    ${rows.length ? `<dl class="local-source-status">${rows.map(([title,value])=>
      `<div><dt>${esc(title)}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl>` : ""}</details>`;
}

export function groupLedgerDetails(task, {expanded = false, revision = ""} = {}) {
  if (!Object.hasOwn(task,"groupLedger")) return "";
  const record = task.groupLedger;
  const key = (task.progress?.group ?? "") + "/" + (record?.sourceRevision ?? revision);
  const orders = record?.orders ?? [];
  const complete = record?.orderCoverage === "ALL_RECORDED";
  const label = "本组委托与成交" + (record ? ` · ${orders.length} 笔委托意图` : " · 等待记录");
  const rows = orders.slice().reverse().map(row => {
    const venue = row.venue === "gate" ? "Gate" : "Bitget", unit = row.venue === "gate" ? "OPENAI" : "PREOPAI";
    const side = row.side === "BUY" ? "买入" : "卖出";
    const attempt = !row.dispatchAttempted ? "尚未记录发送尝试" : row.venueOrderLinked
      ? "已记录发送尝试，账本已关联交易所单号" : "已记录发送尝试，账本尚未关联交易所单号";
    const count = row.recordedFillCount;
    const coverage = count == null ? "逐笔成交记录待核对" : count === 0 ? "账本尚无逐笔成交记录"
      : row.fills.length < count ? `账本有 ${count} 笔成交，此处显示 ${row.fills.length} 笔` : `账本已记 ${count} 笔成交`;
    const fills = row.fills.map(fill => `<li>${esc(time(fill.atMs))} · ${esc(fill.quantity)} ${unit}</li>`).join("");
    return `<li><strong>${venue} ${side} ${esc(row.quantity)} ${unit}</strong>
      <small>意图创建于 ${esc(time(row.createdAtMs))} · ${attempt}</small><small>${coverage}</small>
      ${fills ? `<ul>${fills}</ul>` : ""}</li>`;
  }).join("");
  const window = record?.orderCoverage === "RECENT_WINDOW" ? "原生账本仅返回最近 40 笔委托中的本组记录。"
    : record && !complete ? "部分委托记录待核对。" : "";
  const missing = record ? ["bitget","gate"].filter(venue => !orders.some(row => row.venue === venue))
    .map(venue => (venue === "bitget" ? "Bitget" : "Gate") + (complete ? " 尚无本组委托意图记录。" : " 在此次窗口中未见本组委托记录。")).join(" ") : "";
  const body = record ? `<p>账本读取于 ${esc(time(record.observedAtMs))} 北京时间。${window}系统在发出网络请求前登记发送尝试。交易所当前挂单和剩余敞口另行核对。</p>
    <ul class="local-task-list">${rows}</ul>${missing ? `<p>${missing}</p>` : ""}` : "<p>尚未取得与本组及当前运行版本匹配的生产账本记录。</p>";
  if (expanded) return `<section data-m4-group-ledger="${esc(key)}"><h2>${label}</h2>${body}</section>`;
  return `<details class="local-more-tasks" data-m4-group-ledger="${esc(key)}"><summary>${label}</summary>
    ${body}${localRoute(task.groupLedgerHref) ? link("查看本组详情", task.groupLedgerHref, "text-link") : ""}</details>`;
}

function taskEvidence(snapshot, task) {
  if (task.source !== "m4") return "";
  const m4 = snapshot.sources.m4;
  const body = groupLedgerDetails(task,{revision:m4?.revision}) + readReceiptDetails(task)
    + (m4?.strategyEvidence ? `<p>${esc(strategyEvidenceSummary(m4.strategyEvidence))}</p>${strategyEvidenceDetails(m4.strategyEvidence)}` : "");
  return body ? `<details class="local-secondary-fold" data-operation-fold="evidence-${esc(task.id)}"><summary>查看核验记录</summary>${body}</details>` : "";
}

function taskList(snapshot, rows) {
  const active = {EXECUTING:["INFO","正在执行"], PARTIALLY_HEDGED:["WARNING","正在配平"], RUNNING:["RUNNING","运行中"]};
  const idle = {PAUSED:["PAUSED","已暂停"], STOPPED:["STOPPED","已停止"], HEDGED:["MATCHED","已配平"]};
  const list = rows => `<ul class="local-task-list">${rows.map(task => {
    const state = (task.actor === "IDLE" ? idle[task.state] : task.actor === "SYSTEM" ? active[task.state] : null)
      ?? responsibility[task.actor] ?? responsibility.UNKNOWN;
    const live = task.executionProgress;
    const href = live ? "#live-strategies/"+encodeURIComponent(live.strategyId) : task.action?.href;
    const title = localRoute(href) ? link(task.title,href,"text-link") : esc(task.title);
    const waiting = task.actor === "SYSTEM" && task.state === "WAITING" && task.nextStep === "后台等待策略条件";
    return `<li data-operation-id="${esc(task.id)}"><div class="local-task-heading"><strong>${title}</strong>${live ? badge(live.stage === "NEEDS_OWNER" ? "WARNING" : "INFO",live.label) : waiting ? badge("INFO","等待条件") : badge(...state)}</div>
      <small>${esc(snapshot.sources[task.source]?.label)} · ${esc(live?.summary ?? (waiting ? "条件达到后，系统会继续执行。" : task.nextStep))}</small>
      ${progressFacts(task)}${taskEvidence(snapshot,task)}</li>`;
  }).join("")}</ul>`;
  const omitted = Math.max(0,snapshot.totalTasks - snapshot.tasks.length);
  const extra = Math.max(0,rows.length - 4) + omitted;
  return list(rows.slice(0,4)) + (extra > 0 ? `<details class="local-more-tasks" data-more-tasks data-operation-fold="tasks"><summary>查看其余 ${extra} 项</summary>
    ${list(rows.slice(4))}${omitted ? link(`查看另外 ${omitted} 个模拟计划`,"#trade-terminal","text-link") : ""}</details>` : "");
}

function activePlans(data) {
  if (data.statusUnavailable) return note("本机执行状态暂时无法读取。");
  if (!data.terminal) return note(data.loading ? "正在读取模拟计划…" : "模拟终端暂不可用");
  if (data.terminal.worker?.status !== "RUNNING") return note("模拟执行状态待核对");
  const plans = data.terminal.plans.filter(row => row.confirmed_at && executing[row.status]);
  const rank = Object.keys(executing);
  plans.sort((left,right) => rank.indexOf(left.status) - rank.indexOf(right.status));
  if (!plans.length) return note("没有正在执行或等待条件的模拟计划");
  return `<ul class="local-home-rows">${plans.slice(0,4).map(row => `<li>
    ${link(row.name,route("trade-plan",row.id),"text-link")}
    ${badge(...executing[row.status])}
    <small>${row.phase === "CLOSE" ? "平仓" : "开仓"} · ${row.market_source === "PUBLIC_BOOK_PAPER" ? "公开盘口模拟" : "离线演示"}</small>
  </li>`).join("")}</ul>${plans.length > 4 ? note(`另有 ${plans.length - 4} 项`) : ""}`;
}

function upcoming(data) {
  if (!data.opportunities) return note(!data.marketReadAt ? "正在读取市场机会…" : "市场机会暂不可用");
  const now = Date.now();
  const candidates = data.opportunities.rows.filter(row => row.mapped
    && row.single_period?.next_at > now && row.single_period?.price_valid_until > now
    && Number.isFinite(Number(row.spread_bp)) && row.spread_bp != null);
  const byAsset = new Map();
  for (const row of candidates) {
    if (!byAsset.has(row.base)) byAsset.set(row.base,row);
  }
  const rows = [...byAsset.values()].slice(0,3);
  if (!rows.length) return note("未来 8 小时暂无报价有效的结算观察项");
  const mode = data.opportunities.source_mode === "PUBLIC" ? "公开行情" : "离线演示";
  return `<p class="local-note">${mode} · 按下次结算时间排列</p>
    <ul class="local-home-rows">${rows.map(row => `<li>
      <span>${link(row.base,details("opportunity-detail",row.long,row.short),"text-link")}
      <small>${esc([row.long,row.short].map(id => venueName(id.split("/")[0])).join(" / "))}</small></span>
      <span>${signed(row.spread_bp,"BP",3)} <small>参考</small></span>
      <small>${esc(at(row.single_period.next_at))}</small>
    </li>`).join("")}</ul>`;
}

export function localOverview(data, writable) {
  const snapshot = data.operations;
  const attention = ownerPanel(snapshot,{home:true});
  const unknown = missingState(data);
  const missingAccounts = attention ? "" : unverifiedAccountNotice(snapshot);
  const risks = operationalRisks(data);
  const ownerItems = snapshot?.attentionOffset === 0 ? snapshot.attentionItems ?? [] : [];
  const visibleRisks = risks.filter(risk => !ownerItems.some(item => sameMatter(risk,item)));
  const tasks = snapshot?.tasks.filter(task => !(attention && task.actor === "USER")) ?? [];
  const hasMoreTasks = snapshot && snapshot.totalTasks > snapshot.tasks.length;
  const idle = snapshot && !attention && !unknown && !missingAccounts && !risks.length && !snapshot.totalTasks;
  const start = idle ? `<section class="local-start" aria-labelledby="local-start-title">
    <span class="local-start-symbol">${icon("orders")}</span><div><h2 id="local-start-title">当前没有进行中的任务</h2>
    <p>查看已有策略，或选择账户并设定新的交易条件。</p><div class="local-start-actions">
    ${writable ? link("新建实盘策略","#live-strategies/new","button button-primary") : ""}
    ${link("查看我的策略","#strategies","text-link")}</div></div></section>` : "";
  return `<div class="local-overview local-home" data-local-overview>
    ${heading("运营总览")}${attention}${unknown}${missingAccounts}${start}
    ${visibleRisks.length ? panel("仍在跟踪的风险",risksList(visibleRisks.slice(0,3)),
      {action:link("查看风险","#risk-center","text-link")}) : ""}
    ${tasks.length || hasMoreTasks || !snapshot && !data.loading ? panel("任务进度",snapshot ? taskList(snapshot,tasks) : activePlans(data),
      {action:link("交易工作台","#trade-terminal","text-link")}) : ""}
    ${snapshot && !idle && !attention && !unknown && !missingAccounts && !risks.length ? `<p class="local-quiet-status">${icon("check")}暂无需要你处理的事项</p>` : ""}
    ${!idle && !attention && writable && !data.loading ? `<div class="local-home-shortcut">${link("新建实盘策略","#live-strategies/new","text-link")}</div>` : ""}
    <details class="local-secondary-fold local-market-fold" data-operation-fold="market"><summary>${icon("activity")}市场观察</summary>
      ${upcoming(data)}${link("查看全部机会","#opportunities","text-link")}</details>
  </div>`;
}
