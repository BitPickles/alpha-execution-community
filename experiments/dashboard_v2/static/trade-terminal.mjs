import {bookedFundingAmount,bpScale,earningsBreakdown,knownNumber,planTriggerChart,signedValue as signed,spotFundingLabel,valueTone} from "./trade-display.mjs";
import {fundingPeriodLabel,historyStepMs,marketHistoryChart,sampledFunding} from "./market-history.mjs";
import {badge, confirmChange, empty, esc, fmt, heading, link, panel, time, urlId} from "./ui.mjs";
import {dashboardAccess, dashboardFetch} from "./dashboard-auth.mjs";
import {renderMonitorReference} from "./trade-monitor-reference.mjs";
import {monitorObservation} from "./monitor-observation.mjs";
import {closeConstraintFacts,closeConstraintPanel,closeWaitingReason} from "./trade-close-constraints.mjs";

const prefix = "/api/trade-terminal/v1/";
const home = "#trade-terminal";
const settlementFold = "funding-settlements";
const settlementSelector = `[data-trade-fold="${settlementFold}"]`;
const pages = new Set(["trade-terminal", "trade-positions", "trade-history", "trade-plan", "trade-position",
  "trade-opportunity", "account-health"]);
const legs = ["A", "B"];
const venues = {binance:"Binance", bitget:"Bitget", gate:"Gate", hyperliquid:"Hyperliquid", aster:"Aster"};
const statuses = {
  DRAFT:["INFO","草案"], WAITING:["INFO","条件等待"], EXECUTING:["INFO","执行中"],
  PARTIALLY_HEDGED:["WARNING","部分配平"], HEDGED:["MATCHED","已配平"],
  PAUSED:["PAUSED","已暂停"], CANCELED:["CANCELED","已取消"], EXPIRED:["INFO","已到期"],
};
const actions = {confirm:"确认计划", pause:"暂停", resume:"恢复等待", cancel:"取消计划", modify:"保存修改",
  "check-original":"核对原单", "take-over":"接管本组", "return-to-system":"交回系统"};
const groupActions = new Set(["check-original","take-over","return-to-system"]);
const tabs = [["","计划"],["positions","持仓"],["history","成交记录"],["accounts","账户健康"]];
const historyPageSize = 6;
const accountStatus = {
  NORMAL:["HEALTHY","正常"], ATTENTION:["WARNING","需关注"], HIGH_RISK:["CRITICAL","高风险"], UNKNOWN:["UNKNOWN","未知"],
};
const capabilityStatus = {
  PASS:["HEALTHY","已验证"], PENDING:["PENDING","待验收"], UNSUPPORTED:["UNAVAILABLE","不支持"],
  UNAVAILABLE:["UNAVAILABLE","不可用"], UNKNOWN:["UNKNOWN","待核对"],
};
const orderStatus = {
  WORKING:["INFO","处理中"], PENDING:["INFO","提交待核对"], SUBMIT_PENDING:["INFO","提交待核对"], RESERVED:["INFO","待提交"],
  CANCEL_PENDING:["WARNING","撤单待核对"], TERMINAL:["INFO","已终结"], FILLED:["FILLED","已成交"],
  CANCELED:["CANCELED","已撤单"], REJECTED:["WARNING","已拒绝"], UNKNOWN:["ORDER_UNKNOWN","订单结果未知"],
};
const pollInterval = 3500;
const staleNotice = "读取失败，页面仍显示上次结果。请核对观测时间。";
let info = null, checking = true, current = null, pendingDraft = null;
const marketOrigins = new Map();
const marketOriginLimit = 64;
const list = value => Array.isArray(value) ? value : [];
const text = value => esc(value ?? "待核对");
const money = (value, unit = "USDT") => knownNumber(value) ? fmt(value,unit) : "待核对";
const clock = value => value == null ? "待核对" : esc(time(value));
const planPath = (id, origin) => "#trade-plan/" + urlId(id) + (origin ? "/" + urlId(origin) : "");
const positionPath = id => "#trade-position/" + urlId(id);
const nameOf = key => Object.hasOwn(venues,key) ? venues[key] : key ?? "交易所待核对";
const phaseName = phase => phase === "CLOSE" ? "平仓" : "开仓";
const productName = product => product === "SPOT" ? "现货" : product === "PERP" ? "永续" : "市场类型待核对";
const reverse = side => side === "SELL" ? "BUY" : side === "BUY" ? "SELL" : null;
function sideName(product, side, reduceOnly = false) {
  if (side === "BUY") return product === "PERP" ? reduceOnly ? "买入（平空）" : "买入（做多）" : "买入";
  if (side === "SELL") return product === "PERP" ? reduceOnly ? "卖出（平多）" : "卖出（做空）" : "卖出";
  return "方向待核对";
}
const phaseSide = (leg, closing) => closing ? reverse(leg?.side) : leg?.side;
const legText = (leg, {reverseSide = false, reduceOnly = false} = {}) => leg
  ? [nameOf(leg.venue),productName(leg.product),leg.symbol,sideName(leg.product,phaseSide(leg,reverseSide),reduceOnly)].join(" · ")
  : "交易腿待核对";
const marketPair = plan => legs.map(key => nameOf(plan.legs?.[key]?.venue)).join(" / ");
const holdingNameKey = id => "alpha-sim-holding-name-v1:" + id;

function namedPair(row) {
  const asset = row.legs?.A?.symbol?.split("/")[0];
  const name = typeof row.name === "string" ? row.name.trim() : "";
  if (name && (!asset || name !== asset + " 双腿计划")) return name;
  return asset ? asset + " · " + marketPair(row) : "持仓";
}

function holdingName(position) {
  try {
    const alias = position.id && localStorage.getItem(holdingNameKey(position.id));
    if (alias?.trim() && alias.length <= 60) return alias;
  } catch { /* Browser storage is optional. */ }
  return namedPair(position);
}
const facts = pairs => `<dl class="trade-facts">${pairs.map(([label,value]) =>
  `<div><dt>${esc(label)}</dt><dd>${value}</dd></div>`).join("")}</dl>`;
const fold = (id, title, content, summary = "") => `<details class="trade-fold" data-trade-fold="${esc(id)}"><summary>${esc(title)}${summary}</summary>
  <div class="trade-fold-body">${content}</div></details>`;
const table = (name, columns, rows) => rows.length ? `<div class="trade-scroll" tabindex="0" aria-label="${esc(name)}">
  <table class="trade-table"><thead><tr>${columns.map(column => `<th scope="col">${esc(column)}</th>`).join("")}</tr></thead>
  <tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`
  : empty("暂无记录");
const stateBadge = status => badge(...(statuses[status] ?? ["UNKNOWN","状态待核对"]));
const buttons = inner => `<div class="actions">${inner}</div>`;
const actionButton = (label, action, primary = false) => `<button type="button" class="button${primary ? " button-primary" : ""}"
  data-trade-action="${action}">${esc(label)}</button>`;
const back = (href, title) => `<p class="trade-back">${link(title,href)}</p>`;
const modeLine = state => {
  const worker = state?.worker?.status;
  const labels = {
    DEGRADED:["DEGRADED","后台核对降级"], STALE:["STALE","后台核对超时"],
    STARTING:["INFO","后台核对待启动"],
  };
  return Object.hasOwn(labels,worker) ? `<p class="trade-mode">${badge(...labels[worker])}</p>` : "";
};

export const active = () => info?.enabled === true && info?.mode === "SIMULATION" && info?.live_enabled === false;
export const availability = () => checking ? "loading" : active() ? "ready" : "unavailable";
export const canManage = () => active() && dashboardAccess().mode === "local"
  && dashboardAccess().authenticated && dashboardAccess().role === "owner";
export const isPage = name => pages.has(name);

export function detach() {
  current?.abort();
  current = null;
}

export async function initialize(callback) {
  try {
    info = await request("info",AbortSignal.timeout(5000));
  } catch {
    info = null;
  }
  checking = false;
  callback();
  return info;
}

