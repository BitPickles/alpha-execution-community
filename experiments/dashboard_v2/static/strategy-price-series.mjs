import {time,venueNames} from "./ui.mjs";
import {knownNumber} from "./trade-display.mjs";
import {marketHistoryChart} from "./market-history.mjs";
import {browserStorage,sampleWindow,visitStored} from "./strategy-sample-storage.mjs";

const prefix = "3dquant.strategy.last-price.v1.";
const archiveStamp = "3dquant.strategy.price-window-read.v1";
const freshFor = 180000;
const priceFormat = new Intl.NumberFormat("zh-CN",{maximumSignificantDigits:12});
const validPrice = value => knownNumber(value) && Number(value) > 0;
const currency = value => typeof value === "string" && /^[A-Z0-9][A-Z0-9._-]{0,19}$/.test(value);

export function lastTrade(market,now) {
  const point = market?.prices?.last;
  if (!["FRESH","RECEIPT_ONLY"].includes(point?.quality) || !validPrice(point.value) || !currency(market.quote)) return null;
  const at = point.source_at ?? point.observed_at;
  if (![at,point.observed_at].every(t => Number.isSafeInteger(t) && t > 0 && t <= now && now-t <= freshFor)) return null;
  return {at,value:Number(point.value),quote:market.quote,receiptOnly:point.source_at == null,
    expires:Math.min(at,point.observed_at)+freshFor+1};
}

export function openPriceSeries(pairKey,legs,now,storage=browserStorage()) {
  return legs.map(leg => {
    const series = {leg,scope:pairKey+"/"+leg.id,storage,points:[],expires:0,pruneAt:now+60000};
    if (!storage) return series;
    try {
      visitStored(series,prefix,now,(key,at) => {
        let point;
        try { point = JSON.parse(storage.getItem(key)); } catch { /* Ignore a truncated record. */ }
        if (validPrice(point?.value) && currency(point.quote)) series.points.push({at,value:Number(point.value),quote:point.quote,
          receiptOnly:point.receiptOnly === true});
        else storage.removeItem(key);
      },{keepAnchor:true});
      series.points.sort((a,b) => a.at-b.at);
    } catch { series.storage = null; }
    return series;
  });
}

function savePoint(line,point,now) {
  if (!line.storage) return;
  try {
    if (now >= line.pruneAt) {
      visitStored(line,prefix,now,null,{keepAnchor:true});
      line.pruneAt = now+60000;
    }
    line.storage.setItem(prefix+point.at+":"+line.scope,JSON.stringify(point));
  } catch { line.storage = null; }
}

export function observePrices(series,markets,now) {
  for (const line of series) {
    const reading = markets.filter(row => row?.id === line.leg.id).map(row => lastTrade(row,now))
      .filter(Boolean).sort((a,b) => b.at-a.at)[0];
    const last = line.points.at(-1);
    if (!reading || last && reading.at < last.at) {
      line.expires = 0;
      continue;
    }
    line.expires = reading.expires;
    if (last && reading.at === last.at) continue;
    const {at,value,quote,receiptOnly} = reading;
    const point = {at,value,quote,receiptOnly};
    line.points.push(point);
    savePoint(line,point,now);
  }
}

// Use the last actual trade before the left edge as the opening price for the window.
export function mergePriceHistory(series,snapshot,now) {
  for (const line of series) {
    const leg = snapshot.legs.find(row => row?.id === line.leg.id);
    if (!leg || !currency(leg.quote)) continue;
    const byTime = new Map();
    for (const sample of snapshot.history) {
      if (!Number.isSafeInteger(sample?.at) || sample.at > now || sample.at < now-86400000) continue;
      const reading = lastTrade({quote:leg.quote,prices:sample.markets?.[leg.id]?.prices},sample.at);
      if (!reading) continue;
      const {at,value,quote,receiptOnly} = reading;
      byTime.set(at,{at,value,quote,receiptOnly});
    }
    const existing = new Set(line.points.map(point => point.at));
    const latest = line.points.at(-1)?.at;
    for (const point of line.points) byTime.set(point.at,point);
    line.points = [...byTime.values()].sort((a,b) => a.at-b.at);
    trimPrices([line],now);
    if (line.points.at(-1)?.at !== latest) line.expires = 0;
    for (const point of line.points) if (!existing.has(point.at)) savePoint(line,point,now);
  }
  if (series.length && series.every(line => line.storage && line.points[0]?.at <= now-sampleWindow)) {
    try { series[0].storage.setItem(archiveStamp,JSON.stringify([series[0].scope,now])); } catch { /* Still usable in memory. */ }
  }
}

export function hasRecentPriceWindow(series,now) {
  if (!series.length || !series.every(line => line.points[0]?.at <= now-sampleWindow)) return false;
  try {
    const raw = series[0].storage?.getItem(archiveStamp);
    if (!raw) return false;
    const [scope,at] = JSON.parse(raw);
    return scope === series[0].scope && Number.isSafeInteger(at) && at <= now && now-at < 60000 && Math.floor(at/300000) === Math.floor(now/300000);
  } catch { return false; }
}

export function trimPrices(series,now) {
  for (const line of series) {
    if (line.points[1]?.at <= now-sampleWindow) {
      const anchor = line.points.findLastIndex(point => point.at <= now-sampleWindow);
      line.points.splice(0,anchor);
    }
  }
}

export function priceChart(series,now,width,{hideValues=false,emptyMessage}={}) {
  const rows = series.map(({leg,points,expires},line) => {
    const last = hideValues ? null : points.at(-1), label = (venueNames[leg.venue] ?? leg.venue)+" · "+leg.symbol;
    const quoteLegend = {value:last ? priceFormat.format(last.value)+" "+last.quote : "等待成交价",
      asOf:last ? (now >= expires ? "沿用上次 " : "")+(last.receiptOnly ? "接收 " : "")+time(last.at).slice(-8) : ""};
    const first = points.findLastIndex(point => point.quote !== last?.quote)+1;
    return {line,label,quoteLegend,kind:"last-price",quote:last?.quote,points:last ? points.slice(first) : []};
  });
  const units = new Set(rows.map(row => row.quote).filter(Boolean));
  const render = (series,unit) => marketHistoryChart({title:"最新成交价",unit:unit ?? "",series,emptyMessage,timeDomain:{from:now-sampleWindow,to:now,width}});
  const view = units.size <= 1 ? render(rows,[...units][0]) : rows.map(row => render([row],row.quote)).join("");
  const partial = rows.some(row => row.points.length && row.points[0].at > now-sampleWindow);
  return view+'<small class="strategy-history-note">'+(partial ? "历史覆盖不足的部分从首个已知价格开始显示。" : "")+'</small>';
}
