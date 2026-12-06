import {dashboardFetch} from "./dashboard-auth.mjs";
import {esc, fmt, link, time, venueNames} from "./ui.mjs";
import {groupOutcomes, knownNumber, signedValue} from "./trade-display.mjs";
import {marketHistoryChart, moveHistoryWindow, priceLabel} from "./market-history.mjs";
import {M4_STATUS_MAX_AGE_MS} from "./m4-permissions.mjs";
import {bookSide,latestReading,marketDirections} from "./strategy-readings.mjs";
import {netWindow,observeNetHistory,openNetHistory} from "./strategy-net-samples.mjs";
import {hasRecentPriceWindow,lastTrade,mergePriceHistory,observePrices,openPriceSeries,priceChart,trimPrices} from "./strategy-price-series.mjs";
import {strategyRunState} from "./strategy-run-status.mjs";
import {M4_ACCOUNT_MAX_AGE_MS} from "./m4-source.mjs";

const marketPrefix = "/api/monitoring/v1/";
const labelVenue = id => venueNames[id] || id;
const positive = value => knownNumber(value) && Number(value) > 0;
const stamp = at => Number.isSafeInteger(at) && at > 0 ? time(at) + " 北京时间" : "时间待核对";
const recent = (at, now, maxAge) => Number.isSafeInteger(at) && at > 0 && at <= now + 2000 && now - at <= maxAge;
const blank = message => '<p class="strategy-market-note">' + esc(message) + '</p>';
const clock = at => time(at).slice(-8);

export function entryMargin(quote) {
  if (!knownNumber(quote.netEdgeBp) || !knownNumber(quote.inventoryThresholdBp)) return ["unknown","待估算"];
  const delta = Number(quote.netEdgeBp) - Number(quote.inventoryThresholdBp);
  const passed = quote.passesDynamicBp;
  if (!Number.isFinite(delta) || (delta > 0 && passed === false) || (delta < 0 && passed === true)) return ["unknown","待核对"];
  // The engine compares full-precision decimals. A rounded tie can still be strictly above.
  if (delta === 0) return passed === true ? ["above","已高于门槛"] :
    passed === false ? ["below","尚未高于门槛"] : ["neutral","与门槛显示值相同"];
  const distance = Math.abs(delta) < .01 ? "&lt; 0.01 BP" : fmt(Math.abs(delta),"BP",2);
  return delta > 0 ? ["above","高出 " + distance] : ["below","还差 " + distance];
}

export function directionQuotes(quotes,fields=new Map()) {
  if (!quotes?.length) return "";
  const rows = quotes.map(quote => {
    const last = quote.reading === "last";
    const key = quote.buy_venue+"/"+quote.sell_venue;
    const [tone,margin] = entryMargin(quote);
    // A distance is one observation. Never recompute it from a new estimate and an old threshold.
    const field = (name,html) => {
      const id = key+"/"+name;
      const sample = html == null ? null : {html,at:quote.at,basis:quote.basis};
      const {value,live} = latestReading(fields,id,sample);
      const shown = value ?? sample;
      const held = Boolean(value && (!live || last));
      const title = shown?.at ? ` title="${esc((held ? "上次有效 · " : "")+shown.basis+" · "+stamp(shown.at))}"` : "";
      return {html:shown?.html,held,attrs:title+(held ? " data-held" : "")};
    };
    const threshold = field("threshold",knownNumber(quote.inventoryThresholdBp) ? fmt(quote.inventoryThresholdBp,"BP",2) : null);
    const quantity = field("quantity",knownNumber(quote.canonicalQuantity) ? esc(quote.canonicalQuantity) : null);
    const complete = knownNumber(quote.netEdgeBp) && knownNumber(quote.inventoryThresholdBp);
    const distance = complete && tone==="unknown" ? {html:margin,attrs:"",held:false} : field("distance",complete ? margin : null);
    const partial = [threshold,quantity,distance].some(f=>f.held);
    const basis = quote.at ? (last ? "上次有效" : partial ? "部分沿用" : ({strategy:"策略报价",account:"账户估算",reference:"盘口估算"})[quote.kind] ?? "报价")+
      " · "+clock(quote.at) : "等待首笔报价";
    const direction = labelVenue(quote.buy_venue)+(quote.buyMarket ? " "+quote.buyMarket : "")+" 买 → "+
      labelVenue(quote.sell_venue)+(quote.sellMarket ? " "+quote.sellMarket : "")+" 卖";
    return `<tr data-reading="${esc(quote.reading ?? "live")}" data-quote-source="${esc(quote.kind ?? "")}"><th scope="row" title="${esc(direction)}">${esc(direction)}<small title="${esc(quote.at ? quote.basis+" · "+stamp(quote.at) : basis)}">${esc(basis)}</small></th>
      <td class="strategy-edge-value" data-label="扣费净价差">${signedValue(quote.netEdgeBp,"BP",2,{missing:"待报价"})}</td>
      <td data-label="入场门槛"${threshold.attrs}>${threshold.html ?? "待采样"}</td>
      <td data-label="距入场门槛"${distance.attrs} data-margin-tone="${last || distance.held ? "neutral" : tone}">${distance.html ?? margin}</td>
      <td data-label="拟成交量"${quantity.attrs}>${quantity.html ?? "待采样"}</td></tr>`;
  });
  return `<table class="live-quotes" aria-label="各方向的入场估算"><thead><tr><th scope="col">方向</th><th scope="col">扣费净价差</th>
    <th scope="col">入场门槛</th><th scope="col" title="扣费净价差须高于该方向的入场门槛">距入场门槛</th><th scope="col">拟成交量</th></tr></thead><tbody>${rows.join("")}</tbody></table>`;
}