async function request(path, signal, payload, headers = {}) {
  const resource = path.startsWith("/") ? path : prefix + path;
  const response = await dashboardFetch(resource,{
    signal:AbortSignal.any([signal,AbortSignal.timeout(resource.endsWith("-depth") ? 12000 : 8000)]),
    ...(payload === undefined ? {} : {method:"POST", body:JSON.stringify(payload),
      headers:{"Content-Type":"application/json",...headers}}),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data || typeof data !== "object") {
    const error = new Error(typeof data?.error === "string" ? data.error : "交易终端服务暂不可用，请重试。");
    error.status = response.status;
    throw error;
  }
  return data;
}

async function confirmation(path, revision, intent, signal) {
  if (!Number.isSafeInteger(revision) || revision < 0) throw new Error("计划版本待核对，请重新读取后确认。");
  const scope = {path:prefix + path, revision, ...(intent ? {intent} : {})};
  const grant = await request("/api/dashboard/v1/confirm",signal,scope);
  if (typeof grant.confirmation !== "string" || !grant.confirmation) {
    throw new Error("本次操作确认暂不可用，请重试。");
  }
  return grant.confirmation;
}

function draftKey(path, payload) {
  const body = JSON.stringify(payload);
  if (pendingDraft?.path === path && pendingDraft.body === body) return pendingDraft.key;
  const key = crypto.randomUUID();
  pendingDraft = {path,body,key};
  return key;
}

function navigation(tab) {
  return `<nav class="trade-tabs" aria-label="交易终端">${tabs.map(([key,label]) => `<a href="${key === "history" ? "#trade-history" : home + (key ? "/" + key : "")}"
    ${key === tab ? 'aria-current="page"' : ""}>${label}</a>`).join("")}</nav>`;
}

const livePlanStatuses = new Set(["WAITING","EXECUTING","PARTIALLY_HEDGED","PAUSED"]);

function planRisk(state, plan) {
  const risks = list(state.risks).filter(row => row.plan_id === plan.id);
  if (risks.some(row => row.kind === "ORDER_UNKNOWN")) {
    return {tone:"ORDER_UNKNOWN",label:"订单结果未知",note:"核对原委托与成交，等待后台对账。"};
  }
  const protection = risks.find(row => row.kind === "PROTECTION");
  if (plan.status === "PARTIALLY_HEDGED") {
    const amount = knownNumber(protection?.unpaired_usdt) ? " · " + money(protection.unpaired_usdt) : "";
    return {tone:"UNPAIRED",label:"仍有未配平量",note:"核对原委托和未配平敞口。" + amount};
  }
  if (protection?.protection === "FAILED") {
    return {tone:"CRITICAL",label:"配平保护失败",note:"核对保护状态、原委托与后台记录。"};
  }
  if (protection) {
    return {tone:"WARNING",label:"保护状态需核对",note:"查看保护状态和后台记录。"};
  }
  if (!Object.hasOwn(statuses,plan.status)) {
    return {tone:"UNKNOWN",label:"计划状态待核对",note:"查看计划详情和后台记录。"};
  }
  return null;
}

function reconciliation(plan) {
  if (!livePlanStatuses.has(plan.status)) return "";
  return plan.reconciled === true ? badge("HEALTHY","已对账") : badge("RECONCILING","待对账");
}

function observedState(state, source) {
  const tick = state.last_tick;
  return `<p class="trade-note trade-source">${esc(source)}${tick == null ? " · 后台核对时间待核对"
    : " · 最近后台核对 " + clock(tick) + " 北京时间"}</p>`;
}

function planRow(plan, manage, risk) {
  const closing = plan.phase === "CLOSE";
  const rules = closing ? plan.closing : plan.opening;
  const unit = plan.legs?.A?.symbol?.split("/")[0] ?? "";
  const amount = closing ? money(plan.quantity,unit) : money(plan.target_usdt);
  const label = risk ? "核对计划"
    : plan.status === "DRAFT" ? manage && list(plan.available_actions).includes("confirm") ? "核对并确认" : "查看草案"
    : plan.status === "PAUSED" ? "核对暂停原因"
    : plan.status === "EXECUTING" ? "查看执行"
    : plan.status === "WAITING" ? "查看等待条件" : "查看记录";
  const reason = risk?.note ?? (livePlanStatuses.has(plan.status) && plan.reason ? text(plan.reason) : "");
  return `<li class="trade-queue-row">
    <div class="trade-row-title"><strong>${text(plan.name)}</strong>
      <small>${esc(phaseName(plan.phase) + " · " + marketPair(plan))} · ${text(plan.legs?.A?.symbol)}</small></div>
    <div class="trade-row-value"><strong>${amount}</strong><small>${closing ? "计划平仓量" : "两腿合计上限"}</small></div>
    <div class="trade-row-value"><strong>${signed(rules?.edge_bp,"BP",4)}</strong><small>触发门槛</small></div>
    <div class="trade-row-status">${risk ? badge(risk.tone,risk.label) : ""}${stateBadge(plan.status)}
      ${reconciliation(plan)}</div>
    <a class="button${risk || plan.status === "DRAFT" ? " button-primary" : ""}" href="${planPath(plan.id)}"
      aria-label="${esc(label + " · " + plan.name)}">${esc(label)}</a>
    ${reason ? `<p class="trade-row-reason">${reason}</p>` : ""}</li>`;
}

function planList(state, manage) {
  if (!Array.isArray(state.plans)) return empty("计划状态待核对","交易后台暂未返回计划列表。");
  if (!state.plans.length) return empty("暂无计划",manage ? "可新建开仓计划，或从监控详情预填两条腿。" : "");
  const groups = {action:[], executing:[], waiting:[], ended:[]};
  for (const plan of state.plans) {
    const risk = planRisk(state,plan);
    const group = risk || plan.status === "DRAFT" || plan.status === "PAUSED" ? "action"
      : plan.status === "EXECUTING" ? "executing" : plan.status === "WAITING" ? "waiting" : "ended";
    groups[group].push({plan,risk});
  }
  const priority = {ORDER_UNKNOWN:0,CRITICAL:1,UNPAIRED:2,WARNING:3,UNKNOWN:4};
  const rank = ({plan,risk}) => priority[risk?.tone] ?? (plan.status === "DRAFT" ? 5 : 6);
  groups.action.sort((a,b) => rank(a) - rank(b));
  const rows = entries => `<ul class="trade-list trade-queue">${entries.map(({plan,risk}) =>
    planRow(plan,manage,risk)).join("")}</ul>`;
  return [["action","需要处理"],["executing","执行中"],["waiting","条件等待"]].map(([key,label]) =>
    groups[key].length ? panel(label,rows(groups[key]),{className:"trade-queue-panel"}) : "").join("")
    + (groups.ended.length ? fold("ended-plans","已结束计划（" + groups.ended.length + "）",rows(groups.ended)) : "");
}

function positionRisk(state, position) {
  const related = list(state.plans).filter(plan => plan.id === position.id || plan.id === position.active_close_id);
  const risks = related.map(plan => planRisk(state,plan)).filter(Boolean);
  return risks.find(risk => risk.tone === "ORDER_UNKNOWN") ?? risks[0] ?? null;
}

function ledgerMoney(amount, currency, cost = false) {
  return knownNumber(amount) && currency ? `<span class="value-tone" data-tone="${valueTone(amount,cost)}">
    ${esc(String(amount))} <span class="unit">${esc(currency)}</span></span>` : "待核对";
}

const negateAmount = value => String(value).startsWith("-") ? String(value).slice(1) : "-" + String(value).replace(/^\+/,"");

function signedLedgerMoney(amount, currency, cost = false) {
  if (!knownNumber(amount)) return "待核对";
  const value = shiftDecimal(cost ? negateAmount(amount) : amount,0,true);
  return ledgerMoney(Number(value) > 0 ? "+" + value : value,currency);
}

function sumLedgerAmounts(values) {
  if (!values.every(knownNumber)) return null;
  try {
    const decimals = values.map(value => shiftDecimal(value,0,true));
    const scale = Math.max(...decimals.map(value => value.split(".")[1]?.length ?? 0));
    const sum = decimals.reduce((total,value) => total + BigInt(shiftDecimal(value,scale)),0n);
    return shiftDecimal(sum.toString(),-scale);
  } catch {
    return null;
  }
}

function holdingFees(accounting) {
  const split = legs.map(key => {
    const leg = accounting?.per_leg?.[key];
    return sumLedgerAmounts([leg?.fee_maker,leg?.fee_taker]);
  });
  const reported = knownNumber(accounting?.actual_fee_total) ? accounting.actual_fee_total : null;
  const missing = split.indexOf(null);
  if (reported !== null && missing >= 0 && split[1 - missing] !== null) {
    const other = split[1 - missing];
    split[missing] = sumLedgerAmounts([reported,other.startsWith("-") ? other.slice(1) : "-" + other]);
  }
  const render = amount => ledgerMoney(amount,accounting?.display_currency,true);
  return {byLeg:Object.fromEntries(legs.map((key,i) => [key,render(split[i])])),
    total:render(reported ?? sumLedgerAmounts(split))};
}

function holdingQuantity(value, leg, custody) {
  const known = knownNumber(value);
  const quantity = known ? Number(value) : null;
  const direction = custody ? "所内现货" : !known ? "当前仓位" : quantity === 0 ? "未持有"
    : leg?.product === "SPOT" ? quantity > 0 ? "现货净买入" : "现货净卖出" : quantity > 0 ? "多仓" : "空仓";
  const amount = custody?.in_exchange ?? (known ? String(value).replace(/^[+-]/,"") : null);
  return `<div class="trade-holding-position value-tone" data-tone="${valueTone(quantity)}">
    <span class="trade-holding-side">${direction}</span>
    <strong data-holding-quantity${custody ? " data-spot-in-exchange" : ""}>${spotAmount(amount,leg?.symbol?.split("/")[0] ?? "")}</strong>
  </div>`;
}

function holdingLeverage(state, leg) {
  if (!leg) return "待核对";
  if (leg.product !== "PERP") return "不适用";
  const account = list(state.accounts).find(row => row.id === leg.account && row.venue === leg.venue
    && row.source === "SIMULATION");
  const health = accountStatus[account?.status];
  if (!health || account.status === "UNKNOWN" || !knownNumber(account.observed_at)) return "待核对";
  const equity = account.equity_usdt, gross = account.gross_usdt;
  const completePerp = Array.isArray(account.positions) && account.positions.every(row => row.product === "PERP")
    && (account.positions.length > 0 || Number(gross) === 0);
  const leverage = completePerp && knownNumber(equity) && Number(equity) > 0 && knownNumber(gross) && Number(gross) >= 0
    ? Number(gross) / Number(equity) : null;
  const riskRate = leverage === null && knownNumber(account.margin_risk_rate)
    ? `<small>保证金风险率 ${fmt(Number(account.margin_risk_rate) * 100,"%",2)}</small>` : "";
  return `<strong data-position-leverage title="模拟合约总名义仓位 ÷ 账户权益">
    ${leverage === null ? "待核对" : "≈ " + fmt(leverage,"×",3)}</strong>
    <span class="trade-holding-health">${badge(...health)}</span>${riskRate}`;
}

function holdingFunding(leg, point) {
  if (leg?.product === "SPOT") return {rate:spotFundingLabel,next:"—"};
  const period = knownNumber(point?.interval_hours) && Number(point.interval_hours) > 0 ? Number(point.interval_hours) : null;
  const stale = point?.stale === true || knownNumber(point?.next_at) && Number(point.next_at) <= Date.now() / 1000;
  const rate = !stale && knownNumber(point?.rate) ? Number(point.rate) : null;
  const annual = period === null || rate === null ? null : rate * (365 * 24 / period) * 100;
  return {
    rate:signed(rate === null ? null : rate * 100,"%",8)
      + (rate !== null ? ` <span class="trade-holding-annual" title="单期费率 × 每年结算期数">（年化 ${signed(annual,"%",4)}）</span>` : "")
      + (stale ? '<small class="trade-caution">采样已过期</small>'
        : period ? '<small class="trade-holding-period">' + fundingPeriodLabel(period * 3600000) + '</small>' : ""),
    next:stale ? "待更新" : clock(point?.next_at),
  };
}

function holdingRateSource(state, detail) {
  const reference = detail?.public_funding;
  if (state.market_source === "PUBLIC" || reference?.source === "PUBLIC") {
    return {label:"公开资金费率",points:reference?.source === "PUBLIC" ? reference.legs : null};
  }
  return {label:"模拟资金费率",points:detail?.market?.source === "SIMULATION" ? detail.market.funding : null};
}

const spotAmount = (value, unit) => knownNumber(value) ? esc(shiftDecimal(value,0,true)) + " " + esc(unit) : "待核对";

function spotLocationMenu(custody, manage) {
  if (!manage) return "";
  const hasOutside = Number(custody.registered_outside) > 0 || Number(custody.unexplained) > 0;
  const canReturn = Number(custody.pending_return) > 0 || (!custody.archived && hasOutside);
  if (custody.archived && !canReturn) return "";
  const fixture = custody.movement_allowed
    ? `<div class="trade-spot-fixture-actions">
        ${Number(custody.available) > 0 ? actionButton("模拟转出","spot-sim-out") : ""}
        ${hasOutside ? actionButton("模拟到账","spot-sim-in") : ""}
      </div>` : "";
  return `<details class="trade-holding-menu trade-spot-menu" data-trade-fold="spot-location-actions" data-trade-holding-actions>
    <summary aria-label="${custody.leg} 腿现货操作" title="现货腿操作"><span aria-hidden="true">⋯</span></summary>
    <div>${custody.archived ? "" : actionButton("登记现货去向","spot-register")}
      ${canReturn ? actionButton("登记转回","spot-return") : ""}${fixture}
    </div></details>`;
}

function spotLocationAlerts(custody, manage, showDetail) {
  if (!custody) return "";
  const warning = Number(custody.unexplained) > 0
    ? `<div class="trade-spot-callout" data-spot-gap><div>
        <strong>现货差额 ${spotAmount(custody.unexplained,custody.asset)}</strong>
        ${showDetail ? "<small>所内余额低于账面持仓。</small>" : ""}</div>
        ${manage && !custody.archived ? actionButton("登记现货去向","spot-register") : ""}</div>` : "";
  const returned = Number(custody.pending_return) > 0
    ? `<div class="trade-spot-callout trade-spot-return" data-spot-pending-return><div>
        <strong>已到账待登记 ${spotAmount(custody.pending_return,custody.asset)}</strong></div>
        ${manage ? actionButton("登记转回","spot-return") : ""}</div>` : "";
  return warning || returned ? `<div class="trade-spot-alerts" aria-live="polite">${warning}${returned}</div>` : "";
}

function spotLocationHistory(custody) {
  const events = list(custody?.events);
  if (!events.length) return "";
  return fold("spot-location-history","现货去向记录（" + events.length + "）",
    `<ol class="trade-spot-history">${events.map(event => `<li><div>
      <strong>${event.type === "SPOT_LOCATION_RETURNED" ? "转回" : "转出"} ${spotAmount(event.quantity,custody.asset)}</strong>
      <small>${clock(event.time)}</small></div><p>${esc(event.destination)}${event.note ? " · " + esc(event.note) : ""}</p></li>`).join("")}</ol>`);
}

function holdingLegCards(state, position, detail, fees, {expanded = false, manage = false} = {}) {
  const {label,points} = holdingRateSource(state,detail);
  return `<div class="trade-holding-legs${expanded ? " trade-holding-legs-expanded" : ""}">${legs.map(key => {
    const leg = position.legs?.[key];
    const custody = position.spot_custody?.leg === key ? position.spot_custody : null;
    const quantity = position.position_base?.[key];
    const venue = nameOf(leg?.venue);
    const logo = Object.hasOwn(venues,leg?.venue) ? `<img class="trade-holding-logo"
      src="${esc(new URL(`./venues/${leg.venue}.png`,import.meta.url).href)}" width="36" height="36" alt="">` : "";
    let legFacts = "", rateBlock = "";
    if (custody) {
      legFacts = `
        <div><dt>在外现货（已登记）</dt><dd data-spot-outside>${spotAmount(custody.registered_outside,custody.asset)}</dd></div>
        ${Number(quantity) > Number(custody.in_exchange) ? `<div><dt>账面现货</dt><dd>${spotAmount(quantity,custody.asset)}</dd></div>` : ""}
        ${Number(custody.available) < Number(custody.in_exchange)
          ? `<div><dt>所内可用</dt><dd>${spotAmount(custody.available,custody.asset)}</dd></div>` : ""}`;
    } else if (leg?.product === "PERP") {
      const funding = holdingFunding(leg,points?.[key]);
      rateBlock = `<dl class="trade-holding-funding" aria-label="永续资金费">
        <div><dt>${label} · 单期</dt><dd data-holding-funding-rate>${funding.rate}</dd></div>
      </dl>`;
      legFacts = `<div><dt>账户杠杆估算</dt><dd>${holdingLeverage(state,leg)}</dd></div>
        ${expanded ? `<div><dt>下次结算（北京时间）</dt><dd>${funding.next}</dd></div>` : ""}`;
    }
    return `<article class="trade-holding-leg" data-holding-leg="${key}" aria-label="${key} 腿 · ${esc(venue)}">
      <header class="trade-holding-leg-heading">
        ${logo}<div class="trade-holding-venue">
          <strong>${esc(venue)}</strong><small>${text(leg?.symbol)} · ${esc(productName(leg?.product))}</small>
        </div>
        <span class="trade-holding-leg-label">${key} 腿</span>
        ${custody ? spotLocationMenu(custody,manage) : ""}
      </header>
      ${holdingQuantity(quantity,leg,custody)}
      ${custody ? spotLocationAlerts(custody,manage,expanded) : ""}
      ${rateBlock}
      <dl class="trade-holding-leg-facts">
        ${legFacts}
        <div><dt>已发生手续费</dt><dd data-holding-leg-fee>${fees.byLeg[key]}</dd></div>
      </dl>
      ${custody && expanded ? spotLocationHistory(custody) : ""}
    </article>`;
  }).join("")}</div>`;
}

const holdingVersion = row => JSON.stringify([row.position_base?.A,row.position_base?.B,row.active_close_id,row.spot_custody?.revision]);

async function readHoldingDetails(state, previous, signal, background) {
  const positions = list(state.positions);
  const readings = new Map();
  for (let offset = 0; offset < positions.length && !signal.aborted; offset += 6) {
    const batch = await Promise.allSettled(positions.slice(offset,offset + 6).map(async row => {
      const version = holdingVersion(row);
      const cached = previous.get(row.id);
      if (background && cached?.version === version && Date.now() - cached.at < 12000) return [row.id,cached];
      const detail = await request("plans/" + urlId(row.id),signal);
      if (detail.position?.id !== row.id || holdingVersion(detail.position) !== version) return null;
      return [row.id,{version,at:Date.now(),detail}];
    }));
    for (const result of batch) if (result.status === "fulfilled" && result.value) readings.set(...result.value);
  }
  return readings;
}

function positionList(state, manage, details) {
  if (!Array.isArray(state.positions)) return empty("持仓状态待核对","交易后台暂未返回持仓。");
  if (!state.positions.length) return empty("暂无持仓","计划成交后可在此查看已开、已平和剩余数量。");
  const entries = state.positions.map(row => ({row,risk:positionRisk(state,row)}));
  const attention = ({row,risk}) => risk ? 2 : Number(row.spot_custody?.unexplained) > 0 ? 1 : 0;
  entries.sort((a,b) => attention(b) - attention(a));
  return `<ul class="trade-list trade-position-list">${entries.map(({row,risk}) => {
    const unit = row.legs?.A?.symbol?.split("/")[0] ?? "";
    const close = list(state.plans).find(plan => plan.id === row.active_close_id);
    const opener = list(state.plans).find(plan => plan.id === row.id);
    const status = risk ? badge(risk.tone,risk.label)
      : close ? stateBadge(close.status)
      : row.active_close_id ? badge("RECONCILING","平仓状态待核对")
      : opener?.reconciled === true ? badge("HEALTHY","已对账")
      : badge("RECONCILING","待对账");
    const primary = risk ? link("核对持仓",positionPath(row.id),"button button-primary")
      : row.active_close_id ? link("查看平仓计划",planPath(row.active_close_id),"button button-primary")
      : manage && row.can_close === true && Number(row.quantity) > 0
        ? link("平仓",closePath(row.id,positionPath(row.id)),"button button-primary trade-close-entry") : "";
    const reading = details.get(row.id)?.detail;
    const fees = holdingFees(reading?.accounting);
    return `<li class="trade-position-row">
      <header class="trade-holding-head">
        <div class="trade-holding-title"><h2>${link(holdingName(row),positionPath(row.id),"trade-holding-link")}</h2>
          <div class="trade-row-status">${status}</div></div>
        <div class="trade-holding-totals">
          <div data-position-booked-fee><small>已发生手续费合计</small><strong>${fees.total}</strong></div>
          <div><small>当前可平数量（每腿）</small><strong>${spotAmount(closeLimit(row),unit)}</strong></div>
        </div>
        <div class="trade-position-actions">${primary}</div>
      </header>
      ${risk ? `<p class="trade-row-reason">${risk.note}</p>` : ""}
      ${holdingLegCards(state,row,reading,fees)}
    </li>`;
  }).join("")}</ul>`;
}

const historyPath = page => "#trade-history" + (page > 1 ? "/" + page : "");

async function readHistory(state, requestedPage, signal) {
  if (!Array.isArray(state.plans)) return null;
  const candidates = state.plans.filter(plan => {
    if (!knownNumber(plan.confirmed_at)) return false;
    const totals = plan.phase === "CLOSE" ? plan.closed_quantity : plan.used_open_usdt;
    return !legs.every(key => knownNumber(totals?.[key]) && Number(totals[key]) === 0);
  });
  const pages = Math.max(1,Math.ceil(candidates.length / historyPageSize));
  const page = Math.min(pages,/^[1-9]\d{0,7}$/.test(requestedPage ?? "") ? Number(requestedPage) : 1);
  const offset = (page - 1) * historyPageSize;
  const pagePlans = candidates.slice(offset,offset + historyPageSize);
  const replies = await Promise.allSettled(pagePlans.map(async ({id}) => {
    const {plan} = await request("plans/" + urlId(id),signal);
    if (plan?.id !== id || !Array.isArray(plan.fills)) throw new Error("缺少成交回执");
    const orders = new Map(list(plan.orders).map(row => [row.id,row]));
    return plan.fills.map(row => ({row,plan,order:orders.get(row.order_id)}));
  }));
  const fills = replies.flatMap(result => result.status === "fulfilled" ? result.value : []);
  fills.sort((a,b) => Number(b.row.time ?? 0) - Number(a.row.time ?? 0));
  const failed = pagePlans.filter((_,index) => replies[index].status === "rejected");
  return {page,pages,offset,count:pagePlans.length,total:candidates.length,fills,failed};
}

function fillFee(row) {
  if (knownNumber(row.fee) && row.fee_currency) return money(row.fee,row.fee_currency);
  return money(row.fee_usdt);
}

function historyView(state, history) {
  const source = observedState(state,"本机模拟成交");
  if (!history) return source + empty("成交记录待核对","刷新成交记录可重试。");
  if (!history.total) return source + empty("暂无成交","计划出现成交后，此处会记录每条腿的数量、价格和费用。");
  const {page,pages,offset,count,total,fills,failed} = history;
  const pager = pages > 1 ? `<nav class="trade-history-pager" aria-label="成交记录分页">
    ${page > 1 ? link("上一页",historyPath(page - 1),"button") : ""}
    <span>第 ${page} / ${pages} 页</span>
    ${page < pages ? link("下一页",historyPath(page + 1),"button") : ""}</nav>` : "";
  const warning = failed.length ? `<div class="trade-history-warning" role="status">
    <p class="trade-caution">${failed.length} 个计划的成交回执暂不可用。</p>
    ${failed.map(plan => link(plan.name,planPath(plan.id,historyPath(page)),"text-link")).join(" ")}</div>` : "";
  const entries = fills.length ? `<ul class="trade-list trade-fill-list">${fills.map(({row,plan,order}) => {
    const leg = plan.legs?.[row.leg];
    const [base,quote] = (leg?.symbol ?? "").split("/");
    const direction = sideName(leg?.product,row.side ?? order?.side,order?.reduce_only === true);
    return `<li class="trade-fill-row">
      <div class="trade-row-title">${link(plan.name,planPath(plan.id,historyPath(page)),"text-link")}
        <small>${esc(phaseName(plan.phase))} · ${text(nameOf(leg?.venue))} · ${text(leg?.symbol)} · ${esc(direction)}</small></div>
      <div class="trade-row-value"><strong>${money(row.qty ?? row.quantity,base)}</strong><small>成交数量</small></div>
      <div class="trade-row-value"><strong>${money(row.price,quote)}</strong><small>成交价</small></div>
      <div class="trade-row-value"><strong>${fillFee(row)}</strong><small>已发生手续费</small></div>
      <div class="trade-row-value"><strong>${clock(row.time ?? row.at)}</strong><small>成交时间 · 北京时间</small></div>
    </li>`;
  }).join("")}</ul>` : empty(failed.length ? "本页成交待核对" : "本页计划尚无成交");
  return source + panel("成交明细",`<p class="trade-note trade-source">按计划分页 · 第 ${offset + 1}–${offset + count} / ${total} 个计划</p>
    ${warning}${entries}${pager}`);
}

function accountRows(rows) {
  const priority = {HIGH_RISK:0,UNKNOWN:1,ATTENTION:2,NORMAL:3};
  return [...list(rows)].sort((a,b) => (priority[a.status] ?? 1) - (priority[b.status] ?? 1)).map(row => {
    const [tone,label] = accountStatus[row.status] ?? accountStatus.UNKNOWN;
    const api = row.api_status ?? row.connection_status ?? (row.status === "NORMAL" ? "模拟连接正常" : null);
    const source = row.source === "SIMULATION" ? "本机模拟" : text(row.source);
    const observed = row.observed_at == null ? "观测时间待核对" : clock(row.observed_at) + " 北京时间";
    return fold("account-" + row.id,row.name ?? nameOf(row.venue),`
      ${facts([
        ["账户模式",text(({CROSS:"全仓",UNIFIED:"统一保证金"})[row.mode] ?? row.mode)],
        ["总权益",money(row.equity_usdt)],["可用保证金",money(row.available_margin_usdt)],
        ["已冻结 / 在途",money(row.frozen_usdt)],["当前敞口",money(row.gross_usdt)],
        ["保证金风险率",knownNumber(row.margin_risk_rate) ? fmt(Number(row.margin_risk_rate) * 100,"%",4) : "待核对"],
        ["连接状态",text(api)],
      ])}
      ${accountActivity(row.id,"仓位",row.status === "UNKNOWN" ? null : row.positions)}
      ${accountActivity(row.id,"挂单",row.status === "UNKNOWN" ? null : row.orders)}
      ${tone !== "HEALTHY" ? `<div class="trade-health-actions">${link("查看交易计划",home,"text-link")}</div>` : ""}`,
      badge(tone,label) + `<small class="trade-health-meta">${source} · ${observed}</small>`);
  }).join("");
}

function accountActivity(accountId, title, rows) {
  if (!Array.isArray(rows)) return `<p class="trade-note">${esc(title)} · 待核对</p>`;
  if (!rows.length) return `<p class="trade-note">暂无${esc(title)}</p>`;
  const count = rows.length;
  return fold("activity-" + accountId + "-" + title,"查看" + title + "（" + count + "）",
    table(title,["标的","方向 / 数量","状态"],rows.map(row => [text(row.symbol ?? row.instrument),
      `${esc(row.side ? sideName(row.product,row.side) : row.product ? productName(row.product) : "方向待核对")}
        ${money(row.quantity ?? row.position ?? row.qty,"")}`,
      text(row.status ?? row.state ?? (row.limit_price ? "挂单中" : "已观测"))])));
}

function capabilityRows(rows) {
  return table("交易所能力",["交易所","现货","永续","本机受控执行","真实执行验收"],list(rows).map(row => {
    const state = capabilityStatus[row.execution_status] ?? capabilityStatus.PENDING;
    const market = key => {
      const value = Array.isArray(row.markets) ? row.markets.find(item => item?.product === key || item?.kind === key)
        : row.markets?.[key];
      return typeof value === "string" ? text(value)
        : text(value?.account_mode ?? value?.label ?? value?.status ?? value?.reason)
          + (value?.public_depth === "SUPPORTED" ? "<small>已接入公开深度读取</small>" : "");
    };
    const controlled = capabilityStatus[row.controlled_execution_status] ?? capabilityStatus.PENDING;
    return [text(row.label ?? nameOf(row.venue)),market("SPOT"),market("PERP"),badge(...controlled),
      badge(...state) + (row.reason ? `<small>${text(row.reason)}</small>` : "")];
  }));
}

function accountCenterRows(accountCenter) {
  const rows = Array.isArray(accountCenter) ? accountCenter : accountCenter?.accounts;
  if (!Array.isArray(rows)) return empty("账户中心状态待核对","可刷新健康状态，重新读取本机缓存。");
  if (!rows.length) return empty("暂无账户中心记录","可从账户管理连接只读账户。");
  const connection = {CONNECTED:["HEALTHY","已连接"], VERIFIED:["HEALTHY","已验证"],
    UNVERIFIED:["UNKNOWN","待验证"], DISABLED:["DISABLED","已停用"], ERROR:["WARNING","连接异常"]};
  const assets = {STALE:["STALE","数据过期"], CURRENT:["FRESH","已读取"],
    NOT_QUERIED:["UNKNOWN","尚未查询"], PARTIAL:["PARTIAL","部分数据"], ERROR:["WARNING","查询失败"]};
  const details = row => "#account-detail/" + urlId(row.id);
  return table("账户中心只读缓存",["账户","连接 / 数据状态","上次查询（北京时间）","操作"],rows.map(row => {
    const source = {FIXTURE:"模拟只读缓存",PRIVATE_READONLY:"私有只读缓存"}[row.source] ?? "只读来源待核对";
    const connected = row.connection_status === "CONNECTED" || row.connection_status === "VERIFIED";
    return [
      text(row.name ?? nameOf(row.venue)) + `<small>${source} · ${esc(nameOf(row.venue))}</small>`,
      `<div class="trade-row-status">${badge(...(connection[row.connection_status] ?? ["UNKNOWN","连接待核对"]))}
        ${badge(...(assets[row.asset_status] ?? ["UNKNOWN","数据待核对"]))}</div>`,
      clock(row.last_success_at),
      connected ? link("查看资产",details(row) + "/overview","text-link")
        : link("检查凭据",details(row) + "/credential","text-link"),
    ];
  }));
}

function accountsView(state) {
  const execution = accountRows(state.accounts) || (Array.isArray(state.accounts)
    ? empty("暂无执行账户观测") : empty("执行账户状态待核对"));
  return panel("执行账户",`<p class="trade-note trade-source">交易后台更新 · 保证金按交易所与账户分别核验</p>${execution}`)
    + panel("账户中心 · 只读缓存",accountCenterRows(state.account_center),
      {action:link("打开资产查询","#account-center","text-link")})
    + fold("capabilities","五家交易所适配状态",capabilityRows(state.venues));
}

function terminalTitle(tab, workbench) {
  return workbench ? ({accounts:"账户健康",positions:"持仓",history:"成交记录"})[tab] ?? "交易计划" : "交易终端";
}

export function terminalView(state, tab = "", manage = false, {workbench = false, history = null, holdingDetails = new Map()} = {}) {
  const selected = tabs.some(([key]) => key === tab) ? tab : "";
  const primary = selected === "history" ? actionButton("刷新成交记录","refresh")
    : workbench && selected === "accounts" ? actionButton("刷新健康状态","refresh")
    : selected === "positions" && workbench ? actionButton("刷新持仓","refresh")
    : manage && (selected === "" || !workbench && selected === "positions")
      ? link("新建开仓计划",home + "/new","button button-primary") : "";
  return heading(terminalTitle(selected,workbench),"",primary) + modeLine(state) + (workbench ? "" : navigation(selected))
    + (selected === "accounts" ? accountsView(state)
      : selected === "history" ? historyView(state,history)
      : selected === "positions" ? observedState(state,"本机模拟持仓") + positionList(state,manage,holdingDetails)
      : observedState(state,"本机模拟计划") + planList(state,manage));
}

const field = (name, label, value = "", {type = "text", required = false, attrs = "", hint = ""} = {}) =>
  `<label>${esc(label)}<input type="${type}" name="${name}" value="${esc(value)}"${required ? " required" : ""} ${attrs}>
  ${hint ? `<small>${esc(hint)}</small>` : ""}</label>`;
const option = ([value,label], selected) => `<option value="${esc(value)}"${value === selected ? " selected" : ""}>${esc(label)}</option>`;
const options = (values, selected) => values.map(item => option(item,selected)).join("");
const decimalField = (name,label,value,required = true,hint = "") => field(name,label,value,
  {required,hint,attrs:'inputmode="decimal" maxlength="32"'});
const accountsFor = (accounts, venue) => list(accounts).filter(row =>
  row.venue === venue && row.source === "SIMULATION" && row.id === "sim-" + venue);
const defaultAccount = (accounts, venue) => {
  const eligible = accountsFor(accounts,venue);
  return eligible.length === 1 ? eligible[0].id : "";
};
const accountOptions = (accounts, venue, account) => options([["","选择账户"],
  ...accountsFor(accounts,venue).map(row => [row.id,row.name ?? row.id])],account);

function legFields(key, leg, accounts) {
  const product = leg?.product ?? (key === "A" ? "SPOT" : "PERP");
  const side = leg?.side ?? (key === "A" ? "BUY" : "SELL");
  return `<fieldset><legend>${key} 腿</legend>
    <label>交易所<select name="venue_${key}" data-trade-venue="${key}" required>
      ${options([["","选择交易所"],...Object.entries(venues)],leg?.venue ?? "")}</select></label>
    <label>账户<select name="account_${key}" required>${accountOptions(accounts,leg?.venue,leg?.account ?? "")}</select></label>
    <div class="trade-field-grid">
      <label>市场类型<select name="product_${key}" data-trade-product="${key}" required>
        ${options([["SPOT","现货"],["PERP","永续"]],product)}</select></label>
      <label>方向<select name="side_${key}" required>${options([["BUY","买入"],["SELL","卖出"]],side)}</select></label>
    </div>
    <p class="trade-note" data-trade-inventory-note="${key}"${product === "SPOT" ? "" : " hidden"}>现货卖出需要已核验的自有库存。</p>
    ${field("symbol_" + key,"市场",leg?.symbol,{required:true,attrs:'maxlength="48" spellcheck="false" placeholder="BTC/USDT"'})}
  </fieldset>`;
}

// Keep input decimals exact across the display conversion between a raw rate and percent.
function shiftDecimal(value, shift, allowExponent = false) {
  const match = /^([+-]?)(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/.exec(String(value).trim());
  const exponent = Number(match?.[4] ?? 0);
  if (!match || !(match[2] || match[3]) || (match[4] && !allowExponent) || Math.abs(exponent) > 100) {
    throw new Error("请输入普通十进制数字。");
  }
  const fraction = match[3] ?? "";
  const digits = match[2] + fraction;
  const index = match[2].length + shift + exponent;
  const integer = index <= 0 ? "0" : digits.slice(0,index) + "0".repeat(Math.max(0,index - digits.length));
  const decimal = ((index < 0 ? "0".repeat(-index) : "") + digits.slice(Math.max(0,index))).replace(/0+$/,"");
  const whole = integer.replace(/^0+(?=\d)/,"") || "0";
  return (match[1] === "-" && (whole !== "0" || decimal) ? "-" : "") + whole + (decimal ? "." + decimal : "");
}

function localDate(value) {
  if (!knownNumber(value)) return "";
  const date = new Date((Number(value) + 28800) * 1000);
  return Number.isFinite(date.valueOf()) ? date.toISOString().slice(0,19) : "";
}

function fundingFields(spec) {
  return fold("funding-rules","可选资金费率条件",`
    <p class="trade-note">各永续腿单独比较交易所原始预计单期费率。留空关闭该腿条件。</p>
    <div class="trade-field-grid">${legs.map(key => `<div data-trade-funding-field="${key}"${
      (spec.legs?.[key]?.product ?? (key === "A" ? "SPOT" : "PERP")) === "SPOT" ? " hidden" : ""}>
      ${decimalField("funding_" + key,key + " 腿最低单期费率（%）",
        knownNumber(spec.funding_min?.[key]) ? shiftDecimal(spec.funding_min[key],2,true) : "",false,"例如 0.01 表示 0.01%。可填负数。")}
    </div>`).join("")}</div>`);
}

function termsFields(spec, phase) {
  const closing = phase === "CLOSE";
  const rules = spec[closing ? "closing" : "opening"] ?? {};
  return `<fieldset><legend>${phaseName(phase)}条件</legend>
    <div class="trade-field-grid">
      ${closing ? decimalField("quantity","本次计划数量",spec.quantity ?? "",true,"请填写本次计划的总平仓量。")
        : decimalField("target_usdt","两腿合计名义金额（USDT）",spec.target_usdt ?? "",true,"两腿累计成交额共用这个上限。")}
      ${decimalField("tranche_usdt","每笔子单上限（USDT）",spec.tranche_usdt ?? "200")}
      ${decimalField("edge_bp","触发门槛（BP）",rules.edge_bp ?? "")}
      ${decimalField("floor_bp","配平底线（BP）",rules.floor_bp ?? "")}
    </div>
    <p class="trade-note">毛价差为有符号 BP。正值表示当前方向的买卖优势，负值表示允许的价差成本。手续费单列。</p>
    ${closing ? "" : field("expires_at","有效期截止（北京时间）",localDate(spec.expires_at),{type:"datetime-local",attrs:'step="1"',hint:"留空时持续等待。"})}
  </fieldset>`;
}

function legCard(key, leg, accounts, {reverseSide = false, reduceOnly = false} = {}) {
  const account = list(accounts).find(row => row.id === leg?.account);
  const name = account?.name ?? leg?.account ?? "尚未选择账户";
  return `<section class="trade-leg"><h3>${key} 腿</h3><strong>${esc(legText(leg,{reverseSide,reduceOnly}))}</strong>
    <small>${text(name)}${reduceOnly && leg?.product === "PERP" ? " · 只减仓" : ""}</small></section>`;
}

function ticketActions(phase) {
  return `<p class="trade-quick-quote" data-trade-quick-quote aria-live="polite"></p><div class="actions trade-ticket-actions">
    <button type="submit" class="button button-primary" name="operation" value="confirm">确认模拟${phaseName(phase)}</button>
    <button type="submit" class="button" name="operation" value="draft">保存草案</button></div>`;
}

function executionFields(spec, phase) {
  const rules = spec[phase === "CLOSE" ? "closing" : "opening"] ?? {};
  return decimalField("tranche_usdt","每笔子单上限（USDT）",spec.tranche_usdt ?? "200")
    + decimalField("floor_bp","配平底线（BP）",rules.floor_bp ?? "-350");
}

function advancedTerms(spec) {
  return fold("execution-settings","执行设置",`<div class="trade-field-grid">${executionFields(spec,"OPEN")}</div>
    ${field("expires_at","有效期截止（北京时间）",localDate(spec.expires_at),
      {type:"datetime-local",attrs:'step="1"',hint:"留空时持续等待。"})}
    <p class="trade-note">首腿成交后，配平底线限制补腿价格。</p>`);
}

function quoteMeets(current, edge) {
  return knownNumber(current) && knownNumber(edge) ? Number(current) >= Number(edge) : null;
}

function quoteFacts(quote, unit) {
  return quote ? facts([["本组测算量",money(quote.quantity,unit)],
    ...(knownNumber(quote.top_bp) ? [["买一／卖一参考",signed(quote.top_bp,"BP",4)],
      ["深度价格影响",money(quote.depth_impact_usdt)]] : []),
    ["预计手续费",money(quote.estimated_fees_usdt)],
    ["预计净执行成本",signed(quote.net_execution_cost_usdt,"USDT",6,{cost:true})]]) : "";
}

const quoteSource = source => source === "PUBLIC_BOOK_PAPER" ? "公开盘口测算 · 本机模拟成交"
  : source === "OFFLINE_DEMO" ? "离线演示盘口 · 本机模拟成交" : "模拟执行盘口";
const publicAssumptions = source => source === "PUBLIC_BOOK_PAPER"
  ? '<p class="trade-note">按可见深度与限价模拟，模拟费率为吃单 5 BP、挂单 2 BP。未计交易所排队、延迟和两腿间盘口变动。</p>' : "";

function quotePanel(phase, snapshot, rules = {}, unit = "", placeholder = "报价待核对") {
  const quote = snapshot?.quote;
  const current = quote?.bp;
  const meets = quoteMeets(current,rules?.edge_bp);
  const waiting = phase === "CLOSE" ? closeWaitingReason(snapshot?.close_constraints) : "";
  const decision = meets === null ? "" : meets ? "毛 BP 已达到触发门槛" : "低于触发门槛 · 确认后等待";
  return `<section class="trade-quote-card" aria-label="${phaseName(phase)}盘口">
    <div class="trade-quote-head"><div><h2>${phase === "CLOSE" ? "反向平仓盘口" : "开仓盘口"}</h2>
      <p class="trade-note">${quoteSource(snapshot?.price_source)}${snapshot?.observed_at ? " · " + clock(snapshot.observed_at) + " 北京时间" : ""}</p></div>
      <strong class="trade-quote-number">${signed(current,"BP",3)}</strong></div>
    ${waiting ? "" : decision ? `<p class="trade-quote-decision" data-met="${meets === true}">${esc(decision)}</p>` :
      `<p class="trade-quote-decision">${esc(snapshot?.reason ?? (knownNumber(current) ? "平仓门槛由新计划设置" : placeholder))}</p>`}
    ${phase === "CLOSE" && !knownNumber(current) ? "" : bpScale(current,rules?.edge_bp,rules?.floor_bp)}
    ${quoteFacts(quote,unit)}
    ${publicAssumptions(snapshot?.price_source)}
  </section>`;
}

export function openForm(state, spec = {}, source = null, returnPath = home, monitor = false) {
  const hasPrefill = Boolean(spec.legs);
  const initial = {...spec,name:hasPrefill ? namedPair(spec) : spec.name,opening:spec.opening ?? {edge_bp:"0",floor_bp:"-350"},
    target_usdt:spec.target_usdt ?? (hasPrefill ? "100" : "")};
  if (hasPrefill) initial.legs = Object.fromEntries(legs.map(key => {
    const leg = spec.legs[key];
    return [key,{...leg,account:leg.account || defaultAccount(state.accounts,leg.venue)}];
  }));
  const legInputs = `<div class="trade-legs trade-leg-inputs">${legs.map(key => legFields(key,initial.legs?.[key],state.accounts)).join("")}</div>`;
  const planName = field("name","计划名称",initial.name ?? "",{required:true,attrs:'maxlength="60" placeholder="例如 资金费套利"'});
  return back(returnPath,returnLabel(returnPath)) + heading("模拟开仓") + modeLine(state)
    + `<form class="trade-form trade-ticket-form" data-trade-form="open">
      ${hasPrefill ? `<div class="trade-legs trade-pair-summary" data-trade-leg-summary>
        ${legs.map(key => legCard(key,initial.legs[key],state.accounts)).join("")}</div>` : legInputs}
      <div class="trade-ticket-layout"${monitor ? " data-monitor-entry" : ""}>
        <section class="trade-ticket"><h2>开仓条件</h2><div class="trade-field-grid">
          <div class="trade-ticket-name">${planName}</div>
          ${decimalField("target_usdt","两腿合计金额（USDT）",initial.target_usdt,true,"两腿累计成交额上限")}
          <div>${decimalField("edge_bp","触发门槛（BP）",initial.opening.edge_bp)}
            ${monitor ? `<div class="trade-monitor-current" data-trade-monitor-current><span>正在读取监控采样…</span></div>
              <small class="trade-note">执行触发按模拟执行盘口判定</small>` : ""}</div>
        </div>${ticketActions("OPEN")}</section>
        <div data-trade-decision>${quotePanel("OPEN",null,initial.opening,"",hasPrefill ? "正在计算模拟盘口…" : "选择市场和金额后计算。")}</div>
        ${monitor ? `<section class="trade-ticket trade-monitor-reference" aria-label="监控门槛参考">
          <header><h3>监控参考</h3><button type="button" data-trade-action="monitor-reference">刷新参考</button></header>
          <div data-trade-monitor-values></div></section>` : ""}
      </div>
      ${hasPrefill ? fold("leg-inputs","编辑两腿",legInputs) : ""}
      ${advancedTerms(initial)}${fundingFields(initial)}
    </form>${!monitor && source?.funding ? fold("entry-funding","查看来源机会的逐腿资金费",fundingView(initial,source)) : ""}`;
}

function positionEstimate(position, accounting) {
  const currency = accounting?.display_currency ?? "USDT";
  const quantity = legs.map(key => position?.position_base?.[key] ?? accounting?.per_leg?.[key]?.position_base);
  const marks = legs.map(key => accounting?.per_leg?.[key]?.exit_average);
  const entries = legs.map(key => accounting?.per_leg?.[key]?.open_average);
  const usable = prices => quantity.every((value,i) => knownNumber(value)
    && (Number(value) === 0 || knownNumber(prices[i]) && Number(prices[i]) > 0));
  if (accounting?.position_reconciled !== true || !usable(marks) && !usable(entries)) return {currency};
  const marked = usable(marks);
  const prices = marked ? marks : entries;
  return {currency, amount:quantity.reduce((sum,value,i) => Number(value) === 0 ? sum : sum + Math.abs(Number(value)) * Number(prices[i]),0),
    perUnit:prices.every(value => knownNumber(value) && Number(value) > 0) ? prices.reduce((sum,value) => sum + Number(value),0) : null,
    source:marked ? "按模拟平仓均价估算" : "按模拟开仓成交均价折算", at:marked ? accounting.valuation_at : null};
}

function estimatedMoney(amount, currency) {
  if (!knownNumber(amount)) return "待核对";
  return (Number(amount) === 0 ? "" : "≈ ") + fmt(amount,currency,Number(amount) < .01 ? 8 : 2);
}

function fullCloseGap(custody) {
  if (Number(custody?.full_close_missing) > 0) {
    return `<p class="trade-spot-close-gap" data-spot-full-close-gap>全平还差 <strong>${spotAmount(custody.full_close_missing,custody.asset)}</strong> 所内现货</p>`;
  }
  return "";
}

function positionOverview(position, estimate, unit) {
  const available = closeLimit(position);
  const custody = position.spot_custody;
  const restricted = knownNumber(available) && Number(available) < Number(position.quantity);
  return `<div class="trade-position-overview" aria-label="当前双腿持仓">
    <div><span>当前配对量（每腿）</span><strong>${spotAmount(position.quantity,unit)}</strong>
      ${restricted ? `<small>当前可平 ${spotAmount(available,unit)} / 腿</small>` : ""}</div>
    <div><span>当前持仓金额（两腿合计）</span>
      <strong data-position-amount>${estimatedMoney(estimate.amount,estimate.currency)}</strong>
      <small>${estimate.source ? esc(estimate.source) + (estimate.at ? " · " + clock(estimate.at) + " 北京时间" : "") : "估值待核对"}</small></div>
  </div>${fullCloseGap(custody)}`;
}

function closeFunding(state, detail, trend) {
  const {position,accounting,public_funding:reference} = detail;
  const {label,points} = holdingRateSource(state,detail);
  const currency = accounting?.display_currency;
  const received = bookedFundingAmount(accounting?.actual_funding_received,accounting?.known_booked_subtotals?.funding_received);
  const columns = legs.map(key => {
    const leg = position.legs?.[key];
    const booked = accounting?.actual_funding_by_leg?.[key]?.received;
    return {
      title:key + " 腿 · " + nameOf(leg?.venue),
      ...holdingFunding(leg,points?.[key]),
      received:knownNumber(booked) ? ledgerMoney(booked,currency) : leg?.product === "SPOT" ? ledgerMoney(0,currency ?? "USDT") : "待核对",
    };
  });
  return `<section class="trade-close-funding" aria-labelledby="trade-close-funding-title">
    <header><h2 id="trade-close-funding-title">资金费</h2><div data-close-funding-total>
      <span>${received.partial ? "已收资金费（已入账部分）" : "已收资金费合计"}</span>
      <strong>${ledgerMoney(received.value,currency)}</strong>
    </div></header>
    <div class="trade-holding-source">${label} · 已收金额来自模拟账本</div>
    ${table("逐腿资金费",["项目",...columns.map(row => row.title)],[
      ["单期费率",...columns.map(row => row.rate)],
      ["已收资金费",...columns.map(row => row.received)],
      ["下次结算（北京时间）",...columns.map(row => row.next)],
    ])}
    <div class="trade-close-funding-history" data-trade-funding-result aria-live="polite">
      ${fundingTrendResult(reference ? trend : {series:[]},reference?.source)}
    </div>
  </section>`;
}

export function closeForm(state, detail, returnPath = positionPath(detail.position.id), fundingTrend = null) {
  const {position,accounting} = detail;
  const unit = position.legs?.A?.symbol?.split("/")[0] ?? "";
  const initial = {closing:{edge_bp:"0",floor_bp:"-350"}};
  const step = position.quantity_step ?? "0.00001";
  const estimate = positionEstimate(position,accounting);
  const available = closeLimit(position);
  const ratioMaxLabel = Number(available) < Number(position.quantity) ? "当前可平量" : "全部配对量";
  return back(returnPath,returnLabel(returnPath)) + heading("模拟平仓",holdingName(position)) + modeLine(state)
    + `<div class="trade-legs trade-pair-summary">${legs.map(key => legCard(key,position.legs?.[key],state.accounts,{reverseSide:true,reduceOnly:true})).join("")}</div>
      <form class="trade-form trade-ticket-form" data-trade-form="close" data-available="${esc(available)}" data-paired="${esc(position.quantity)}"
        data-step="${esc(step)}" data-unit="${esc(unit)}" data-unit-estimate="${esc(estimate.perUnit ?? "")}"
        data-estimate-currency="${esc(estimate.currency)}">
      <div class="trade-ticket-layout">
        <section class="trade-ticket">
          ${positionOverview(position,estimate,unit)}
          <div class="trade-close-slider">
            <div class="trade-close-range-heading"><label for="trade-close-percent">平仓比例</label>
              <output data-close-percent for="trade-close-percent trade-close-quantity">0%</output></div>
            <input type="range" name="close_percent" id="trade-close-percent" min="0" max="100" step="0.01" value="0"
              aria-describedby="trade-close-quantity-note" aria-valuetext="0%">
            <div class="trade-close-range-ends"><span>0%</span><span>100% · ${ratioMaxLabel}</span></div>
          </div>
          <div class="trade-field-grid">
            ${field("quantity","本次平仓数量（每腿 " + unit + "）","0",{required:true,
              attrs:'id="trade-close-quantity" inputmode="decimal" maxlength="32" aria-describedby="trade-close-quantity-note trade-close-quantity-error"'})}
            ${decimalField("edge_bp","触发门槛（BP）",initial.closing.edge_bp)}
            ${executionFields(initial,"CLOSE")}
          </div>
          <p class="trade-field-error" id="trade-close-quantity-error" data-trade-quantity-error role="status"></p>
          <div class="trade-close-context"><small id="trade-close-quantity-note">拖动时按步长 ${text(step)} ${esc(unit)} 向下取整</small>
            <small>本次金额（估算） <strong data-close-amount>—</strong></small>
            <small class="trade-close-remainder">本次完成后预计剩余配对量（每腿） <strong data-close-remainder>${spotAmount(position.quantity,unit)}</strong></small>
            <small data-close-left-warning role="status" hidden></small></div>
          ${ticketActions("CLOSE")}
        </section>
        <div class="trade-close-market">
          <div data-trade-decision>${quotePanel("CLOSE",null,initial.closing,unit,"选择本次平仓数量后计算。")}</div>
          <div data-close-constraints-result hidden></div>
          ${closeFunding(state,detail,fundingTrend)}
        </div>
      </div></form>`;
}

function quantityGrid(available, step, value = "0") {
  const numbers = [available,step,value].map(item => shiftDecimal(item,0,true));
  const digits = Math.max(...numbers.map(item => item.split(".")[1]?.length ?? 0));
  const [maximum,increment,selected] = numbers.map(item => BigInt(shiftDecimal(item,digits)));
  if (maximum < 0n || increment <= 0n) throw new Error("当前可平数量或步长待核对。");
  const limit = maximum / increment * increment;
  return {limit,increment,selected,format:value => shiftDecimal(value.toString(),-digits)};
}

function closeLimit(position) {
  const available = position?.close_available_quantity ?? position?.quantity;
  if (!knownNumber(available)) return null;
  try {
    const grid = quantityGrid(available,position.quantity_step ?? "0.00001");
    return grid.format(grid.limit);
  } catch {
    return null;
  }
}

function closePercent(grid) {
  if (grid.selected === 0n || grid.limit === 0n) return "0";
  if (grid.selected === grid.limit) return "100";
  const hundredths = (grid.selected * 10000n + grid.limit / 2n) / grid.limit;
  return shiftDecimal((hundredths < 10000n ? hundredths : 9999n).toString(),-2);
}

function syncCloseSelection(form, fromSlider) {
  const input = form.elements.namedItem("quantity");
  const range = form.elements.namedItem("close_percent");
  let grid;
  try {
    if (fromSlider) {
      const whole = quantityGrid(form.dataset.available,form.dataset.step);
      const ratio = BigInt(shiftDecimal(range.value,2));
      input.value = whole.format(whole.limit * ratio / (10000n * whole.increment) * whole.increment);
    }
    grid = quantityGrid(form.dataset.available,form.dataset.step,shiftDecimal(input.value.trim() || "0",0));
  } catch {
    grid = null;
  }
  const valid = grid && grid.selected >= 0n && grid.selected <= grid.limit && grid.selected % grid.increment === 0n;
  const percent = valid ? closePercent(grid) : null;
  if (!fromSlider) range.value = percent ?? "0";
  range.style.setProperty("--close-fill",range.value + "%");
  range.setAttribute("aria-valuetext",valid ? percent + "% · " + grid.format(grid.selected) + " " + form.dataset.unit : "数量待核对");
  form.querySelector("[data-close-percent]").textContent = percent === null ? "—"
    : percent === "0" && grid.selected > 0n ? "<0.01%" : percent + "%";
  const notional = valid && grid.selected > 0n && knownNumber(form.dataset.unitEstimate)
    ? Number(input.value) * Number(form.dataset.unitEstimate) : null;
  form.querySelector("[data-close-amount]").innerHTML = valid && grid.selected > 0n
    ? estimatedMoney(notional,form.dataset.estimateCurrency) : "—";
  form.querySelector("[data-close-remainder]").innerHTML = spotAmount(
    valid ? sumLedgerAmounts([form.dataset.paired,"-" + grid.format(grid.selected)]) : null,form.dataset.unit);
}


function termsPayload(form, phase, spec = null) {
  const data = new FormData(form);
  const read = key => String(data.get(key) ?? "").trim();
  const decimal = (key, label, positive = false) => {
    const value = shiftDecimal(read(key),0);
    if (!knownNumber(value)) throw new Error(label + "超出支持范围。");
    if (positive && Number(value) <= 0) throw new Error(label + "须大于零。");
    return value;
  };
  const closing = phase === "CLOSE";
  const terms = {
    tranche_usdt:decimal("tranche_usdt","子单上限",true),
    [closing ? "closing" : "opening"]:{edge_bp:decimal("edge_bp","触发门槛"),floor_bp:decimal("floor_bp","配平底线")},
  };
  if (closing) {
    try {
      const quantity = decimal("quantity","平仓数量",true);
      if (form.dataset.tradeForm === "close") {
        const grid = quantityGrid(form.dataset.available,form.dataset.step,quantity);
        if (grid.selected > grid.limit || grid.selected % grid.increment !== 0n) {
          throw new Error("平仓数量须小于等于当前可平量，并符合共同数量步长。");
        }
      }
      return {...terms,quantity};
    } catch (error) {
      if (form.dataset.tradeForm === "close") error.field = "quantity";
      throw error;
    }
  }
  const expires = read("expires_at");
  const epoch = expires ? Date.parse(expires + "+08:00") / 1000 : null;
  if (expires && (!Number.isFinite(epoch) || epoch * 1000 <= Date.now())) throw new Error("请选择未来的有效期截止时间。");
  const opening = spec ? {} : {name:read("name"),legs:{}};
  if (!spec) for (const key of legs) opening.legs[key] = {
    venue:read("venue_" + key),account:read("account_" + key),product:read("product_" + key),
    symbol:read("symbol_" + key).toUpperCase(),side:read("side_" + key),
  };
  const planLegs = spec?.legs ?? opening.legs;
  if (!spec && (!opening.name || planLegs.A.venue === planLegs.B.venue
    || planLegs.A.side === planLegs.B.side || !legs.some(key => planLegs[key].product === "PERP"))) {
    throw new Error("请输入计划名称，选择不同交易所的反向双腿。至少一腿为永续。");
  }
  const funding_min = {};
  for (const key of legs) if (planLegs[key]?.product === "PERP" && read("funding_" + key)) {
    funding_min[key] = shiftDecimal(read("funding_" + key),-2);
  }
  return {...opening,...terms,target_usdt:decimal("target_usdt","两腿合计名义金额",true),expires_at:epoch,funding_min};
}

function countdown(nextAt, stale) {
  if (stale || !knownNumber(nextAt)) return "";
  const seconds = Math.ceil(Number(nextAt) - Date.now() / 1000);
  if (seconds <= 0) return "结算时间待更新";
  if (seconds < 60) return "不足 1 分钟";
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  return (hours ? hours + " 小时 " : "") + (minutes % 60) + " 分钟后";
}

function fundingFlow(point, side, enabled = true) {
  if (!enabled) return "";
  if (!knownNumber(point?.rate) || point.stale || (side !== "BUY" && side !== "SELL")) return "收付待核对";
  const rate = Number(point.rate);
  return rate === 0 ? "预计收付为零" : (rate > 0) === (side === "BUY") ? "预计支付" : "预计收取";
}

const fundingTone = flow => flow === "预计收取" ? "positive" : flow === "预计支付" ? "negative" : "neutral";

function fundingView(plan, market, showFlow = true) {
  const perpLegs = legs.filter(key => plan.legs?.[key]?.product === "PERP");
  if (!perpLegs.length) return "";
  const points = market?.funding ?? {};
  const periods = new Set(perpLegs.map(key => points[key]?.interval_hours).filter(knownNumber).map(Number));
  const pointRows = legs.filter(key => plan.legs?.[key]).map(key => {
    const leg = plan.legs[key];
    const title = text(key + " 腿 · " + nameOf(leg.venue));
    if (leg.product === "SPOT") return `<div class="trade-funding-point"><h3>${title}</h3>
      ${facts([["原始预计费率",spotFundingLabel]])}</div>`;
    const point = points[key] ?? {};
    const hasRate = knownNumber(point.rate);
    const rawRate = hasRate ? Number(point.rate) : null;
    const flow = fundingFlow(point,leg.side,showFlow);
    const next = countdown(point.next_at,point.stale);
    const flowTone = fundingTone(flow);
    return `<div class="trade-funding-point"><h3>${title}</h3>
      ${facts([
        ["原始预计费率",(hasRate ? signed(rawRate * 100,"%",6) : "待核对") + (flow ? `<small class="value-tone" data-tone="${flowTone}">${esc(flow)}</small>` : "")],
        ["结算周期",money(point.interval_hours,"小时")],
        ["下次结算（北京时间）",clock(point.next_at) + (next ? `<small class="trade-countdown">${esc(next)}</small>` : "")],
        ["质量 / 观测时间",(point.stale ? badge("STALE") : point.observed_at ? badge("INFO","预计值") : badge("UNKNOWN","未知"))
          + `<small>${clock(point.observed_at)}</small>`],
      ])}</div>`;
  });
  const source = market?.source === "PUBLIC" || market?.source === "PUBLIC_READONLY"
    ? "公开行情快照" : market?.source === "SIMULATION" || market?.source === "FIXTURE" ? "本机模拟" : "来源待核对";
  return panel("单期资金费率",`<p class="trade-note">${esc(source)} · 正费率由多头付给空头，负费率由空头付给多头。</p>
    ${periods.size > 1 ? '<p class="trade-caution">两腿结算周期不同，各自按单期查看。</p>' : ""}
    <div class="trade-funding-list">${pointRows.join("")}</div>`,
    {className:"trade-funding"});
}

function simulationSnapshot(phase, market) {
  const closing = phase === "CLOSE";
  const bp = closing ? market?.close_bp : market?.open_bp;
  const quote = market?.source === "SIMULATION" && knownNumber(bp) ? {
    bp,quantity:closing ? market.close_quantity : market.quantity,
    top_bp:closing ? market.close_top_bp : market.top_bp,
    depth_impact_usdt:closing ? market.close_depth_impact_usdt : market.depth_impact_usdt,
    estimated_fees_usdt:closing ? market.close_estimated_fees_usdt : market.estimated_fees_usdt,
    net_execution_cost_usdt:closing ? market.close_net_execution_cost_usdt : market.net_execution_cost_usdt,
  } : null;
  return {quote,observed_at:market?.observed_at};
}

function planQuote(plan, market, depth, publicAvailable, unit, held) {
  const phase = held ? "CLOSE" : plan.phase;
  const {quote,observed_at:at} = simulationSnapshot(phase,market);
  const rules = plan[phase === "CLOSE" ? "closing" : "opening"];
  const heading = held ? "反向平仓参考" : phaseName(phase) + "条件";
  return `<section class="trade-quote-card trade-plan-quote" aria-label="${heading}">
    <div class="trade-quote-head"><div><h2>${heading}</h2>
      <p class="trade-note">${quoteSource(market?.price_source)}${at ? " · " + clock(market.book_at ?? at) + " 北京时间" : ""}</p></div></div>
    ${market?.reason ? `<p class="trade-caution">${text(market.reason)}</p>` : ""}
    ${held ? `<p class="trade-quote-number">${signed(quote?.bp,"BP",4)}</p>`
      : planTriggerChart(quote?.bp,rules?.edge_bp)}
    ${held ? "" : `<div class="trade-hedge-floor" data-trade-hedge-floor>
      <span>配平底线</span><strong>${signed(rules?.floor_bp,"BP",4)}</strong><small>限制补腿价格</small>
    </div>`}
    ${quoteFacts(quote,unit)}
    ${publicAssumptions(market?.price_source)}
    ${publicAvailable ? planPublicDepth(depth,unit) : ""}
  </section>`;
}

function positionProgress(progress, unit, remaining = null) {
  if (!progress && remaining == null) return "";
  progress ??= {remaining};
  const maximum = knownNumber(progress.opened) ? Number(progress.opened) : 0;
  const closed = knownNumber(progress.closed) ? Number(progress.closed) : null;
  return `<section class="trade-progress" aria-label="双腿持仓数量">${facts([
    ["已配平开仓",money(progress.opened,unit)],["已配平平仓",money(progress.closed,unit)],
    ["剩余配对仓位",money(progress.remaining,unit)],
  ])}${maximum > 0 && closed !== null ? `<progress aria-label="已平数量占已配平开仓量"
    max="${maximum}" value="${Math.min(maximum,closed)}"></progress>` : ""}</section>`;
}

function depthEvidence(data, includeAverage = false) {
  return [
    ...legs.flatMap(key => {
      const leg = data.legs?.[key];
      if (!leg) return [];
      return [
        ...(includeAverage ? [[key + " 腿均价",money(leg.average_price_usdt)]] : []),
        [key + " 腿源时间",clock(leg.source_at)],
        [key + " 腿交易所最低名义额",money(leg.min_notional,leg.min_notional_currency)],
      ];
    }),
    ...Object.entries(data.fx ?? {}).flatMap(([currency,quote]) => [
      [currency + " / USDT 换算",money(quote.rate,"")],
      ["换算来源",text(quote.source) + " · " + clock(quote.source_at ?? quote.observed_at)],
    ]),
  ];
}

function publicDepthView(data) {
  const stale = data?.status === "AVAILABLE" && Date.now() / 1000 - data.as_of > 5;
  const numbers = data?.status === "AVAILABLE" ? facts([
    ["公开" + phaseName(data.phase) + "盘口毛价差",signed(data.gross_bp,"BP",4)],["盘口测算数量",money(data.quantity,"")],
    ["观测（北京时间）",clock(data.as_of) + (stale ? " · 已过期" : "")],
    ...depthEvidence(data,true),
  ]) : data ? `<p class="trade-caution">${text(data.reason ?? "公开盘口暂不可用。")}</p>` : "";
  return fold("public-depth","公开盘口参考",`<p class="trade-note">手动读取交易所公开盘口，按当前可见深度计算一组订单的毛 BP。</p>
    ${actionButton("读取公开盘口","public-depth")}${numbers}`);
}

function planDepthResult(data, unit) {
  if (!data || data.status === "LOADING") return '<p class="trade-note">正在读取公开盘口…</p>';
  if (data.status !== "AVAILABLE") return `<p class="trade-caution">${text(data.reason ?? "公开盘口暂不可用。")}</p>`;
  const stale = !knownNumber(data.as_of) || Date.now() / 1000 - Number(data.as_of) > 5;
  const evidence = depthEvidence(data);
  return `<p class="trade-note">公开快照 · ${clock(data.as_of)} 北京时间
    ${stale ? '<strong class="trade-caution"> · 已过期</strong>' : ""}</p>
    ${table("公开盘口测算",["项目","估算值"],[
      ["本组测算量",money(data.quantity,unit)],
      [phaseName(data.phase) + "毛 BP",signed(data.gross_bp,"BP",4)],
      ...legs.map(key => [text(key + " 腿 · " + nameOf(data.legs?.[key]?.venue) + " 均价"),money(data.legs?.[key]?.average_price_usdt)]),
    ])}
    ${evidence.length ? fold("public-depth-sources","来源与规格",facts(evidence)) : ""}`;
}

function planPublicDepth(data, unit) {
  return `<details class="trade-fold trade-plan-depth" data-trade-fold="public-depth" data-trade-plan-depth>
    <summary>查公开盘口</summary><div class="trade-fold-body">
      <div data-trade-depth-result aria-live="polite">${planDepthResult(data,unit)}</div>
      <button type="button" class="button" data-trade-action="public-depth"${data?.status === "LOADING" ? " disabled" : ""}>重新读取</button>
    </div></details>`;
}

function fundingTrendResult(result, mode) {
  if (!result || result.loading) return '<p class="trade-note">正在读取资金费率采样…</p>';
  if (result.error) return `<p class="trade-caution">${esc(result.error)}</p>${actionButton("重读费率历史","funding-history")}`;
  const sampled = result.series.filter(line => line.points.some(point => knownNumber(point.value)));
  if (!sampled.length) return '<p class="trade-note">暂无可核对的历史费率采样</p>';
  const missing = result.series.filter(line => !sampled.includes(line)).map(line => line.label).join("、");
  const source = ({PUBLIC:"公开行情",FIXTURE:"离线样本"})[mode] ?? "行情采样";
  return marketHistoryChart({title:"单期费率历史",unit:"%",series:sampled,step:historyStepMs("hour"),zero:true})
    + `<p class="trade-note">${source} · 小时采样${missing ? " · " + esc(missing) + "暂无采样" : ""}</p>`;
}

function planFunding(plan, position, market, accounts, reference, trend) {
  const closing = plan.phase === "CLOSE";
  const showFlow = !closing || Number(position?.quantity) > 0;
  const columns = legs.map(key => {
    const leg = plan.legs?.[key];
    const observed = market?.funding?.[key] ?? {};
    const stale = observed.stale || knownNumber(observed.next_at) && Number(observed.next_at) <= Date.now() / 1000;
    const point = {...observed,stale};
    const flow = fundingFlow(point,(closing ? position?.legs?.[key] : leg)?.side,showFlow);
    const minRate = closing ? null : plan.funding_min?.[key];
    const meets = quoteMeets(stale ? null : point.rate,minRate);
    const hasRate = knownNumber(point.rate);
    const rate = hasRate ? (Number(point.rate) > 0 ? "+" : "") + fmt(Number(point.rate) * 100,"%",8) : "待核对";
    const gate = knownNumber(minRate) ? `<small data-trade-funding-gate>
      门槛 ≥ ${signed(Number(minRate) * 100,"%",8)} · ${meets === null ? "待核对" : meets ? "已达" : "未达"}</small>` : "";
    const eta = countdown(point.next_at,stale);
    const account = list(accounts).find(row => row.id === leg?.account);
    return {
      key,leg,account:account?.name ?? leg?.account ?? "账户待核对",
      rate:rate + (stale ? '<small class="trade-caution">采样已过期</small>' : "") + gate,
      period:fundingPeriodLabel(knownNumber(point.interval_hours) ? Number(point.interval_hours) * 3600000 : null),
      next:stale ? "待更新" : clock(point.next_at) + (eta ? `<small>${esc(eta)}</small>` : ""),
      flow:flow ? `<span class="value-tone" data-tone="${fundingTone(flow)}">${flow}</span>` : "—",
    };
  });
  const hasPerp = columns.some(row => row.leg?.product === "PERP");
  const rows = [["单期费率","rate"],["结算周期","period"],["下次结算（北京时间）","next"],["持有至结算","flow"]];
  const source = market?.price_source === "PUBLIC_BOOK_PAPER" ? "公开单期费率 · 预计收付"
    : market?.source === "SIMULATION" ? "离线演示费率" : "来源待核对";
  return `<section class="trade-plan-funding" aria-labelledby="trade-plan-funding-title">
    <header><h2 id="trade-plan-funding-title">${hasPerp ? "两腿资金费" : "交易两腿"}</h2>
      ${hasPerp ? `<span>${source}</span>` : ""}</header>
    <table class="trade-table" aria-label="两腿与单期资金费">
      <thead><tr><th scope="col">项目</th>${columns.map(row => `<th scope="col">
        <span>${row.key} 腿</span><strong>${esc(legText(row.leg,{reduceOnly:closing}))}</strong>
        <small>${esc(row.account)}${closing && row.leg?.product === "PERP" ? " · 只减仓" : ""}</small></th>`).join("")}</tr></thead>
      ${hasPerp ? `<tbody>${rows.map(([label,field]) => `<tr><th scope="row">${label}</th>${columns.map(row =>
        `<td>${row.leg?.product === "SPOT" ? field === "rate" ? spotFundingLabel : "—" : row[field]}</td>`).join("")}</tr>`).join("")}</tbody>` : ""}
    </table>
    ${hasPerp && reference ? `<details class="trade-fold trade-funding-trend" data-trade-fold="funding-history" data-trade-funding-history>
      <summary>资金费趋势</summary><div class="trade-fold-body">
        <div data-trade-funding-result aria-live="polite">${fundingTrendResult(trend,reference.source)}</div>
        ${Object.keys(reference.legs ?? {}).length ? fundingView(position ?? plan,{source:reference.source,funding:reference.legs},showFlow) : ""}
      </div></details>` : ""}
  </section>`;
}

async function planFundingHistory(plan, signal) {
  const markets = await Promise.all(legs.map(async key => {
    const leg = plan.legs[key];
    const [base,quote] = leg.symbol.split("/");
    const query = new URLSearchParams({venue:leg.venue,kind:leg.product,q:base,limit:"200"});
    const response = await request("/api/monitoring/v1/markets?" + query,signal);
    const matches = list(response.rows).filter(row => row.venue === leg.venue && row.kind === leg.product
      && row.base === base && row.quote === quote && row.mapping === "VERIFIED_MAPPING");
    return matches.length === 1 ? matches[0] : null;
  }));
  if (!markets.every(Boolean)) return {error:"无法唯一匹配两腿的历史行情"};
  const pair = markets[1].kind === "SPOT" ? [...markets].reverse() : markets;
  const query = new URLSearchParams({long:pair[0].id,short:pair[1].id,history:"hour"});
  const data = await request("/api/monitoring/v1/opportunity?" + query,signal);
  if (data.legs?.[0]?.id !== pair[0].id || data.legs?.[1]?.id !== pair[1].id) return {error:"历史行情与计划两腿不一致"};
  const records = list(data.history);
  return {series:markets.flatMap((market,i) => market.kind === "PERP" ? [{
    label:legs[i] + " 腿 · " + nameOf(market.venue),
    points:records.map(row => {
      const point = row.markets?.[market.id]?.funding;
      return {at:row.at,value:sampledFunding(point,row.at),period:point?.interval_ms,
        note:fundingPeriodLabel(point?.interval_ms) + (point?.next_at ? " · 当时预计结算 " + time(point.next_at) : "")};
    }),
  }] : [])};
}

const settlementClock = new Intl.DateTimeFormat("zh-CN", {
  timeZone:"Asia/Shanghai", year:"numeric", month:"2-digit", day:"2-digit",
  hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23",
});

function fundingSettlementDetails(bills, status, marketLegs) {
  const signedAmount = (amount, currency) =>
    ledgerMoney(valueTone(amount) === "positive" && !String(amount).startsWith("+") ? `+${amount}` : amount,currency);
  const rows = [...bills].sort((a,b) => b.time - a.time).map(row => {
    const date = new Date(row.time * 1000);
    const at = knownNumber(row.time) && Number.isFinite(date.getTime())
      ? `<time datetime="${date.toISOString()}">${text(settlementClock.format(date))}</time>` : "时间待核对";
    const leg = text(row.leg) + " 腿";
    const venue = marketLegs?.[row.leg]?.venue;
    const rate = knownNumber(row.rate_bp) ? `${text(row.rate_bp)} <span class="unit">BP</span>` : "—";
    const original = row.currency && knownNumber(row.amount_native) ? signedAmount(row.amount_native,row.currency) : "";
    let amount = "金额待核对";
    if (knownNumber(row.amount_usdt)) {
      amount = signedAmount(row.amount_usdt,"USDT");
      if (original && row.currency !== "USDT") amount += `<small>原币 ${original}</small>`;
    } else if (original) {
      amount = original + "<small>USDT 折合待核对</small>";
    }
    return [at,venue ? `${leg}<small>${text(nameOf(venue))}</small>` : leg,rate,amount];
  });
  const content = rows.length ? table("资金费逐笔收付",["结算时间（北京时间）","交易腿","结算费率","收付金额"],rows)
    : '<p class="trade-note">暂无已入账的资金费结算记录</p>';
  const count = rows.length ? `<span class="badge badge-muted">${rows.length} 笔</span>` : "";
  return fold(settlementFold,"资金费结算明细",
    content + (status ? `<p class="trade-note">${text(status)}</p>` : ""),count);
}

function bookedNetFunding(data) {
  const {actual_funding_received:received,actual_funding_paid:paid,known_booked_subtotals:subtotals} = data;
  const complete = knownNumber(received) && knownNumber(paid);
  const credit = received ?? subtotals?.funding_received;
  const debit = paid ?? subtotals?.funding_paid;
  const known = knownNumber(credit) && knownNumber(debit)
    && (complete || Number(credit) > 0 || Number(debit) > 0
      || list(data.funding_bills).some(row => knownNumber(row.amount_usdt)));
  return {amount:known ? sumLedgerAmounts([credit,negateAmount(debit)]) : null,complete};
}

function holdingEarnings(data, unit, settlement, {exitBp, hasPosition, fullyClosed, reconciled}) {
  const funding = bookedNetFunding(data);
  const fees = data.actual_fee_total;
  const spread = data.realized_pnl;
  const hasClose = legs.some(leg => Number(data.per_leg?.[leg]?.closed_quantity) > 0);
  const complete = reconciled && funding.complete
    && [spread,fees,data.interest,data.other_cost].every(knownNumber);
  const feeSubtotal = fees ?? data.known_booked_subtotals?.fees;
  const feePartial = !knownNumber(fees) && knownNumber(feeSubtotal) && Number(feeSubtotal) !== 0;
  const bookedOther = sumLedgerAmounts([data.interest ?? data.known_booked_subtotals?.interest,
    data.other_cost ?? data.known_booked_subtotals?.other_cost]);
  const booked = [spread,funding.amount,feeSubtotal,bookedOther];
  const subtotal = booked.some(knownNumber) ? sumLedgerAmounts([
    spread ?? "0",funding.amount ?? "0",negateAmount(feeSubtotal ?? "0"),negateAmount(bookedOther ?? "0"),
  ]) : null;
  const netLabel = complete ? fullyClosed ? "最终净收益" : "已实现净收益" : "已入账小计";
  const pending = !funding.complete ? "资金费待核对" : !reconciled ? "仓位待对账" : "成本待核对";
  const hasActualClose = knownNumber(data.closing_spread_bp);
  const bp = (label,value) => `<span><span>${label}</span> ${signed(value,"BP",4)}</span>`;
  return `<section class="trade-holding-earnings" data-holding-earnings aria-labelledby="trade-holding-earnings-title">
    <header class="trade-earnings-head">
      <h2 id="trade-holding-earnings-title">收益明细</h2>
      <div class="trade-earnings-total"><div>
        <span>${netLabel} <small>模拟</small></span>
        ${complete ? "" : `<small>${pending}</small>`}
      </div><strong data-holding-net>${signedLedgerMoney(subtotal,unit)}</strong></div>
    </header>
    <div class="trade-earnings-cards">
      <article class="trade-earnings-card" data-earnings-line="spread">
        <h3>价差</h3>
        <strong data-earnings-amount>${hasClose ? signedLedgerMoney(spread,unit) : "尚未平仓"}</strong>
        <div class="trade-earnings-bp">
          ${bp("开仓成交",data.opening_spread_bp)}
          ${hasActualClose ? bp("平仓成交",data.closing_spread_bp)
            : hasClose ? "<span>平仓成交待配对</span>" : ""}
          ${hasPosition ? bp("当前平仓参考",exitBp) : ""}
        </div>
      </article>
      <article class="trade-earnings-card" data-earnings-line="funding">
        <h3>资金费${!funding.complete && knownNumber(funding.amount) ? "<small>已入账部分</small>" : ""}</h3>
        <strong data-earnings-amount>${signedLedgerMoney(funding.amount,unit)}</strong>
        ${settlement}
      </article>
      <article class="trade-earnings-card" data-earnings-line="fees">
        <h3>手续费${feePartial ? "<small>已入账部分</small>" : ""}</h3>
        <strong data-earnings-amount>${signedLedgerMoney(feePartial ? feeSubtotal : fees,unit,true)}</strong>
        ${knownNumber(bookedOther) && Number(bookedOther) !== 0
          ? `<p class="trade-earnings-bp">利息与其他费用 ${signedLedgerMoney(bookedOther,unit,true)}</p>` : ""}
      </article>
    </div>
  </section>`;
}

function economicsView(accounting, {holdingDetail = false, marketLegs, exitBp, hasPosition, fullyClosed, reconciled} = {}) {
  const data = accounting ?? {};
  const unit = data.display_currency ?? "";
  const ledgerStatus = {
    PENDING_ATTRIBUTION: "待核算归属", PENDING_FX: "待核算换汇", PENDING_SOURCE: "待核验账单",
    WINDOW_RECORDED: "本期账单已记入", NO_SETTLEMENT: "该时间段暂无账单",
  };
  const bills = list(data.funding_bills);
  const status = Object.entries(data.funding_ledger ?? {}).map(([leg,value]) =>
    leg + " 腿 " + (ledgerStatus[value] ?? "待核算")).join(" · ");
  if (holdingDetail) {
    return holdingEarnings(data,unit,fundingSettlementDetails(bills,status,marketLegs),{exitBp,hasPosition,fullyClosed,reconciled});
  }
  const billDetails = bills.length ? table("已核验资金费账单",["交易腿","原币收付","USDT 折合","结算时间"],
    bills.map(row => [text(row.leg) + " 腿",signed(row.amount_native,row.currency,8),
      signed(row.amount_usdt,"USDT",8),clock(row.time)])) : "";
  return panel("持仓与收益",`
    <p class="trade-note">本机模拟账本 · ${data.valuation_at == null ? "核算时间待核对" : "核算于 " + clock(data.valuation_at) + " 北京时间"}${data.position_reconciled === false ? " · 仓位待对账" : ""}</p>
    ${facts([
      ["开仓成交毛价差",signed(data.opening_spread_bp,"BP",4)],
      ["退出盘口覆盖率",knownNumber(data.exit?.coverage) ? fmt(Number(data.exit.coverage) * 100,"%",2) : "待核对"],
    ])}
    ${earningsBreakdown(data,unit)}
    ${fold("venue-ledger","查看逐腿收付与仓位",table("逐腿收益",["交易腿","已收资金费","已付资金费","仓位","未实现盈亏（估计）"],
      legs.map(key => [key + " 腿",signed(data.actual_funding_by_leg?.[key]?.received,unit,8),
        signed(data.actual_funding_by_leg?.[key]?.paid,unit,8,{cost:true}),money(data.per_leg?.[key]?.position_base,""),
        signed(data.per_leg?.[key]?.unrealized_pnl,unit,8)])))}
    ${status ? fold("funding-ledger","查看已结算资金费账单",
      `<p class="trade-note">${text(status)}</p>${billDetails}`) : ""}`);
}

function parameters(plan) {
  const closing = plan.phase === "CLOSE";
  const rule = plan[closing ? "closing" : "opening"];
  const unit = plan.legs?.A?.symbol?.split("/")[0] ?? "";
  return facts([
    [closing ? "平仓目标数量" : "两腿合计名义金额",closing ? plan.quantity == null ? "全部可平数量" : money(plan.quantity,unit)
      : money(plan.target_usdt)],
    ["每笔子单上限",money(plan.tranche_usdt)],
    ["触发门槛",signed(rule?.edge_bp,"BP",4)],
    ["配平底线",signed(rule?.floor_bp,"BP",4)],
    ...(closing ? [] : [["计划有效期",plan.expires_at == null ? "无截止时间" : clock(plan.expires_at) + " 北京时间"],
      ...legs.filter(key => knownNumber(plan.funding_min?.[key])).map(key =>
        [key + " 腿最低原始单期费率",signed(Number(plan.funding_min[key]) * 100,"%",6)])]),
  ]);
}

function orderView(plan) {
  const rows = list(plan.orders);
  const terminalBadge = row => knownNumber(row.filled_qty) && knownNumber(row.quantity)
    && Number(row.filled_qty) >= Number(row.quantity) ? badge("FILLED")
    : Number(row.filled_qty) > 0 ? badge("WARNING","部分成交，订单已终结") : badge("INFO","已终结");
  return fold("orders","订单与拆单" + (rows.length ? "（" + rows.length + "）" : ""),table("订单与拆单",
    ["组 / 订单","方向","委托数量 / 成交","限价","状态"],rows.map(row => [
      text(row.group) + `<small>${text(row.venue_order_id ?? row.id)}</small>`,
      text(row.leg) + " · " + esc(sideName(plan.legs?.[row.leg]?.product,row.side,row.reduce_only === true))
        + (row.reduce_only ? "<small>只减仓</small>" : ""),
      money(row.quantity,"") + " / " + money(row.filled_qty,""),money(row.limit_price,plan.legs?.[row.leg]?.symbol?.split("/")[1] ?? ""),
      row.state === "TERMINAL" ? terminalBadge(row) : badge(...(orderStatus[row.state] ?? ["UNKNOWN",row.state ?? "状态待核对"])),
    ])));
}

function fillsView(plan) {
  const rows = list(plan.fills);
  return fold("fills","成交" + (rows.length ? "（" + rows.length + "）" : ""),table("成交记录",
    ["成交 ID","交易腿","成交量","成交价","手续费","时间（北京时间）"],rows.map(row => [
      text(row.trade_id) + `<small>${text(row.order_id)}</small>`,text(row.leg),
      money(row.qty ?? row.quantity,""),money(row.price,plan.legs?.[row.leg]?.symbol?.split("/")[1] ?? "")
        + (row.price_source === "PUBLIC_BOOK_PAPER" ? `<small>公开盘口模拟 · ${clock(row.book_at)}</small>` : "<small>离线演示</small>"),
      fillFee(row),clock(row.time ?? row.at),
    ])));
}

function auditView(events) {
  const rows = list(events);
  return fold("audit","计划事件时间线",rows.length ? `<ol class="trade-event-timeline">${rows.map(event =>
    `<li><time>${clock(event.at ?? event.time)}</time><span>${text(event.message ?? event.detail ??
      actions[event.action] ?? event.label ?? event.type)}</span></li>`).join("")}</ol>` : empty("暂无计划事件"));
}

const modifySelector = '[data-trade-form="modify"]';

function planActionProblem(plan, action, revision, group = null) {
  if (!plan || !Number.isSafeInteger(revision)) return "计划版本待核对，请重新读取。";
  if (groupActions.has(action)) {
    if (!group || plan.recovery?.group_id !== group) return "当前订单组已更新，请重新核对。";
  } else if (plan.status === "EXPIRED") return "计划已到期，当前条件只读。";
  if (!list(plan.available_actions).includes(action)) {
    return action === "modify" ? "当前计划状态不允许修改条件。" : "当前计划状态不允许此操作。";
  }
  if (plan.revision !== revision) return "计划版本已更新，请核对当前条件。";
  return "";
}

function modifyForm(plan) {
  return `<form class="trade-form" data-trade-form="modify">
    <p class="trade-caution" data-trade-edit-notice role="status" hidden></p>
    ${termsFields(plan,plan.phase)}${plan.phase !== "CLOSE" ? fundingFields(plan) : ""}
    <div class="actions"><button type="submit" class="button-primary">核对并保存修改</button>
    <button type="button" data-trade-action="discard-edit" hidden>舍弃未保存输入</button></div></form>`;
}

const stoppedPlanLabels = {CANCELED:"已取消",EXPIRED:"已到期",PAUSED:"已暂停"};
const terminalOrderStates = new Set(["TERMINAL","FILLED","CANCELED","REJECTED"]);

function executionFlow(plan, risk, unit) {
  const orders = list(plan.orders);
  const fills = list(plan.fills);
  const touched = orders.length > 0 || fills.length > 0;
  const stop = stoppedPlanLabels[plan.status];
  const partial = plan.status === "PARTIALLY_HEDGED";
  const finished = plan.status === "HEDGED";
  const unknown = risk?.tone === "ORDER_UNKNOWN" || orders.some(row => row.state === "UNKNOWN");
  const operatorHeld = plan.recovery?.owner === "USER";
  const pairedFills = legs.every(leg => fills.some(row => row.leg === leg && Number(row.qty ?? row.quantity) > 0));
  const settled = orders.length > 0 && orders.every(row => terminalOrderStates.has(row.state));
  const paired = finished && pairedFills && settled && !risk && !unknown;
  const historical = plan.historical_completion;
  const historicalVerified = paired && historical?.status === "VERIFIED";

  const condition = stop && !touched ? ["stopped",stop]
    : plan.status === "DRAFT" ? ["current","待确认"]
    : plan.status === "WAITING" ? ["current",touched ? "等待下一组触发" : "等待触发"]
    : touched ? [paired ? "done" : "recorded","已有触发记录"] : ["check","触发情况待核对"];
  const execution = unknown ? ["blocked","原委托待核对"]
    : operatorHeld ? ["stopped","本组人工接管"]
    : stop ? ["stopped",touched ? "停止新增委托" : "未进入执行"]
    : paired ? ["done","两腿成交已记录"]
    : partial || plan.status === "EXECUTING" ? ["current",touched ? "执行处理中" : "委托待核对"]
    : touched ? ["recorded","已有委托或成交"] : ["pending","尚无委托"];
  const reconciliation = unknown ? ["blocked","订单结果未知"]
    : partial ? ["blocked","仍有未配平量"]
    : risk ? ["check","保护状态待核对"]
    : operatorHeld ? ["recorded","继续核对已有委托"]
    : stop ? ["stopped",touched ? "原订单仍可核对" : "流程已停止"]
    : historical?.status === "UNKNOWN" ? ["check","历史对账待核对"]
    : historicalVerified ? ["done","已配平并对账"]
    : paired ? plan.reconciled === true ? ["done","已配平并对账"] : ["check","已配平 · 对账待更新"]
    : finished ? ["check","配平回执待核对"]
    : ["pending","等待执行结果"];
  const steps = [["conditions","交易条件",condition],["execution","双腿执行",execution],
    ["reconciliation","配平对账",reconciliation]];
  const activity = touched && Array.isArray(plan.orders) && Array.isArray(plan.fills)
    ? `<p class="trade-note trade-lifecycle-note">${orders.length} 笔委托 · ${fills.length} 笔成交</p>` : "";
  const closing = plan.phase === "CLOSE";
  const cumulative = legs.map(key => {
    if (closing) return [key + " 腿累计平仓量",money(plan.closed_quantity?.[key],unit)];
    const quantities = fills.filter(row => row.leg === key).map(row => row.qty ?? row.quantity);
    const quantity = Array.isArray(plan.fills) && quantities.every(knownNumber)
      ? quantities.reduce((sum,value) => sum + Number(value),0) : null;
    const notional = plan.used_open_usdt?.[key];
    return [key + " 腿累计成交",money(quantity,unit)
      + (knownNumber(notional) ? ` <small>${money(notional)}</small>` : "")];
  });
  return `<section class="trade-lifecycle" aria-label="本次计划执行步骤">
    <ol class="trade-lifecycle-steps">${steps.map(([id,label,[state,status]]) => `
      <li data-trade-step="${id}" data-step-state="${state}"><strong>${label}</strong><small>${status}</small></li>`).join("")}</ol>
    ${stop ? `<p class="trade-lifecycle-note trade-caution" data-trade-step-stop-reason>${plan.reason ? text(plan.reason) : "停止原因待核对"}</p>` : ""}
    ${historicalVerified ? `<p class="trade-note trade-lifecycle-note" data-trade-completion-time>全平完成 ${clock(historical.completed_at)} 北京时间 · 最后核验 ${clock(historical.reconciled_at)} 北京时间</p>` : ""}
    <div class="trade-leg-progress" data-trade-leg-progress>${facts(cumulative)}</div>
    ${activity}</section>`;
}

function nextStep(plan, position, risk = null) {
  if (risk) return risk.tone === "ORDER_UNKNOWN" ? "核对原委托与成交，等待后台对账。"
    : "查看后台记录和剩余敞口。";
  if (plan.status === "DRAFT") return "核对参数后确认本次模拟计划。";
  if (plan.status === "WAITING") return plan.phase === "CLOSE"
    ? "后台会继续核验反向盘口和执行条件。可查看或修改本次平仓条件。" : "等盘口达到门槛，或修改条件。";
  if (plan.status === "PAUSED") return "核对原因后可恢复条件等待。";
  if (plan.status === "PARTIALLY_HEDGED") return "先核对原委托与剩余未配平量。";
  if (plan.status === "EXECUTING") return "后台正在核对本组委托与成交。";
  if (plan.status === "HEDGED") {
    const custody = position?.spot_custody;
    if (position?.can_close === false && !position.active_close_id && Number(custody?.full_close_missing) > 0) {
      return "全平还差 " + custody.full_close_missing + " " + custody.asset + " 所内现货。可到持仓详情核对。";
    }
    if (plan.phase === "CLOSE") return Number(position?.quantity) > 0
      ? "本次平仓已配平。剩余仓位可再发起平仓。" : "本次平仓已配平。可核对成交记录。";
    return position?.can_close ? "可为剩余仓位发起平仓。" : "可在持仓详情核对余量和已有平仓计划。";
  }
  if (plan.status === "CANCELED" || plan.status === "EXPIRED") {
    return position ? "已有成交仍可在持仓详情核对。" : "可返回交易终端创建新计划。";
  }
  return "可刷新并核对订单与成交记录。";
}

function closePath(positionId, origin) {
  return positionPath(positionId) + "/close" + (origin ? "/" + urlId(origin) : "");
}

function groupRecovery(plan, unit, available) {
  const recovery = plan.recovery, group = plan.group;
  if (!recovery?.group_id || group?.id !== recovery.group_id) return "";
  const held = recovery.owner === "USER";
  const orders = list(plan.orders).filter(row => row.group === group.id && !terminalOrderStates.has(row.state));
  const quantity = value => spotAmount(value,unit);
  const checkedAt = recovery.reconciled_at ?? recovery.checked_at;
  const check = recovery.checking ? "正在核对原单和成交"
    : plan.reconciled && checkedAt != null ? clock(checkedAt) : "等待可信订单回报";
  const hasFills = Number(group.first_qty) > 0;
  const unpaired = plan.reconciled ? quantity(group.unpaired_qty)
    : hasFills ? quantity(group.unpaired_qty) + "（最近记录）" : "待核对";
  const note = recovery.returning ? "正在复核原单和成交。复核完成前保持人工接管。"
    : held ? "本组自动派单已停止。" + (orders.length ? "已有委托按场所回报继续核对。" : "")
    : "系统按已保存的策略处理本组。";
  const controls = [...groupActions].filter(action => available.includes(action)).map(action =>
    actionButton(action === "take-over" && recovery.returning ? "取消交回" : actions[action], action,
      action === (held && !recovery.returning ? "return-to-system" : "take-over")));
  return `<section class="trade-ticket trade-recovery" data-trade-recovery aria-label="本组处置">
    <h2>本组处置</h2><p class="trade-status">${held ? badge("PAUSED","人工接管") : badge("INFO","系统处理")}</p>
    ${facts([[`首腿 ${group.first} 已确认成交`,quantity(group.first_qty)],
      ["已确认配平",quantity(group.hedged_qty)],["剩余未配平",unpaired],["原单核对（北京时间）",check]])}
    ${orders.length ? `<h3>${plan.reconciled ? "尚待结清的委托" : "最近记录的未结委托"}</h3><ul>${orders.map(row =>
      `<li>${esc(row.leg)} 腿 · ${text(row.venue_order_id ?? row.id)} · ${esc(orderStatus[row.state]?.[1] ?? "状态待核对")}</li>`
    ).join("")}</ul>` : `<p class="trade-note">${plan.reconciled ? "最近核对无未结委托。" : "未结委托待核对。"}</p>`}
    <p class="trade-note">${esc(note)}</p>${controls.length ? `<div class="actions trade-ticket-actions">${controls.join("")}</div>` : ""}</section>`;
}

export function planView(state, detail, manage, depth = null, returnPath = home, here = null, fundingTrend = null) {
  const {plan,position,market,accounting,events} = detail;
  const closing = plan.phase === "CLOSE";
  const held = !closing && plan.status === "HEDGED" && Number(position?.quantity) > 0;
  const risk = planRisk(state,plan);
  const available = manage ? list(plan.available_actions) : [];
  const positionId = position?.id ?? plan.position_id;
  const unit = plan.legs?.A?.symbol?.split("/")[0] ?? "";
  const closeConstraints = closing ? detail.close_constraints : null;
  const confirmLabel = closeWaitingReason(closeConstraints) ? "确认条件等待" : "确认模拟" + phaseName(plan.phase);
  const primary = available.includes("confirm") ? actionButton(confirmLabel,"confirm",true)
    : manage && !risk && held && position?.can_close ? link("平仓",closePath(positionId,here ?? planPath(plan.id)),
      "button button-primary trade-close-entry") : "";
  const viewPosition = positionId && (closing || Number(position?.quantity) > 0);
  const more = available.filter(action => !["modify","confirm"].includes(action) && !groupActions.has(action) && Object.hasOwn(actions,action))
    .map(action => actionButton(actions[action],action));
  if (viewPosition) more.push(link("查看关联持仓",positionPath(positionId),"button"));
  more.push(actionButton("刷新计划","refresh"));
  const progress = detail.position_progress ?? position?.progress;
  const guidance = plan.recovery?.owner === "USER" ? "" : nextStep(plan,position,risk);
  const amount = closing ? money(plan.quantity,unit) : money(plan.target_usdt);
  const conditions = available.includes("modify") ? modifyForm(plan)
    : `<p class="trade-note" data-trade-condition-note>${esc(planActionProblem(plan,"modify",plan.revision) || "当前会话只能查看条件。")}</p>${parameters(plan)}`;
  return back(returnPath,returnLabel(returnPath)) + heading(plan.name,phaseName(plan.phase) + "计划",primary)
    + modeLine(state) + `<div class="trade-plan-screen">
      <section class="trade-plan-summary" aria-label="计划状态">
        <p class="trade-status">${risk ? badge(risk.tone,risk.label) : ""}${stateBadge(plan.status)}${reconciliation(plan)}
          ${plan.reason && !Object.hasOwn(stoppedPlanLabels,plan.status) ? " " + text(plan.reason) : ""}</p>
        <div class="trade-plan-amount">
          ${held ? `<span>当前可平 <strong>${spotAmount(closeLimit(position),unit)}</strong></span>`
            : `<span>${closing ? "本次平仓量" : "两腿合计金额"} <strong>${amount}</strong></span>`}
          ${!closing && plan.expires_at != null ? `<span>有效至 <strong>${clock(plan.expires_at)} 北京时间</strong></span>` : ""}
        </div>
      </section>
      ${groupRecovery(plan,unit,available)}
      <div class="trade-plan-layout">
        ${planQuote(plan,market,depth,detail.public_depth_available,unit,held)}
        <section class="trade-ticket trade-plan-execution" aria-label="执行进度">
          <h2>执行进度</h2>
          ${executionFlow(plan,risk,unit)}
          ${closeConstraints ? closeConstraintPanel(closeConstraints,unit) : ""}
          ${progress ? positionProgress(progress,unit) : ""}
          ${guidance ? `<p class="trade-note">${esc(guidance)}</p>` : ""}
          ${buttons(more.join(""))}
          ${fold("conditions","计划条件",conditions)}
        </section>
      </div>
      ${planFunding(plan,position,market,state.accounts,detail.public_funding,fundingTrend)}
    </div>
    ${position || progress ? economicsView(accounting) : ""}${orderView(plan)}${fillsView(plan)}${auditView(events)}`;
}

function holdingRename(position) {
  return `<dialog class="trade-holding-rename" data-trade-rename-dialog aria-labelledby="trade-rename-title">
    <form class="trade-form" data-trade-form="rename-position">
      <h2 id="trade-rename-title">编辑持仓名称</h2>
      ${field("name","持仓名称",holdingName(position),{required:true,attrs:'maxlength="60" autofocus'})}
      <p class="trade-note">名称保存在当前浏览器。</p>
      <p class="trade-caution" data-trade-rename-error role="status"></p>
      <div class="actions">${actionButton("取消","cancel-rename")}<button type="submit" class="button button-primary">保存名称</button></div>
    </form></dialog>`;
}

function holdingHeading(name, rename) {
  return `<header class="page-heading trade-holding-page-heading"><h1>${esc(name)}</h1>
    ${rename ? `<details class="trade-holding-menu" data-trade-fold="holding-actions" data-trade-holding-actions>
      <summary aria-label="更多持仓操作" title="更多持仓操作"><span aria-hidden="true">⋯</span></summary>
      <div>${actionButton("改名","rename-position")}</div></details>` : ""}
    </header>`;
}

function spotLocationDialog(custody, action) {
  const {asset} = custody;
  const locations = list(custody.registrations);
  const sources = (field, extra = []) => locations.filter(row => Number(row[field]) > 0)
    .map(row => ({id:row.id,destination:row.destination,quantity:row[field]})).concat(extra);
  const returned = sources("pending_return");
  const pending = sources("outside_quantity",Number(custody.unexplained) > 0
    ? [{id:"",destination:"未登记现货",quantity:custody.unexplained}] : []);
  const options = {
    "spot-register":["REGISTER","登记现货去向",custody.unexplained,
      Number(custody.unexplained) > 0 ? "填入这笔差额的去向，之后可在这里登记转回。" : "当前没有待登记的现货差额。"],
    "spot-return":["RETURN","登记转回",returned[0]?.quantity ?? "0",
      returned.length ? "登记这次已到账的现货，可按实际数量分批记录。" : "所内余额出现对应到账后，即可登记转回。"],
    "spot-sim-out":["SIM_OUT","模拟转出",custody.available,"模拟库存将减少，回到持仓后可登记差额。"],
    "spot-sim-in":["SIM_IN","模拟到账",pending[0]?.quantity ?? "0","选择从哪里模拟转回，所内库存会随到账更新。"],
  };
  const [operation,title,maximum,note] = options[action];
  const usable = Number(maximum) > 0;
  const registration = operation === "REGISTER";
  const returning = operation === "RETURN";
  const origins = returning ? returned : operation === "SIM_IN" ? pending : [];
  const label = registration ? "待登记差额" : returning ? "已到账待登记" : "本次最多";
  const simulation = operation.startsWith("SIM_");
  const form = usable ? `
    ${origins.length ? `<label><span>${returning ? "原登记去向" : "从哪里转回"}</span><select name="registration_id">
      ${origins.map(row => `<option value="${esc(row.id)}" data-maximum="${esc(row.quantity)}">
        ${esc(row.destination)} · ${spotAmount(row.quantity,asset)}</option>`).join("")}</select></label>` : ""}
    ${field("quantity","数量（" + asset + "）",simulation ? "" : shiftDecimal(maximum,0,true),{required:true,
      attrs:'inputmode="decimal" maxlength="32" aria-describedby="trade-spot-limit" autofocus'})}
    <p class="trade-note" id="trade-spot-limit">${label} <strong data-spot-dialog-maximum>${spotAmount(maximum,asset)}</strong></p>
    ${registration ? field("destination","去向","",{required:true,attrs:'maxlength="80" placeholder="例如 冷钱包" autocomplete="off"'}) : ""}
    ${simulation ? "" : field("note","备注（选填）","",{attrs:'maxlength="160" autocomplete="off"'})}` : "";
  return `<dialog class="trade-holding-rename trade-spot-dialog" data-trade-spot-dialog aria-labelledby="trade-spot-dialog-title">
    <form class="trade-form" data-trade-form="spot-custody" data-operation="${operation}"
      data-revision="${custody.revision}" data-maximum="${esc(maximum)}" data-asset="${esc(asset)}">
      <h2 id="trade-spot-dialog-title">${title}</h2>
      <p class="trade-note">${note}</p>${form}
      <p class="trade-caution" data-trade-spot-error role="status"></p>
      <div class="actions">${actionButton(usable ? "取消" : "关闭","spot-cancel")}
        ${usable ? `<button type="submit" class="button button-primary">${simulation ? title : "保存登记"}</button>` : ""}
      </div>
    </form></dialog>`;
}

function positionView(state, detail, manage, depth = null, workbench = false) {
  const {plan,position,market,accounting} = detail;
  const fees = holdingFees(accounting);
  const id = position?.id ?? plan.id;
  const progress = detail.position_progress ?? position?.progress;
  const risk = positionRisk(state,position ?? {id});
  const unit = plan.legs?.A?.symbol?.split("/")[0] ?? "";
  const custody = position?.spot_custody ?? detail.spot_custody;
  const holding = position ?? {...plan,spot_custody:custody,
    position_base:Object.fromEntries(legs.map(key => [key,accounting?.per_leg?.[key]?.position_base]))};
  const hasSpotOutside = Number(custody?.registered_outside) > 0 || Number(custody?.unexplained) > 0;
  const activeClose = position?.active_close_id;
  const primary = activeClose ? link("查看平仓计划",planPath(activeClose),"button button-primary")
    : manage && !risk && position?.can_close === true && Number(position.quantity) > 0
      ? link("平仓",closePath(id),"button button-primary trade-close-entry") : "";
  const rename = manage && Boolean(position);
  const available = position ? closeLimit(position) : progress?.remaining;
  const estimate = positionEstimate(position,accounting);
  const {quote,observed_at:at} = simulationSnapshot("CLOSE",market);
  const closed = !position && Number(progress?.closed) > 0;
  const reconciled = accounting?.position_reconciled === true || closed && detail.historical_completion?.status === "VERIFIED";
  const metrics = facts([
    ["持仓金额（两腿合计）",`<strong data-position-amount>${estimatedMoney(estimate.amount,estimate.currency)}</strong>
      ${estimate.source ? `<small>${esc(estimate.source)}${hasSpotOutside ? " · 含已转出现货" : ""}</small>` : ""}`],
    ["已发生手续费合计",`<strong data-position-booked-fee>${fees.total}</strong>`],
    ["模拟平仓毛 BP",`<strong data-position-close-bp>${signed(quote?.bp,"BP",4)}</strong>
      ${quote && at ? `<small>${clock(at)} 北京时间</small>` : ""}`],
  ]);
  return back(workbench ? "#trade-positions" : home + "/positions","返回持仓列表")
    + holdingHeading(holdingName(holding),rename) + modeLine(state)
    + `<section class="trade-holding-detail" data-trade-holding-detail aria-labelledby="trade-holding-title">
      <header class="trade-holding-detail-head">
        <h2 id="trade-holding-title">双腿持仓</h2>
        <div class="trade-holding-close">
          <div><small>当前可平数量（每腿）</small><strong>${spotAmount(available,unit)}</strong>${fullCloseGap(custody)}</div>${primary}
        </div>
      </header>
      ${risk ? `<p class="trade-holding-risk">${badge(risk.tone,risk.label)} ${risk.note}</p>` : ""}
      ${holdingLegCards(state,holding,detail,fees,{expanded:true,manage})}
      ${metrics}
      ${Number(progress?.closed) > 0 ? positionProgress(progress,unit) : ""}
      <div class="trade-holding-detail-tools">
        ${link("查看开仓计划",planPath(id),"button")}${actionButton("刷新持仓","refresh")}
      </div>
      ${detail.public_depth_available ? publicDepthView(depth) : ""}
    </section>`
    + economicsView(accounting,{holdingDetail:true,marketLegs:plan.legs,exitBp:quote?.bp,
      hasPosition:Boolean(position),fullyClosed:closed,reconciled})
    + (rename ? holdingRename(position) : "");
}

function confirmationCopy(action, plan, intent, closePosition = null, closeConstraints = null) {
  const closing = plan.phase === "CLOSE";
  const title = action === "confirm" ? "确认模拟" + phaseName(plan.phase) : actions[action];
  const description = {
    confirm:closing ? "授权在本机模拟中按反向盘口执行本次平仓。原开仓计划如有剩余意图，将先停止新增开仓并处理已提交订单。"
      : "授权在本机模拟中按指定条件执行这笔开仓计划。LIVE DISABLED。",
    pause:"暂停继续执行。已提交的订单和已成交的敞口由后台继续核对。",
    resume:"恢复本机模拟条件等待。后台会重新核验盘口和账户。",
    cancel:"停止计划的剩余交易意图。后台会核对已提交订单及已发生的成交。",
    modify:"将显示的条件应用于这笔计划。原成交和审计记录保留。",
  }[action];
  const spec = {...plan,...intent};
  const rules = spec[closing ? "closing" : "opening"];
  const facts = [["计划",plan.name],...((action === "confirm" || action === "modify") ? [
    ...legs.map(key => {
      const leg = plan.legs?.[key];
      const reduceOnly = closing && leg?.product === "PERP";
      const details = legText(leg,{reduceOnly}) + " · " + (leg?.account ?? "待核对") + (reduceOnly ? " · 只减仓" : "");
      return [key + " 腿",details];
    }),
    ...(closing && closePosition ? [
      ["当前可平数量（每腿）",closeLimit(closePosition) + " " + (plan.legs.A.symbol.split("/")[0] ?? "")],
      ["本次平仓数量（每腿）",spec.quantity + " " + (plan.legs.A.symbol.split("/")[0] ?? "")],
    ] : [[closing ? "计划数量" : "两腿合计名义金额",closing ? spec.quantity ?? "全部可平数量" : spec.target_usdt + " USDT"]]),
    ["子单上限",spec.tranche_usdt + " USDT"],
    ["触发门槛",knownNumber(rules?.edge_bp) ? rules.edge_bp + " BP" : "待核对"],
    ["配平底线",knownNumber(rules?.floor_bp) ? rules.floor_bp + " BP" : "待核对"],
    ...(closing ? closeConstraintFacts(closeConstraints,plan.legs?.A?.symbol?.split("/")[0] ?? "") : []),
    ...(closing ? [] : [
      ["有效期（北京时间）",spec.expires_at == null ? "无截止时间" : time(spec.expires_at)],
      ...legs.filter(key => knownNumber(spec.funding_min?.[key])).map(key =>
        [key + " 腿最低单期费率",shiftDecimal(spec.funding_min[key],2,true) + "%"]),
    ]),
  ] : [])];
  return {title,description,facts,button:action === "confirm" && closeWaitingReason(closeConstraints) ? "确认条件等待" : title};
}

function workflowOrigin(value, fallback) {
  return typeof value === "string" && value.length <= 2500
    && /^#(?:(?:opportunity-detail|watch-detail|trade-plan|trade-position|monitor-event)\/[^?#\s]+|monitor-events|trade-history(?:\/[1-9]\d{0,7})?)$/.test(value)
    ? value : fallback;
}

function rememberMarketOrigin(id, origin) {
  if (!id || !origin || !/^#(?:opportunity-detail|watch-detail)\//.test(origin)) return;
  marketOrigins.delete(id);
  marketOrigins.set(id,origin);
  if (marketOrigins.size > marketOriginLimit) marketOrigins.delete(marketOrigins.keys().next().value);
}

function returnLabel(path) {
  if (path.startsWith("#opportunity-detail/")) return "返回机会详情";
  if (path.startsWith("#watch-detail/")) return "返回监控详情";
  if (path.startsWith("#trade-plan/")) return "返回开仓计划";
  if (path.startsWith("#trade-position/")) return "返回持仓";
  if (path.startsWith("#monitor-event/")) return "返回事件详情";
  if (path === "#monitor-events") return "返回事件与通知";
  if (path === home + "/positions" || path === "#trade-positions") return "返回持仓列表";
  if (path === "#trade-history" || path.startsWith("#trade-history/")) return "返回成交记录";
  return path === "#opportunities" ? "返回机会发现" : "返回交易终端";
}

export function mount(ctx, root, route) {
  detach();
  const controller = new AbortController();
  current = controller;
  const signal = controller.signal;
  let state, detail, opportunity, referenceDepth, history, busy = false, pendingLoad = null, timer = null;
  let pressingControl = false, pendingHoldingRender = false;
  let previewTimer, previewController, monitorReference, monitorTimer, readingMonitor = false;
  let awaitingCloseData = false;
  let fundingTrend = null;
  let holdingDetails = new Map();
  let editor = null;
  let planReadProblem = "";
  let reviewingPlan = false;
  const newOpen = route.name === "trade-terminal" && route.id === "new";
  const newClose = route.name === "trade-position" && route.tab === "close";
  const prefill = route.name === "trade-opportunity";
  const planDetail = route.name === "trade-plan";
  const positionDetail = route.name === "trade-position";
  const formPage = newOpen || newClose || prefill;
  const settlementKey = positionDetail && !newClose ? "alpha.holding.funding." + route.id : null;
  let settlementsOpen = false;
  function saveSettlementDisclosure(open) {
    settlementsOpen = open;
    try {
      if (open) sessionStorage.setItem(settlementKey,"open");
      else sessionStorage.removeItem(settlementKey);
    } catch { /* The disclosure still works in the current page. */ }
  }
  if (settlementKey) {
    try {
      settlementsOpen = sessionStorage.getItem(settlementKey) === "open";
    } catch { /* Use the current page state when storage is unavailable. */ }
    window.addEventListener("pagehide",() => {
      const disclosure = root.querySelector(settlementSelector);
      if (disclosure) saveSettlementDisclosure(disclosure.open);
    },{signal});
  }
  const tab = ({ "trade-positions":"positions", "trade-history":"history", "account-health":"accounts" })[route.name]
    ?? (route.name === "trade-terminal" ? route.id ?? "" : "");
  const historyPage = route.name === "trade-history" ? route.id : null;
  const workbench = ctx.workbench === true;
  const resource = "plans/" + urlId(route.id);
  const explicitOrigin = planDetail ? workflowOrigin(route.tab,null) : null;
  const origin = prefill ? workflowOrigin(route.tab,"#opportunities")
    : newClose ? workflowOrigin(route.listQuery,positionPath(route.id))
    : planDetail ? explicitOrigin ?? (workbench ? marketOrigins.get(route.id) : null) ?? home : home;
  const monitorId = prefill ? /^#watch-detail\/(m-[a-f0-9]+)$/.exec(origin)?.[1] : null;
  const canWrite = () => canManage() && state?.mode === "SIMULATION" && state?.live_enabled === false && state?.can_manage === true;
  signal.addEventListener("abort",() => {
    clearTimeout(timer);
    clearTimeout(previewTimer);
    clearTimeout(monitorTimer);
    previewController?.abort();
  },{once:true});

  function feedback(message, error = false) {
    const node = root.querySelector("[data-trade-message]");
    if (node) {
      node.textContent = message;
      node.dataset.error = String(error);
    }
  }

  function syncEditor() {
    if (!editor) return;
    const {form,revision} = editor;
    const problem = canWrite() ? planActionProblem(detail?.plan,"modify",revision) : "当前会话只能查看条件。";
    editor.problem = problem || editor.problem;
    const lockReason = editor.problem || planReadProblem;
    const locked = Boolean(lockReason);
    form.querySelectorAll("input").forEach(input => { input.readOnly = locked; });
    form.querySelector('button[type="submit"]').disabled = locked;
    form.querySelector('[data-trade-action="discard-edit"]').hidden = !editor.problem;
    const notice = form.querySelector("[data-trade-edit-notice]");
    notice.textContent = locked ? `${lockReason} 未保存输入已保留，仅供核对。` : "";
    notice.hidden = !locked;
  }

  function set(html) {
    if (signal.aborted) return;
    const saved = new Set([...root.querySelectorAll("[data-trade-fold][open]")].map(row => row.dataset.tradeFold));
    const currentSettlement = root.querySelector(settlementSelector);
    if (settlementKey && currentSettlement && currentSettlement.open !== settlementsOpen) {
      saveSettlementDisclosure(currentSettlement.open);
    }
    const focus = document.activeElement;
    const settlementScroll = currentSettlement?.open ? currentSettlement.querySelector(".trade-scroll") : null;
    const settlementOffset = settlementScroll ? [settlementScroll.scrollLeft,settlementScroll.scrollTop] : null;
    const editorFocus = editor?.form.contains(focus) ? focus : null;
    const dirty = editor && [...editor.values].some(([name,value]) => editor.form.elements.namedItem(name)?.value !== value);
    const focused = root.querySelector("[data-trade-fold] > summary:focus")?.parentElement.dataset.tradeFold;
    const targetLink = root.contains(focus) ? focus.closest("a")?.getAttribute("href") : null;
    const targetAction = root.contains(focus) ? focus.closest("[data-trade-action]")?.dataset.tradeAction : null;
    const oldFeedback = root.querySelector("[data-trade-message]");
    const message = oldFeedback?.textContent ?? "";
    const error = oldFeedback?.dataset.error === "true";
    root.innerHTML = `<div class="trade-content"><p class="trade-message" data-trade-message aria-live="polite"></p>${html}</div>`;
    root.setAttribute("aria-busy","false");
    const replacement = root.querySelector(modifySelector);
    if (editor && (dirty || (replacement && editor.revision === detail.plan.revision))) {
      if (replacement) {
        if (editor.problem || planActionProblem(detail.plan,"modify",editor.revision)) {
          replacement.insertAdjacentHTML("beforebegin",`<h3>当前已保存条件</h3>${parameters(detail.plan)}`);
        }
        replacement.replaceWith(editor.form);
      } else {
        const conditions = root.querySelector('[data-trade-fold="conditions"] > .trade-fold-body');
        const readOnlyNote = conditions?.querySelector("[data-trade-condition-note]");
        if (readOnlyNote) readOnlyNote.outerHTML = "<h3>当前已保存条件</h3>";
        conditions?.append(editor.form);
      }
    } else {
      editor = replacement ? {form:replacement,revision:detail.plan.revision,problem:"",
        values:new Map([...replacement.querySelectorAll("input[name]")].map(input => [input.name,input.value]))} : null;
    }
    syncEditor();
    for (const row of root.querySelectorAll("[data-trade-fold]")) {
      if (saved.has(row.dataset.tradeFold) || row.dataset.tradeFold === settlementFold && settlementsOpen) row.open = true;
      if (row.dataset.tradeFold === focused) row.querySelector("summary")?.focus({preventScroll:true});
    }
    if (settlementOffset) {
      const scroll = root.querySelector(settlementSelector + " .trade-scroll");
      scroll?.scrollTo(...settlementOffset);
      if (focus === settlementScroll) scroll?.focus({preventScroll:true});
    }
    if (targetLink) [...root.querySelectorAll("a")].find(anchor => anchor.getAttribute("href") === targetLink)?.focus({preventScroll:true});
    if (targetAction) [...root.querySelectorAll("[data-trade-action]")]
      .find(button => button.dataset.tradeAction === targetAction)?.focus({preventScroll:true});
    if (editorFocus) {
      const input = editorFocus.name && editor?.form.elements.namedItem(editorFocus.name);
      const target = root.contains(editorFocus) && !editorFocus.disabled && !editorFocus.hidden
        ? editorFocus : input || root.querySelector('[data-trade-fold="conditions"] > summary');
      target?.focus({preventScroll:true});
    }
    feedback(message,error);
  }

  function show() {
    if (formPage && !canWrite()) return set(heading("交易终端","此操作需要本机所有者会话。",link("返回交易终端",home,"button")));
    if (newOpen || prefill) {
      const snapshot = opportunity?.opportunity;
      const source = snapshot ? {...snapshot,funding:Object.fromEntries(legs.map(key => [key,snapshot.legs?.[key]?.funding]))} : null;
      set(openForm(state,opportunity?.prefill,source,origin,Boolean(monitorId)));
      const form = root.querySelector("[data-trade-form]");
      if (monitorId) void refreshMonitorReference(form);
      schedulePreview(form,0);
      return;
    }
    if (planDetail) {
      if (workbench) rememberMarketOrigin(route.id,explicitOrigin);
      return set(planView(state,detail,canWrite(),referenceDepth,origin,
        planPath(route.id,origin === home ? null : origin),fundingTrend));
    }
    if (newClose) {
      if (detail.position?.can_close === true && Number(detail.position.quantity) > 0) {
        set(closeForm(state,detail,origin,fundingTrend));
        if (fundingTrend === null && detail.public_funding) void readFundingTrend();
        return;
      }
      const activeClose = detail.position?.active_close_id;
      return set(heading("当前无法新建平仓计划",
        activeClose ? "该持仓已有待确认或正在处理的平仓计划。" : "当前没有符合步长的双腿可平数量。",
        activeClose ? link("查看已有平仓计划",planPath(activeClose),"button") : link(returnLabel(origin),origin,"button"))
        + fullCloseGap(detail.position?.spot_custody));
    }
    if (positionDetail) return set(positionView(state,detail,canWrite(),referenceDepth,workbench));
    set(terminalView(state,tab,canWrite(),{workbench,history,holdingDetails}));
  }

  async function load({background = false, keepView = false} = {}) {
    if (signal.aborted) return;
    const reading = pendingLoad;
    if (reading) {
      if (background) return;
      await reading;
      if (signal.aborted) return;
      if (pendingLoad && pendingLoad !== reading) return pendingLoad;
    }
    if (!active()) {
      if (availability() !== "loading") set(heading("交易终端","本机交易终端暂不可用。",link(returnLabel(origin),origin,"button")));
      return;
    }
    const read = async () => {
      try {
        const [nextState,nextDetail,nextOpportunity] = await Promise.all([
          request("state",signal),
          planDetail || positionDetail ? request(resource,signal) : null,
          prefill ? request("opportunities/" + urlId(route.id),signal) : null,
        ]);
        if (signal.aborted || (background && deferRefresh())) return;
        if ((planDetail || positionDetail) && !nextDetail?.plan) throw new Error("计划详情暂不可用。");
        if (prefill && !nextOpportunity?.prefill?.legs) throw new Error("机会预填暂不可用。");
        if (tab === "positions" && !state) {
          state = nextState;
          show();
        }
        const nextHistory = tab === "history" ? await readHistory(nextState,historyPage,signal) : null;
        const nextHoldings = tab === "positions" ? await readHoldingDetails(nextState,holdingDetails,signal,background) : null;
        if (signal.aborted || (background && deferRefresh())) return;
        [state,detail,opportunity,history] = [nextState,nextDetail,nextOpportunity,nextHistory];
        if (nextHoldings) holdingDetails = nextHoldings;
        planReadProblem = "";
        if (tab === "positions" && pressingControl) {
          pendingHoldingRender = true;
          return true;
        }
        pendingHoldingRender = false;
        show();
        if (root.querySelector("[data-trade-message]")?.textContent === staleNotice) feedback("");
        return true;
      } catch (error) {
        if (signal.aborted) return;
        if (planDetail && detail) {
          planReadProblem = "当前计划读取失败，恢复后才能修改条件。";
          syncEditor();
        }
        if ((background || keepView || planDetail) && state) feedback(staleNotice,true);
        else set(heading(prefill ? "当前组合无法预填" : "交易终端暂不可用",error.message,
          buttons(actionButton("重新读取","refresh") + (route.name === "trade-terminal" && !route.id ? "" : link(returnLabel(origin),origin,"button")))));
      }
    };
    const loading = read();
    pendingLoad = loading;
    const loaded = await loading;
    if (pendingLoad === loading) pendingLoad = null;
    return loaded;
  }

  function deferRefresh() {
    return (busy && !reviewingPlan) || document.hidden || formPage || pressingControl
      || Boolean(root.querySelector("[data-trade-rename-dialog][open], [data-trade-spot-dialog][open]"));
  }

  function poll() {
    timer = setTimeout(async () => {
      if (awaitingCloseData && !document.hidden && !busy) {
        const form = root.querySelector('[data-trade-form="close"]');
        if (form) await updatePreview(form,true);
      } else if (!deferRefresh()) await load({background:true});
      if (!signal.aborted) poll();
    },pollInterval);
  }

  function quantityError(form, message) {
    const notice = form.querySelector("[data-trade-quantity-error]");
    if (!notice) return;
    notice.textContent = message;
    const input = form.elements.namedItem("quantity");
    if (message) input.setAttribute("aria-invalid","true");
    else input.removeAttribute("aria-invalid");
  }

  function updateMonitorReference(form, force = false, now = Date.now()) {
    const values = form?.querySelector("[data-trade-monitor-values]");
    if (!values) return;
    const original = opportunity?.prefill?.legs;
    const same = original && legs.every(key => ["venue","product","side","symbol"].every(name => {
      const value = form.elements.namedItem(name + "_" + key)?.value;
      return value?.trim().toUpperCase() === original[key]?.[name]?.toUpperCase();
    }));
    const status = !same ? "changed" : monitorReference?.status ?? "loading";
    if (!force && values.dataset.state === status) return;
    values.dataset.state = status;
    const reading = same && monitorReference?.watch ? renderMonitorReference(monitorReference.watch,monitorReference.market,
      route.id.split("|"),opportunity?.opportunity?.source,{available:status === "ready",now}) : null;
    const message = status === "changed" ? "双腿已修改。请从对应监控打开参考。" : status === "error" ? "监控参考暂不可用。" : "";
    form.querySelector("[data-trade-monitor-current]").innerHTML = reading?.current
      ?? `<span>${status === "loading" ? "正在读取监控采样…" : "监控价差 · 参考"}</span>`;
    values.innerHTML = reading?.detail ?? (message ? `<p class="trade-note">${esc(message)}</p>` : "");
  }

  function scheduleMonitorRefresh(form, displayedAt) {
    clearTimeout(monitorTimer);
    if (signal.aborted || !root.contains(form)) return;
    const next = monitorReference?.watch ? monitorObservation(monitorReference.watch,displayedAt).nextChange : null;
    monitorTimer = setTimeout(() => {
      const now = Date.now();
      updateMonitorReference(form,true,now);
      if (document.hidden) scheduleMonitorRefresh(form,now);
      else void refreshMonitorReference(form);
    },Math.min(45000,Math.max(0,(next ?? Infinity) - Date.now())));
  }

  async function refreshMonitorReference(form) {
    if (!monitorId || !form || readingMonitor || signal.aborted) return;
    clearTimeout(monitorTimer);
    readingMonitor = true;
    const button = form.querySelector('[data-trade-action="monitor-reference"]');
    if (button) button.disabled = true;
    const ids = route.id.split("|");
    const query = new URLSearchParams({long:ids[0],short:ids[1],history:"fast"});
    try {
      const [watch,market] = await Promise.all([
        request("/api/monitoring/v1/monitors/" + urlId(monitorId) + "?history=fast",signal),
        monitorReference?.market ?? request("/api/monitoring/v1/opportunity?" + query,signal).catch(() => null),
      ]);
      monitorReference = {status:"ready",watch,market};
    } catch {
      monitorReference = {...monitorReference,status:"error"};
    } finally {
      readingMonitor = false;
      if (button) button.disabled = false;
      if (!signal.aborted && root.contains(form)) {
        const now = Date.now();
        updateMonitorReference(form,true,now);
        scheduleMonitorRefresh(form,now);
      }
    }
  }

  if (monitorId) document.addEventListener("visibilitychange",() => {
    if (document.hidden) return;
    const form = root.querySelector("[data-trade-form]");
    updateMonitorReference(form,true);
    void refreshMonitorReference(form);
  },{signal});


  function schedulePreview(form, delay = 260) {
    if (monitorId) updateMonitorReference(form);
    clearTimeout(previewTimer);
    previewController?.abort();
    awaitingCloseData = false;
    if (!form || !formPage) return;
    if (newClose) {
      form.querySelector("[data-close-constraints-result]").hidden = true;
      form.querySelector("[data-close-left-warning]").hidden = true;
      form.querySelector('[value="confirm"]').textContent = "确认模拟平仓";
    }
    previewTimer = setTimeout(() => void updatePreview(form),delay);
  }

  async function updatePreview(form, background = false) {
    if (!root.contains(form) || signal.aborted) return;
    const output = form.querySelector("[data-trade-decision]");
    if (!output) return;
    const phase = newClose ? "CLOSE" : "OPEN";
    const read = key => form.elements.namedItem(key)?.value;
    const rule = {edge_bp:read("edge_bp"),floor_bp:read("floor_bp")};
    const unit = (newClose ? detail.position?.legs?.A?.symbol : read("symbol_A"))?.split("/")[0] ?? "";
    const quick = form.querySelector("[data-trade-quick-quote]");
    const showQuote = (snapshot, message) => {
      output.innerHTML = quotePanel(phase,snapshot,rule,unit,message);
      const constraints = snapshot?.close_constraints;
      const waiting = closeWaitingReason(constraints);
      if (newClose) {
        const limits = form.querySelector("[data-close-constraints-result]");
        limits.innerHTML = closeConstraintPanel(constraints,unit);
        limits.hidden = !limits.firstElementChild;
        const remainder = form.querySelector("[data-close-remainder]");
        if (knownNumber(constraints?.remaining_quantity)) remainder.innerHTML = spotAmount(constraints.remaining_quantity,unit);
        const warning = form.querySelector("[data-close-left-warning]");
        const residual = limits.querySelector("[data-close-residual-limit]");
        warning.textContent = waiting || (residual ? "本次完成后，余仓低于当前最小订单要求。" : "");
        warning.hidden = !warning.textContent;
        form.querySelector('[value="confirm"]').textContent = waiting ? "确认条件等待" : "确认模拟平仓";
      }
      const bp = snapshot?.quote?.bp;
      const meets = quoteMeets(bp,rule.edge_bp);
      quick.innerHTML = waiting || meets === null ? "" : `<span>当前 ${signed(bp,"BP",3)}</span><span>${meets ? "达到触发门槛" : "等待达标"}</span>`;
    };
    const summary = form.querySelector("[data-trade-leg-summary]");
    if (summary) summary.innerHTML = legs.map(key => legCard(key,Object.fromEntries(
      ["venue","product","side","symbol","account"].map(name => [name,read(name + "_" + key)])),state.accounts)).join("");
    const present = newClose ? "选择本次平仓数量后计算。" : "选择市场和金额后计算。";
    if ((newClose && knownNumber(read("quantity")) && Number(read("quantity")) === 0) || !form.checkValidity()) {
      showQuote(null,present);
      return;
    }
    let payload;
    try {
      payload = termsPayload(form,phase);
    } catch (error) {
      if (error.field === "quantity") {
        quantityError(form,error.message);
        showQuote(null,"调整平仓数量后计算。");
      } else showQuote(null,error.message);
      return;
    }
    if (!state.draft_quote_available) {
      showQuote(null,"预览暂不可用。保存草案后可在计划详情查看盘口。");
      return;
    }
    const controller = new AbortController();
    previewController = controller;
    if (!background) showQuote(null,"正在计算模拟盘口…");
    try {
      const path = newClose ? "positions/" + urlId(route.id) + "/preview" : "preview";
      const combined = AbortSignal.any([controller.signal,signal]);
      let snapshot;
      for (let attempt = 0; attempt < 5 && !combined.aborted; attempt++) {
        snapshot = await request(path,combined,payload);
        if (snapshot.price_source !== "PUBLIC_BOOK_PAPER" || snapshot.quote
          || !["等待两腿可用的公开盘口","公开盘口已过期，等待下一份有效盘口"].includes(snapshot.reason)) break;
        if (root.contains(form)) showQuote(snapshot);
        await new Promise(resolve => setTimeout(resolve,1000));
      }
      if (!combined.aborted && root.contains(form)) {
        showQuote(snapshot);
        awaitingCloseData = newClose && ["ACCOUNT_UNAVAILABLE","MARKET_UNAVAILABLE"].includes(snapshot?.close_constraints?.status);
      }
    } catch (error) {
      if (!background && !controller.signal.aborted && !signal.aborted && root.contains(form)) {
        showQuote(null,error.message);
      }
    }
  }

  function writeControls() {
    return [...root.querySelectorAll("button,input,select")].filter(control => !control.disabled);
  }

  async function saveOrConfirm(path, payload, confirmNow) {
    if (!canWrite() || busy) return;
    busy = true;
    const controls = writeControls();
    let savedId;
    try {
      if (confirmNow) {
        const current = newClose ? {...payload,name:detail.position.name,phase:"CLOSE",
          legs:Object.fromEntries(legs.map(key => [key,{...detail.position.legs[key],side:reverse(detail.position.legs[key].side)}]))}
          : {...payload,phase:"OPEN"};
        const closePreview = newClose && state.draft_quote_available
          ? await request("positions/" + urlId(route.id) + "/preview",signal,payload) : null;
        if (!await confirmChange(confirmationCopy("confirm",current,{},newClose ? detail.position : null,
          closePreview?.close_constraints),signal)) return;
      }
      controls.forEach(control => { control.disabled = true; });
      feedback(confirmNow ? "正在保存并确认本次模拟计划…" : "正在保存草案…");
      const result = await request(path,signal,payload,{"Idempotency-Key":draftKey(path,payload)});
      if (typeof result.id !== "string" || !result.id) throw new Error("草案回执暂不可用，请重试。");
      savedId = result.id;
      if (confirmNow) {
        const target = "plans/" + urlId(savedId);
        const {plan} = await request(target,signal);
        if (plan?.status === "DRAFT") {
          if (plan.revision !== 1) throw new Error("草案已更新。请打开草案核对后确认。");
          const confirmPath = target + "/confirm";
          const token = await confirmation(confirmPath,plan.revision,null,signal);
          await request(confirmPath,signal,{revision:plan.revision},{"X-Dashboard-Confirm":token});
        } else if (!plan?.confirmed_at) {
          throw new Error("未能核对确认结果。请打开已保存计划。");
        }
      }
      pendingDraft = null;
      ctx.navigate(planPath(savedId,origin === home ? null : origin));
    } catch (error) {
      if (!signal.aborted) {
        feedback(error.message,true);
        if (savedId) {
          const message = root.querySelector("[data-trade-message]");
          message?.insertAdjacentHTML("beforeend"," " + link("打开已保存计划",planPath(savedId,origin === home ? null : origin),"text-link"));
        }
      }
    } finally {
      controls.forEach(control => { control.disabled = false; });
      busy = false;
    }
  }

  async function mutate(path, payload, {action,revision = detail?.plan?.revision}) {
    if (!canWrite() || busy) return;
    const plan = detail?.plan;
    const groupAction = groupActions.has(action);
    const problem = planActionProblem(plan,action,revision,payload.group);
    if (problem) {
      feedback(problem,true);
      return;
    }
    busy = true;
    let controls = [];
    try {
      if (!groupAction) {
        const closeConstraints = action === "confirm" && plan.phase === "CLOSE" ? detail.close_constraints : null;
        reviewingPlan = true;
        const confirmed = await confirmChange(confirmationCopy(action,plan,payload,closeConstraints ? detail.position : null,
          closeConstraints),signal);
        reviewingPlan = false;
        if (!confirmed) return;
      }
      if (!await load()) return;
      const changed = canWrite() ? planActionProblem(detail?.plan,action,revision,payload.group) : "当前会话只能查看计划。";
      if (changed) {
        feedback(changed,true);
        return;
      }
      controls = writeControls();
      controls.forEach(control => { control.disabled = true; });
      feedback("正在处理…");
      const token = await confirmation(path,revision,action === "modify" || groupAction ? payload : null,signal);
      await request(path,signal,{...payload,revision},{"X-Dashboard-Confirm":token});
      if (signal.aborted) return;
      if (action === "modify") {
        editor = null;
        const edit = root.querySelector('[data-trade-fold="conditions"]');
        if (edit) edit.open = false;
      }
      await load();
      feedback(({confirm:"已确认本次计划。后台按已授权条件处理。",
        "check-original":"已请求核对本组原单。",
        "take-over":plan.recovery?.returning ? "已取消交回，继续由人工接管。" : "本组接管已记录。",
        "return-to-system":"已请求复核并交回本组。"})[action] ?? "操作已记录。");
    } catch (error) {
      if (!signal.aborted) {
        await load();
        feedback(error.message,true);
      }
    } finally {
      reviewingPlan = false;
      controls.forEach(control => { control.disabled = false; });
      syncEditor();
      busy = false;
    }
  }

  function editTicket(form, name) {
    if (newClose && ["close_percent","quantity"].includes(name)) {
      syncCloseSelection(form,name === "close_percent");
      quantityError(form,"");
    }
    if (root.querySelector('[data-trade-message][data-error="true"]')) feedback("");
    schedulePreview(form);
  }

  function openSpotLocation(action, opener) {
    const custody = detail?.position?.spot_custody ?? detail?.spot_custody;
    if (!positionDetail || !canWrite() || busy || !custody || root.querySelector("[data-trade-spot-dialog]")) return;
    if (custody.archived && action !== "spot-return") return;
    if (action.startsWith("spot-sim-") && !custody.movement_allowed) return;
    const menu = opener.closest("details");
    if (menu) menu.open = false;
    root.querySelector(".trade-content").insertAdjacentHTML("beforeend",spotLocationDialog(custody,action));
    const dialog = root.querySelector("[data-trade-spot-dialog]");
    dialog.addEventListener("cancel",event => {
      if (busy) event.preventDefault();
    });
    dialog.addEventListener("close",() => {
      dialog.remove();
      const target = menu?.querySelector("summary") ?? opener;
      target.focus({preventScroll:true});
    },{once:true});
    dialog.showModal();
  }

  async function saveSpotLocation(form) {
    const fields = new FormData(form);
    const notice = form.querySelector("[data-trade-spot-error]");
    const controls = [...form.querySelectorAll("input,select,button")];
    const operation = form.dataset.operation;
    try {
      const quantity = shiftDecimal(String(fields.get("quantity") ?? ""),0);
      if (Number(quantity) <= 0 || Number(quantity) > Number(form.dataset.maximum)) {
        throw new Error("数量须大于零，且不能超过当前可登记或模拟转移的数量。");
      }
      const payload = {action:operation, quantity, revision:Number(form.dataset.revision)};
      if (fields.has("note")) payload.note = String(fields.get("note")).trim();
      if (fields.has("destination")) payload.destination = String(fields.get("destination")).trim();
      if (fields.get("registration_id")) payload.registration_id = fields.get("registration_id");
      const path = "positions/" + urlId(route.id) + "/spot-custody";
      busy = true;
      controls.forEach(control => { control.disabled = true; });
      const result = await request(path,signal,payload,{"Idempotency-Key":draftKey(path,payload)});
      if (!Number.isSafeInteger(result.revision)) throw new Error("暂时无法核对保存结果，请重试。");
      pendingDraft = null;
      const dialog = form.closest("dialog");
      notice.textContent = "已保存，正在刷新持仓…";
      const loaded = await load({keepView:true});
      if (dialog.isConnected) dialog.close();
      if (loaded) feedback({REGISTER:"已登记现货去向。", RETURN:"已登记转回。",
        SIM_OUT:"模拟现货已转出。", SIM_IN:"模拟现货已到账。"}[operation]);
      else if (!signal.aborted) feedback("操作已保存，页面尚未更新。可刷新持仓。",true);
      root.querySelector("[data-trade-fold='spot-location-actions'] > summary")?.focus({preventScroll:true});
    } catch (error) {
      if (!signal.aborted) notice.textContent = error.message;
    } finally {
      controls.forEach(control => { control.disabled = false; });
      busy = false;
    }
  }

  root.addEventListener("change",event => {
    const {tradeVenue,tradeProduct} = event.target.dataset ?? {};
    if (tradeVenue) {
      const select = event.target.form.elements.namedItem("account_" + tradeVenue);
      const venue = event.target.value;
      select.innerHTML = accountOptions(state.accounts,venue,defaultAccount(state.accounts,venue));
    }
    if (tradeProduct) {
      const form = event.target.form;
      const fieldset = form.querySelector(`[data-trade-funding-field="${tradeProduct}"]`);
      const inventory = form.querySelector(`[data-trade-inventory-note="${tradeProduct}"]`);
      if (fieldset) fieldset.hidden = event.target.value !== "PERP";
      if (inventory) inventory.hidden = event.target.value !== "SPOT";
    }
    const form = event.target.form;
    if (form?.dataset.tradeForm === "spot-custody" && event.target.name === "registration_id") {
      const maximum = event.target.selectedOptions[0].dataset.maximum;
      form.dataset.maximum = maximum;
      form.elements.namedItem("quantity").value = form.dataset.operation === "RETURN" ? shiftDecimal(maximum,0,true) : "";
      form.querySelector("[data-spot-dialog-maximum]").textContent = shiftDecimal(maximum,0,true) + " " + form.dataset.asset;
    }
    if (form && formPage) editTicket(form,event.target.name);
  },{signal});

  root.addEventListener("input",event => {
    if (formPage && event.target.form && event.target.type !== "select-one") {
      editTicket(event.target.form,event.target.name);
    }
  },{signal});
  root.addEventListener("invalid",event => {
    const disclosure = event.target.closest?.("details");
    if (disclosure) disclosure.open = true;
  },{signal,capture:true});

  root.addEventListener("keydown",event => {
    const menu = event.target.closest?.("[data-trade-holding-actions][open]");
    if (!menu || event.key !== "Escape") return;
    menu.open = false;
    menu.querySelector("summary")?.focus({preventScroll:true});
  },{signal});

  // Keep a rendered link or button under the pointer until its click is
  // dispatched. A state response can otherwise replace the pressed node.
  root.addEventListener("pointerdown",event => {
    pressingControl = event.button === 0 && Boolean(event.target.closest?.("a,button,summary"));
  },{signal});
  const releaseControl = () => setTimeout(() => {
    pressingControl = false;
    if (signal.aborted || !pendingHoldingRender) return;
    pendingHoldingRender = false;
    show();
  },0);
  window.addEventListener("pointerup",releaseControl,{signal});
  window.addEventListener("pointercancel",releaseControl,{signal});
  window.addEventListener("blur",releaseControl,{signal});

  root.addEventListener("click",event => {
    const menu = root.querySelector("[data-trade-holding-actions][open]");
    if (menu && !menu.contains(event.target)) menu.open = false;
    const button = event.target.closest?.("[data-trade-action]");
    const action = button?.dataset.tradeAction;
    if (action === "refresh") return void load();
    if (action === "discard-edit" && !busy && editor?.problem) {
      editor = null;
      show();
      const target = editor?.form.querySelector("input") ?? root.querySelector('[data-trade-fold="conditions"] > summary');
      target?.focus({preventScroll:true});
      feedback("");
      return;
    }
    if (action === "monitor-reference") return void refreshMonitorReference(root.querySelector("[data-trade-form]"));
    if (action === "public-depth") return void readPublicDepth();
    if (action === "funding-history") return void readFundingTrend();
    if (action === "spot-cancel") return void root.querySelector("[data-trade-spot-dialog]")?.close();
    if (["spot-register","spot-return","spot-sim-out","spot-sim-in"].includes(action)) {
      return openSpotLocation(action,button);
    }
    if (action === "rename-position" || action === "cancel-rename") {
      const dialog = root.querySelector("[data-trade-rename-dialog]");
      if (action === "cancel-rename") dialog?.close();
      else if (!busy && canWrite() && dialog && !dialog.open) {
        if (menu) menu.open = false;
        const opener = menu?.querySelector("summary");
        dialog.addEventListener("close",() => opener?.focus({preventScroll:true}),{once:true});
        dialog.showModal();
      }
      return;
    }
    if (!list(detail?.plan?.available_actions).includes(action)) return;
    const payload = groupActions.has(action) ? {group:detail.plan.recovery?.group_id} : {};
    void mutate(resource + "/" + action,payload,{action});
  },{signal});

  root.addEventListener("toggle",event => {
    if (settlementKey && event.target.dataset.tradeFold === settlementFold) {
      saveSettlementDisclosure(event.target.open);
    }
    if (!planDetail || !event.target.open) return;
    if (event.target.hasAttribute("data-trade-plan-depth") && referenceDepth == null) void readPublicDepth();
    if (event.target.hasAttribute("data-trade-funding-history") && fundingTrend === null) void readFundingTrend();
  },{signal,capture:true});

  async function readFundingTrend() {
    if ((!planDetail && !newClose) || !detail?.public_funding || fundingTrend?.loading) return;
    const refresh = () => {
      const result = root.querySelector("[data-trade-funding-result]");
      if (result && !signal.aborted) result.innerHTML = fundingTrendResult(fundingTrend,detail.public_funding.source);
    };
    fundingTrend = {loading:true};
    refresh();
    try {
      fundingTrend = await planFundingHistory(detail.plan,signal);
    } catch {
      fundingTrend = {error:"资金费历史暂不可用，可重试"};
    }
    refresh();
  }

  async function readPublicDepth() {
    if (!detail?.public_depth_available) return;
    if (planDetail) {
      if (referenceDepth?.status === "LOADING") return;
      const unit = detail.plan.legs?.A?.symbol?.split("/")[0] ?? "";
      const refresh = () => {
        if (signal.aborted) return;
        const panel = root.querySelector("[data-trade-plan-depth]");
        if (!panel) return;
        panel.querySelector("[data-trade-depth-result]").innerHTML = planDepthResult(referenceDepth,unit);
        panel.querySelector("[data-trade-action=public-depth]").disabled = referenceDepth.status === "LOADING";
      };
      referenceDepth = {status:"LOADING"};
      refresh();
      try {
        referenceDepth = await request(resource + "/public-depth",signal);
      } catch (error) {
        referenceDepth = {status:"UNAVAILABLE",reason:error.message};
      }
      refresh();
      return;
    }
    if (busy) return;
    busy = true;
    try {
      feedback("正在读取公开盘口…");
      referenceDepth = await request(resource + (positionDetail ? "/exit-depth" : "/public-depth"),signal);
      show();
      feedback("");
    } catch (error) {
      if (!signal.aborted) feedback(error.message,true);
    } finally {
      busy = false;
    }
  }

  root.addEventListener("submit",event => {
    const kind = event.target.dataset.tradeForm;
    if (!kind) return;
    event.preventDefault();
    if (!canWrite() || busy) return;
    if (kind === "spot-custody") return void saveSpotLocation(event.target);
    if (kind === "rename-position" && positionDetail && detail?.position?.id === route.id) {
      const form = event.target;
      const notice = form.querySelector("[data-trade-rename-error]");
      const name = form.elements.namedItem("name").value.trim();
      if (!name || name.length > 60) {
        notice.textContent = "请输入 1 至 60 个字符。";
        return;
      }
      try {
        localStorage.setItem(holdingNameKey(route.id),name);
      } catch {
        notice.textContent = "当前浏览器无法保存持仓名称。";
        return;
      }
      form.closest("dialog").close();
      show();
      root.querySelector("[data-trade-holding-actions] > summary")?.focus({preventScroll:true});
      feedback("持仓名称已保存在当前浏览器。");
      return;
    }
    try {
      const confirmNow = event.submitter?.value === "confirm";
      if (kind === "open") void saveOrConfirm("plans",termsPayload(event.target,"OPEN"),confirmNow);
      if (kind === "close") void saveOrConfirm("positions/" + urlId(route.id) + "/close",
        termsPayload(event.target,"CLOSE"),confirmNow);
      if (kind === "modify" && editor?.form === event.target) {
        const plan = detail.plan;
        const problem = editor.problem || (planReadProblem && staleNotice) || planActionProblem(plan,"modify",editor.revision);
        if (problem) {
          feedback(problem,true);
          return;
        }
        void mutate(resource + "/modify",termsPayload(event.target,plan.phase,plan),{action:"modify",revision:editor.revision});
      }
    } catch (error) {
      if (error.field === "quantity") quantityError(event.target,error.message);
      else feedback(error.message,true);
    }
  },{signal});

  root.replaceChildren();
  set(heading(terminalTitle(tab,workbench),"正在读取本机数据。"));
  root.setAttribute("aria-busy","true");
  void load();
  if ((!formPage || newClose) && tab !== "history") poll();
}
