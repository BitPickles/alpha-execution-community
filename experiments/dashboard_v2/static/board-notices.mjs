import {esc, link} from "./ui.mjs";
import {homeSourceIssues, localRoute} from "./local-operations.mjs";
import {strategyRunState} from "./strategy-run-status.mjs";

const inboxHref = "#risk-center/messages";
const executionId = (strategy, group) => "execution/" + strategy + "/" + (group || "");
const phaseReason = progress => [progress?.strategyRevision, progress?.stage, progress?.reason].join("/");

// Match the owner task and its risk to the same execution reported by the strategy catalogue.
// Prices, balances, poll times and changing quantities are observations, not new messages.
export function boardNotices(data, strategies, options = {}) {
  const snapshot = data?.operations;
  const rows = new Map();
  const tasks = new Map((snapshot?.tasks ?? []).map(task => [task.id, task]));
  const visible = row => row.source !== "terminal" &&
    !(row.source === "monitoring" && snapshot?.sources?.monitoring?.mode === "FIXTURE");
  const risks = (snapshot?.risks ?? []).filter(visible);
  const linked = new Set();

  function add(row) {
    const old = rows.get(row.id);
    const severity = old?.severity === "P0" ? "P0" : row.severity || old?.severity || "P1";
    const owner = Boolean(row.owner || old?.owner);
    rows.set(row.id, {...row, severity, owner, href:localRoute(row.href) ? row.href : "#risk-center",
      observed:Math.max(row.observed || 0, old?.observed || 0),
      version:JSON.stringify([severity, owner, row.cause || old?.cause || ""])});
  }

  function operation(item, risk, task) {
    const run = task?.executionProgress;
    const href = item?.action?.href || risk?.href;
    const strategy = run?.strategyId || task?.strategyId || (item?.source === "live" && item.id) ||
      (/^#(?:live-strategies|trades)\/(ls-[a-f0-9]{32})(?:\/|$)/.exec(href || "")?.[1]);
    const group = run?.group?.group || task?.progress?.group || (/\/(grp-[a-f0-9]{20})$/.exec(href || "")?.[1]);
    const source = item?.source || risk?.source;
    const id = strategy ? executionId(strategy, group) : source + "/" + (risk?.id || item?.id);
    add({id, strategy, source, cause:run ? phaseReason(run) : task?.reason || task?.state,
      title:item?.reason || risk?.title || item?.title || "查看系统事件", context:task?.title || "", href,
      severity:risk?.severity || item?.severity, owner:Boolean(item || risk?.intervention), observed:risk?.observed || task?.observedAtMs});
  }

  for (const item of (snapshot?.attentionItems ?? []).filter(visible)) {
    const risk = risks.find(row => row.planId === item.id || row.id === item.id || "event:" + row.id === item.id);
    if (risk) linked.add(risk.id);
    operation(item, risk, tasks.get(item.id));
  }
  for (const risk of risks) {
    if (!linked.has(risk.id)) operation(null, risk, tasks.get(risk.planId));
  }

  for (const item of strategies ?? []) {
    const state = strategyRunState(item, options), run = state.progress;
    if (!run) continue;
    const group = run.group?.group;
    if (run.stage === "NEEDS_OWNER" || group && ["CHECKING_ORDER","GUARDED"].includes(run.stage)) {
      const href = group ? "#trades/" + encodeURIComponent(item.id) + "/" + encodeURIComponent(group)
        : "#live-strategies/" + encodeURIComponent(item.id);
      add({id:executionId(item.id, group), strategy:item.id, source:"live", cause:phaseReason(run),
        title:state.detail || run.summary || state.displayLabel || state.label,
        context:[item.name, state.label].filter(Boolean).join(" · "), href, owner:run.stage === "NEEDS_OWNER",
        observed:item.execution.observedAtMs});
    }
    const warning = run.fundsWarning;
    if (warning?.code === "INSUFFICIENT_AVAILABLE_FUNDS") {
      add({id:"funds/" + item.id + "/" + (warning.venue || ""), strategy:item.id, source:"live", cause:warning.code,
        title:"可用资金不足", context:[item.name, warning.venue].filter(Boolean).join(" · "), href:"#account-center", owner:true});
    }
    for (const fact of warning?.low ?? run.lowFunds ?? []) {
      add({id:"reserve/" + item.id + "/" + fact.venue + "/" + fact.asset, strategy:item.id, source:"live",
        title:"资金余量偏低", context:`${item.name} · ${fact.venue} · 本组预留后可用 ${fact.remaining ?? "待核对"} ${fact.asset}`,
        href:"#account-center"});
    }
  }
  const sources = snapshot?.sources;
  if (options.online !== false) {
    for (const [id, title] of homeSourceIssues(sources)) {
      add({id:"health/" + id, source:"health", title, href:"#risk-center", cause:title});
    }
    if (sources?.m4?.quality === "FRESH" && sources.m4.accountQuality !== "FRESH") {
      add({id:"health/accounts", source:"health", title:"实盘订单与敞口待核对", href:"#account-center"});
    }
  }
  return [...rows.values()].sort((a,b) => Number(b.severity === "P0") - Number(a.severity === "P0") ||
    Number(b.owner) - Number(a.owner) || b.observed - a.observed || a.id.localeCompare(b.id));
}

// One local key per matter keeps acknowledgments of different messages independent across tabs.
export class BoardReads {
  constructor(storage, prefix) {
    this.storage = storage;
    this.prefix = prefix;
    this.rows = new Map();
    try {
      for (let i = 0; i < storage.length; i++) {
        const key = storage.key(i);
        if (key?.startsWith(prefix)) this.changed(key, storage.getItem(key));
      }
    } catch { /* A restricted browser still supports in-session acknowledgment. */ }
  }

  changed(key, value) {
    if (!key?.startsWith(this.prefix)) return;
    const id = key.slice(this.prefix.length);
    try {
      const row = JSON.parse(value);
      if (row?.id === id && typeof row.version === "string" && typeof row.title === "string" && Number.isFinite(row.at)) {
        this.rows.set(id, row);
        return;
      }
    } catch { /* Discard an invalid or removed local record. */ }
    this.rows.delete(id);
  }

  save(row) {
    this.rows.set(row.id, row);
    try { this.storage.setItem(this.prefix + row.id, JSON.stringify(row)); return true; }
    catch { return false; }
  }

  acknowledge(row) {
    return this.save({id:row.id, version:row.version, title:row.title, context:row.context, href:row.href,
      source:row.source, strategy:row.strategy, at:Date.now(), active:true});
  }

  isRead(row) {
    const receipt = this.rows.get(row.id);
    return receipt?.active === true && receipt.version === row.version;
  }

  reconcile(rows, canRetire) {
    const active = new Set(rows.map(row => row.id));
    for (const receipt of this.rows.values()) {
      if (receipt.active && !active.has(receipt.id) && canRetire(receipt)) this.save({...receipt, active:false});
    }
    const older = [...this.rows.values()].filter(row => !row.active).sort((a,b) => b.at - a.at).slice(100);
    for (const row of older) {
      this.rows.delete(row.id);
      try { this.storage.removeItem(this.prefix + row.id); } catch { /* In-memory only. */ }
    }
  }
}

export function noticeRow(row, read = false) {
  const href = localRoute(row.href) ? row.href : "#risk-center";
  const action = row.owner ? "去处理" : "查看详情";
  return `<li class="board-notice" data-severity="${esc(row.severity)}">
    <span class="board-notice-dot" aria-hidden="true"></span>
    <span class="board-notice-copy"><strong title="${esc(row.title)}">${esc(row.title)}</strong>${row.context ? `<small>${esc(row.context)}</small>` : ""}</span>
    ${link(action, href, "text-link board-notice-action")}
    ${read ? "" : `<button type="button" class="board-notice-ack" data-board-ack="${esc(row.id)}" data-notice-version="${esc(row.version)}">知道了</button>`}</li>`;
}

export function noticeSection(inbox) {
  return `<section class="board-system-panel" aria-labelledby="board-system-title">
    <header class="board-section-head"><div class="board-system-title"><h2 id="board-system-title">系统状态</h2>
      <span data-board-health></span><span data-board-notice-count></span></div>
      ${inbox ? link("风险明细与历史", "#risk-center", "text-link") : link("查看全部", inboxHref, "text-link")}</header>
    <div data-board-alerts></div>
    <details class="board-read-fold" data-board-read-fold hidden><summary><span data-board-read-count></span></summary>
      <div data-board-read-list></div></details></section>`;
}

export function noticePage(rows, current, size, kind, render) {
  const pages = Math.ceil(rows.length / size);
  const index = Math.max(0, Math.min(current, pages - 1));
  const buttons = pages > 1 ? `<nav class="board-notice-paging" aria-label="消息分页">
    <button type="button" data-notice-page="${kind}" data-page="${index - 1}" ${index ? "" : "disabled"}>上一页</button>
    <span>${index + 1} / ${pages}</span>
    <button type="button" data-notice-page="${kind}" data-page="${index + 1}" ${index + 1 < pages ? "" : "disabled"}>下一页</button></nav>` : "";
  return rows.length ? '<ul class="board-notices">' + rows.slice(index * size, (index + 1) * size).map(render).join("") + "</ul>" + buttons : "";
}
