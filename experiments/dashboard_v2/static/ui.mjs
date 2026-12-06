/** Shared presentation helpers. Values remain source-attributed and nullable. */
export const venueNames = {binance:"Binance", bitget:"Bitget", gate:"Gate", bybit:"Bybit", okx:"OKX", hyperliquid:"Hyperliquid", aster:"Aster"};
export const esc = value => String(value ?? "").replace(/[&<>"']/g, character => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[character]);

const statuses = {
  BLOCKED: ["系统阻塞", "danger", "◆"], HEALTHY: ["快照正常", "good", "●"],
  DEGRADED: ["数据降级", "warning", "▲"], UNKNOWN: ["待核对", "muted", "◇"],
  CRITICAL: ["紧急", "danger", "◆"], WARNING: ["需关注", "warning", "▲"], INFO: ["信息", "muted", "◇"],
  OPEN: ["待处理", "warning", "▲"], RESOLVED: ["已解除", "good", "●"],
  RUNNING: ["运行中", "good", "●"], PAUSED: ["已暂停", "warning", "Ⅱ"], STOPPED: ["已停止", "muted", "■"],
  DISABLED: ["未启用", "muted", "◇"], PENDING: ["待处理", "warning", "▲"], ARCHIVED: ["已归档", "muted", "◇"],
  VALIDATING: ["待校验", "muted", "◇"], CLEAR: ["无敞口", "good", "●"], EXPOSED: ["仍有敞口", "warning", "▲"],
  MATCHED: ["已配平", "good", "●"], UNPAIRED: ["未配平", "danger", "◆"],
  ORDER_UNKNOWN: ["订单未知", "danger", "◆"], INVENTORY_SHORT: ["库存不足", "warning", "▲"],
  FRESH: ["本地快照已核对", "good", "●"], STALE: ["数据过期", "warning", "▲"], PARTIAL: ["部分缺失", "warning", "▲"],
  RECONCILING: ["待对账", "warning", "▲"], UNAVAILABLE: ["不可用", "danger", "◆"],
  FILLED: ["已成交", "good", "●"], PARTIALLY_FILLED: ["部分成交", "warning", "▲"],
  CANCELED: ["已撤单", "muted", "■"], CANCEL_UNKNOWN: ["撤单结果未知", "danger", "◆"],
  COMPLETE: ["已完成", "good", "●"], COMPLETED: ["已完成", "good", "●"],
};

export const statusLabel = status => statuses[status]?.[0] ?? (typeof status === "string" && status ? status : "待核对");
export function badge(status, label = null) {
  const [defaultLabel, tone, icon] = statuses[status] ?? [statusLabel(status), "muted", "◇"];
  return `<span class="badge badge-${tone}"><span aria-hidden="true">${icon}</span>${esc(label ?? defaultLabel)}</span>`;
}

export function fmt(value, unit = "", maxDigits = 8) {
  if ((typeof value !== "number" && typeof value !== "string") || String(value).trim() === "") return "待核对";
  const number = Number(value);
  if (!Number.isFinite(number)) return "待核对";
  const tiny = number !== 0 && Math.abs(number) < 10 ** -maxDigits;
  const text = tiny ? number.toExponential(2)
    : new Intl.NumberFormat("zh-CN", { maximumFractionDigits: maxDigits }).format(number);
  return `${esc(text)}${unit ? ` <span class="unit">${esc(unit)}</span>` : ""}`;
}

const beijingTime = new Intl.DateTimeFormat("zh-CN",{
  timeZone:"Asia/Shanghai", month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit",
  second:"2-digit", hourCycle:"h23",
});

export function time(value) {
  if (value === null || value === undefined || value === "") return "时间待核对";
  const date = new Date(typeof value === "number" && value < 1e12 ? value * 1000 : value);
  if (!Number.isFinite(date.getTime())) return "时间待核对";
  return beijingTime.format(date);
}

export const link = (label, href, className = "") =>
  `<a class="${esc(className)}" href="${esc(href)}">${esc(label)}</a>`;
export const meta = (source, asOf, dataStatus = null) =>
  `<span class="data-meta">${esc(source || "来源待核对")} · ${esc(time(asOf))} 北京时间${dataStatus ? ` · ${esc(statusLabel(dataStatus))}` : ""}</span>`;
export const empty = (title, text = "") =>
  `<div class="empty"><strong>${esc(title)}</strong>${text ? `<p>${esc(text)}</p>` : ""}</div>`;
export const panel = (title, html, { eyebrow = "", className = "", action = "" } = {}) =>
  `<section class="panel ${esc(className)}"><header class="panel-head"><div>${eyebrow ? `<p class="eyebrow">${esc(eyebrow)}</p>` : ""}<h2>${esc(title)}</h2></div>${action}</header>${html}</section>`;

export function heading(title, description = "", action = "") {
  return `<div class="page-heading"><div><h1>${esc(title)}</h1>${description ? `<p>${esc(description)}</p>` : ""}</div>${action}</div>`;
}

export function confirmChange({title, description, button, facts = []}, signal) {
  if (signal.aborted) return Promise.resolve(false);
  const dialog = document.createElement("dialog");
  dialog.dataset.dashboardConfirmDialog = "";
  dialog.setAttribute("aria-labelledby","dashboard-confirm-title");
  dialog.setAttribute("aria-describedby","dashboard-confirm-description");
  const summary = facts.length ? `<dl class="dashboard-confirm-facts">${facts.map(([label,value]) =>
    `<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`).join("")}</dl>` : "";
  dialog.innerHTML = `<form method="dialog">
    <h2 id="dashboard-confirm-title">${esc(title)}</h2>
    <p id="dashboard-confirm-description">${esc(description)}</p>${summary}
    <div class="actions">
      <button type="submit" value="cancel" data-dashboard-cancel autofocus>取消</button>
      <button type="submit" value="confirm" class="button-primary" data-dashboard-confirm>${esc(button)}</button>
    </div>
  </form>`;
  document.body.append(dialog);
  return new Promise(resolve => {
    const finish = () => {
      dialog.removeEventListener("close",finish);
      signal.removeEventListener("abort",abort);
      dialog.remove();
      resolve(dialog.returnValue === "confirm" && !signal.aborted);
    };
    const choose = value => {
      dialog.close(value);
      finish();
    };
    const abort = () => choose("cancel");
    dialog.addEventListener("close",finish,{once:true});
    dialog.addEventListener("cancel",event => { event.preventDefault(); choose("cancel"); },{once:true});
    dialog.querySelector("form").addEventListener("submit",event => {
      event.preventDefault();
      choose(event.submitter?.value ?? "cancel");
    },{once:true});
    signal.addEventListener("abort",abort,{once:true});
    dialog.showModal();
  });
}

export const urlId = value => encodeURIComponent(String(value ?? ""));
export const kindLabel = kind => ({ directional: "主动目标仓位", paired: "双腿相对价值", inventory: "持续库存价差", custom: "扩展策略" })[kind] ?? "策略";

const riskRank = { ORDER_UNKNOWN: 0, UNPAIRED: 1, EXPOSED: 2, INVENTORY_SHORT: 3, UNKNOWN: 4, MATCHED: 5, CLEAR: 6 };
const runRank = { RUNNING: 0, PAUSED: 1, STOPPED: 2, DISABLED: 3 };
export const severityRank = { CRITICAL: 0, WARNING: 1, INFO: 2 };

export function orderedStrategies(items, incidents) {
  const highest = new Map();
  for (const row of incidents) {
    if (row.status !== "OPEN" || row.severity === "INFO" || !row.instanceId) continue;
    highest.set(row.instanceId, Math.min(highest.get(row.instanceId) ?? 9, severityRank[row.severity] ?? 9));
  }
  const priority = item => highest.get(item.id) ?? (["ORDER_UNKNOWN", "UNPAIRED"].includes(item.riskStatus) ? 0 : 9);
  return [...items].sort((a, b) => priority(a) - priority(b)
    || (runRank[a.runStatus] ?? 9) - (runRank[b.runStatus] ?? 9)
    || (riskRank[a.riskStatus] ?? 9) - (riskRank[b.riskStatus] ?? 9)
    || a.name.localeCompare(b.name, "zh-CN"));
}
