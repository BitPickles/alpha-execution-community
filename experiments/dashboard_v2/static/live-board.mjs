import {dashboardFetch} from "./dashboard-auth.mjs";
import {esc, link, badge, time} from "./ui.mjs";
import {boardControlAction,controlBoardStrategy,reviewBoardDraft} from "./live-strategies.mjs";
import {numberOrNull, periods} from "./monitor-data.mjs";
import {groupOutcomes as outcomes,signedValue} from "./trade-display.mjs";
import {homeSystemHealth} from "./local-operations.mjs";
import {boardNotices, BoardReads, noticePage, noticeRow, noticeSection} from "./board-notices.mjs";
import {bindMonitor,captureMotion,performanceCurve,profit,renderWithStableReturns} from "./monitor.mjs";
import {nextRunExpiry,nextRunRead,runReadError,strategyRunOrbit,strategyRunState} from "./strategy-run-status.mjs";
import {boardQuoteView} from "./board-quotes.mjs";

const prefix = "/api/operations/v1/";
const scopeId = /^ls-[a-f0-9]{32}$/;
const groupId = /^grp-[a-f0-9]{20}$/;
const recentWindow = 10 * 60_000;
const homeOrbit = strategyRunOrbit+'<svg class="board-orbit-arc" viewBox="0 0 34 34" aria-hidden="true">'+
  '<circle cx="17" cy="17" r="15.5" pathLength="100"/></svg>';
const noData = text => `<p class="local-note">${esc(text)}</p>`;
const strategyLink = id => "#live-strategies/" + encodeURIComponent(id);
const tradeLink = (scope, id) => "#trades/" + encodeURIComponent(scope) + "/" + encodeURIComponent(id);
const value = v => esc(v ?? "未取得");
let session;
let sessionOnlyReads;

function set(node, html) {
  if (node._boardHTML === html) return;
  node.innerHTML = html;
  node._boardHTML = html;
}

async function get(path, signal) {
  const response = await dashboardFetch(prefix + path, {signal:AbortSignal.any([signal,AbortSignal.timeout(8000)])});
  if (!response.ok) throw Object.assign(new Error("暂时无法读取。"),{httpStatus:response.status});
  return response.json();
}

function paintStrategies(s,items,options,contributions) {
  const container=s.root.querySelector("[data-board-strategies]");
  const count=s.root.querySelector("[data-board-running-count]");
  const entries=items?.filter(item=>item.archivedAt==null);
  if (!entries?.length) {
    set(container,noData(entries?"尚未保存策略。":"策略列表暂时无法读取。")+
      (entries && s.ctx.workspaceWritable ? link("创建策略","#live-strategies/new/custom","button button-primary") : ""));
    count.textContent="";
    return;
  }
  let list=container.querySelector("ul");
  if (!list) {
    list=document.createElement("ul");
    list.className="board-strategies";
    container.replaceChildren(list);
    container._boardHTML=null;
  }
  const old=new Map(Array.from(list.children,row=>[row.dataset.strategyId,row]));
  const owned=new Map((contributions??[]).map(row=>[row.strategyId,row.netUsdt]));
  let running=0, checking=0;
  entries.forEach((item,index)=>{
    const state=strategyRunState(item,options);
    const action=s.ctx.workspaceWritable && !s.catalogError && (item.status==="DRAFT"?"REVIEW":boardControlAction(item,state));
    const name=item.name, href=strategyLink(item.id);
    let row=old.get(item.id);
    if (!row) {
      row=document.createElement("li");
      row.className="board-strategy-row strategy-run-status";
      row.dataset.strategyId=item.id;
      row.innerHTML='<span class="board-border-light" aria-hidden="true"><i></i></span>'+
        '<span class="board-orbit-slot"></span><div class="board-strategy-name"><strong></strong></div>'+
        '<div class="strategy-run-copy"><span class="board-run-label"></span><span class="board-bars"></span></div>'+
        '<span class="board-strategy-pnl"></span><small class="board-quantity"></small>';
      row.style.setProperty("--edge-delay",(-2.7*index)+"s");
    }
    old.delete(item.id);
    if (list.children[index]!==row) list.insertBefore(row,list.children[index]??null);
    row.dataset.runIndicator=state.indicator;
    row.dataset.runIntent=state.intent;
    row.dataset.revision=item.revision;
    if (state.indicator==="running") running++;
    const slot=row.querySelector(".board-orbit-slot");
    const label=(action==="FREEZE"?"暂停":action==="CHECK_RESUME" || action==="RESUME"?"开始":item.status==="DRAFT"?"查看开启条件":"查看策略详情")+" · "+name;
    const a11y=' class="board-orbit-action" aria-label="'+esc(label)+'" title="'+esc(label)+'"';
    const icon=homeOrbit+(action ? '<i class="board-orbit-glyph" aria-hidden="true"></i>' : "");
    set(slot,action ? '<button type="button" data-board-control="'+action+'"'+a11y+'>'+icon+'</button>' :
      '<a href="'+esc(href)+'"'+a11y+'>'+icon+'</a>');
    const quotes=boardQuoteView(row,item,state,s,options.online,()=>paint(s));
    if (quotes?.checkLabel) checking++;
    row.toggleAttribute("data-board-quotes",Boolean(quotes));
    set(row.querySelector(".board-strategy-name strong"),link(name,href,"text-link"));
    set(row.querySelector(".board-bars"),quotes?.bars ?? "");
    const runLabel=row.querySelector(".board-run-label");
    runLabel.classList.toggle("local-sr-only",Boolean(quotes?.replaceStatus));
    if (quotes?.checkLabel) {
      set(runLabel,'<small class="board-entry-check" title="'+esc(state.detail || state.label)+'">'+esc(quotes.checkLabel)+'</small>');
    } else {
      set(runLabel,"<strong>"+esc(state.displayLabel??state.label)+"</strong>"+
        (state.detail?"<small>"+esc(state.detail)+"</small>":""));
    }
    const net=owned.get(item.id) ?? (contributions && !owned.has(null) ? "0" : null);
    set(row.querySelector(".board-strategy-pnl"),signedValue(net,"USDT",2));
    set(row.querySelector(".board-quantity"),quantities(state.progress?.group,true));
  });
  for (const row of old.values()) row.remove();
  count.textContent=[running || !checking ? running+" 个运行中" : "",checking ? checking+" 个核验中" : ""].filter(Boolean).join(" · ");
}

