import { dashboardAccess, dashboardFetch } from "./dashboard-auth.mjs";
import { badge, confirmChange, esc, heading, link, panel, time, urlId, venueNames as venues } from "./ui.mjs";
import { capitalLimit, venueLimit } from "./m4-permissions.mjs";
import {balanceMarkup,reasonText} from "./m4-launch.mjs";
import { progressFacts } from "./local-operations.mjs";
import {blankPair,capturePair,customId,legTitle,pairEditor,pairFacts,pairOutline,searchMarkets} from "./custom-live-strategy.mjs";
import {liveCards,refreshLiveCards} from "./live-strategy-cards.mjs";
import {paintStrategyMarket,stopTrendClock,updateStrategyMarket} from "./strategy-market.mjs";
import {nextRunExpiry,nextRunRead,runReadError,strategyRunState,strategyRunStatus} from "./strategy-run-status.mjs";

const api = "/api/operations/v1/live-strategies";
const base = "#live-strategies";
const accounts = "#account-management";
const idPattern = /^ls-[a-f0-9]{32}$/;
const backKey = "alpha.live-strategy.account-return";
const newCredentialKey = "alpha.live-strategy.new-credential";
const legReturnKey = "alpha.live-strategy.account-leg";
const session = new Map();
const statusNames = {DRAFT:"草稿",SUBMITTING:"正在提交",PENDING:"等待执行回执",ACTIVE:"已确认开启",BLOCKED:"未开启"};
const productName = product => ({SPOT:"现货",PERPETUAL:"永续合约"})[product] ?? product;
const limits = {maxRoundLossUsdt:"单轮损失上限",maxDailyLossUsdt:"每日损失上限"};
let current = null;
let requestedReview = null;
let boardReview = null;

export function reviewBoardDraft(item) {
  boardReview={id:item.id,revision:item.revision,until:Date.now()+15000};
  location.hash=path(item.id);
}

function cached(key) {
  try { return JSON.parse(sessionStorage.getItem(key)) ?? session.get(key); } catch { return session.get(key); }
}
function remember(key, value) {
  if (value == null) session.delete(key); else session.set(key,value);
  try {
    if (value == null) sessionStorage.removeItem(key); else sessionStorage.setItem(key,JSON.stringify(value));
  } catch { /* This tab still retains the draft in memory. */ }
}
const path = id => id ? `${base}/${id}` : base;
function draftPath(route) {
  if (route.name !== "live-strategies" || !(route.id === "new" || idPattern.test(route.id))) return null;
  if (route.id==="new" && route.tab==="custom") return path("new")+"/custom";
  if (route.id==="new" && route.monitorOrigin) return path("new")+"/watch/"+route.monitorOrigin.id+"/"+route.monitorOrigin.version;
  return path(route.id) + (["edit","copy"].includes(route.tab) && route.id !== "new" ? "/"+route.tab : "");
}
export function trackAccountReturn(previous, next) {
  if (["account-detail","account-management","account-center"].includes(next.name)) {
    const back = draftPath(previous);
    if (back) { remember(backKey,back); remember(newCredentialKey,null); }
  } else {
    remember(backKey,null);
    remember(newCredentialKey,null);
    remember(legReturnKey,null);
  }
}
export function accountReturn() {
  const value = cached(backKey);
  return typeof value === "string" && /^#live-strategies\/(?:new(?:\/custom|\/watch\/m-[a-f0-9]{32}\/[1-9]\d{0,14})?|ls-[a-f0-9]{32}(?:\/(?:edit|copy))?)$/.test(value) ? value : null;
}

