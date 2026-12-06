import {esc, fmt, time, venueNames} from "./ui.mjs";
import {knownNumber} from "./trade-display.mjs";
import {bookSide, marketDirections} from "./strategy-readings.mjs";
import {currentMarkets, entryMargin, marketBook, strategyMarkets} from "./strategy-market.mjs";

const venue = id => venueNames[id] ?? id;
const clock = at => time(at).split(" ").at(-1);
const price = new Intl.NumberFormat("zh-CN",{maximumSignificantDigits:9});
const basisPoints = new Intl.NumberFormat("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2});
function bpValue(value,signed=false) {
  if (!knownNumber(value)) return "—";
  const n=Number(value);
  const text=n!==0 && Math.abs(n)<.01 ? fmt(n,"",2) : basisPoints.format(n);
  return signed && n>0 ? "+"+text : text;
}
const logoVenues = new Set(["bitget","gate","binance","aster","hyperliquid"]);
const bookChecks = new Set([
  "BITGET_SNAPSHOT_TOO_OLD","BITGET_TIMING_UNVERIFIED","BITGET_LOCAL_CLOCK_INCONSISTENT","BITGET_RESPONSE_OUTSIDE_REQUEST_WINDOW",
  "GATE_SYNCING","GATE_SEQUENCE_GAP","GATE_WS_DISCONNECTED","LIVE_BOOK_LEASE_EXPIRED","LIVE_BOOK_TIMING_UNVERIFIED",
  "PAIR_UNSYNCHRONIZED","PRODUCTION_FINAL_BOOK_EXPIRED","PUBLIC_MARKET_RATE_LIMITED"
]);

function entryCheck(item,state) {
  const progress=state.progress;
  if (state.intent!=="RUN" || !progress || progress.group || progress.actor==="USER" ||
      item.execution.canCheckResume || !["checking","attention"].includes(state.indicator)) return null;
  if (progress.stage==="WAITING_CONNECTION" && (!progress.reason || progress.reason==="WORKSPACE_LEASE_EXPIRED"))
    return "账户核验中 · 暂缓开仓";
  if (progress.stage==="CHECKING_ACCOUNT" && !progress.reason) return "核对账户与挂单";
  if (["GUARDED","CHECKING_ORDER"].includes(progress.stage) && bookChecks.has(progress.reason))
    return "盘口同步中 · 暂缓开仓";
  return null;
}

function rangeFor(quotes) {
  const values=quotes.flatMap(q=>[q.netEdgeBp,q.inventoryThresholdBp]).filter(knownNumber);
  const max=Math.max(1,...values.map(v=>Math.abs(Number(v))));
  const base=10**Math.floor(Math.log10(max));
  return ([1,2,5,10].find(n=>n*base>=max) ?? 10)*base;
}

function bookLeg(leg,side,reading,sameVenue) {
  const buying=side==="ask", name=venue(leg.venue), label=buying ? "买" : "卖";
  const bookLabel=buying ? "卖一" : "买一";
  const {top,live}=reading ?? {};
  const title=[name,leg.symbol,leg.kind,label+"方取"+bookLabel];
  title.push(top ? String(top.price) : "待报价");
  if (top) title.push(top.source,time(top.at)+" 北京时间");
  const logo=logoVenues.has(leg.venue) ? '<img src="'+esc(new URL("./venues/"+leg.venue+".png",import.meta.url).href)+
    '" alt="'+esc(name)+'" width="16" height="16">' : '<span class="board-venue-name">'+esc(name)+'</span>';
  const instrument=sameVenue ? '<span class="board-book-instrument">'+esc(leg.symbol+" "+leg.kind)+'</span>' : "";
  const age=top && !live ? '<span class="board-book-age">上次 '+esc(clock(top.at))+'</span>' : "";
  return '<span class="board-book-leg" data-side="'+side+'" title="'+esc(title.filter(Boolean).join(" · "))+'">'+
    '<span class="board-book-quote">'+logo+instrument+'<span>'+label+'</span><b><span class="local-sr-only">'+bookLabel+' </span>'+
    (top?esc(price.format(Number(top.price))):"—")+'</b></span>'+age+'</span>';
}

export function directionBars(item,legs,readings,sides=[]) {
  const entry=item.settings?.entry, buyOn=item.settings?.buyOn;
  const quotes=readings.map((reading,i)=>{
    const enabled=Array.isArray(buyOn) ? buyOn.includes(legs[i].venue) : legs[i].side!=="SELL" && legs[1-i].side!=="BUY";
    const fixed=enabled && entry?.mode==="FIXED_BP" && knownNumber(entry.minNetBp) ? entry.minNetBp : null;
    const threshold=knownNumber(reading.inventoryThresholdBp) ? reading.inventoryThresholdBp : fixed;
    const quote={...reading,enabled,inventoryThresholdBp:threshold};
    const comparable=quote.kind!=="reference" && knownNumber(quote.netEdgeBp) && knownNumber(threshold);
    const [tone,margin]=comparable ? entryMargin(quote) : ["unknown","门槛待更新"];
    return {...quote,tone,margin,distance:enabled && comparable && tone!=="unknown" && quote.reading==="live" ?
      Math.max(0,Number(threshold)-Number(quote.netEdgeBp)) : Infinity};
  });
  const range=rangeFor(quotes);
  const position=bp=>50+50*(Number(bp)/range);
  return quotes.map((q,i)=>{
    const leg=legs[i], opposite=legs[1-i];
    const place=l=>venue(l.venue)+(leg.venue===opposite.venue ? " "+l.symbol+" "+l.kind : "");
    const buy=place(leg), sell=place(opposite);
    const net=knownNumber(q.netEdgeBp), target=knownNumber(q.inventoryThresholdBp);
    const x=net ? position(q.netEdgeBp) : 50;
    const fill=net ? '<rect class="board-bar-fill" x="'+Math.min(x,50)+'" width="'+Math.abs(x-50)+'" height="10"/>' : "";
    const targetX=target && position(q.inventoryThresholdBp);
    const tick=target && q.enabled ? '<line class="board-bar-target" x1="'+targetX+'" x2="'+targetX+'" y2="10"/>' : "";
    const last=q.reading==="last", highlight=q.distance<quotes[1-i].distance;
    const note=!q.enabled ? "未启用" : last ? "上次 "+clock(q.at) : !net ? "待报价" : q.kind==="reference" ? "盘口估算" : q.margin;
    const delta=Math.abs(Number(q.netEdgeBp)-Number(q.inventoryThresholdBp));
    const showDistance=q.enabled && q.reading==="live" && q.kind!=="reference" && ["above","below"].includes(q.tone) && delta>0;
    const gap=showDistance ? '<span class="board-gap-label">'+(q.tone==="above"?"高出":"还差")+'</span> '+
      '<span class="board-gap-number">'+(delta<.01?"&lt; 0.01":bpValue(delta))+'</span> <span class="unit">BP</span>' : note;
    const context=[buy+" 买 → "+sell+" 卖","扣费净价差 "+(net?q.netEdgeBp+" BP":"待报价"),"开仓门槛 "+(target?q.inventoryThresholdBp+" BP":"待更新"),
      last ? "上次有效报价 "+time(q.at)+" 北京时间" : q.basis].filter(Boolean).join(" · ");
    const sameVenue=leg.venue===opposite.venue;
    return '<span class="board-quote-row" data-reading="'+esc(q.reading)+'"'+(!q.enabled?' data-disabled':'')+(x<50?' data-negative':'')+(highlight?' data-nearest':'')+' title="'+esc(context)+'">'+
      '<span class="board-quote-track">'+bookLeg(leg,"ask",sides[i]?.ask,sameVenue)+
      '<svg class="board-bar" aria-hidden="true" viewBox="0 0 100 10" preserveAspectRatio="none">'+fill+'<line class="board-bar-zero" x1="50" x2="50" y2="10"/>'+tick+'</svg>'+
      bookLeg(opposite,"bid",sides[1-i]?.bid,sameVenue)+'</span>'+
      '<span class="board-quote-metrics">'+
      '<span class="board-quote-values"><span class="board-quote-net"><span class="local-sr-only">扣费净价差 </span>'+bpValue(q.netEdgeBp,true)+'</span>'+
      '<span aria-hidden="true">/</span><span class="board-quote-target"><span class="local-sr-only">开仓门槛 </span>'+
      (q.enabled?bpValue(q.inventoryThresholdBp):"—")+'</span><span>BP</span></span>'+
      '<span class="board-quote-gap">'+gap+'</span></span></span>';
  }).join("");
}

export function boardQuoteView(row,item,state,session,online,repaint) {
  const run=item.execution, p=run?.progress;
  const mismatch=value=>value && (value.strategyId!=null && value.strategyId!==item.id ||
    value.strategyRevision!=null && value.strategyRevision!==item.revision);
  const blocked=["denied","missing"].includes(session.catalogError) || item.status!=="ACTIVE" || !run ||
    ["UNBOUND","OTHER_STRATEGY"].includes(run.state) || mismatch(run) || mismatch(p) ||
    p && (p.strategyId!==item.id || p.strategyRevision!==item.revision);
  const legs=strategyMarkets(item,session.catalog.templates);
  const identified=run?.strategyId===item.id && run.strategyRevision===item.revision ||
    p?.strategyId===item.id && p.strategyRevision===item.revision;
  if (blocked || !identified || legs.length!==2 || legs[0].id===legs[1].id) {row.boardQuotes=null;return null;}
  const scope=JSON.stringify([item.id,item.revision,legs.map(l=>l.id)]);
  if (row.boardQuotes?.scope!==scope)
    row.boardQuotes={scope,sides:new Map(),directions:new Map(),nextRead:0,waiting:false};
  const model=row.boardQuotes, stage=state.progress?.stage ?? state.stage;
  const waiting=["WAITING_SPREAD","CHECKING_ENTRY","WAITING_CONDITIONS"].includes(stage) && state.intent==="RUN" && !state.progress?.group?.group;
  const checkLabel=entryCheck(item,state);
  const staleView=model.waiting && !state.progress && (state.indicator==="unknown" ||
    state.indicator==="checking" && stage==="CHECKING_PROGRESS");
  if (!waiting && !checkLabel && !staleView) {model.waiting=false;return null;}
  model.waiting=true;
  const now=Date.now(), fresh=online && !session.catalogError && waiting;
  const native=session.ctx.state.nativeMarketBooks;
  const books=legs.map(leg=>marketBook(leg,native,model.publicBooks,now,fresh));
  if (fresh && !document.hidden && now>=model.nextRead && (session.quoteReads??0)<2 &&
      books.some(b=>!knownNumber(b.bid) || !knownNumber(b.ask))) {
    model.nextRead=now+30000;
    session.quoteReads=(session.quoteReads??0)+1;
    void currentMarkets(item,legs,session.events.signal).then(quotes=>{
      if (row.boardQuotes===model) model.publicBooks=quotes;
    },error=>{
      if ([401,403].includes(error?.httpStatus)) {model.publicBooks=null;model.sides.clear();}
    }).finally(()=>{
      session.quoteReads--;
      if (!session.events.signal.aborted && row.isConnected && row.boardQuotes===model) repaint();
    });
  }
  const quotes=marketDirections(model.directions,item,legs,native,state.progress,now,fresh,false);
  const sides=legs.map((leg,i)=>({ask:bookSide(model.sides,leg.id,"ask",books[i]),bid:bookSide(model.sides,leg.id,"bid",books[i])}));
  return {bars:directionBars(item,legs,quotes,sides),checkLabel,
    replaceStatus:["WAITING_SPREAD","WAITING_CONDITIONS"].includes(stage) && !state.progress?.reason && !state.detail};
}