function contributionList(rows, catalog) {
  if (!rows) return noData("各策略的结算归属待核对。");
  if (!rows.length) return noData("今天还没有已结算的交易。");
  const known = new Map([...(catalog?.archivedStrategies ?? []),...(catalog?.strategies ?? [])].map(item=>[item.id,item]));
  return '<ul class="board-contributions">' + [...rows].sort((a,b)=>Math.abs(Number(b.netUsdt))-Math.abs(Number(a.netUsdt)))
    .map(row=>{
      const item=known.get(row.strategyId);
      return `<li>${item ? link(item.name,strategyLink(item.id),"text-link") : esc(row.name || "归属待核对")}
        ${signedValue(row.netUsdt,"USDT",2)}</li>`;
    }).join("")+"</ul>";
}

const venueLabel = venue => ({bitget:"Bitget",gate:"Gate",binance:"Binance",okx:"OKX",bybit:"Bybit"}[venue] ?? venue);
const fillNumber=new Intl.NumberFormat("zh-CN",{maximumSignificantDigits:12});
function fillAmount(raw) {
  const amount=numberOrNull(raw);
  return amount===null?"待核对":'<b title="'+esc(raw)+'">'+esc(fillNumber.format(amount))+'</b>';
}
function fillRows(data, firstUse) {
  if (firstUse) return noData("开始实盘后，这里会显示每一笔双腿成交。");
  const groups=data?.recentGroups;
  const partial=data?.coverage==="UNAVAILABLE" ? noData("部分成交记录待核对。") : "";
  if (!Array.isArray(groups)) return partial || noData("最近双腿成交待核对。");
  if (!groups.length) return partial || noData("暂无实盘成交。");
  return partial+'<ol class="board-trade-cards" aria-label="最近成交，最新在前">'+groups.map(group=>{
    const href=tradeLink(scopeId.test(group.strategyId)?group.strategyId:"all",group.groupId);
    const legs=group.legs.map(leg=>{
      const side={BUY:"买入",SELL:"卖出"}[leg.side] ?? "方向待核对";
      return '<li><b data-side="'+esc(leg.side)+'">'+side+'</b><strong>'+esc(venueLabel(leg.venue))+'</strong>'+
        '<span>'+esc(leg.instrument)+'</span><span>均价 '+fillAmount(leg.price)+'</span><span>成交量 '+fillAmount(leg.qty)+'</span></li>';
    }).join("");
    const incomplete=group.evidenceStatus==="INCOMPLETE";
    const outcome=incomplete?"部分回报待核对":outcomes[group.status];
    const note=group.partialWindow?"仅显示最近收到的成交，完整记录见交易明细。":
      group.legs.length===1?"另一腿尚无成交回报":"";
    const single=note?'<p class="board-missing-leg">'+note+'</p>':"";
    return '<li class="board-trade-card" data-fill-id="'+esc(group.id)+'" data-fill-at="'+esc(group.atMs)+'">'+
      '<div class="board-trade-body"><header>'+link(group.name||"归属待核对",href,"text-link")+
      '<span class="board-fill-time"><i class="board-fill-light" aria-hidden="true"></i><time>'+esc(time(group.atMs))+'</time></span>'+
      (outcome?'<small>'+esc(outcome)+'</small>':"")+'</header><ul class="board-trade-legs">'+legs+'</ul>'+single+'</div>'+
      '<div class="board-group-net"><small>双腿已实现盈亏</small>'+signedValue(incomplete?null:group.realizedPnlUsdt,"USDT",4,
        {missing:incomplete?"待核对":"待结算"})+'</div></li>';
  }).join("")+"</ol>";
}