export function strategyMarkets(item, templates = []) {
  const template = templates.find(row => row.id === item.templateId);
  const legs = item.legs?.length ? item.legs : (template?.legs ?? []);
  return legs.map(leg => {
    const definition = leg.product && leg.symbol ? leg : template?.legs?.find(row => row.venue === leg.venue);
    const id = leg.marketId || (definition && [definition.venue, definition.product === "PERPETUAL" ? "PERP" : definition.product, definition.symbol].join("/"));
    if (!id) return null;
    const [venue, kind, ...parts] = id.split("/");
    const symbol = parts.join("/");
    return venue && ["SPOT","PERP"].includes(kind) && symbol ? {id,venue,kind,symbol,side:leg.side} : null;
  }).filter(Boolean);
}

function queryLegs(legs) {
  const pair = [...legs];
  if (pair[0]?.kind === "PERP" && pair[1]?.kind === "SPOT" ||
      pair[0]?.kind === pair[1]?.kind && pair[0]?.side === "SELL") pair.reverse();
  return pair;
}

async function json(path, signal,options={},timeout=5500) {
  const res = await dashboardFetch(path, {...options,signal:AbortSignal.any([signal, AbortSignal.timeout(timeout)])});
  if (!res.ok) throw Object.assign(new Error("读取失败"),{httpStatus:res.status});
  return res.json();
}
const canRetry = error => ![401,403,404].includes(error?.httpStatus);

function currentPoint(p,now) {
  return ["FRESH","RECEIPT_ONLY"].includes(p?.quality) && positive(p.value) &&
    recent(p.source_at ?? p.observed_at,now,180000) && recent(p.observed_at,now,180000);
}

function currentWatch(watch,now) {
  return watch?.monitor?.state === "ACTIVE" && ["CURRENT","UNKNOWN"].includes(watch.monitor.observation) &&
    recent(watch.sampleAtMs,now,180000) && Number.isSafeInteger(watch.monitor.validUntilMs) && now < watch.monitor.validUntilMs;
}

export async function currentMarkets(item,legs,signal,onPublic) {
  const {mode} = await json(marketPrefix+"info",signal);
  if (mode !== "PUBLIC") return {mode, legs:[]};
  onPublic?.();
  const origin = item.origin, ids = legs.map(l => l.id);
  const watchRead = origin?.kind === "MONITOR" && /^m-[a-f0-9]{32}$/.test(origin.id) ?
    json("/api/operations/v1/call",signal,{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({name:"get_market_monitor",arguments:{id:origin.id}})}) : null;
  const [stored,...reads] = await Promise.allSettled([watchRead,...legs.map(leg => json(marketPrefix+"markets?"+
    new URLSearchParams({venue:leg.venue,kind:leg.kind,q:leg.id,limit:"20"}),signal))]);
  const watch = stored.value;
  const bound = watch?.source === "MONITOR_CACHE" && watch.mode === "PUBLIC" && watch.monitor?.id === origin?.id &&
    watch.monitor.version === origin.version && watch.monitor.markets?.length === 2 &&
    watch.monitor.markets[0] !== watch.monitor.markets[1] && watch.monitor.markets.every(id => ids.includes(id));
  const markets = reads.flatMap((result,i) => result.value?.meta?.degraded ? [] :
    (result.value?.rows ?? []).filter(row => row?.id === legs[i].id && row.prices));
  return {mode,legs:markets,watch:bound ? watch : null};
}

async function loadPriceWindow(s,model,signal,active) {
  const [left,right] = queryLegs(model.legs);
  try {
    const query = new URLSearchParams({long:left.id,short:right.id,history:"fast"});
    const snapshot = await json(marketPrefix+"opportunity?"+query,signal,{},15000);
    if (!active()) return;
    if (snapshot.pair?.long !== left.id || snapshot.pair?.short !== right.id ||
        !Array.isArray(snapshot.legs) || snapshot.legs.length !== 2 ||
        !model.legs.every(leg => snapshot.legs.some(row => row?.id === leg.id)) || !Array.isArray(snapshot.history)) {
      throw new Error("历史行情的市场与策略不一致");
    }
    mergePriceHistory(model.prices,snapshot,Date.now());
    model.priceHistoryStatus = "ready";
    model.nextHistory = model.prices.every(line => line.points[0]?.at <= Date.now()-netWindow) ? Infinity : Date.now()+300000;
  } catch (error) {
    if (!active()) return;
    model.priceHistoryStatus = "unavailable";
    model.nextHistory = canRetry(error) ? Date.now()+300000 : Infinity;
  }
  paintStrategyMarket(s);
}