export function noteNewCredential(back, venue, account, credentialId) {
  const target=cached(legReturnKey);
  const pair=target?.back===back && target.marketId?.split("/")[0]===venue;
  const draft = typeof back === "string" && back===accountReturn() &&
    (pair || /^#live-strategies\/(new|ls-[a-f0-9]{32}\/edit)$/.test(back));
  const row = account.credentials?.find(item=>item.id === credentialId);
  if (!draft || !row || venue !== account.account?.venue ||
      !Object.hasOwn(venues,venue) || !/^ac-[a-f0-9]{32}$/.test(account.account.id) ||
      !/^ak-[a-f0-9]{32}$/.test(row.id) || !Number.isSafeInteger(row.generation)) return;
  remember(newCredentialKey,{back,target:pair?target:null,leg:{venue,accountId:account.account.id,credentialId:row.id,generation:row.generation}});
}

export function credentialForDraft(account, credentials) {
  const saved = cached(newCredentialKey);
  if (!saved || saved.back !== accountReturn() || saved.leg.accountId !== account?.id || saved.leg.venue !== account.venue) return null;
  const row = credentials?.find(item=>item.id === saved.leg.credentialId && item.generation === saved.leg.generation);
  if (row?.state !== "ACTIVE") return null;
  return saved;
}

export function pickNewCredential(selection) {
  const parts=selection.back.split("/");
  const suffix=parts[2]==="custom"?".custom":parts[2]==="watch"?".watch."+parts[3]+"."+parts[4]:"";
  const key = "alpha.live-strategy.draft." + parts[1]+suffix;
  const form = cached(key);
  if (!form?.draft || form.attempt?.submitted || form.draft.source || !Array.isArray(form.draft.legs)) return false;
  if (form.draft.templateId===customId) {
    const target=selection.target, leg=target && form.draft.legs[target.index];
    if (!leg || leg.marketId!==target.marketId || leg.marketId.split("/")[0]!==selection.leg.venue) return false;
    Object.assign(leg,selection.leg);
  } else {
    if (form.draft.legs.some(leg=>leg.venue===selection.leg.venue)) return false;
    form.draft.legs.push(selection.leg);
  }
  remember(key,{...form,attempt:null});
  remember(newCredentialKey,null);
  return true;
}
function credentialPath(leg) {
  if (!/^ac-[a-f0-9]{32}$/.test(leg?.accountId)) return accounts;
  return `#account-detail/${leg.accountId}/credential` +
    (/^ak-[a-f0-9]{32}$/.test(leg.credentialId) ? "/" + leg.credentialId : "");
}
function internalAction(value) {
  if (typeof value !== "string") return null;
  if (/^#(?:account-management|account-detail\/ac-[a-f0-9]{32}\/credential(?:\/ak-[a-f0-9]{32})?|system|overview\/live|group\/grp-[0-9a-f]{20}|strategy\/[a-z0-9_-]+\/rules)$/.test(value)) return value;
  return /^\/openai(?:#[a-z0-9-]+)?$/.test(value) ? value : null;
}
const primary = (label,href) => link(label,href,"strategy-button strategy-button--primary");
const button = (key,label,main=false) => `<button type="button" class="strategy-button${main ? " strategy-button--primary" : ""}" data-live-action="${key}">${esc(label)}</button>`;
const amount = val => val === "" || val == null ? "未填写" : `${val} USDT`;
const facts = rows => `<dl class="live-facts">${rows.map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>`;
const choiceLabel = item => item ? `${item.accountName} · ${item.credentialName} · 第 ${item.generation} 版` : "当前账户目录暂不可读";
const accountEntry = venue => accounts + "/" + venue + "/strategy-credential";
const preparing = detail => detail?.preparation ? detail.preparation.status === "PREPARING" :
  detail?.checks?.some(row=>row.id === "execution" && row.code === "PREPARING");
const unavailableChoice = row => row.state && row.state !== "ACTIVE" ? "已停用" : "";
const sameLeg = (a,b) => a && b && a.venue === b.venue && a.accountId === b.accountId && a.credentialId === b.credentialId && a.generation === b.generation;
const stateBadge = value => badge(({DRAFT:"DISABLED",ACTIVE:"INFO",PENDING:"PENDING",SUBMITTING:"PENDING"})[value] ?? "UNKNOWN",statusNames[value] ?? "状态待核对");
function sourceLink(s,ref) {
  const original = s.catalog.strategies.find(row=>row.id===ref.id && row.revision===ref.revision);
  return `<div class="workspace-rows"><a class="workspace-row" href="${esc(path(ref.id))}">
    <span><strong>${esc(original?.name ?? "原策略")}</strong><small>第 ${esc(ref.revision)} 版开启回执</small></span><span aria-hidden="true">›</span></a></div>`;
}
function emptyDraft(catalog) {
  return {name:"",templateId:catalog.templates.find(t=>t.id==="openai-spot-inventory")?.id ?? "",legs:[],
    settings:{buyOn:[],totalCapitalUsdt:"",maxLegUsdt:"",quoteByVenue:{},riskLimits:{}}};
}
function formSeed(strategy) {
  const {name,templateId,legs,settings} = strategy;
  if (templateId===customId) return {name,templateId,legs:structuredClone(legs),settings:structuredClone(settings),...(strategy.origin?{origin:strategy.origin}:{})};
  return {name,templateId,legs:legs.filter(row=>row.credentialId).map(({venue,accountId,credentialId,generation})=>
    ({venue,accountId,credentialId,generation})),settings:structuredClone(settings),...(strategy.source ? {source:strategy.source} : {})};
}

async function request(s, suffix="", payload, confirmation) {
  const headers = {};
  if (payload) headers["Content-Type"] = "application/json";
  if (confirmation) headers["X-Dashboard-Confirm"] = confirmation;
  const signal=AbortSignal.any([s.controller.signal,AbortSignal.timeout(suffix.endsWith("/verify-accounts") ? 65000 : 15000)]);
  let response;
  try {
    response=await dashboardFetch(api + suffix,{method:payload ? "POST" : "GET",headers,
      body:payload ? JSON.stringify(payload) : undefined,signal});
  } catch (error) {
    if (!s.controller.signal.aborted && (error instanceof TypeError || ["NetworkError","TimeoutError"].includes(error.name))) {
      throw new Error(payload ? "暂未收到本机回执。连接恢复后，请先查看策略状态。" :
        "暂时无法读取本机策略。请在连接恢复后刷新状态。");
    }
    throw error;
  }
  const data = await response.json().catch(()=>null);
  if (!response.ok) {
    const message = typeof data?.message === "string" ? data.message :
      typeof data?.error === "string" ? data.error : `本机暂时无法完成请求（${response.status}）。`;
    throw Object.assign(new Error(message),{httpStatus:response.status});
  }
  if (!data || typeof data !== "object") throw new Error("本机返回的数据不完整，请重新读取。");
  return data;
}

function draftChecks(detail) { return detail.checks ?? []; }
function canReview(detail) {
  return detail?.strategy.status === "DRAFT" && detail.canReview === true;
}
function canViewConfirmation(detail) {
  return detail?.strategy.status === "DRAFT" && (detail.canViewConfirmation || canReview(detail));
}
function requirements(s) {
  if (s.scopeStale) return panel("开启前核验","<p>正在等待本机最新的账户与策略状态。</p>",
    {action:button("refresh","刷新状态")});
  const checks = draftChecks(s.detail).filter(item=>!(item.id === "execution" && item.state !== "PASS" && s.detail.canViewConfirmation));
  const row = item => {
    const ok = item.state === "PASS";
    let url = internalAction(item.href);
    if (item.code === "INSTALL_PACKAGE_MISSING" || !s.native && (url?.startsWith("#strategy/") ||
        url?.startsWith("#group/") || url==="#overview/live" || url?.startsWith("/openai"))) url = null;
    let label = url?.startsWith("#account-detail") ? "核对这组凭据" : url?.startsWith("#group/") ? "处理原交易组" : "前往处理";
    const venue=item.venue ?? item.id;
    if (url === accounts && Object.hasOwn(venues,venue)) {
      const hasChoice = s.catalog.accounts.some(c=>c.venue===venue && !unavailableChoice(c));
      url = hasChoice ? path(s.detail.strategy.id)+"/edit" : accountEntry(venue);
      label = hasChoice ? "选择账户与凭据" : "录入 "+venues[venue]+" 账户";
    } else if (item.code === "CREDENTIAL_CHANGED" || item.code === "CREDENTIAL_MISSING" || item.code === "VENUE_CHANGED") {
      url = path(s.detail.strategy.id)+"/edit"; label = "重新选择凭据";
    } else if (item.id === "settings" && !ok) {
      url = path(s.detail.strategy.id)+"/edit"; label = "编辑策略设置";
    } else if (item.code === "REPLACEMENT_CREDENTIAL_REQUIRED" && !ok) {
      url = path(s.detail.strategy.id)+"/edit"; label = "选择新凭据";
    } else if (["INSTALL_RISK_REQUIRED","WORKSPACE_INITIAL_LIMITS_REQUIRED"].includes(item.code) && !ok) {
      url = path(s.detail.strategy.id)+"/edit/risk"; label = "填写风险额度";
    } else if (["PRODUCTION_STRATEGY_CAPITAL_LIMIT","PRODUCTION_CAPITAL_LIMIT"].includes(item.code) && !ok
               && s.detail.strategy.status === "DRAFT" && !s.detail.strategy.source) {
      url = path(s.detail.strategy.id)+"/edit"; label = "编辑策略额度";
    }
    const prepare = item.action === "prepare" && !ok && !preparing(s.detail) && s.detail.strategy.status === "DRAFT";
    const legacy = item.code === "LEGACY_INSTALL_REQUIRED";
    const prior = legacy && location.hostname === "127.0.0.1" && location.port === "8814"
      ? '<a class="strategy-link" target="_blank" rel="noopener noreferrer" href="http://127.0.0.1:8913/">打开原工作台</a>' : "";
    const prepareLabel = s.detail.preparation?.status==="BLOCKED" ? "重新准备执行服务" :
      legacy ? "交接本机执行服务" : s.detail.strategy.source ? "重新准备已选凭据" : "准备实盘执行服务";
    const testIssue = s.detail.accountTests?.[item.id];
    return `<li class="live-check" data-check="${esc(item.id)}" data-state="${ok ? "pass" : "blocked"}">
      <span class="live-check-mark" aria-label="${ok ? "通过" : "待处理"}">${ok ? "✓" : "!"}</span>
      <div><strong>${esc(item.label)}</strong><p>${esc(item.message)}</p>${testIssue ? `<p class="account-caution">本次复测未完成 · ${esc(testIssue)}</p>` : ""}${prior}</div>${prepare ? button("prepare",prepareLabel) : url && !ok ? link(label,url,"strategy-link") : ""}</li>`;
  };
  const blocked = checks.filter(item=>item.state !== "PASS" || s.detail.accountTests?.[item.id]);
  const passed = checks.filter(item=>item.state === "PASS" && !s.detail.accountTests?.[item.id]);
  const waiting = blocked.filter(item=>item.code === "SCOPE_INCOMPLETE");
  const actionable = blocked.filter(item=>item.code !== "SCOPE_INCOMPLETE");
  return panel("开启前核验", (actionable.length ? `<ul class="live-checks">${actionable.map(row).join("")}</ul>` : "") +
    (waiting.length ? `<details class="strategy-details"><summary>等待前一步完成</summary><ul class="live-checks">${waiting.map(row).join("")}</ul></details>` : "") +
    (passed.length ? `<details class="strategy-details"><summary>${passed.length} 项已通过</summary><ul class="live-checks">${passed.map(row).join("")}</ul></details>` : "") +
    (!checks.length ? "<p>尚未取得核验结果。</p>" : ""), {action:button("refresh","刷新状态")});
}

const bpNumber = new Intl.NumberFormat("zh-CN",{maximumFractionDigits:2,useGrouping:false});
const bp = value => value != null && value !== "" && Number.isFinite(Number(value)) ? bpNumber.format(Number(value))+" BP" : "待估算";
function quoteFacts(preview) {
  return (preview?.directions ?? []).filter(row=>row.netEdgeBp != null && row.inventoryThresholdBp != null).map(row=>[
    "买 "+venues[row.buy_venue]+" · 卖 "+venues[row.sell_venue],
    "预计 "+bp(row.netEdgeBp)+"，入场须高于 "+bp(row.inventoryThresholdBp),
  ]);
}
function inventoryRule(policy,preview=null,editing=false,running=false) {
  if (policy?.type !== "DYNAMIC_INVENTORY_BP") return "";
  const percent = new Intl.NumberFormat("zh-CN",{style:"percent",maximumFractionDigits:2});
  const edge = bp => percent.format(Number(bp)/10000);
  const split = fraction => {
    const bitget = Math.round(100*Number(fraction));
    return `${bitget}:${100-bitget}`;
  };
  const range = policy.parameters;
  const quotes = quoteFacts(preview);
  const hedge = policy.hedge;
  const examples = policy.examples.map(row => {
    const buy = venues[row.buyOn], sell = venues[row.buyOn === "gate" ? "bitget" : "gate"];
    return `<div class="strategy-inventory"><strong>买 ${esc(buy)}，卖 ${esc(sell)}</strong>
      <span>${esc(split(row.bitgetBefore))} → ${esc(split(row.bitgetAfter))}</span>
      <meter min="0" max="1" value="${esc(row.bitgetAfter)}" aria-label="示例成交后 Bitget 库存占比"></meter>
      <small>入场门槛约 ${esc(bp(row.thresholdBp))}（${esc(edge(row.thresholdBp))}）</small></div>`;
  }).join("");
  return panel("下单与配平",`<div data-quote-preview>${running ? "" : quotes.length ? `<p>已保存配置的盘口估算 · ${esc(time(preview.observedAtMs))}（北京时间）</p>${facts(quotes)}` :
    '<p>预计净价差按两边能成交的价格、数量和手续费计算。取得这份策略的账户与盘口后显示估算。</p>'}</div>
    ${facts([["本笔入场门槛",bp(range.min_bp)+" 至 "+bp(range.max_bp)+"，预计净价差须高于该笔门槛"],
    ...(!hedge ? [["配平方式","沿用首腿下单时的另一腿限价"]] : editing ? [] : [["补腿最低净价差",hedge.floorBp+" BP"]])])}
    ${hedge ? `<p>首腿成交后按原限价挂另一腿。挂单确认满 ${esc(hedge.repriceWaitMs/1000)} 秒后，整组预计扣费净价差达到所设 BP 才可改价。1 BP 等于 0.01%。</p>` : ""}
    <details class="strategy-details" data-inventory-examples><summary>库存如何决定买卖 · 查看双向示例</summary><p>按 Bitget ∶ Gate 的持币数量计算。成交后更接近各半或偏离程度持平，门槛为 ${esc(bp(range.min_bp))}。库存更偏向一边时门槛升高。1 BP 等于 0.01%。</p>
    <div class="live-legs">${examples}</div></details>`);
}

function allocationChart(container, amounts) {
  if (!container) return;
  const names = ["bitget","gate"];
  const values = names.map(venue=>amounts?.[venue] ?? "");
  const valid = values.every(value=>/^(?:0|[1-9]\d{0,8})(?:\.\d{1,8})?$/.test(value));
  const total = valid ? Number(values[0]) + Number(values[1]) : 0;
  container.hidden = total <= 0;
  if (container.hidden) return;
  const percent = Math.round(100 * Number(values[0]) / total);
  container.querySelector(".allocation-track").style.setProperty("--bitget",percent+"%");
  container.querySelector("[data-allocation-bitget]").textContent = "Bitget "+percent+"%";
  container.querySelector("[data-allocation-gate]").textContent = "Gate "+(100-percent)+"%";
}

function outline(s) {
  if (s.detail.strategy.templateId===customId) return pairOutline(s);
  const {strategy,runtimeLimits} = s.detail;
  const {settings} = strategy;
  return panel("市场与账户",`<div class="live-legs">${strategy.legs.map(leg=>{
    const choice = s.catalog.accounts.find(c=>sameLeg(c,leg));
    const selected = !leg.credentialId ? "尚未选择" : choice ? choiceLabel(choice) : `原选凭据第 ${leg.generation} 版，需重新核对`;
    return `<article class="live-leg"><h3>${esc(venues[leg.venue])} <small>${esc(productName(leg.product))}</small></h3><strong>${esc(leg.symbol)}</strong>
      ${facts([["账户与凭据",selected],["交易所额度",venueLimit(settings.quoteByVenue[leg.venue])]])}</article>`;
  }).join("")}</div>`) + panel("策略范围",facts([
    ["允许买入",settings.buyOn.map(v=>venues[v]).join("、") || "尚未选择"],
    ["策略总额度",capitalLimit(settings.totalCapitalUsdt)],["每腿上限",amount(settings.maxLegUsdt)],
    ...Object.entries(limits).filter(([k])=>settings.riskLimits?.[k]).map(([k,label])=>[label,amount(settings.riskLimits[k])]),
  ]) + (Object.keys(limits).some(k=>runtimeLimits?.[k] != null) ? `<h3>执行服务已核对的风控</h3>${facts(Object.entries(limits).filter(([k])=>runtimeLimits[k] != null).map(([k,label])=>[label,amount(runtimeLimits[k])]))}` : ""));
}

function directory(s) {
  return heading("我的策略","",primary("新建双腿策略",path("new")+"/custom")+link("库存策略模板",path("new"),"strategy-button")) +
    '<div data-live-cards aria-label="实盘策略">'+liveCards(s.catalog)+'</div>'+
    '<details class="strategy-details"><summary>策略资料</summary><nav class="strategy-tabbar" aria-label="策略资料">'+
    link("策略库","#library")+link("研究策略目录","#strategies/research")+'</nav></details>';
}

async function pollCards(s) {
  if (current!==s || s.route.id || s.readingCards || document.hidden) return;
  clearTimeout(s.timer);
  s.readingCards=true;
  try {
    const data=await request(s);
    if (current!==s) return;
    s.catalog=data;s.cardOffline=false;
  } catch (error) {
    if (current===s) s.cardOffline=runReadError(error);
  } finally {
    s.readingCards=false;
    if (current===s) {showCardStates(s);s.timer=setTimeout(()=>void pollCards(s),nextRunRead(s.catalog?.strategies));}
  }
}

function showCardStates(s) {
  const target=s.root.querySelector("[data-live-cards]");
  if (!target || !s.catalog) return;
  const options={online:navigator.onLine!==false,readError:s.cardOffline};
  refreshLiveCards(target,s.catalog,{...options,pressed:s.cardPressed});
  clearTimeout(s.expires);
  if (options.online) s.expires=nextRunExpiry(s.catalog.strategies,()=>{if(current===s) showCardStates(s);});
}

function editor(s) {
  if (s.draft.templateId===customId) return pairEditor(s);
  const f = s.draft, model = s.catalog.templates.find(x=>x.id === f.templateId), copy = s.route.tab==="copy", locked = Boolean(f.source);
  const existing = Boolean(s.detail) && !copy;
  const policy = s.detail?.entryPolicy ?? model?.entryPolicy;
  const floorField = policy?.hedge ? `<label>补腿最低净价差（BP）<input name="hedgeFloorBp" inputmode="decimal" required
    value="${esc(f.settings.hedgeFloorBp ?? policy.hedge.floorBp)}" maxlength="18" autocomplete="off"
    pattern="(?:0|[1-9][0-9]{0,8})(?:[.][0-9]{1,8})?" title="填写非负 BP 数值，最多 8 位小数" ${locked ? "readonly" : ""}>
    <small>补腿改价后，整组交易至少要保留的扣费净价差。1 BP 等于 0.01%。</small></label>` : "";
  const select = model
    ? `<div class="live-fixed-market"><span>交易市场组合</span><strong>${esc(model.name)}</strong><input type="hidden" name="templateId" value="${esc(model.id)}"></div>`
    : `<label>交易市场组合<select name="templateId" ${locked ? "disabled" : "required"}><option value="">选择市场组合</option>${s.catalog.templates.map(t=>
    `<option value="${esc(t.id)}" ${t.id === f.templateId ? "selected" : ""}>${esc(t.name)}</option>`).join("")}</select></label>`;
  const money = (name,label,value,placeholder="") => `<label>${esc(label)}<input name="${esc(name)}" inputmode="decimal" maxlength="20" value="${esc(value ?? "")}" placeholder="${esc(placeholder)}" autocomplete="off"
    pattern="(?:0|[1-9][0-9]{0,8})(?:[.][0-9]{1,8})?" title="填写非负金额，最多 9 位整数和 8 位小数" ${locked ? "readonly" : ""}></label>`;
  const inheritedRisk = locked && !Object.keys(limits).some(k=>f.settings.riskLimits?.[k]);
  const risks = inheritedRisk ? "<p>沿用本机已核对的风控额度。准备新凭据后可在复核单查看。</p>" :
    `${locked ? "" : '<p class="strategy-guide">首次准备执行服务时填写单轮和每日亏损上限。</p>'}<div class="live-inputs">${Object.keys(limits).map(key=>money(key,limits[key]+"（USDT）",f.settings.riskLimits?.[key])).join("")}</div>`;
  const legFields = market => {
    const venue = market.venue, chosen = f.legs.find(a=>a.venue === venue);
    const available = s.catalog.accounts.filter(a=>a.venue === venue && (!locked || a.accountId===chosen?.accountId));
    const missing = Boolean(chosen) && !available.some(a=>sameLeg(a,chosen));
    return `<article class="live-leg" data-live-leg="${esc(venue)}"><h3>${esc(venues[venue])} <small>${esc(productName(market.product))}</small></h3>
      <strong>${esc(market.symbol)}</strong><label>账户与 API 凭据<select name="leg-${esc(venue)}"><option value="" ${locked ? "disabled" : ""}>选择已录入的凭据</option>
      ${missing ? `<option selected value="previous">当前目录未找到原选第 ${esc(chosen.generation)} 版，请核对</option>` : ""}
      ${available.map(a=>`<option value="${s.catalog.accounts.indexOf(a)}" ${sameLeg(a,chosen) ? "selected" : unavailableChoice(a) ? "disabled" : ""}>${esc(choiceLabel(a))}${unavailableChoice(a) ? " · "+esc(unavailableChoice(a)) : ""}</option>`).join("")}</select></label>
      ${link(chosen ? locked ? "核对或替换这组 API" : "查看这组凭据" : "录入 "+venues[venue]+" 账户",chosen ? credentialPath(chosen) : accountEntry(venue),"strategy-link")}
      ${money("quote-"+venue,"交易所额度（选填，USDT）",f.settings.quoteByVenue[venue],"不限")}
      <label class="strategy-check"><input type="checkbox" name="buy-${esc(venue)}" ${f.settings.buyOn.includes(venue) ? "checked" : ""} ${locked ? "disabled" : ""}>允许从 ${esc(venues[venue])} 买入</label></article>`;
  };
  return heading(locked ? "换用 API 凭据" : existing ? "编辑实盘策略" : "新建实盘策略",locked ? "原市场、账户和额度已保留。选好新凭据后，需再次复核并由你确认开启。" : s.catalog.installationBlocker?.message || "保存后可逐项补全账户权限和执行条件。") +
    link(copy ? "‹ 返回原开启记录" : existing ? "‹ 返回策略详情" : "‹ 实盘策略",path(s.detail?.strategy.id),"strategy-back") +
    `<form class="strategy-form live-form" data-live-form>${panel("策略设置",`<div class="live-inputs"><label>策略名称<input name="name" required maxlength="64" value="${esc(f.name)}" autocomplete="off"></label>${select}${floorField}</div>`)}
      ${model ? panel("两腿账户与市场",`${s.catalog.accountsMessage ? `<p>${esc(s.catalog.accountsMessage)}</p>` : ""}
        <div class="live-legs">${model.legs.map(legFields).join("")}</div>
        <figure class="allocation-chart" data-allocation hidden><figcaption>两地资金分配</figcaption>
          <div class="allocation-track" aria-hidden="true"></div><div class="allocation-labels"><span data-allocation-bitget></span><span data-allocation-gate></span></div></figure>`) +
        panel("策略额度",`<div class="live-inputs">${money("maxLegUsdt","每腿上限（USDT）",f.settings.maxLegUsdt)}</div>
          <p class="strategy-guide">每腿可填 ${esc(model.minLegUsdt)} 至 ${esc(model.maxLegUsdt)} USDT。</p>
          <details class="strategy-details" data-live-details="total"${f.settings.totalCapitalUsdt ? " open" : ""}><summary>策略总额度（选填）</summary>
          <div class="live-inputs">${money("totalCapitalUsdt","策略总额度（选填，USDT）",f.settings.totalCapitalUsdt)}</div>
          <p class="strategy-guide">填写后会一并计入两地分配和现有库存估值。留空时按两地分配、每腿上限和风控额度执行。</p></details>
          <details class="strategy-details" data-live-details="risk"${s.route.editSection === "risk" ? " open" : ""}><summary>亏损上限</summary>
          ${risks}</details>`) + inventoryRule(policy,existing && !s.quoteEdited ? s.detail.quotePreview : null,true) : ""}
      <div class="actions">${s.conflict ? button("replace","载入已保存版本") : `<button type="submit" class="strategy-button strategy-button--primary">${copy ? "保存为新草稿" : "保存草稿"}</button>`}</div></form>`;
}

function validReview(s) {
  const r = s.detail?.review;
  return !s.scopeStale && canReview(s.detail) &&
    typeof r?.id === "string" && typeof r.confirmation === "string" && r.confirmation.length > 0 && Number.isSafeInteger(r.expiresAt) && r.expiresAt > Date.now();
}

const money = new Intl.NumberFormat("zh-CN",{maximumFractionDigits:2});
function showEquity(s) {
  const target = s.root.querySelector("[data-strategy-equity]");
  if (!target) return;
  const item = s.detail.strategy, curve = s.equityUnavailable ? null : s.curve ?? s.ctx.state.strategyEquity;
  const scoped = curve?.id === item.id && curve.revision === item.revision;
  const now = Date.now();
  const verifiedPoints = rows => {
    const points = [];
    for (const p of Array.isArray(rows) ? rows : []) {
      if (Number.isSafeInteger(p?.atMs) && p.atMs > (points.at(-1)?.atMs ?? 0) && p.atMs <= now &&
          typeof p.valueUsdt === "string" && p.valueUsdt !== "" && Number.isFinite(Number(p.valueUsdt))) points.push(p);
    }
    return points;
  };
  const markTime = stamp => new Date(stamp).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",month:"numeric",
    day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false});
  const waiting = scoped ? ({
    OPEN_GROUP:"本组仍有委托或余量，结清后再记估值。",ACCOUNT:"正在等两地账户和余额核对。",
    EXECUTION_OR_MARKET:"正在等执行服务和两地盘口恢复。",OPENING_OR_FEES:"期初资金或费用尚未核清。",
    ORIGINAL_OR_FEES:"正在核对本策略原单的成交和手续费。"
  })[curve.waitingFor] : null;
  const series = (label, points) => {
    const last = points.at(-1);
    let html = `<p>${esc(label)} <strong>${esc(money.format(last.valueUsdt))} USDT</strong> · ${esc(markTime(last.atMs))}（北京时间）</p>`;
    if (points.length === 1) return html+"<p>已记录首个估值点，取得第二个点后显示曲线。</p>";
    const first = points[0], values = points.map(p=>Number(p.valueUsdt));
    const low = Math.min(...values), high = Math.max(...values), duration = last.atMs-first.atMs;
    const xy = p=>[4+592*(p.atMs-first.atMs)/duration,high===low ? 40 : 76-72*(p.valueUsdt-low)/(high-low)];
    const paths = [], dots = [];
    for (let i=0; i<points.length; i++) {
      const [x,y] = xy(points[i]);
      if (!i || points[i].atMs-points[i-1].atMs > 2*3600000) paths.push([]);
      paths.at(-1).push(x.toFixed(2)+","+y.toFixed(2));
      dots.push(`<circle cx="${x.toFixed(2)}" cy="${y.toFixed(2)}" r="2"/>`);
    }
    html += `<figure class="strategy-equity"><svg viewBox="0 0 600 80" role="img" aria-label="${esc(label)}，共 ${points.length} 个核对点">${paths.map(p=>`<polyline points="${p.join(" ")}"/>`).join("")}${dots.join("")}</svg>
      <figcaption>${esc(markTime(first.atMs))} 至 ${esc(markTime(last.atMs))} · 最低 ${esc(money.format(low))} / 最高 ${esc(money.format(high))} USDT</figcaption></figure>`;
    return html;
  };
  const own = scoped && curve.basis === "STRATEGY_NET_CHANGE";
  const points = verifiedPoints(own ? curve.points : []);
  const reference = scoped ? verifiedPoints(own ? curve.reference?.points : curve.points) : [];
  let html = points.length ? series("本策略累计净变动",points) : "<p>这版策略还没有可核对的估值点。</p>";
  if (scoped && s.equityDelayed) html += "<p>正在更新，显示上次读取的估值。</p>";
  if (waiting) html += `<p>${esc(waiting)}</p>`;
  if (points.length) html += "<p>按本策略成交、手续费和净买卖数量估值，首笔成交前为 0。</p>";
  if (reference.length) html += `<details class="strategy-details"><summary>共享账户参考（历史）</summary>${series("共享账户参考估值",reference)}</details>`;
  if (target.renderedEquity !== html) { target.innerHTML = html; target.renderedEquity = html; }
}

function showProgress(s) {
  const box = s.root.querySelector("[data-live-progress]");
  if (!box) return;
  showEquity(s);
  clearTimeout(s.expires);
  const item = s.detail.strategy, sample = item.execution, now = Date.now();
  const state=strategyRunState(item,{now,readError:s.progressOffline});
  const progress = state.progress, fresh=Boolean(progress), label=state.label;
  const matches = sample && (sample.strategyId == null || sample.strategyId === item.id) &&
    (sample.strategyRevision == null || sample.strategyRevision === item.revision) &&
    (!sample.progress || (sample.progress.strategyId === item.id && sample.progress.strategyRevision === item.revision));
  const scope = item.id+"/"+item.revision;
  const temporary = !fresh && !["denied","missing"].includes(s.progressOffline) &&
    !["UNBOUND","OTHER_STRATEGY"].includes(sample?.state) && (!sample || matches);
  if (s.lastRunFacts?.scope!==scope || !fresh && !temporary) s.lastRunFacts=null;
  if (!document.hidden) updateStrategyMarket(s,item);
  paintStrategyMarket(s);
  const title = box.querySelector("[data-live-execution]");
  const status=strategyRunStatus(temporary ? {...state,detail:""} : state);
  if (title.renderedStatus!==status) {title.innerHTML=status;title.renderedStatus=status;}
  const toolbar=s.root.querySelector("[data-strategy-controls]");
  if (toolbar) {
    const html=lifecycleButtons(s);
    if (toolbar.renderedControls!==html) {
      const focused=toolbar.contains(document.activeElement) ? document.activeElement.dataset.controlSlot : null;
      toolbar.innerHTML=html;
      toolbar.renderedControls=html;
      if (focused) toolbar.querySelector('[data-control-slot="'+focused+'"]:enabled')?.focus({preventScroll:true});
    }
  }
  box.dataset.stage = progress?.stage ?? state.stage ?? "UNKNOWN";
  const summary = progress?.summary ?? (progress?.reason==="WORKSPACE_LEASE_EXPIRED" ?
    "本机账户核验超时。"+(sample.canCheckResume ? "可检测并恢复实盘。" : "系统正在重试。") : null);
  const group = progress?.group?.group;
  const action = progress?.action;
  const href = internalAction(action?.href) ?? (/^grp-[a-f0-9]{20}$/.test(group) ? "#trades/"+urlId(item.id)+"/"+group : null);
  if (fresh) {
    const positions = ["OWNER_PAUSED","PAUSED","STOPPED"].includes(sample.state) && Array.isArray(sample.positions) ? sample.positions : null;
    const quantities=group && group===s.lastRunFacts?.group?.group ? s.lastRunFacts.quantities : new Map();
    s.lastRunFacts={scope,at:progress.group?.observedAtMs ?? sample.observedAtMs,group:progress.group,positions,quantities};
  }
  const holdings=s.lastRunFacts?.positions, observedGroup=s.lastRunFacts?.group;
  const html = (summary && summary!==label && summary!==state.detail ? `<p>${esc(summary)}</p>` : "") +
    (s.detail.balanceAvailable && balanceAccess(item.execution,s.detail.control)==="account" && balanceAlert(item) && !s.balanceOpen ?
      button("open-balance",s.balance?.dismissed ? "已忽略本次提醒 · 查看差异" : "处理账户对账差异",!s.balance?.dismissed) : "") +
    (holdings ? (holdings.length ? facts(holdings.map(p=>[p.marketId,(({"BUY":"净买入","SELL":"净卖出"})[p.side] ?? "数量")+" "+p.quantity])) : "<p>本轮没有待策略处理的仓位。</p>") : "") +
    (observedGroup ? progressFacts({progress:observedGroup},s.lastRunFacts.quantities) : "") +
    (href && !sample?.lifecycleSupported ? link(action?.label || (progress.stage==="NEEDS_OWNER"?"查看并处理本组":"查看这笔交易"),href,"strategy-button"+(progress.stage==="NEEDS_OWNER" ? " strategy-button--primary" : "")) : "");
  const stamp = box.querySelector("[data-progress-time]");
  const original = progress?.group;
  stamp.title = temporary ? state.detail ?? state.label : "";
  stamp.textContent = temporary && s.lastRunFacts ? "上次有效 "+time(s.lastRunFacts.at)+"（北京时间）" : original?.refreshStatus==="UPDATING"
    ? "成交数量截至 "+time(original.observedAtMs)+"（北京时间），正在更新。"
    : matches && sample.observedAtMs ? "上次采样 "+time(sample.observedAtMs)+"（北京时间）" : "";
  const body = box.querySelector("[data-progress-facts]");
  body.toggleAttribute("data-held",Boolean(temporary && (holdings || observedGroup)));
  body.style.minHeight=temporary && body.observedHeight ? body.observedHeight+"px" : "";
  if (body.renderedFacts !== html) {
    const focused = body.contains(document.activeElement) ? document.activeElement.getAttribute("href") : null;
    body.innerHTML = html;
    body.renderedFacts = html;
    if (focused && focused === href) body.querySelector("a")?.focus({preventScroll:true});
  }
  if (fresh) body.observedHeight=body.offsetHeight;
  if (state.validUntilMs) s.expires = setTimeout(()=>{ if (current === s) showProgress(s); },Math.min(2147483647,state.validUntilMs-now+1));
}

function trustedOwner(s,user=dashboardAccess()) {
  return s.native && s.ctx.workspaceWritable && user.authenticated && user.mode==="local" && user.role==="owner";
}

function finishedRound(run,receipt) {
  if (run?.lifecycle) return run.lifecycle.mode==="FINISH" && run.lifecycle.phase==="DONE";
  return (!run || run.state==="UNKNOWN" || run.state==="STOPPED") && receipt?.action==="FINISH" && receipt.status==="COMPLETED";
}

function balanceAccess(run,receipt) {
  if (receipt?.action==="FINISH" && receipt.status==="PENDING" && run?.lifecycle?.mode!=="FINISH") return "closed";
  if (run?.lifecycle?.phase==="CHOICE") return "remainder";
  if (run?.lifecycle?.mode==="FINISH" || run?.state==="STOPPED" || finishedRound(run,receipt)) return "closed";
  return "account";
}

function lifecycleChoices(s) {
  const item=s.detail.strategy, run=item.execution, life=run?.lifecycle, receipt=s.detail.control;
  const fresh=trustedOwner(s) && s.detail.controlAvailable && !s.scopeStale && !s.progressOffline &&
    item.archivedAt==null && strategyRunState(item).progress && run?.lifecycleSupported===true;
  const pending=receipt?.status==="PENDING", ended=run?.state==="STOPPED" || finishedRound(run);
  const remainder=s.detail.startWithRemainderAvailable && life?.mode==="FREEZE" && life.phase==="CHOICE" &&
    s.balance?.handoff?.review && !s.balance.halted && !["WAITING","CHECKING"].includes(s.balance.job?.status);
  const start=run?.canResume ? "resume-pair" : run?.canCheckResume ? "check-resume" : remainder ? "start-new-group" : null;
  const starting=pending && ["RESUME","CHECK_RESUME","START_NEW_GROUP"].includes(receipt.action);
  return [
    ["start","开始",fresh && !pending && (!ended || finishedRound(run) && run.canResume) && start],
    ["pause","暂停",fresh && !ended && (starting || life?.mode==="FINISH" || !life && !run.canResume) &&
      !(pending && receipt.action==="FREEZE") && "freeze-pair"],
    ["finish","结束",fresh && !ended && life?.mode!=="FINISH" && !(pending && receipt.action==="FINISH") && "finish-pair"]
  ];
}
function lifecycleButtons(s) {
  const item=s.detail.strategy, run=item.execution, receipt=s.detail.control;
  let reason="";
  if (finishedRound(run,receipt)) {
    if (s.scopeStale || s.progressOffline || !strategyRunState(item).progress) {
      reason="正在等待最新执行回报，收到后才能开始下一轮。";
    } else if (finishedRound(run) && run.canResume) {
      reason="下次开始时，以两所当时的余额作为本轮期初。";
    } else if (run?.progress?.reason) {
      reason=reasonText(run.progress.reason);
    }
  }
  const buttons=lifecycleChoices(s).map(([slot,label,action])=>{
    const cls=action && slot!=="finish" ? " strategy-button--primary" : "";
    const enabled=action && !s.busy ? ' data-live-action="'+action+'"' : " disabled";
    return '<button type="button" class="strategy-button'+cls+'" data-control-slot="'+slot+'"'+enabled+'>'+label+'</button>';
  }).join("");
  return buttons+(reason ? '<small role="status">'+esc(reason)+'</small>' : "");
}
async function sendControl(s,strategy,op,previous,scope={}) {
  const key="alpha.live-strategy.control."+strategy.id+"."+strategy.revision+"."+op;
  const cachedRequest=cached(key);
  const original=cachedRequest && (cachedRequest.previous===(previous?.id ?? null) ||
    previous?.status==="PENDING" && cachedRequest.command===previous.id);
  const stored=original && cachedRequest.freezeId===scope.freezeId && cachedRequest.review===scope.review
    ? cachedRequest : {requestId:crypto.randomUUID(),previous:previous?.id ?? null,...scope};
  remember(key,stored);
  const result=await request(s,"/"+strategy.id+"/control",{revision:strategy.revision,action:op,requestId:stored.requestId,...scope});
  if (result.control?.status!=="PENDING") remember(key,null);
  else if (result.control.id) remember(key,{...stored,command:result.control.id});
  window.dispatchEvent(new Event('strategy-operation'));
  return result;
}

export function boardControlAction(item,state) {
  if (item.status!=="ACTIVE" || item.archivedAt!=null || !state.progress || !item.execution?.lifecycleSupported) return null;
  if (item.execution.state==="STOPPED") {
    return item.execution.canResume && finishedRound(item.execution) ? "RESUME" : null;
  }
  if (item.execution.canCheckResume) return "CHECK_RESUME";
  if (!item.execution.lifecycle && !item.execution.canResume) return "FREEZE";
  if (item.execution?.canResume===true && state.intent==="PAUSED") return "RESUME";
  return null;
}

export async function controlBoardStrategy(ctx,signal,item,op) {
  const s={ctx,native:true,controller:{signal}};
  const canRead=()=>!signal.aborted && !document.hidden && navigator.onLine!==false && trustedOwner(s);
  const matches=strategy=>strategy?.id===item.id && strategy.revision===item.revision &&
    boardControlAction(strategy,strategyRunState(strategy))===op;
  const changed="策略状态已变化，请查看最新状态。";
  if (!canRead()) return changed;
  const detail=await request(s,"/"+item.id);
  if (!canRead() || !matches(detail.strategy) || !detail.controlAvailable || detail.control?.status==="PENDING") return changed;
  const latest=await request(s,"/"+item.id+"/progress");
  if (!canRead() || !matches(latest) || latest.control?.status==="PENDING") return changed;
  const result=await sendControl(s,item,op,latest.control);
  if (result.control?.status==="COMPLETED") return op==='FREEZE'?'策略已暂停。':"这份策略已恢复运行。";
  return result.control?.message || (result.control?.status==="PENDING"?"指令已提交，正在等待执行回执。":"请在策略详情查看执行回执。");
}

export function canCheckResume(s,{user=dashboardAccess(),online=navigator.onLine!==false,now=Date.now()}={}) {
  const item=s.detail?.strategy;
  return Boolean(trustedOwner(s,user) && !s.scopeStale && !s.progressOffline && online && s.detail?.controlAvailable &&
    s.detail.control?.status!=="PENDING" && item?.archivedAt==null && item?.execution?.canCheckResume===true &&
    strategyRunState(item,{now,online}).progress);
}

async function pollProgress(s) {
  if (current !== s || s.draft || s.busy || s.readingProgress || document.hidden) return;
  const item = s.detail?.strategy;
  if (item?.status !== "ACTIVE") return;
  clearTimeout(s.timer);
  s.readingProgress = true;
  try {
    const result = await request(s,"/"+item.id+"/progress");
    if (current !== s || s.detail.strategy !== item || s.busy) return;
    if (result.id !== item.id || result.revision !== item.revision || result.status !== item.status) {
      await load(s); return;
    }
    const changed=JSON.stringify(item.execution?.lifecycle)!==JSON.stringify(result.execution?.lifecycle) || item.execution?.lifecycleSupported!==result.execution?.lifecycleSupported || item.execution?.state!==result.execution?.state || item.execution?.canArchive!==result.execution?.canArchive ||
      item.execution?.canResume!==result.execution?.canResume || item.execution?.canCheckResume!==result.execution?.canCheckResume;
    const access=balanceAccess(result.execution,result.control);
    const controlChanged=JSON.stringify(result.control)!==JSON.stringify(s.detail.control);
    if (access!=="account") s.balanceOpen=false;
    if (access==="closed" || access!==balanceAccess(item.execution,s.detail.control) ||
        item.execution?.lifecycle?.id!==result.execution?.lifecycle?.id) {
      s.balance=null;
      s.balanceReadAt=0;
    }
    s.progressOffline=false;
    item.execution=result.execution;
    s.detail.control=result.control;
    if (changed || controlChanged) paint(s);
    if (s.detail.balanceAvailable && access!=="closed" && Date.now()>=(s.balanceReadAt ?? 0)) {
      s.balanceReadAt=Date.now()+4000;
      const balance=await request(s,"/"+item.id+"/balance").catch(()=>null);
      if (current!==s || s.detail.strategy!==item || s.busy) return;
      const previous=s.balance;
      if (balance) {
        s.balance=balance;
        const region=s.root.querySelector("[data-owner-balance]");
        if (region && JSON.stringify(previous)!==JSON.stringify(balance)) {
          const markup=balancePanel(s);
          if (region.balanceMarkup!==markup) {region.innerHTML=markup;region.balanceMarkup=markup;}
        }
      }
    }
    if (s.root.querySelector('[data-live-details="equity"][open]')) void loadEquity(s);
    if (result.control?.status && result.control.status!=="PENDING") {
      const key="alpha.live-strategy.control."+item.id+"."+item.revision+"."+result.control.action;
      const pending=cached(key);
      if (pending && result.control.id!==pending.previous && (!pending.command || result.control.id===pending.command)) remember(key,null);
    }
    if (s.detail.close?.state==="PENDING") {
      const detail=await request(s,"/"+item.id);
      if (current===s && s.detail.strategy===item && detail.strategy?.id===item.id && detail.strategy.revision===item.revision && detail.close?.state!=="PENDING") {
        s.detail=detail;paint(s);
      }
    }
  } catch (error) {
    if (current === s && s.detail.strategy === item) s.progressOffline=runReadError(error);
  } finally {
    s.readingProgress = false;
    if (current === s && !s.draft && s.detail?.strategy.status === "ACTIVE" && !s.busy) {
      showProgress(s);
      clearTimeout(s.timer);
      s.timer = setTimeout(()=>void pollProgress(s),nextRunRead([s.detail.strategy]));
    }
  }
}

async function loadEquity(s) {
  const item = s.detail?.strategy;
  if (!item || s.loadingEquity || (s.nextEquity ?? 0)>Date.now()) return;
  s.loadingEquity = true;
  try {
    const result = await request(s,"/"+item.id+"/equity");
    if (current!==s || result.id!==item.id || result.revision!==item.revision) return;
    s.curve = result.curve;
    s.equityUnavailable = false;
    s.equityDelayed = false;
    showEquity(s);
  } catch (error) {
    if (current===s && s.detail.strategy.id===item.id && s.detail.strategy.revision===item.revision) {
      s.equityUnavailable = ["denied","missing"].includes(runReadError(error));
      if (s.equityUnavailable) s.curve = null;
      s.equityDelayed = !s.equityUnavailable;
      showEquity(s);
    }
  } finally {
    s.loadingEquity=false;
    s.nextEquity=Date.now()+15000;
  }
}

function balanceAlert(item) {
  const run=item.execution;
  return [run?.reason,run?.progress?.reason,run?.durableHalt].includes("PRODUCTION_ACCOUNT_LEDGER_MISMATCH") ||
    [run?.openingReason,run?.progress?.summary].some(value=>value?.includes("账本尚未对平"));
}

function balancePanel(s) {
  const b=s.balance;
  if (!s.detail.balanceAvailable) return "";
  const item=s.detail.strategy, run=item.execution, life=run?.lifecycle;
  const access=balanceAccess(run,s.detail.control);
  if (access==="closed") {
    if (!finishedRound(run,s.detail.control)) return "";
    const last=run?.strategyId===item.id && run.strategyRevision===item.revision ? life?.lastNetExposure : null;
    const sampled=last && Number.isSafeInteger(last.atMs) && last.atMs>0 &&
      [last.quantity,last.holdings].every(value=>typeof value==="string" && value.trim()!=="" && Number.isFinite(Number(value)));
    return panel("两所合计净敞口",sampled ? facts([
      ["上次采样时的净敞口",(Number(last.quantity)===0 ? "0" : last.quantity)+" OPENAI"],
      ["当时两所现货总持仓",last.holdings+" OPENAI"],["采样时间",time(last.atMs)+" 北京时间"]]) :
      "<p>本轮已结束，未取得上次净敞口采样。</p>");
  }
  if (!b && access!=="remainder") return "";
  const e=b?.netExposure, handoff=b?.handoff;
  const signed=q=>Number(q)>0 ? "+"+q+"（净多）" : Number(q)<0 ? q+"（净空）" : q;
  const exposure=panel("两所合计净敞口",(e ? facts([[e.carried ? "OPENAI · 含已保留敞口" : "OPENAI · 相对本轮期初库存",Number(e.quantity)===0 ? "0" : signed(e.quantity)],
    ["两所现货总持仓",(e.holdings ?? "待核对")+" OPENAI"],
    ["参考价值",e.usdt==null ? "等待新报价" : Number(e.usdt).toLocaleString("zh-CN",{maximumFractionDigits:2})+" USDT"],
    ["余额采样",time(e.atMs)+" 北京时间"]]) : access==="remainder" ? "<p>暂无已采样的两所净敞口。</p>" : "<p>等待读取两所账户余额。</p>")+
    (handoff && !s.balanceOpen && !s.detail.strategy.execution?.lifecycle ? button("open-balance","处理这组单边成交",true) : ""));
  if (life?.phase==="CHOICE") {
    const offer=life.offer, end=life.mode==="FINISH";
    const fresh=offer && offer.expiresAt>Date.now();
    const estimate=fresh ? offer : life.estimate;
    const quoted=estimate && estimate.expiresAt>Date.now() ? facts([["配平数量",estimate.quantity+" OPENAI"],["预计均价",estimate.average+" USDT"],
      ["本组预计净盈亏（含手续费）",estimate.estimatedPnl+" USDT"],["按限价成交时的净盈亏",estimate.worstPnl+" USDT"],
      ["报价有效至",time(estimate.expiresAt)+" 北京时间"]]) : "";
    const message=end && !fresh ? "<p>"+esc(life.note ? reasonText(life.note) : "正在读取可成交深度并更新报价。")+"</p>" : "";
    const job=["retain-exposure","finish-hedge"].includes(b?.job?.action) ? b.job : null;
    const blocked=job?.status==="BLOCKED" ? "<p>"+esc(reasonText(job.reason))+"</p>" : "";
    return exposure+panel(end?"结束前处理剩余敞口":"本组已暂停",facts([["本组净敞口",signed(life.remaining)+" OPENAI"]])+quoted+message+blocked+
      (["WAITING","CHECKING"].includes(b?.job?.status) ? "<p>正在核对原请求…</p>" : (end ? (fresh ? button("finish-hedge","继续，按报价配平并结束",true) : '<button type="button" class="strategy-button" disabled>继续，按报价配平并结束</button>') : "")+
      (handoff?.review ? button("retain-exposure",end?"停止，保留敞口":"保留敞口，由我手动配平") : "")));
  }
  if (!s.balanceOpen) return exposure;
  const job=b.job, pending=["WAITING","CHECKING"].includes(job?.status);
  const result=pending ? "正在向交易所重新核对余额…" : job?.status==="BLOCKED" ? reasonText(job.reason) :
    job?.action==="retain-exposure" && job.status==="DONE" ? "本组已交给你手动配平。" :
    b.dismissed ? "本次提醒已忽略，账户差异仍可在这里处理。" :
    !b.halted && job?.status==="DONE" ? "账户余额已对平。" : "";
  const actions=[];
  if (b.halted && !pending) {
    if (b.review) {
      actions.push(button("record-external-balance","认可本次变动，按交易所余额记账",true));
      if (!b.dismissed) actions.push(button("dismiss-balance","仅忽略本次提醒"));
    }
    actions.push(button("inspect-balance","重新核对余额"));
  }
  const takeover=handoff ? panel("本组剩余敞口",(handoff.review ?
    facts([["本组 OPENAI",signed(handoff.quantity)]])+"<p>确认后系统结束本组的自动补腿，由你决定何时配平。</p>"+
    (pending ? "" : button("retain-exposure","忽略本组，我手动配平",true)) :
    "<p>原单成交或挂单仍在核对。</p>")+link("查看原单与挂单","#trades/"+s.detail.strategy.id+"/"+handoff.group)) : "";
  return exposure + takeover + panel("账户对账",balanceMarkup(b.mismatch) +
    (b.review ? "<p>手动买入或划转可以按上方全部差额记账。记账后可按原策略恢复运行。</p>" :
      !b.halted ? "<p>当前没有余额对账暂停。</p>" : "<p>请重新核对，读取这份策略的最新差额。</p>") +
    (result ? `<p role="status">${esc(result)}</p>` : "") + actions.join(" ")+" "+button("hide-balance","收起"));
}

export function detailView(s) {
  const d = s.detail, item = d.strategy;
  const active = item.status === "ACTIVE";
  const draft = item.status === "DRAFT" && item.archivedAt==null;
  let primary = "", more = draft ? link("编辑草稿",path(item.id)+"/edit") : button("refresh","刷新进度");
  if (validReview(s)) primary = button("confirm","查看实盘确认单",true);
  else if (!s.scopeStale && canViewConfirmation(d)) primary = button("review","查看实盘确认单",true);
  else if (draft) primary = button("requirements","继续准备实盘",true);
  if (draft && d.preparation?.status==="BLOCKED" && canViewConfirmation(d) && !s.scopeStale &&
      draftChecks(d).some(row=>row.action==="prepare")) primary += button("prepare","重新准备执行服务");
  if (active) {
    primary=""; more="";
    if (item.archivedAt==null && trustedOwner(s)) primary=lifecycleButtons(s);
  } else {
    more+=link("全部交易","#trades/"+item.id);
    if (draft) more+=button("archive","归档");
  }
  const related = s.catalog.strategies.filter(other=>other.source?.id===item.id && other.source.revision===item.revision);
  const records = related.length ? panel("沿用本次配置的策略",`<div class="workspace-rows">${related.map(other=>
    `<a class="workspace-row" href="${esc(path(other.id))}"><span><strong>${esc(other.name)}</strong><small>换用凭据 · 第 ${esc(other.revision)} 版</small></span>${stateBadge(other.status)}</a>`).join("")}</div>`) : "";
  const source = item.source ? panel("沿用的开启记录",sourceLink(s,item.source)) : "";
  const receipt = d.receipt ? panel("开启回执",facts([["处理结果",statusNames[d.receipt.status] ?? "待核对"],
    ...(d.receipt.atMs ? [["处理时间",time(d.receipt.atMs)+" 北京时间"]] : [])]) +
    (d.receipt.message ? `<p>${esc(d.receipt.message)}</p>` : "")) : "";
  const closing=d.close?.receipt;
  const closeStatus=closing?panel("本策略平仓回执",facts([["进度",({PENDING:"正在核对原平仓请求",COMPLETED:"原平仓已完成",BLOCKED:"未受理本次平仓"})[closing.status] ?? "待核对"]])+
    (closing.message?"<p>"+esc(closing.message)+"</p>":"")+
    (/^grp-[a-f0-9]{20}$/.test(closing.groupId)?link("查看这组交易","#trades/"+item.id+"/"+closing.groupId,"strategy-link"):"")):"";
  const control=d.control;
  const checking=control?.action==="CHECK_RESUME";
  const controlLabel=({PAUSE:"暂停新开仓",RESUME:"开始",CHECK_RESUME:"开始",START_NEW_GROUP:"开始新一组",FREEZE:"暂停",FINISH:"结束",STOP:"停止这份策略"})[control?.action] ?? "核对操作";
  const result=({PENDING:checking?"正在检测账户与执行服务":"正在核对原请求",COMPLETED:"已完成",BLOCKED:checking?"未恢复":"未受理"})[control?.status] ?? "待核对";
  const outcome=control?.message || (checking && control?.status==="BLOCKED" ?
    (control.code==="WORKSPACE_LEASE_EXPIRED" ? "本机账户核验仍超时，连接恢复后可重新检测。" : "请查看当前执行状态，待阻碍解除后再检测。") : "");
  const operation=control?panel("策略操作回执",facts([["操作",controlLabel],["进度",result]])+
    (outcome?"<p>"+esc(outcome)+"</p>":"")):"";
  const preparation = d.preparation?.status==="BLOCKED" && !s.preparingConfirmation
    ? `<p class="strategy-form-error" role="alert">${esc(d.preparation.message ?? "本机准备失败。")}</p>`
    : d.preparation?.status==="PREPARING" && !s.error && !s.preparingConfirmation
      ? `<p class="strategy-rule-notice" role="status">${esc(d.preparation.message)}</p>` : "";
  const status = '<span data-live-execution role="status">'+strategyRunStatus(strategyRunState(item,{readError:s.progressOffline}))+'</span>';
  const back = link("‹ 实盘策略",base,"strategy-back");
  const menu = active ? "" : `<details class="live-more" data-live-more="${esc(item.id)}/${esc(item.revision)}">
    <summary aria-label="更多策略操作" title="更多策略操作"><span aria-hidden="true">⋯</span></summary>
    <div class="live-more-list">${more}</div></details>`;
  const title = '<div class="live-detail-head">'+heading(item.name,"实盘策略 · 第 "+item.revision+" 版",
    '<div class="live-heading-tools">'+status+'<div class="strategy-lifecycle-actions"'+(active && primary ? ' data-strategy-controls role="group" aria-label="策略操作"' : '')+'>'+primary+'</div></div>'+menu)+'</div>';
  const review = validReview(s) ? `<div class="strategy-rule-notice"><strong>等待你确认开启</strong><p>本次复核有效至 ${esc(time(d.review.expiresAt))}（北京时间）。请核对下方市场、资金范围和风控。</p></div>` : "";
  const header = active
    ? `<section class="strategy-market-panel strategy-run-panel" data-live-progress aria-label="当前执行状态">
        <div class="strategy-run-nav">${back}<small data-progress-time></small></div>
        ${title}<div data-progress-facts></div></section>${review}`
    : title + back + review;
  return header + (active && d.balanceAvailable ? '<div data-owner-balance>'+balancePanel(s)+'</div>' : "") +
    (operation ? '<div data-live-control-receipt>'+operation+'</div>' : "") + closeStatus +
    (active ? '<div data-strategy-market><p class="data-meta">正在读取两腿盘口和历史记录…</p></div>' : "") +
    source + preparation + (active
      ? '<details class="strategy-details" data-live-details="equity"><summary>资金曲线</summary><div data-strategy-equity></div></details>'+
        '<details class="strategy-details" data-live-details="settings"><summary>开启回执与策略设置</summary>'+receipt+inventoryRule(d.entryPolicy,null,false,true)+outline(s)+
        (item.archivedAt==null && item.execution?.canArchive && trustedOwner(s) ? button("archive","归档") : "")+'</details>'+records
      : receipt + records + (draft && !validReview(s) ? requirements(s) : "") + inventoryRule(d.entryPolicy,d.quotePreview) + outline(s) + (validReview(s) ? requirements(s) : ""));
}

function paint(s) {
  if (current !== s) return;
  clearTimeout(s.timer);
  const focusName = document.activeElement?.closest("[data-live-form]") ? document.activeElement.name : null;
  const controlFocus=s.root.contains(document.activeElement) && document.activeElement?.dataset.controlSlot;
  const oldMenu = s.root.querySelector("[data-live-more]");
  const menuFocus = oldMenu?.contains(document.activeElement) ? document.activeElement : null;
  const openDetails = [...s.root.querySelectorAll("details[data-live-details][open]")].map(el=>el.dataset.liveDetails);
  const market = s.root.querySelector("[data-strategy-market]");
  const focusedMarketControl = market?.contains(document.activeElement) ? document.activeElement : null;
  let content = "";
  if (!s.catalog || s.route.id && !s.detail && !s.draft) {
    content = heading("实盘策略") + (s.error ? button("reload","重新读取") : "<p>正在读取本机策略…</p>");
  } else if (!s.route.id) content = directory(s);
  else if (s.draft && s.attempt?.submitted) {
    content = heading("核对草稿保存结果",s.draft.name) + panel("保存进度",
      "<p>后台正在查找这次保存。连接恢复后会打开同一份草稿。</p>" + button("recover-save","重新核对"));
  } else if (s.draft) content = editor(s);
  else content = detailView(s);
  s.root.innerHTML = `<div class="strategy-shell live-strategy-page">${s.error ? `<p class="strategy-form-error" role="alert">${esc(s.error)}</p>` : ""}
    ${s.preparingConfirmation ? '<p class="strategy-rule-notice" role="status">正在准备本机执行服务并核对账户…</p>' :
      s.notice ? `<p class="strategy-rule-notice" role="status">${esc(s.notice)}</p>` : ""}${content}</div>`;
  const placeholder = s.root.querySelector("[data-strategy-market]");
  if (!placeholder && s.trendNode) stopTrendClock(s);
  if (market && placeholder && market.strategyId === s.detail?.strategy.id && market.strategyRevision === s.detail.strategy.revision) {
    placeholder.replaceWith(market);
    for (const button of market.querySelectorAll("[data-toggle-depth],[data-trend-view]")) button.disabled = Boolean(s.busy);
    if (focusedMarketControl && !s.busy) focusedMarketControl.focus({preventScroll:true});
  }
  s.root.querySelectorAll("button,input,select").forEach(el=>{ if (s.busy) el.disabled = true; });
  const menu = s.root.querySelector("[data-live-more]");
  if (menu && menu.dataset.liveMore === oldMenu?.dataset.liveMore && !s.busy) {
    menu.open = oldMenu.open;
    if (menuFocus) {
      const match = [...menu.querySelectorAll("button,a")].find(el => el.tagName === menuFocus.tagName &&
        el.dataset.liveAction === menuFocus.dataset.liveAction && el.getAttribute("href") === menuFocus.getAttribute("href"));
      (match ?? menu.querySelector("summary")).focus({preventScroll:true});
    }
  }
  for (const el of s.root.querySelectorAll("details[data-live-details]")) {
    if (openDetails.includes(el.dataset.liveDetails)) el.open=true;
  }
  if (!s.draft && s.detail?.strategy.status === "ACTIVE") showProgress(s);
  if (controlFocus && !s.busy) s.root.querySelector('[data-control-slot="'+controlFocus+'"]:enabled')?.focus({preventScroll:true});
  if (s.draft) {
    allocationChart(s.root.querySelector("[data-allocation]"),s.draft.settings.quoteByVenue);
    if (focusName && !s.busy) s.root.querySelector("[data-live-form]")?.elements.namedItem(focusName)?.focus({preventScroll:true});
    else if (s.focusRisk && !s.busy) {
      s.focusRisk = false;
      const section = s.root.querySelector('[data-live-details="risk"]');
      (section?.querySelector("input:not([readonly])") ?? section?.querySelector("summary"))?.focus();
    }
  }
  if (!s.busy && s.attempt?.submitted) {
    s.timer = setTimeout(()=>s.catalog && s.draft ? void act(s,"recover-save") : void load(s),s.saveRetryMs ?? 4000);
  } else if (validReview(s)) {
    const accountEnds = s.detail.checks.filter(row=>Object.hasOwn(venues,row.id) && Number.isSafeInteger(row.validUntilMs))
      .map(row=>row.validUntilMs);
    const end = Math.min(s.detail.review.expiresAt,...accountEnds);
    s.timer = setTimeout(()=>{
      s.reviewDialog?.abort(); s.detail.review=null;
      s.notice="本次实盘确认单已到期，请重新复核。";
      paint(s);
    },Math.min(end-Date.now()+15,2147483647));
  } else if (!s.busy && !s.draft && s.detail?.strategy.status === "ACTIVE") {
    s.timer = setTimeout(()=>void pollProgress(s),nextRunRead([s.detail.strategy]));
  } else if (s.catalog && !s.route.id) {
    showCardStates(s);s.timer=setTimeout(()=>void pollCards(s),nextRunRead(s.catalog.strategies));
  } else if (!s.busy && (["SUBMITTING","PENDING"].includes(s.detail?.strategy.status) || preparing(s.detail) ||
             s.detail?.checks?.some(row=>row.id==="execution" && row.code==="WORKSPACE_MARKET_CLOCK_SKEW"))) {
    s.timer = setTimeout(()=>void act(s,"refresh"),4500);
  } else if (!s.busy && !s.draft && s.detail?.strategy.status === "DRAFT") {
    const now = Date.now();
    const deadlines = s.detail.checks.filter(row=>Object.hasOwn(venues,row.id) && row.state === "PASS" &&
      Number.isSafeInteger(row.validUntilMs) && row.validUntilMs > now).map(row=>row.validUntilMs);
    if (deadlines.length) s.timer = setTimeout(()=>paint(s), Math.min(2147483647,Math.min(...deadlines)-now+15));
  }
}

function capture(s,form) {
  if (s.draft.templateId===customId) {
    capturePair(s,form);remember(s.key,{draft:s.draft,revision:s.editRevision,attempt:s.attempt});return;
  }
  const f = s.draft, values = form.elements, model = s.catalog.templates.find(t=>t.id === values.templateId.value);
  const prior = f.legs;
  const marketChanged = f.templateId !== values.templateId.value;
  f.name = values.name.value;
  f.templateId = values.templateId.value;
  if (values.totalCapitalUsdt) f.settings.totalCapitalUsdt = values.totalCapitalUsdt.value;
  if (values.maxLegUsdt) f.settings.maxLegUsdt = values.maxLegUsdt.value;
  if (values.hedgeFloorBp) f.settings.hedgeFloorBp = values.hedgeFloorBp.value;
  f.settings.riskLimits = Object.fromEntries(Object.keys(limits).filter(key=>values[key]?.value).map(key=>[key,values[key].value]));
  f.legs = [];
  f.settings.buyOn = [];
  f.settings.quoteByVenue = {};
  if (!marketChanged) for (const {venue} of model?.legs ?? []) {
    const value = values["leg-"+venue]?.value;
    const c = value === "previous" ? prior.find(x=>x.venue === venue) :
      value != null && /^\d+$/.test(value) ? s.catalog.accounts[Number(value)] : null;
    if (c?.venue === venue) f.legs.push({venue,accountId:c.accountId,credentialId:c.credentialId,generation:c.generation});
    if (values["buy-"+venue]?.checked) f.settings.buyOn.push(venue);
    f.settings.quoteByVenue[venue] = values["quote-"+venue]?.value ?? "";
  }
  remember(s.key,{draft:f,revision:s.editRevision,attempt:s.attempt});
}

async function load(s) {
  if (current !== s) return;
  s.error = "";
  try {
    if (!dashboardAccess().authenticated || dashboardAccess().mode !== "local" || dashboardAccess().role !== "owner")
      throw new Error("请从本机所有者工作台打开实盘策略。");
    if (s.route.id && s.route.id !== "new" && !idPattern.test(s.route.id)) throw new Error("该实盘策略地址无效。");
    const [catalog,detail] = await Promise.all([request(s),s.route.id && s.route.id!=="new" ? request(s,"/"+s.route.id) : null]);
    if (current !== s) return;
    if (![catalog.templates,catalog.accounts,catalog.strategies].every(Array.isArray) || detail && detail.strategy?.id !== s.route.id)
      throw new Error("本机策略信息不完整，请重新读取。");
    if (s.detail?.strategy.id!==detail?.strategy.id || s.detail?.strategy.revision!==detail?.strategy.revision) {
      s.balance=null;s.balanceOpen=false;s.balanceReadAt=0;
    }
    s.catalog = catalog;
    s.detail = detail;
    const copy = s.route.tab==="copy" && detail?.strategy.status==="ACTIVE" && detail.strategy.archivedAt==null && detail.strategy.templateId!==customId;
    if (s.route.tab==="watch" && !s.route.monitorOrigin) throw new Error("单次开仓的监控地址无效。请从监控详情重新打开。");
    if (s.attempt?.submitted && detail && !copy && detail.strategy.status!=="DRAFT") {
      if (!await findSavedDraft(s) && current===s) {
        remember(s.key,null); s.attempt=null; location.hash=path(detail.strategy.id);
      }
      return;
    }
    if (s.route.id==="new" || copy || s.route.tab==="edit" && detail?.strategy.status === "DRAFT" && detail.strategy.archivedAt==null) {
      const stored = cached(s.key);
      s.quoteEdited = Boolean(stored);
      s.editRevision = stored?.revision ?? detail?.strategy.revision ?? null;
      s.conflict = Boolean(detail && s.editRevision !== detail.strategy.revision);
      if (s.route.monitorOrigin && !stored?.attempt?.submitted) {
        const origin=s.route.monitorOrigin;
        const response=await dashboardFetch("/api/monitoring/v1/monitors/"+origin.id,{signal:s.controller.signal});
        if (!response.ok) throw new Error("这条监控已不可读取，请返回我的监控。");
        const watch=await response.json();
        if (current!==s) return;
        if (watch.id!==origin.id || watch.version!==origin.version || !watch.spec?.long || !watch.spec?.short) throw new Error("监控市场或版本已变化。请从当前监控重新打开。");
        s.watchCanOpen=watch.orderChannels?.length===2 && [watch.spec.long,watch.spec.short].every((mid,i)=>
          watch.orderChannels[i]?.marketId===mid && watch.orderChannels[i].status==="NATIVE_ADAPTER");
        s.draft=stored?.draft ?? blankPair();
        if (!stored) {
          s.draft.origin=origin;s.draft.name=watch.spec.name;
          s.draft.settings.executionMode="ONE_SHOT";
          s.draft.legs=[{marketId:watch.spec.long,side:"BUY"},{marketId:watch.spec.short,side:"SELL"}];
        }
      } else s.draft = stored?.draft ?? (detail ? formSeed(detail.strategy) : s.route.tab==="custom"?blankPair():emptyDraft(catalog));
      if (!copy && !s.draft.source && !stored?.attempt?.submitted) {
        for (const market of catalog.templates.find(t=>t.id===s.draft.templateId)?.legs ?? []) {
          if (s.draft.legs.some(leg=>leg.venue===market.venue)) continue;
          let choices = catalog.accounts.filter(c=>c.venue===market.venue && !unavailableChoice(c));
          if (choices.length > 1) choices = choices.filter(c=>c.applicableMarkets?.some(
            m=>m.product === market.product && m.symbol === market.symbol));
          if (choices.length===1) {
            const {venue,accountId,credentialId,generation}=choices[0];
            s.draft.legs.push({venue,accountId,credentialId,generation});
          }
        }
      }
      if (copy) s.draft.source={id:detail.strategy.id,revision:detail.strategy.revision};
      s.attempt = stored?.attempt;
      if (s.conflict) s.error = "已保存的草稿有新版本。载入新版本后可以继续编辑。";
      if (s.attempt?.submitted) { await act(s,"recover-save"); return; }
    }
    if (s.route.tab==="archive" && detail?.strategy.archivedAt==null && !s.archiveOpened) {
      s.archiveOpened=true;queueMicrotask(()=>void act(s,"archive"));
    }
    const fromBoard=s.boardReview && s.boardReview.id===detail?.strategy.id && s.boardReview.revision===detail.strategy.revision &&
      Date.now()<s.boardReview.until && trustedOwner(s) && !s.scopeStale && !document.hidden;
    s.boardReview=null;
    if (detail && (fromBoard || requestedReview===detail.strategy.id)) {
      requestedReview=null;
      if (canViewConfirmation(detail)) queueMicrotask(()=>void act(s,"review"));
    }
  } catch (e) {
    if (!s.controller.signal.aborted) s.error=e.message;
    if (s.attempt?.submitted) s.saveRetryMs=Math.min(30000,(s.saveRetryMs ?? 2000)*2);
  }
  paint(s);
  if (current===s && !s.error && !s.balance && s.detail?.balanceAvailable && s.detail.strategy.status==="ACTIVE") void pollProgress(s);
}

function refreshOnReturn(s) {
  if (current !== s || s.busy || !s.refreshOnReturn || document.hidden) return;
  s.refreshOnReturn=false;
  void act(s,"refresh");
}

function openSavedDraft(s,id) {
  if (!idPattern.test(id) || s.route.tab==="edit" && id!==s.route.id ||
      s.route.tab==="copy" && id===s.route.id) throw new Error("收到的保存回执与这份草稿不符。");
  if (current !== s) return;
  if (s.attempt?.reviewAfterSave) requestedReview=id;
  remember(s.key,null);
  s.attempt=null;
  location.hash=path(id);
}

async function findSavedDraft(s) {
  const receipt=await request(s,"/save-receipts/"+encodeURIComponent(s.attempt.requestId));
  if (receipt.state==="NOT_RECORDED") return false;
  if (receipt.state!=="SAVED") throw new Error("本次草稿保存状态尚待核对。");
  openSavedDraft(s,receipt.strategyId);
  return true;
}

async function submitDraft(s) {
  const {requestId,signature}=s.attempt;
  const body={...JSON.parse(signature),requestId};
  const suffix=s.route.tab==="edit" ? "/"+s.route.id : "";
  let result;
  try {
    result=await request(s,suffix,body);
  } catch (error) {
    if (current===s && [400,401,403,404,409,422].includes(error.httpStatus)) {
      s.attempt=null;
      remember(s.key,{draft:s.draft,revision:s.editRevision,attempt:null});
    }
    throw error;
  }
  if (s.route.tab==="copy" && (result.strategy?.source?.id!==body.source?.id ||
      result.strategy?.source?.revision!==body.source?.revision)) throw new Error("没有取得原策略对应的草稿回执。");
  openSavedDraft(s,result.strategy?.id);
}

function confirmationTerms(detail) {
  const strategy = detail.strategy;
  const hedge = detail.runtimeHedge ?? detail.entryPolicy?.hedge ?? null;
  const custom = strategy.templateId===customId;
  const risk = Object.keys(limits).map(k=>detail.runtimeLimits?.[k] ??
    (custom ? strategy.settings.limits?.[k] || "0" : strategy.settings.riskLimits?.[k] ?? ""));
  const permissions = strategy.legs.map((leg,i)=>
    detail.checks.find(row=>row.id === (custom ? "leg"+(i+1) : leg.venue))?.tradePermission);
  return JSON.stringify([strategy.id,strategy.revision,strategy.name,strategy.legs,strategy.settings,
    detail.entryPolicy?.parameters,hedge?.policy,hedge?.floorBp,hedge?.repriceWaitMs,risk,permissions]);
}

async function prepareConfirmedTerms(s, original, epoch) {
  const id=original.strategy.id, revision=original.strategy.revision, terms=confirmationTerms(original);
  const deadline=Date.now()+60000;
  let prepared=false;
  while (current===s && !s.scopeStale && s.scopeEpoch===epoch && !document.hidden && Date.now()<deadline) {
    const detail=await request(s,"/"+id+"/review",{revision});
    if (current!==s || s.scopeEpoch!==epoch || s.scopeStale || document.hidden) break;
    s.detail=detail;
    const execution=detail.checks.find(c=>c.id==="execution");
    if (prepared && detail.preparation?.status==="BLOCKED") throw new Error(detail.preparation.message);
    if (!canViewConfirmation(detail)) throw new Error(detail.preparation?.message ?? detail.checks.find(c=>c.state==="BLOCKED")?.message ?? "暂时无法开启，请查看核验结果。");
    if (confirmationTerms(detail)!==terms) throw new Error("账户或策略参数已变化，请查看新的实盘确认单。");
    if (validReview(s)) return detail.review;
    if (!prepared && execution?.action==="prepare" && execution.code==="INSTALL_REQUIRED") {
      prepared=true;
      const reply=await request(s,"/"+id+"/prepare",{revision});
      if (current!==s || s.scopeEpoch!==epoch || s.scopeStale || document.hidden) break;
      s.detail=reply;
      if (reply.preparation?.status==="BLOCKED") throw new Error(reply.preparation.message ?? "本机准备尚未完成。");
    }
    await new Promise(resolve=>setTimeout(resolve,750));
  }
  throw new Error("本次确认已结束。请查看当前状态，再决定是否开启。");
}

async function act(s,action,reviewAfterSave=false) {
  if (s.busy || current !== s) return;
  if (["save","recover-save"].includes(action) && location.hash!==draftPath(s.route)+(s.route.editSection ? "/"+s.route.editSection : "")) return;
  if (["prepare","review","confirm"].includes(action) && (s.scopeStale || document.hidden)) return;
  if (action==="reload") return load(s);
  if (action==="requirements") {
    const target=s.root.querySelector(".live-check[data-state=blocked]") ?? s.root.querySelector('[data-live-action="refresh"]');
    if (target) { target.tabIndex=-1; target.focus(); target.scrollIntoView({block:"center"}); }
    return;
  }
  if (action==="replace") {
    if (!await confirmChange({title:"载入已保存版本",description:"当前表单的未保存修改将被替换。",button:"载入新版本"},s.controller.signal)) return;
    remember(s.key,null); return load(s);
  }
  const strategy = s.detail?.strategy;
  const scopeEpoch=s.scopeEpoch;
  let newDetail;
  try {
    s.error = ""; s.notice = "";
    if (action==="save") {
      const form = s.root.querySelector("[data-live-form]");
      if (!form || !form.reportValidity() || s.conflict) return;
      capture(s,form);
      const editing = strategy && s.route.tab!=="copy";
      const data = {...s.draft,...(editing ? {revision:s.editRevision} : {})};
      const signature = JSON.stringify(data);
      if (s.attempt?.signature !== signature) s.attempt = {signature,requestId:crypto.randomUUID()};
      s.attempt.reviewAfterSave=Boolean(reviewAfterSave && s.route.monitorOrigin && s.watchCanOpen);
      s.attempt.submitted=true;
      remember(s.key,{draft:s.draft,revision:s.editRevision,attempt:s.attempt});
      s.busy = true; paint(s);
      await submitDraft(s);
      return;
    }
    if (action==="recover-save" && s.attempt?.submitted) {
      s.busy=true; paint(s);
      if (!await findSavedDraft(s) && current===s) await submitDraft(s);
      return;
    }
    if (!strategy) return;
    if (action==="hide-balance") {s.balanceOpen=false;return;}
    if (["open-balance","inspect-balance","dismiss-balance","record-external-balance","retain-exposure","finish-hedge"].includes(action)) {
      const access=balanceAccess(strategy.execution,s.detail.control);
      if (!s.detail.balanceAvailable || access==="closed" || access==="remainder" && !["retain-exposure","finish-hedge"].includes(action) ||
          s.scopeStale || document.hidden) return;
      s.busy=true;
      const suffix="/"+strategy.id+"/balance";
      if (action!=="open-balance") {
        const life=strategy.execution?.lifecycle;
        if (!s.balanceOpen && !(life?.phase==='CHOICE' && ['finish-hedge','retain-exposure'].includes(action))) return;
        if (action==='finish-hedge' && !(life?.offer?.expiresAt>Date.now())) {s.notice='报价已过期，正在更新。';return;}
        const review=action==='finish-hedge' ? life?.offer?.review : action==="retain-exposure" ? s.balance?.handoff?.review : s.balance?.review;
        if (action==="inspect-balance" ? !s.balance?.halted : !review) return;
        const payload={action,revision:strategy.revision,id:crypto.randomUUID().replaceAll("-","")};
        if (action!=="inspect-balance") payload.review=review;
        await request(s,suffix,payload);
      }
      window.dispatchEvent(new Event('strategy-operation'));
      if (access==="remainder" && strategy.execution?.lifecycle?.mode==="FINISH") {
        s.balance=null;s.balanceOpen=false;s.balanceReadAt=0;
        newDetail=await request(s,"/"+strategy.id);
      } else {
        s.balance=await request(s,suffix);
        s.balanceOpen=true;
        return;
      }
    } else if (action==="refresh" && strategy.status==="ACTIVE") { await pollProgress(s); return; }
    else if (["freeze-pair","finish-pair","resume-pair","check-resume","start-new-group"].includes(action)) {
      if (document.hidden || !lifecycleChoices(s).some(([, ,enabled])=>enabled===action)) return;
      const op=({"freeze-pair":"FREEZE","finish-pair":"FINISH","resume-pair":"RESUME","check-resume":"CHECK_RESUME","start-new-group":"START_NEW_GROUP"})[action];
      let scope={};
      if (op==="START_NEW_GROUP") {
        const {handoff}=s.balance;
        scope={freezeId:strategy.execution.lifecycle.id,review:handoff.review};
        s.busy=true;
        s.reviewDialog=new AbortController();
        const ok=await confirmChange({title:"保留这笔敞口并开始新一组？",description:"原组的单边仓位留在账户中，由你管理。策略按原配置等待下一组机会。",
          facts:[["策略",strategy.name],["本组净敞口（基础资产）",handoff.quantity]],
          button:"保留并开始"},AbortSignal.any([s.controller.signal,s.reviewDialog.signal]));
        if (!ok || current!==s || s.scopeEpoch!==scopeEpoch || document.hidden ||
            !lifecycleChoices(s).some(([, ,enabled])=>enabled===action) || s.balance?.handoff?.review!==scope.review ||
            strategy.execution?.lifecycle?.id!==scope.freezeId) return;
      }
      if (op==="CHECK_RESUME") {
        if (current!==s || !trustedOwner(s) || s.scopeEpoch!==scopeEpoch || navigator.onLine===false || document.hidden) return;
        s.busy=true;s.notice="正在核对当前策略状态…";paint(s);
        const latest=await request(s,"/"+strategy.id+"/progress");
        if (current!==s || s.scopeEpoch!==scopeEpoch || document.hidden) return;
        if (latest.id!==strategy.id || latest.revision!==strategy.revision || latest.status!==strategy.status) {
          await load(s);return;
        }
        strategy.execution=latest.execution;s.detail.control=latest.control;s.progressOffline=false;
        if (!canCheckResume(s)) {s.notice="策略状态已更新，请查看当前执行状态。";return;}
        s.notice="正在检测账户连接与执行条件…";paint(s);
      }
      s.busy=true;
      if (op==="FINISH" || op==="RESUME" && finishedRound(strategy.execution,s.detail.control)) {
        s.balance=null;s.balanceOpen=false;s.balanceReadAt=0;
        paint(s);
      }
      const result=await sendControl(s,strategy,op,s.detail.control,scope);
      if (["FINISH","CHECK_RESUME"].includes(op) && current===s) {
        s.detail.control=result.control;
        s.notice="";
        paint(s);
      }
      newDetail=await request(s,"/"+strategy.id);
    } else if (action==="close-plan") {
      if (strategy.status!=="ACTIVE" || s.scopeStale || document.hidden) return;
      s.busy=true;
      const result=await request(s,"/"+strategy.id+"/close-review",{revision:strategy.revision});
      if (current!==s || document.hidden || scopeEpoch!==s.scopeEpoch) return;
      s.detail.close=result.close;
      if (!result.review) {s.notice=result.close.message ?? "本策略暂时没有可确认的平仓数量。";return;}
      const {id,expiresAt,confirmation}=result.review;
      if (result.close.state!=="READY" || expiresAt<=Date.now()) return;
      s.reviewDialog=new AbortController();
      const expiry=setTimeout(()=>s.reviewDialog?.abort(),expiresAt-Date.now());
      const ok=await confirmChange({title:"只平这份策略",description:"将按原市场反向执行下列两腿，数量来自这份策略尚未平掉的成交。",button:"确认平仓",
        facts:[["策略",strategy.name+" · 第 "+strategy.revision+" 版"],...result.close.legs.map((leg,i)=>[
          i===0?"反向首腿":"反向补腿",(leg.side==="BUY"?"买入 ":"卖出 ")+legTitle(leg)+" · "+leg.quantity+" "+(leg.unit ?? "市场交易单位")])]},
        AbortSignal.any([s.controller.signal,s.reviewDialog.signal]));
      clearTimeout(expiry);
      if (!ok || current!==s || document.hidden || scopeEpoch!==s.scopeEpoch || Date.now()>=expiresAt) return;
      try {
        const reply=await request(s,"/"+strategy.id+"/close-confirm",{revision:strategy.revision,reviewId:id},confirmation);
        if (current===s) s.detail.close=reply.close;
      } catch (err) {
        if (current===s) s.detail=await request(s,"/"+strategy.id);
        throw err;
      }
      return;
    } else if (action==="archive") {
      if (!await confirmChange({title:"归档这份策略",description:"归档后可在已归档策略中查看。原有交易和持仓继续保留归属。",button:"归档"},s.controller.signal)) return;
      s.busy=true;newDetail=await request(s,"/"+strategy.id+"/archive",{revision:strategy.revision});
      if (current===s) {location.hash="#strategies";return;}
    } else if (action==="verify-accounts") {
      if (strategy.status !== "DRAFT" || !strategy.legs.some(leg=>leg.credentialId)) return;
      s.busy=true; s.detail.review=null; s.notice="正在向交易所核验所选 API…"; paint(s);
      newDetail=await request(s,"/"+strategy.id+"/verify-accounts",{revision:strategy.revision});
      const attempts=Object.entries(newDetail.accountTests ?? {});
      if (!attempts.length) throw new Error("尚未取得本次复测结果，请刷新状态。");
      const refreshed=attempts.filter(([,issue])=>issue == null).map(([v])=>venues[v]);
      s.notice=refreshed.length ? refreshed.join("、")+" 的核验结果已更新。" : "本次复测未完成，请查看对应账户。";
    } else if (action==="prepare") {
      if (strategy.status !== "DRAFT" || !draftChecks(s.detail).some(c=>c.action==="prepare" && c.state==="BLOCKED")) return;
      s.busy=true;
      s.reviewDialog=new AbortController();
      const legacy=s.detail.checks.some(item=>item.code==="LEGACY_INSTALL_REQUIRED");
      if (!await confirmChange({title:legacy ? "交接本机执行服务" : strategy.source ? "重新准备这组凭据" : "准备本机实盘执行服务",description:legacy ?
        "系统将核对原服务已暂停、原单已结束，再保留原配置并为这份策略建空账本。仍有待处理交易时，请先在原工作台处理。" : strategy.source ?
        "本机将核对原策略的暂停回执、原单及两地账户，再准备新凭据。准备完成后仍需本人重新确认开启。" :
        "接下来会出现本机安装确认。准备完成后服务保持只读，开启实盘需要单独复核并确认。",button:"继续准备",facts:[
        ["策略",strategy.name+" · 第 "+strategy.revision+" 版"],
      ]},AbortSignal.any([s.controller.signal,s.reviewDialog.signal])) || current !== s || s.scopeStale) return;
      s.reviewDialog=null;
      s.detail.review=null; paint(s);
      newDetail = await request(s,"/"+strategy.id+"/prepare",{revision:strategy.revision});
    } else if (action==="confirm") {
      if (!canViewConfirmation(s.detail)) return;
      const original=s.detail, initialReview=validReview(s) ? original.review : null, revision=strategy.revision;
      if (!initialReview && !(original.sheetExpiresAt>Date.now())) return;
      const hedge = original.runtimeHedge ?? original.entryPolicy.hedge, quote = quoteFacts(original.quotePreview);
      s.busy = true;
      s.reviewDialog = new AbortController();
      const closeSheet = !initialReview ? setTimeout(()=>{
        s.reviewDialog?.abort();
        s.notice="本次实盘确认单已到期，请重新复核。";
      },original.sheetExpiresAt-Date.now()) : null;
      const accepted = await confirmChange({title:"实盘确认单",description:"确认后，工作台将核对账户和可用资金，并按以下条件开启策略。",button:"确认开启实盘",facts:[
        ["策略",strategy.name+" · 第 "+revision+" 版"],
        ...(strategy.templateId===customId ? pairFacts(strategy,s.catalog.accounts,original.checks):[...strategy.legs.map(leg=>[venues[leg.venue]+" · "+leg.symbol,
          choiceLabel(s.catalog.accounts.find(c=>sameLeg(c,leg)))+" · 额度"+venueLimit(strategy.settings.quoteByVenue[leg.venue])+
          (original.checks.some(c=>c.id === leg.venue && c.tradePermission === "UNKNOWN") ? " · 交易权限无法预查" : "")]),
        ["允许买入",strategy.settings.buyOn.map(v=>venues[v]).join("、")],["策略总额度",capitalLimit(strategy.settings.totalCapitalUsdt)],["每腿上限",amount(strategy.settings.maxLegUsdt)],
        ["入场门槛",bp(s.detail.entryPolicy.parameters.min_bp)+" 至 "+bp(s.detail.entryPolicy.parameters.max_bp)+"，按成交后库存计算"],
        hedge ? ["补腿最低净价差",hedge.floorBp+" BP，挂单满 "+(hedge.repriceWaitMs/1000)+" 秒后可改价"] : ["配平方式","沿用原限价"],
        ...(quote.length ? [["盘口估算时间",time(s.detail.quotePreview.observedAtMs)+"（北京时间）"],...quote] : [["预计净价差","待取得本笔盘口"]]),
        ...Object.entries(limits).map(([k,label])=>[label,amount(s.detail.runtimeLimits?.[k] ?? strategy.settings.riskLimits?.[k])])]),
      ]},AbortSignal.any([s.controller.signal,s.reviewDialog.signal]));
      clearTimeout(closeSheet);
      s.reviewDialog=null;
      if (!accepted || current !== s) return;
      if (s.scopeStale || scopeEpoch!==s.scopeEpoch || document.hidden) return;
      if (initialReview && !validReview(s)) { s.detail.review=null; s.notice="本次实盘确认单已到期，请重新复核。"; return; }
      if (!initialReview) { s.preparingConfirmation=true; paint(s); }
      const {id,confirmation}=initialReview ?? await prepareConfirmedTerms(s,original,scopeEpoch);
      s.preparingConfirmation=false;
      if (current!==s || s.scopeStale || s.scopeEpoch!==scopeEpoch || document.hidden || !validReview(s)) return;
      s.detail.review=null; paint(s);
      try { newDetail = await request(s,"/"+strategy.id+"/confirm",{revision,reviewId:id},confirmation); }
      catch (error) {
        if (current !== s) return;
        s.notice="请根据当前策略和开启回执核对结果。";
        const latest = await request(s,"/"+strategy.id);
        if (latest.strategy?.id === strategy.id) s.detail=latest;
        throw error;
      }
    } else {
      if (action==="review" && !canViewConfirmation(s.detail)) return;
      s.busy=true; s.detail.review=null; paint(s);
      newDetail = action==="review" ? await request(s,"/"+strategy.id+"/review",{revision:strategy.revision}) : await request(s,"/"+strategy.id);
    }
    if (newDetail?.strategy?.id !== strategy.id) throw new Error("收到的结果与本次策略不符，请重新读取。");
    if (s.scopeStale) {
      newDetail.review=null;
      if (action==="refresh" && s.scopeEpoch===scopeEpoch && !document.hidden) s.scopeStale=false;
    }
    s.detail = newDetail;
    if (action==="check-resume") s.notice="";
    if (action === "review" && !s.scopeStale && canViewConfirmation(s.detail)) queueMicrotask(()=>void act(s,"confirm"));
  } catch(e) {
    if (!s.controller.signal.aborted && !(s.detail?.preparation?.status==="BLOCKED" &&
        s.detail.preparation.message===e.message)) s.error = e.message;
    if (action === "verify-accounts" || action==="check-resume") {
      s.notice="";
      if (current === s) {
        try {
          const observed=await request(s,"/"+strategy.id);
          if (current===s && observed.strategy?.id===strategy.id && observed.strategy.revision===strategy.revision) {
            s.detail=observed;
          }
        } catch { if (action==="check-resume") s.progressOffline=true; }
      }
    }
    if ((action==="save" || action==="recover-save") && s.attempt?.submitted && current===s) {
      if (action==="save") {
        try { if (await findSavedDraft(s)) return; } catch { /* Resume with the original request when the service returns. */ }
      }
      s.error="";
      s.saveRetryMs=Math.min(30000,(s.saveRetryMs ?? 2000)*2);
    } else if ((action==="save" || action==="recover-save") && strategy && current===s) {
      try { const latest=await request(s,"/"+strategy.id); s.conflict=latest.strategy?.revision !== s.editRevision; } catch { /* Keep the original draft to retry. */ }
    }
  } finally { s.preparingConfirmation=false; s.reviewDialog=null; s.busy=false; paint(s); refreshOnReturn(s); }
}

export function detach() {
  if (!current) return;
  current.controller.abort();
  clearTimeout(current.timer);
  clearTimeout(current.expires);
  clearTimeout(current.marketExpiry);
  stopTrendClock(current);
  current=null;
}
export function refreshMarket() {
  if (current?.detail?.strategy.status === "ACTIVE" && !current.draft && !document.hidden) paintStrategyMarket(current);
}
export function mount(ctx,root,route) {
  detach();
  const variant=route.monitorOrigin?".watch."+route.monitorOrigin.id+"."+route.monitorOrigin.version:
    route.id==="new"&&route.tab==="custom"?".custom":route.tab==="copy"?".copy":"";
  const s = {root,route,ctx,native:ctx.nativeWorkspace,scopeEpoch:0,controller:new AbortController(),key:"alpha.live-strategy.draft."+(route.id ?? "list")+variant};
  s.reducedTrendMotion = matchMedia("(prefers-reduced-motion: reduce)");
  s.trendView = cached("alpha.strategy.trend-view") === "net" ? "net" : "price";
  s.boardReview=route.id===boardReview?.id && !route.tab ? boardReview : null;
  boardReview=null;
  s.focusRisk = route.editSection === "risk";
  if (route.id==="new" || ["edit","copy"].includes(route.tab)) {
    const saved=cached(s.key);
    if (saved?.attempt?.submitted) s.attempt=saved.attempt;
  }
  current=s;
  paint(s);
  const opts={signal:s.controller.signal};
  s.reducedTrendMotion.addEventListener("change",()=>{if (s.trendNode) paintStrategyMarket(s);},opts);
  const dismissOutside = event => {
    const menu = root.querySelector("[data-live-more][open]");
    if (menu && !menu.contains(event.target)) menu.open = false;
  };
  document.addEventListener("pointerdown",dismissOutside,opts);
  document.addEventListener("focusin",dismissOutside,opts);
  root.addEventListener("keydown",event=>{
    const menu = event.target.closest("[data-live-more][open]");
    if (menu && event.key === "Escape") {
      event.preventDefault();
      menu.open = false;
      menu.querySelector("summary").focus();
    }
  },opts);
  root.addEventListener("toggle",event=>{
    if (event.target.matches?.('[data-live-details="equity"][open]')) void loadEquity(s);
  },{...opts,capture:true});
  root.addEventListener("pointerdown",()=>{s.cardPressed=true;},opts);
  window.addEventListener("pointerup",()=>{s.cardPressed=false;},opts);
  window.addEventListener("pointercancel",()=>{s.cardPressed=false;},opts);
  window.addEventListener("online",()=>{
    if (s.marketDetail) s.marketDetail.next = s.marketDetail.nextQuotes = 0;
    if (s.attempt?.submitted) {
      if (s.catalog && s.draft) void act(s,"recover-save");
      else void load(s);
    } else if (!s.route.id && s.catalog) {clearTimeout(s.timer);void pollCards(s);}
    else if (s.detail?.strategy?.status==="ACTIVE") {clearTimeout(s.timer);void pollProgress(s);}
  },opts);
  window.addEventListener("offline",()=>{
    s.cardOffline="offline";s.progressOffline="offline";
    if (s.detail?.strategy?.status==="ACTIVE") {s.reviewDialog?.abort();showProgress(s);}
    else if (!s.route.id) showCardStates(s);
  },opts);
  document.addEventListener("visibilitychange",()=>{
    if (document.hidden) {
      stopTrendClock(s);
    } else if (s.marketDetail) {
      s.marketDetail.next = s.marketDetail.nextQuotes = 0;
    }
    if (!s.route.id && !document.hidden) {void pollCards(s);return;}
    if (s.draft || !s.detail) return;
    if (document.hidden && s.detail.strategy.status==="ACTIVE" && s.reviewDialog) {
      s.scopeEpoch++;s.reviewDialog.abort();return;
    }
    if (document.hidden && s.detail.strategy.status==="DRAFT") {
      s.scopeEpoch++;
      s.scopeStale=true;
      s.refreshOnReturn=true;
      s.detail.review=null;
      s.reviewDialog?.abort();
      paint(s);
    } else if (!document.hidden && s.refreshOnReturn) refreshOnReturn(s);
    else if (!document.hidden && s.detail.strategy.status==="ACTIVE") {showProgress(s);void pollProgress(s);}
  },opts);
  root.addEventListener("input",e=>{
    const form=e.target.closest("[data-live-form]");
    if (form && !s.busy && s.draft && e.target.name !== "templateId") {
      capture(s,form);
      const preview = form.querySelector("[data-quote-preview]");
      if (e.target.name!=="name") {
        s.quoteEdited=true;
        if (preview && s.detail?.quotePreview) preview.textContent="保存并重新核对后，按更新的配置估算净价差。";
      }
      if (e.target.name.startsWith("quote-")) allocationChart(form.querySelector("[data-allocation]"),s.draft.settings.quoteByVenue);
    }
  },opts);
  root.addEventListener("change",e=>{
    const form=e.target.closest("[data-live-form]");
    if (form && !s.busy && s.draft) {
      capture(s,form);
      if (e.target.name==="templateId" || e.target.name.startsWith("leg-") || /^(market[01]|sizingMode|entryMode)$/.test(e.target.name)) paint(s);
    }
  },opts);
  root.addEventListener("submit",e=>{
    if (!e.target.matches("[data-live-form]")) return;
    e.preventDefault();
    void act(s,"save",e.submitter?.value==="review");
  },opts);
  root.addEventListener("click",e=>{
    const choice = e.target.closest(".live-more-list a,.live-more-list button");
    if (choice) {
      const menu = choice.closest("details");
      menu.open = false;
      menu.querySelector("summary").focus({preventScroll:true});
    }
    const depth=e.target.closest("[data-toggle-depth]");
    if (depth && s.marketDetail) {
      s.marketDetail.depthOpen=!s.marketDetail.depthOpen;
      paintStrategyMarket(s);
      return;
    }
    const trend=e.target.closest("[data-strategy-market] [data-trend-view]");
    if (trend && s.detail?.strategy.status==="ACTIVE") {
      s.trendView=trend.dataset.trendView;
      remember("alpha.strategy.trend-view",s.trendView);
      paintStrategyMarket(s);
      return;
    }
    const search=e.target.closest("[data-pair-search]");
    if (search) void searchMarkets(s,Number(search.dataset.pairSearch)).catch(err=>{if (current===s) {s.error=err.message;paint(s);}});
    const accountLink=e.target.closest("[data-live-leg] a,[data-pair-leg] a");
    if (accountLink && s.draft && !s.busy) {
      capture(s,accountLink.closest("form"));
      const row=accountLink.closest("[data-pair-leg]");
      const index=row?Number(row.dataset.pairLeg):-1;
      const marketId=s.draft.legs[index]?.marketId;
      remember(legReturnKey,marketId?{back:draftPath(s.route),index,marketId}:null);
    }
    const b=e.target.closest("[data-live-action]");
    if (b) void act(s,b.dataset.liveAction);
  },opts);
  void load(s);
}