function syncFillLights(root, sessionState) {
  const now=Date.now();
  clearTimeout(sessionState.fillExpiry);
  let next=Infinity;
  for (const row of root.querySelectorAll("[data-fill-at]")) {
    const age=now-Number(row.dataset.fillAt);
    if (age>=0 && age<recentWindow) {
      next=Math.min(next,recentWindow-age);
      if (!row.hasAttribute("data-recent")) {
        row.style.setProperty("--fill-age",`-${age}ms`);
        row.setAttribute("data-recent","");
        row.querySelector("time").title="10 分钟内成交";
      }
    } else if (row.hasAttribute("data-recent")) {
      row.removeAttribute("data-recent");
      row.querySelector("time").removeAttribute("title");
    }
  }
  if (Number.isFinite(next)) sessionState.fillExpiry=setTimeout(()=>syncFillLights(root,sessionState),next+1);
}

const sourceTitle = row => row.origin?.kind === "MONITOR" ? "监控开仓 · " + row.name : row.name || "来源待核对";
function quantities(group,highlightRemaining=false) {
  if (!group) return "";
  const items = [["首腿成交",group.firstFilled,group.firstUnit],["已配平",group.hedged,group.hedgeUnit],
    ["待配平",group.remaining ?? group.unhedged,group.remainingUnit]];
  const values=items.filter(([,qty])=>qty!=null).map(([label,qty,unit])=>{
    const text=esc([label,qty,unit || group.unit].filter(Boolean).join(" "));
    return highlightRemaining && label==="待配平" && Number(qty)>0 ? "<strong>"+text+"</strong>" : text;
  });
  if (group.refreshStatus==="UPDATING") values.push("截至 "+esc(time(group.observedAtMs))+"，正在更新");
  return values.join(" · ");
}
function tradeRows(data, scope, firstUse=false) {
  if (!data) return noData("交易记录暂时无法读取。");
  const rows = data.rows ?? [];
  if (firstUse && !rows.length) return noData("开始实盘后，可在这里查看双腿委托和成交。");
  const unavailable = data.coverage === "UNAVAILABLE" ? noData(rows.length ? "部分交易记录仍待核对。" : "执行账本暂时无法读取。") : "";
  if (!rows.length) return unavailable || noData(scope === "all" ? "尚无实盘交易记录。" : "这份策略尚无实盘交易记录。");
  return unavailable + '<ul class="board-trades">' + rows.map(row =>
    `<li><div><strong>${link(sourceTitle(row),tradeLink(scope,row.id),"text-link")}</strong>
      ${badge(row.needsOwner ? "WARNING" : "INFO",row.label || outcomes[row.status] || "成交待核对")}</div>
      <span>${quantities(row.quantities) || esc(row.markets?.join(" / ") || "双腿交易")}</span><small>${tradeTime(row)}</small></li>`
  ).join("") + "</ul>";
}

function tradeTime(row) {
  if (row.atMs==null) return "时间未取得";
  const prefix = {GROUP_CLOSED:"账本结算于 ",GROUP_STARTED:"账本开始于 "}[row.timeSource] || "";
  return prefix + esc(time(row.atMs));
}