function restoreObservedQuotes(model) {
  const {samples,opening,directions} = model.netHistory;
  const basis = "上次策略采样";
  for (const leg of model.legs) {
    const id = [...directions].find(direction=>direction.startsWith(leg.venue+"/"));
    if (!id) continue;
    const last = key => {
      const sample = samples.findLast(row=>Number.isFinite(row.values[id]?.[key]));
      return sample ? {at:sample.at,value:sample.values[id][key]} : opening.get(id)?.[key];
    };
    const net = last("net"), threshold = last("threshold");
    if (net) model.netQuotes.set(leg.id,{at:net.at,netEdgeBp:net.value,kind:"strategy",basis,
      inventoryThresholdBp:threshold?.at===net.at ? threshold.value : null});
    if (threshold) model.quoteFields.set(id+"/threshold",{at:threshold.at,html:fmt(threshold.value,"BP",2),basis});
  }
}

export function updateStrategyMarket(s,item) {
  const legs = strategyMarkets(item, s.catalog.templates);
  const pairKey = JSON.stringify([s.native === true ? "native" : "local",item.id,item.revision,legs.map(leg => leg.id)]);
  const old = s.marketDetail;
  if (old?.pairKey === pairKey && (old.loading || Date.now() < old.next)) return;
  old?.controller?.abort();
  const model = old?.pairKey === pairKey ? old : {pairKey,legs,id:item.id,revision:item.revision,depthOpen:true,nextHistory:0,
    netHistory:openNetHistory(pairKey,legs,Date.now()),prices:openPriceSeries(pairKey,legs,Date.now()),
    bookSides:new Map(),netQuotes:new Map(),quoteFields:new Map(),references:new Map()};
  if (model !== old) {
    restoreObservedQuotes(model);
    if (hasRecentPriceWindow(model.prices,Date.now())) model.nextHistory = Infinity;
  }
  s.marketDetail = model;
  if (navigator.onLine === false) return;
  const controller = new AbortController();
  model.controller = controller;
  model.loading = true;
  const signal = AbortSignal.any([controller.signal, s.controller.signal]);
  const reuseLedger = model.ledger && Date.now() - model.ledgerAt < 15000;
  const trades = reuseLedger ? Promise.resolve(model.ledger) : json("/api/operations/v1/trade-history/" + encodeURIComponent(item.id), signal);
  const active = () => !signal.aborted && s.marketDetail === model &&
    s.detail?.strategy?.id === item.id && s.detail.strategy.revision === item.revision;
  const readMarket = legs.length === 2 && !(Date.now() < model.nextQuotes);
  const readHistory = readMarket && (Date.now() >= model.nextHistory || Date.now()-model.lastMarketRead > 90000);
  if (readMarket) model.lastMarketRead = Date.now();
  if (readHistory) {
    model.priceHistoryStatus = "loading";
    model.hasCachedWindow = model.prices.some(line => line.points.length >= 2 || line.points[0]?.at <= Date.now()-netWindow);
  }
  const quotesReady = readMarket && currentMarkets(item,legs,signal,readHistory ?
    () => { void loadPriceWindow(s,model,signal,active); } : null).catch(() => ({legs:[]})).then(quotes => {
    if (!active()) return;
    if (readHistory && quotes.mode !== "PUBLIC") {
      model.priceHistoryStatus = "unavailable";
      model.nextHistory = Date.now()+60000;
    }
    model.quotes = quotes;
    model.nextQuotes = Date.now()+30000;
    paintStrategyMarket(s);
  });
  const ledgerReady = trades.then(ledger => {
    if (!active()) return;
    const partial = ledger?.scope === item.id && ledger.coverage!=="AVAILABLE" && !ledger.rows?.length && model.ledger?.rows?.length;
    if (!partial) model.ledger = ledger?.scope === item.id ? ledger : null;
    model.ledgerRead = true;
    if (!reuseLedger) model.ledgerDelayed = Boolean(partial);
    if (!reuseLedger && model.ledger && !partial) model.ledgerAt = Date.now();
    paintStrategyMarket(s);
  },error => {
    if (!active()) return;
    if (!canRetry(error)) model.ledger = null;
    model.ledgerRead = true;
    model.ledgerDelayed = Boolean(model.ledger);
    paintStrategyMarket(s);
  });
  void Promise.all([quotesReady,ledgerReady]).then(() => {
    if (!active()) return;
    model.loading = false;
    model.next = Date.now() + 15000;
  });
}