function orders(row) {
  return (row.orders ?? []).map(order => {
    const fills = order.fills ?? [];
    return `<article class="board-order"><h3>${esc(order.venue)} · ${esc(order.instrument)} · ${order.side === "BUY" ? "买入" : "卖出"}</h3>
      <p>委托 ${value(order.quantity)} · 已成交 ${value(order.filledQty)} · 限价 ${value(order.limitPrice)}</p>
      ${fills.length ? `<ul>${fills.map(fill=>`<li>${esc(time(fill.atMs))} · 成交 ${value(fill.qty)} @ ${value(fill.price)}</li>`).join("")}</ul>`
        : noData(order.attempted ? "尚无成交回报。" : "尚无已发送委托回报。")}</article>`;
  }).join("") || noData("尚无可核对的委托回报。");
}

function openReadHistory() {
  const prefix = "3dquant.home.read.v1." + (document.documentElement.hasAttribute("data-m4-runtime") ? "native." : "local.");
  if (sessionOnlyReads) return sessionOnlyReads;
  let storage;
  try { storage = window.localStorage; } catch { /* Browser storage is optional. */ }
  const reads = sessionOnlyReads = new BoardReads(storage,prefix);
  window.addEventListener("storage", event => {
    if (event.storageArea !== storage) return;
    if (event.key === null) reads.rows = new BoardReads(storage,prefix).rows;
    else if (event.key.startsWith(prefix)) reads.changed(event.key,event.newValue);
    else return;
    if (session?.reads === reads) paint(session);
  });
  return reads;
}

function paintNotices(s, list, options) {
  const panel = s.root.querySelector(".board-system-panel");
  const snapshot = s.operations.operations;
  const messages = boardNotices(s.operations, list, options);
  const partial = Boolean(snapshot?.moreRisks || snapshot?.nextAttentionOffset || snapshot?.attentionOffset);
  const byStrategy = new Map((list ?? []).map(item => [item.id, item]));
  s.reads.reconcile(messages, row => {
    if (!options.online || !snapshot) return false;
    if (row.strategy) {
      const strategy = byStrategy.get(row.strategy);
      return Array.isArray(list) && !s.catalogError &&
        (!strategy || strategy.status !== "ACTIVE" || Boolean(strategyRunState(strategy, options).progress));
    }
    if (row.source === "health") {
      if (row.id === "health/accounts") return snapshot.sources.m4?.accountQuality === "FRESH";
      if (row.id === "health/platform") return snapshot.sources.monitoring?.quality === "AVAILABLE";
      return snapshot.sources.strategies?.quality === "AVAILABLE";
    }
    return snapshot.attentionComplete === true && !partial;
  });
  s.noticeRows = new Map(messages.map(row => [row.id, row]));
  const unread = messages.filter(row => !s.reads.isRead(row));
  const pending = messages.filter(row => row.owner);
  const history = [...s.reads.rows.values()].sort((a,b) => b.at - a.at);
  const health = homeSystemHealth(s.operations, {
    detail:partial || messages.some(row => row.source !== "health" || row.id === "health/accounts"),
    online:options.online, compact:true,
    catalogError:(list ?? []).some(item => item.status === "ACTIVE" && strategyRunState(item, options).indicator === "unknown") ||
      (!list && s.catalogError), ledgerMissing:s.historyLoaded && (!s.data || s.data.coverage === "UNAVAILABLE") &&
        !(s.data?.ledgerConnection === "NOT_CONNECTED" && list?.length === 0 && !s.catalog?.archivedStrategies?.length),
  }, s.health);
  set(panel.querySelector("[data-board-health]"), health);
  const counts = [];
  const urgent = messages.filter(row => row.severity === "P0").length;
  if (urgent) counts.push(urgent + " 项紧急");
  if (pending.length) counts.push(pending.length + " 项待处理");
  if (unread.length) counts.push(unread.length + " 条未读");
  if (!counts.length && messages.length) counts.push(messages.length + " 项跟踪中");
  if (partial) counts.push("还有其他记录");
  const follow = pending.length === 1 && s.reads.isRead(pending[0]) ? link("去处理", pending[0].href, "text-link") : "";
  set(panel.querySelector("[data-board-notice-count]"), esc(counts.join(" · ")) + (follow ? " " + follow : ""));
  const preview = s.inbox ? noticePage(unread, s.unreadPage, 10, "unread", row => noticeRow(row)) :
    noticePage(unread.slice(0, 2), 0, 2, "unread", row => noticeRow(row));
  set(panel.querySelector("[data-board-alerts]"), preview);
  const fold = panel.querySelector("[data-board-read-fold]");
  fold.hidden = !history.length;
  set(panel.querySelector("[data-board-read-count]"), "已读消息（" + history.length + "）");
  set(panel.querySelector("[data-board-read-list]"), noticePage(history, s.readPage, 5, "read", receipt => {
    const active = s.noticeRows.get(receipt.id);
    return noticeRow(active && s.reads.isRead(active) ? active : receipt, true);
  }));
  if (s.inbox && partial) {
    set(s.root.querySelector("[data-board-more-risks]"), link("查看其余风险与待办", "#risk-center", "text-link"));
  } else if (s.inbox) set(s.root.querySelector("[data-board-more-risks]"), "");
}

function paint(s) {
  if (session !== s) return;
  const {root, scope, group, home, data, catalog, ctx} = s;
  const list = catalog?.strategies;
  const archived = catalog?.archivedStrategies ?? [];
  const firstUse = scope === "all" && data?.ledgerConnection === "NOT_CONNECTED" && list?.length === 0 && !archived.length;
  const item = scope !== "all" && [...(list || []),...archived].find(i=>i.id===scope);
  if (home || s.inbox) {
    const options={online:navigator.onLine!==false,readError:s.catalogError};
    clearTimeout(s.statusExpiry);
    if (options.online) s.statusExpiry=nextRunExpiry(list,()=>paint(s));
    paintNotices(s,list,options);
    if (s.inbox) return;
    paintPerformance(s);
    if (catalog || s.catalogError) paintStrategies(s,list,options,data?.performance?.contributions);
    if (s.historyLoaded) {
      const container=root.querySelector("[data-board-trades]");
      set(container,fillRows(data,firstUse));
      syncFillLights(container,s);
    }
  } else {
    const row = group && data?.rows?.find(trade=>trade.id===group);
    const more = data?.next ? '<button type="button" data-trades-next>查看更多交易</button>' : "";
    set(root.querySelector("[data-board-trades]"),group
      ? row ? `<h2>${esc(sourceTitle(row))}</h2><p>${esc(row.label || outcomes[row.status] || "成交待核对")}</p>` +
        (row.evidenceStatus==="INCOMPLETE" ? noData("部分原委托尚待核对。"+tradeTime(row)) : "") +
        quantities(row.quantities) + orders(row) +
        (row.needsOwner && row.recoveryHref ? (ctx.liveControlSupported ? `<button type="button" class="button" data-open-live data-live-scope data-live-group="${esc(row.id)}">处理这笔交易</button>`
          : noData("执行服务恢复连接后可处理本组。")) : "")
        : noData(data ? "当前账本中未找到这笔交易。" : "交易明细暂时无法读取。")
      : (item ? `<h2>${esc(item.name)}</h2>` : "") + tradeRows(data,scope,firstUse) + more);
  }
}