export function marketBook(leg, native, quotes, now, online) {
  const row = leg.kind === "SPOT" ? native?.books?.[leg.venue] : null;
  const at = row?.observedAtMs ?? row?.receivedAtMs;
  if (online && row?.symbol === leg.symbol && row.state === "FRESH" && recent(native.at, now, M4_STATUS_MAX_AGE_MS) &&
      recent(at, now, M4_STATUS_MAX_AGE_MS) && (positive(row.bid) || positive(row.ask))) {
    return {source:"执行服务盘口", at, expires:Math.min(at,native.at)+M4_STATUS_MAX_AGE_MS+1,
      bid:row.bid, ask:row.ask, quote:"USDT", bids:row.bids, asks:row.asks};
  }
  const publicMarket = quotes?.legs?.find(market => market.id === leg.id);
  const watch = quotes?.watch;
  const watched = online && currentWatch(watch,now) && watch.books?.find(row => row.marketId === leg.id);
  if (watched && (positive(watched.bid) || positive(watched.ask))) return {source:"绑定监控盘口",at:watch.sampleAtMs,
    expires:watch.monitor.validUntilMs,bid:watched.bid,ask:watched.ask,quote:publicMarket?.quote};
  const current = p => online && currentPoint(p,now);
  const expires = p => Math.min(p.observed_at, p.source_at ?? p.observed_at) + 180001;
  let reference;
  if (!quotes?.degraded && publicMarket) {
    const market = publicMarket;
    const {bid, ask} = market.book || {};
    const sides = [bid,ask].filter(current);
    if (sides.length) return {source:"公开行情盘口",
      at:Math.min(...sides.map(p => p.source_at ?? p.observed_at)), expires:Math.min(...sides.map(expires)),
      bidAt:current(bid) ? bid.source_at ?? bid.observed_at : null, askAt:current(ask) ? ask.source_at ?? ask.observed_at : null,
      bid:current(bid) ? bid.value : null,
      ask:current(ask) ? ask.value : null, quote:market.quote};
    const basis = ["last","mark","mid","index"].find(k => current(market.prices?.[k]));
    if (!reference && basis) reference = {label:priceLabel(basis),value:market.prices[basis].value,quote:market.quote,
      at:market.prices[basis].source_at ?? market.prices[basis].observed_at,expires:expires(market.prices[basis])};
  }
  const last = [row?.symbol === leg.symbol ? at : 0,...["bid","ask"].map(k => publicMarket?.book?.[k]?.observed_at || 0)]
    .filter(t => Number.isSafeInteger(t) && t <= now + 2000);
  return {source:!online ? "连接中断" : quotes?.mode === "FIXTURE" ? "当前仅有模拟行情" : "等待有效盘口",
    at:Math.max(0,...last), reference, expires:reference?.expires};
}

function bookSideRows({top,depth,live,depthLive},side,expanded) {
  const sell = side === "ask", label = sell ? "卖盘" : "买盘";
  const count = expanded ? 5 : 1;
  // Keep price and size from one depth snapshot. Report a newer top-only quote separately.
  const levels = depth?.levels ?? (top ? [[top.price,null]] : []);
  const rows = Array.from({length:count},(_,i)=>({price:levels[i]?.[0],qty:levels[i]?.[1],best:i===0}));
  if (sell) rows.reverse();
  return `<tbody data-book-side="${side}">${rows.map((row,i) => `<tr data-reading="${row.price == null ? "waiting" : (depth ? depthLive : live) ? "live" : "last"}"${row.best ? " data-best" : ""}>
    ${i === 0 ? `<th scope="rowgroup" rowspan="${rows.length}">${label}</th>` : ""}
    <td class="strategy-book-price">${esc(row.price ?? (row.best ? "待报价" : ""))}</td><td aria-label="${sell ? "卖量" : "买量"}">${esc(row.qty ?? (row.best && top ? "待数量" : ""))}</td></tr>`).join("")}</tbody>`;
}

export function bookCard(leg, book, bid, ask, {value:reference,live:referenceLive},expanded) {
  const note = ({top,depth,live,depthLive},side) => {
    let text = "等待首笔盘口", detail = book.source;
    if (top) {
      const topOnly = depth && !depthLive && (top.at!==depth.at || top.source!==depth.source || Number(top.price)!==Number(depth.levels[0][0]));
      text = topOnly ? `${side}一 ${top.price} · ${clock(top.at)} · 深度 ${clock(depth.at)}` :
        `${side}盘 · ${live ? top.source : "上次有效"} · ${clock(top.at)}`;
      detail = `${side}一 ${top.price} ${top.quote ?? ""} · ${top.source} · ${stamp(top.at)}`+
        (depth ? " · 挂单量取自"+depth.source+" · "+stamp(depth.at) : " · 仅有一档");
    } else if (reference && side==="卖") {
      text = (referenceLive ? "" : "上次参考 · ")+reference.label+" "+reference.value+" "+(reference.quote ?? "");
      detail = text+" · "+stamp(reference.at);
    }
    return `<small title="${esc(detail)}">${esc(text)}</small>`;
  };
  return `<section class="strategy-book"><header><strong>${esc(labelVenue(leg.venue))} · ${esc(leg.symbol)}</strong><small>${leg.kind === "SPOT" ? "现货" : "永续"}${leg.side ? " · " + (leg.side === "BUY" ? "买入" : "卖出") : ""}</small></header>
    <table class="strategy-depth" aria-label="${esc(labelVenue(leg.venue)+" "+leg.symbol+" 买卖盘口")}">
      <thead><tr><th scope="col">盘口</th><th scope="col">价格</th><th scope="col">挂单量</th></tr></thead>
      ${bookSideRows(ask,"ask",expanded)}${bookSideRows(bid,"bid",expanded)}</table>
    <div class="strategy-book-stamps">${note(ask,"卖")}${note(bid,"买")}</div></section>`;
}