function paintPerformance(s) {
  const root = s.root.querySelector("[data-board-performance]");
  const facts = s.data?.coverage === "AVAILABLE" ? s.data.performance : null;
  const period = s.ctx.state.monitorPeriod ?? "7D";
  const end = facts?.observedAtMs;
  const start = end - periods[period] * 86400000;
  const asOf = end ? new Date(end).toISOString() : null;
  let current = numberOrNull(facts?.openingUsdt);
  const points = [];
  if (asOf && Number.isFinite(current) && Array.isArray(facts.points)) {
    for (const point of facts.points) {
      const delta = Number(point.netUsdt);
      if (point.atMs > start && !points.length) points.push({at:start,value:current});
      current += delta;
      if (point.atMs > start) points.push({at:point.atMs,value:current});
    }
    if (!points.length) points.push({at:start,value:current});
    if (points.at(-1).at < end) points.push({at:end,value:current});
  }
  const net=numberOrNull(facts?.dailyNetUsdt);
  const daily = net!==null ? {net,source:"已扣手续费 · 北京时间 00:00 起"} : null;
  const padding=Math.min(26,Math.max(16,innerWidth*.016));
  const column=root.querySelector(".monitor-plot-link")?.clientWidth;
  const width=Math.max(220,Math.round(column || (innerWidth>760 ? root.clientWidth*.61 : root.clientWidth)-2*padding));
  const height=Math.round(Math.min(305,Math.max(165,innerHeight*.24)));
  const frame={width,height,left:width<480?44:65,right:width-12,top:12,bottom:height-32};
  const key = JSON.stringify([period,width,height,Math.floor((end || 0)/60000),points[0]?.value,points.slice(1,-1),current]);
  const display = {points,key,verifiedAt:asOf,delayed:false};
  const options = {realized:true,demo:false,display,detailHref:"#trades",frame};
  const html = `<section class="monitor home-dashboard" data-home-feed="settled" aria-label="实盘盈亏">
    <div class="monitor-upper">${profit(daily,asOf,false,{settlementsOnly:true,showAccountEquity:false,
      contributions:contributionList(facts?.contributions,s.catalog),settledRows:facts?.contributions})}${performanceCurve(points,period,options)}</div></section>`;
  if (s.performance === html) return;
  const motion = captureMotion(root), open = root.querySelector("details")?.open;
  const focusSummary=document.activeElement===root.querySelector("summary");
  const contributionFocus=document.activeElement?.closest(".board-contributions a")?.hash;
  renderWithStableReturns(root,html);
  if (open) root.querySelector("details").open = true;
  if (focusSummary) root.querySelector("summary").focus({preventScroll:true});
  else if (contributionFocus) Array.from(root.querySelectorAll(".board-contributions a")).find(a=>a.hash===contributionFocus)?.focus({preventScroll:true});
  bindMonitor(s.ctx,root,points,options,motion);
  s.performance = html;
}

async function readCatalog(s) {
  if (session!==s || s.catalogReading || document.hidden) return;
  clearTimeout(s.catalogTimer);
  s.catalogReading=true;
  try {
    const catalog=await get("live-strategies",s.events.signal);
    if (session!==s) return;
    s.catalog=catalog;
    s.catalogError=null;
  } catch (error) {
    if (session!==s) return;
    s.catalogError=runReadError(error);
  } finally {
    s.catalogReading=false;
    if (session===s) {
      s.loaded=true;
      paint(s);
      s.catalogTimer=setTimeout(()=>void readCatalog(s),s.home || s.inbox ? nextRunRead(s.catalog?.strategies) : 5000);
    }
  }
}

async function refresh(s, append=false) {
  if (session !== s || s.request || document.hidden) return;
  const request = new AbortController();
  s.request = request;
  const previous = s.data;
  const pagePath = "trade-history/" + s.scope + (s.group ? "/group/"+s.group
    : append && previous?.next ? "/before/"+encodeURIComponent(previous.next) : "");
  try {
    const data = await get(pagePath,request.signal).catch(()=>null);
    if (session !== s || request.signal.aborted) return;
    s.loaded = true;
    s.historyLoaded = true;
    if (append && data && previous) {
      const ids = new Set(previous.rows.map(row=>row.id));
      s.data = {...data,rows:[...previous.rows,...data.rows.filter(row=>!ids.has(row.id))]};
      s.paged = true;
    } else if (!append) s.data = data;
    if (append && !data) s.ctx.toast("无法读取下一页，可以重试。");
    paint(s);
  } finally {
    s.request = null;
  }
}

export function detach() {
  if (!session) return;
  clearInterval(session.timer);
  clearTimeout(session.catalogTimer);
  clearTimeout(session.statusExpiry);
  clearTimeout(session.fillExpiry);
  session.resize?.disconnect();
  session.events.abort();
  session.request?.abort();
  session.root.removeEventListener("click",session.click);
  session = null;
}