function currentSpread(item, model, quotes, now, online) {
  const facts = [];
  const watch = quotes?.watch;
  let current;
  if (online && currentWatch(watch,now) && knownNumber(watch.spreadBpBeforeFees)) {
    const [buy,sell] = watch.monitor.markets;
    const direction = labelVenue(buy.split("/")[0]) + " 买 → " + labelVenue(sell.split("/")[0]) + " 卖";
    current = {label:"盘口毛价差 · "+direction,bp:watch.spreadBpBeforeFees,digits:2,at:watch.sampleAtMs};
  } else if (online && quotes?.mode === "PUBLIC" && model.legs.length === 2) {
    const [left,right] = queryLegs(model.legs).map(leg => quotes.legs.find(row => row?.id === leg.id && lastTrade(row,now)));
    if (left?.mapping === "VERIFIED_MAPPING" && right?.mapping === "VERIFIED_MAPPING" &&
        left.asset_id && left.asset_id === right.asset_id && left.quote === right.quote) {
      const a = lastTrade(left,now), b = lastTrade(right,now);
      current = {label:"成交价参考差 · "+labelVenue(right.venue)+" ÷ "+labelVenue(left.venue),
        bp:(b.value/a.value-1)*10000,digits:3,at:Math.min(a.at,b.at)};
    }
  }
  const {value,live} = latestReading(model.references,"spread",current);
  facts.push(value ? esc(value.label)+" "+signedValue(value.bp,"BP",value.digits)+
    " · "+(live ? "" : "上次 ")+esc(clock(value.at)) : "参考价差 · 等待可比报价");
  const entry = item.settings?.entry;
  if (entry?.mode === "FIXED_BP" && knownNumber(entry.minNetBp)) facts.push("入场门槛 <strong>" + fmt(entry.minNetBp,"BP",2) + "</strong>");
  else if (entry?.mode === "INVENTORY_BP" && knownNumber(entry.minNetBp) && knownNumber(entry.maxNetBp)) {
    facts.push("库存门槛范围 <strong>" + fmt(entry.minNetBp,"BP",2) + " 至 " + fmt(entry.maxNetBp,"BP",2) + "</strong>");
  }
  return facts.map(fact => "<span>" + fact + "</span>").join("");
}

export function netHistory({samples,opening,directions,storage,denied},now,width) {
  const note = denied ? "当前无法读取这份策略的采样。" :
    "每 10 秒最多采样一次 · 空档沿用上次报价"+(storage ? "" : " · 仅本次打开有效");
  const charts = [...directions].map((id,i) => {
    const [buy,sell] = id.split("/");
    const points = key => {
      const anchor = opening.get(id)?.[key];
      const observed = samples.filter(row=>Number.isFinite(row.values[id]?.[key]))
        .map(row=>({at:row.at,value:row.values[id][key]}));
      return anchor ? [anchor,...observed] : observed;
    };
    const title = labelVenue(buy)+" 买 → "+labelVenue(sell)+" 卖";
    const chart = marketHistoryChart({title,unit:"BP",rangeLabel:"扣费净价差",
      timeDomain:{from:now-netWindow,to:now,width,holdClipId:"strategy-net-window-"+i},
      series:[{label:"扣费净价差",kind:"net",points:points("net")},{label:"当时入场门槛",kind:"threshold",points:points("threshold")}]});
    return `<div>${chart}</div>`;
  });
  return `<section class="strategy-net-window"><header><h2>扣费净价差历史</h2><small>${esc(note)}</small></header>
    ${charts.length ? '<div class="strategy-net-charts">'+charts.join("")+'</div>' : blank("暂无可配对的报价方向。")}</section>`;
}

function samplingWindow(item,model,native,online,blocked) {
  const [a,b] = model.legs;
  if (!a || !b || a.kind!=="SPOT" || b.kind!=="SPOT" || a.venue===b.venue) return "";
  const bound = native?.binding;
  if (blocked || bound && (bound.id!==item.id || bound.revision!==item.revision)) {
    model.sampling=null;
    return "";
  }
  const window = native?.funnel;
  const valid = online && bound && window?.directions && window.sinceAtMs>0 && window.lastAtMs>=window.sinceAtMs &&
    model.legs.every(leg=>native.books?.[leg.venue]?.symbol===leg.symbol);
  let saved = model.sampling;
  const fresh = valid && (!saved || window.sinceAtMs>saved.since ||
    window.sinceAtMs===saved.since && window.lastAtMs>=saved.at);
  if (fresh && (!saved || saved.since!==window.sinceAtMs || saved.source!==window.source)) {
    model.sampling = saved = {since:window.sinceAtMs,source:window.source,counts:new Map()};
  }
  if (fresh) saved.at=window.lastAtMs;
  let held=false;
  const rows = [[a,b],[b,a]].map(([buy,sell])=>{
    const id=buy.venue+"->"+sell.venue;
    const cells=["marketValid","aboveBp"].map(key=>{
      const value=fresh ? window.directions[id]?.counts?.[key] : null;
      const seen=saved && latestReading(saved.counts,id+"/"+key,
        Number.isSafeInteger(value) && value>=0 ? {at:saved.at,value} : null);
      if (seen?.value && !seen.live) held=true;
      return seen?.value ? `<td title="${esc(stamp(seen.value.at))}">${fmt(seen.value.value)}</td>` : "<td>待采样</td>";
    });
    return `<tr><th>${esc(labelVenue(buy.venue))} 买 → ${esc(labelVenue(sell.venue))} 卖</th>${cells.join("")}</tr>`;
  });
  const note = saved ? (held ? "上次有效" : saved.source==="READ_ONLY" ? "只读估算" : "执行采样")+" · "+clock(saved.since)+" 至 "+clock(saved.at) : "等待首轮采样";
  return `<section class="strategy-sampling"><h3>执行服务的市场采样</h3>
    <small>${esc(note)}</small><table><thead><tr><th>方向</th><th>有效行情轮数</th><th>达到门槛次数</th></tr></thead><tbody>${rows.join("")}</tbody></table></section>`;
}

function executionHistory(item, model) {
  const ledger = model.ledger;
  const rows = (ledger?.rows ?? []).filter(row => row.strategyId === item.id &&
    /^grp-[a-f0-9]{20}$/.test(row.id)).slice(0,5);
  const empty = model.loading && !model.ledgerRead && !ledger ? "正在读取交易记录…" :
    ledger?.coverage === "AVAILABLE" ? "这份策略还没有交易记录。" : "本策略交易记录待核对。";
  const note = model.ledgerDelayed && model.ledgerAt ? "上次读取 "+clock(model.ledgerAt) : rows.length && ledger.coverage!=="AVAILABLE" ? "部分记录待核对" : "";
  return `<section class="strategy-market-panel"><header><h2>本策略最近交易</h2>
    ${link("全部交易", "#trades/" + item.id, "text-link")}</header>${rows.length ?
      '<ul class="strategy-recent-groups">' + rows.map(row => {
        const group = Array.isArray(ledger.recentGroups) && ledger.recentGroups.find(g => g.groupId === row.id && g.strategyId === item.id);
        const fills = (Array.isArray(group?.legs) ? group.legs : []).filter(leg => ["BUY","SELL"].includes(leg.side) && leg.venue && leg.instrument && positive(leg.qty));
        const detail = fills.map(leg => labelVenue(leg.venue) + (leg.side === "BUY" ? " 买 " : " 卖 ") + leg.instrument + " × " + leg.qty);
        const markets = Array.isArray(row.markets) ? row.markets.filter(name => typeof name === "string") : [];
        const receipt = detail.length ? (group.partialWindow ? "可见成交 · " : "") + detail.join(" / ") : markets.join(" / ");
        return `<li><div>${link(row.label || groupOutcomes[row.status] || "查看双腿交易", "#trades/" + item.id + "/" + row.id, "text-link")}
          ${receipt ? "<small>" + esc(receipt) + "</small>" : ""}</div><span>${esc(stamp(row.atMs))}</span>
          <div class="strategy-recent-pnl"><small>本组已实现</small>${signedValue(row.evidenceStatus === "INCOMPLETE" ? null : row.realizedPnlUsdt,"USDT",4,{missing:row.evidenceStatus === "INCOMPLETE" ? "待核对" : "待结算"})}</div></li>`;
      }).join("") + "</ul>" : blank(empty)}
    <small class="strategy-ledger-note">${esc(note)}</small></section>`;
}

function replaceSection(node, html) {
  if (node.marketHtml === html) return;
  const focus = node.contains(document.activeElement) ? document.activeElement : null;
  const href = focus?.getAttribute("href");
  node.innerHTML = html;
  node.marketHtml = html;
  if (href) [...node.querySelectorAll("a")].find(a => a.getAttribute("href") === href)?.focus({preventScroll:true});
}