export function mount(root, ctx, route, operations) {
  const home = route.name === "overview";
  const inbox = route.name === "risk-center" && route.id === "messages";
  const scope = home || inbox ? "all" : route.id || "all";
  const group = home || inbox ? null : route.tab;
  if (scope !== "all" && !scopeId.test(scope) || group && !groupId.test(group)) {
    detach();
    root.innerHTML = "<h1>找不到这笔交易</h1>" + link("全部交易","#trades","text-link");
    return;
  }
  const key = [route.name,scope,group].join("/");
  if (session?.key !== key) {
    detach();
    const s = session = {key,root,home,inbox,scope,group,ctx,operations,health:{},events:new AbortController(),unreadPage:0,readPage:0};
    if (home || inbox) s.reads = openReadHistory();
    root.innerHTML = home ? `<article class="local-home live-board" data-local-overview><header class="home-heading"><h1>总览</h1>
      </header><div data-board-performance></div>
      <div class="panel board-runtime-panel"><section class="board-strategy-panel"><header class="board-section-head"><div class="board-strategy-title"><h2>策略</h2><small data-board-running-count></small></div>${link("全部策略","#live-strategies","text-link")}</header>
        <div class="board-money-heading"><small class="board-bar-key">扣费净价差 / 开仓门槛 <i aria-hidden="true"></i></small><small>今日已实现盈亏</small></div><div data-board-strategies>正在读取策略…</div></section>
      ${noticeSection(false)}</div>
      <section class="panel board-trades-panel"><header class="board-section-head"><h2>最近成交</h2>${link("全部交易","#trades","text-link")}</header>
        <div data-board-trades>正在读取成交…</div></section></article>`
      : inbox ? `<article class="live-board board-inbox"><header class="home-heading"><h1>风险与通知</h1>${link("返回总览","#overview","text-link")}</header>
        <div class="panel">${noticeSection(true)}<div data-board-more-risks></div></div></article>`
      : `<article class="live-board"><header class="home-heading"><h1>${group ? "双腿交易明细" : "全部交易"}</h1>
        ${group ? link("返回交易列表",scope === "all" ? "#trades" : "#trades/"+scope,"text-link") :
          scope !== "all" ? link("返回策略",strategyLink(scope),"text-link") : link("返回总览","#overview","text-link")}</header>
        <section class="panel" data-board-trades aria-live="polite">正在读取交易…</section></article>`;
    s.click = async event => {
      const ack = event.target.closest("[data-board-ack]");
      if (ack) {
        const message = s.noticeRows?.get(ack.dataset.boardAck);
        if (message?.version === ack.dataset.noticeVersion) {
          const saved = s.reads.acknowledge(message);
          s.readPage = 0;
          root.querySelector("[data-board-read-fold]").open = false;
          paint(s);
          (root.querySelector("[data-board-ack]") || root.querySelector("[data-board-read-fold] summary"))?.focus({preventScroll:true});
          if (!saved) s.ctx.toast("当前浏览器仅在本次打开期间保存已读记录。");
        }
        return;
      }
      const pager = event.target.closest("[data-notice-page]");
      if (pager) {
        if (pager.dataset.noticePage === "read") s.readPage = Number(pager.dataset.page);
        else s.unreadPage = Number(pager.dataset.page);
        paint(s);
        root.querySelector(`[data-notice-page="${pager.dataset.noticePage}"]:not(:disabled)`)?.focus({preventScroll:true});
        return;
      }
      if (event.target.closest("[data-trades-next]")) {void refresh(s,true);return;}
      const button=event.target.closest("button[data-board-control]");
      if (!button || s.controlBusy || !s.home) return;
      const row=button.closest("[data-strategy-id]");
      const item=s.catalog?.strategies?.find(item=>item.id===row.dataset.strategyId && String(item.revision)===row.dataset.revision);
      if (!item) return;
      if (button.dataset.boardControl==="REVIEW") {reviewBoardDraft(item);return;}
      s.controlBusy=true;
      try {
        const message=await controlBoardStrategy(s.ctx,s.events.signal,item,button.dataset.boardControl);
        if (session===s && message) s.ctx.toast(message);
      } catch (error) {
        if (session===s) s.ctx.toast(error.message);
      } finally {
        s.controlBusy=false;
        if (session===s) void readCatalog(s);
      }
    };
    if (home) {
      s.resize=new ResizeObserver(()=>{
        const width=root.querySelector("[data-board-performance]").clientWidth;
        if (width!==s.lastWidth && session===s) {s.lastWidth=width;paintPerformance(s);}
      });
      s.resize.observe(root.querySelector("[data-board-performance]"));
    }
    root.addEventListener("click",s.click);
    const resumeReads=()=>{if (!document.hidden) {void readCatalog(s);if (!s.paged) void refresh(s);}};
    window.addEventListener("offline",()=>{s.catalogError="offline";paint(s);},{signal:s.events.signal});
    window.addEventListener("online",resumeReads,{signal:s.events.signal});
    document.addEventListener("visibilitychange",resumeReads,{signal:s.events.signal});
    s.timer = setInterval(()=>{if (!s.paged) void refresh(s);},5000);
    void readCatalog(s);
    void refresh(s);
  }
  if (!home && !inbox) return;
  session.ctx = ctx;
  session.operations = operations;
  paint(session);
}