// Keep the mounted rows and cells (and any text selection) while updating these read-only tables.
function updateReadingChildren(parent,incoming) {
  const children=Array.from(incoming.childNodes);
  children.forEach((next,i)=>{
    const current=parent.childNodes[i];
    if (!current) parent.append(next);
    else if (current.nodeName!==next.nodeName) current.replaceWith(next);
    else if (current.nodeType===Node.TEXT_NODE) {
      if (current.data!==next.data) current.data=next.data;
    } else {
      for (const name of current.getAttributeNames()) if (!next.hasAttribute(name)) current.removeAttribute(name);
      for (const {name,value} of next.attributes) if (current.getAttribute(name)!==value) current.setAttribute(name,value);
      updateReadingChildren(current,next);
    }
  });
  while (parent.childNodes.length>children.length) parent.lastChild.remove();
}

function updateReadings(node,html) {
  if (node.marketHtml===html) return;
  const template=document.createElement("template");
  template.innerHTML=html;
  updateReadingChildren(node,template.content);
  node.marketHtml=html;
}

function stopTrendMotion(node) {
  for (const trace of node.querySelectorAll("[data-window-trace]")) {
    for (const animation of trace.getAnimations()) animation.cancel();
  }
}

export function stopTrendClock(s) {
  clearTimeout(s.trendClock);
  s.trendObserver?.disconnect();
  if (s.trendNode) stopTrendMotion(s.trendNode);
  s.trendNode = null;
  s.trendObserver = null;
  s.trendModel = null;
}

// The browser scrolls fixed geometry between samples. The clock only maintains the ten-minute window and labels.
function paintTrends(s,target,model) {
  if (document.hidden || s.controller.signal.aborted || s.marketDetail !== model || !target.isConnected) return;
  clearTimeout(s.trendClock);
  const now = Date.now(), second = Math.floor(now/1000), netView = s.trendView === "net";
  const history = model.netHistory;
  trimPrices(model.prices,now);
  observeNetHistory(history,null,now,history.denied);
  const prices = target.querySelector("[data-prices]"), net = target.querySelector("[data-net-history]");
  prices.hidden = netView;
  net.hidden = !netView;
  for (const tab of target.querySelectorAll("[data-trend-view]")) {
    tab.setAttribute("aria-pressed",String((tab.dataset.trendView === "net") === netView));
  }
  const node = netView ? net : prices, width = node.clientWidth;
  if (s.trendNode !== node || s.trendModel !== model) {
    stopTrendClock(s);
    s.trendNode = node;
    s.trendModel = model;
    s.trendVisible = false;
    s.trendObserver = new IntersectionObserver(entries => {
      if (s.trendNode !== node || s.marketDetail !== model) return;
      const visible = entries.at(-1).isIntersecting;
      if (visible !== s.trendVisible) {
        s.trendVisible = visible;
        paintTrends(s,target,model);
      }
    });
    s.trendObserver.observe(node);
  }
  const smooth = s.trendVisible && !s.reducedTrendMotion.matches;
  const waiting = model.priceHistoryStatus === "loading" && !model.hasCachedWindow && model.priceOnline !== false;
  const seriesState = netView ? history.samples : String(waiting)+"/"+model.prices.map(line =>
    [line.points.length,line.points[0]?.at,line.points[0]?.at <= now-netWindow,line.points.at(-1)?.at,now<line.expires].join(",")).join("/");
  const redraw = node.seriesState !== seriesState || node.width !== width || node.denied !== history.denied ||
    now < node.renderedAt || now-node.renderedAt >= netWindow;
  if (redraw) {
    const chartWidth = netView ? (width >= 684 ? (width-10)/2 : width)-26 : width;
    const html = netView ? netHistory(history,now,chartWidth) : priceChart(model.prices,now,width,{
      hideValues:history.denied,emptyMessage:history.denied ? "当前无法读取这份策略的行情。" : waiting ? "正在读取最近 10 分钟的成交价…" : "等待首笔成交价"});
    if (node.marketHtml !== html) stopTrendMotion(node);
    replaceSection(node,html);
    Object.assign(node,{renderedAt:now,seriesState,width,denied:history.denied});
  }
  if (redraw || node.second !== second || node.smooth !== smooth) {
    for (const svg of node.querySelectorAll("svg[data-window-to]")) moveHistoryWindow(svg,node.renderedAt,now-netWindow,now,smooth);
  }
  node.second = second;
  node.smooth = smooth;
  if (s.trendVisible && !history.denied && (netView ? history.samples.length || history.opening.size : model.prices.some(line => line.points.length))) {
    s.trendClock = setTimeout(() => paintTrends(s,target,model),1000 - now%1000 + 1);
  }
}

export function paintStrategyMarket(s) {
  const target = s.root.querySelector("[data-strategy-market]");
  const model = s.marketDetail, item = s.detail?.strategy;
  if (!target || !model || model.id !== item?.id || model.revision !== item.revision) return;
  target.strategyId = item.id;
  target.strategyRevision = item.revision;
  const now = Date.now(), online = navigator.onLine !== false;
  const denied = ["denied","missing"].includes(s.progressOffline);
  if (denied) {model.bookSides.clear();model.references.clear();}
  const run = strategyRunState(item,{now,online,readError:s.progressOffline}), progress = run.progress;
  const native = s.ctx.state.nativeMarketBooks;
  if (!target.querySelector("[data-books]")) {
    target.innerHTML = '<section class="strategy-market-panel"><h2>实时扣费净价差</h2><div data-net-quotes></div>' +
      '<header class="strategy-books-heading"><h2 tabindex="-1">两腿盘口</h2><button type="button" class="button" data-toggle-depth aria-controls="strategy-books" hidden>收起五档</button></header>' +
      '<div class="strategy-book-grid" data-books id="strategy-books"></div><div class="strategy-pair-reading" data-spread></div></section>' +
      '<section class="strategy-market-panel strategy-trends"><header><h2>实时走势 <small>最近 10 分钟</small></h2>' +
      '<div class="market-strip" role="group" aria-label="走势指标"><button type="button" class="button" data-trend-view="price" aria-controls="strategy-prices">成交价</button>' +
      '<button type="button" class="button" data-trend-view="net" aria-controls="strategy-net">扣费净价差</button></div></header>' +
      '<div data-prices id="strategy-prices"></div><div data-net-history id="strategy-net" hidden></div></section>' +
      '<section class="strategy-market-panel" data-sampling hidden></section>' +
      '<div data-recent-groups></div>';
  }
  const quotes = model.quotes;
  const books = model.legs.map(leg => marketBook(leg,native,quotes,now,online && !denied));
  const sides = books.map((book,i) => ["bid","ask"].map(side => bookSide(model.bookSides,model.legs[i].id,side,book)));
  const toggle = target.querySelector("[data-toggle-depth]"), bookGrid = target.querySelector("[data-books]");
  toggle.hidden = !model.legs.length;
  const expanded = model.depthOpen;
  if (toggle.getAttribute("aria-expanded") !== String(expanded)) {
    toggle.setAttribute("aria-expanded",String(expanded));
    toggle.textContent = expanded ? "收起五档" : "展开五档";
  }
  bookGrid.toggleAttribute("data-depth-open",expanded);
  updateReadings(bookGrid,books.map((book,i) => bookCard(model.legs[i],book,...sides[i],
    latestReading(model.references,model.legs[i].id,book.reference),expanded)).join("") || blank("这份策略的市场配置待核对。"));
  const mismatch = sample => sample && ((sample.strategyId != null && sample.strategyId !== item.id) ||
    (sample.strategyRevision != null && sample.strategyRevision !== item.revision));
  const blocked = denied || ["UNBOUND","OTHER_STRATEGY"].includes(item.execution?.state) || mismatch(item.execution) || mismatch(item.execution?.progress);
  if (blocked) model.quoteFields.clear();
  const directions = marketDirections(model.netQuotes,item,model.legs,native,s.progressOffline ? null : progress,now,online,blocked);
  updateReadings(target.querySelector("[data-net-quotes]"),directionQuotes(directions,model.quoteFields) || blank("等待两腿市场与扣费报价。"));
  updateReadings(target.querySelector("[data-spread]"),currentSpread(item,model,quotes,now,online && !denied));
  const priceOnline = online && !denied;
  if (!document.hidden && model.priceInput !== quotes && priceOnline) {
    observePrices(model.prices,quotes?.mode === "PUBLIC" ? quotes.legs : [],now);
    model.priceInput = quotes;
  } else if (!priceOnline && model.priceOnline !== false) {
    observePrices(model.prices,[],now);
  }
  model.priceOnline = priceOnline;
  const history = model.netHistory;
  observeNetHistory(history,blocked || s.progressOffline || !online || document.hidden ? null : progress,now,denied);
  paintTrends(s,target,model);
  const sampling = target.querySelector("[data-sampling]");
  const window = samplingWindow(item,model,native,online,blocked);
  sampling.hidden = !window;
  updateReadings(sampling,window);
  replaceSection(target.querySelector("[data-recent-groups]"),executionHistory(item,model));
  clearTimeout(s.marketExpiry);
  const marketDeadlines = online ? [...books.map(book => book.expires),...model.prices.map(line=>line.expires),run.validUntilMs,native?.accountAt + M4_ACCOUNT_MAX_AGE_MS + 1,
    quotes?.watch?.monitor.validUntilMs] : [];
  const deadlines = [...marketDeadlines,history.samples[0]?.at + netWindow].filter(value => Number.isSafeInteger(value) && value > now);
  if (!document.hidden && deadlines.length) {
    s.marketExpiry = setTimeout(() => paintStrategyMarket(s),Math.min(2147483647,Math.min(...deadlines)-now));
  }
}
