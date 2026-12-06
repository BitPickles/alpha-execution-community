import {esc, fmt, time} from "./ui.mjs";
import {knownNumber, signedValue, spotFundingLabel} from "./trade-display.mjs";
import {historyStepMs, marketHistoryChart, priceLabel, sampledFunding, sampledPrice} from "./market-history.mjs";
import {monitorHistoryStart,monitorObservation} from "./monitor-observation.mjs";

const step = historyStepMs("fast");
const validPrice = pair => ["FRESH","RECEIPT_ONLY"].includes(pair?.price_state) && knownNumber(pair?.spread_bp);
const samePair = (pair,ids) => pair?.long === ids[0] && pair?.short === ids[1];
const sourceLabel = mode => ({FIXTURE:"模拟行情",PUBLIC:"公开行情"})[mode] ?? "行情采样";

function recordedSpreads(watch) {
  const index = watch.spec.conditions.findIndex(condition => condition.metric === "SPREAD_BP");
  if (index < 0) return [];
  const start = monitorHistoryStart(watch,index);
  return (watch.history ?? []).filter(row => row.at >= start && row.data?.conditions?.[index]?.metric === "SPREAD_BP")
    .map(row => ({at:row.at,value:row.data.conditions[index].value})).reverse();
}

function marketSpreads(opportunity, ids, basis) {
  const [left,right] = opportunity?.legs ?? [];
  if (!basis || !samePair(opportunity?.pair,ids) || !opportunity.pair.mapped
    || !left?.quote || left.quote !== right?.quote) return [];
  return (opportunity.history ?? []).map(row => {
    const a = sampledPrice(row.markets[ids[0]]?.prices?.[basis]);
    const b = sampledPrice(row.markets[ids[1]]?.prices?.[basis]);
    return {at:row.at,value:a === null || b === null ? null : (b / a - 1) * 10000};
  });
}

export function renderMonitorReference(watch, opportunity, ids, mode, {available = true, now = Date.now()} = {}) {
  if (!samePair(watch?.spec,ids)) return {current:"<span>监控价差 · 参考</span>",
    detail:'<p class="trade-note">监控已更换组合或暂不可读。可返回监控重新进入。</p>'};
  const observed = monitorObservation(watch,now);
  const current = available ? observed.sample : null;
  const sample = current ?? observed.lastSample;
  const at = current ? observed.sampleAt : observed.lastValidAt;
  const pair = samePair(sample?.pair,ids) ? sample.pair : null;
  const snapshot = validPrice(pair) ? pair : null;
  const basis = pair?.basis ?? (watch.spec.basis === "auto" ? opportunity?.pair?.basis : watch.spec.basis);
  const values = ids.map((id,i) => {
    const market = sample?.legs?.[i]?.id === id ? sample.legs[i] : null;
    const price = sampledPrice(market?.prices?.[basis]);
    const rate = sampledFunding(market?.funding,current ? now : at);
    return {price:price === null ? "待核对" : fmt(price,market.quote),
      funding:id.split("/")[1] === "SPOT" ? spotFundingLabel : signedValue(rate === null ? null : rate * 100,"BP",6)};
  });

  const recorded = recordedSpreads(watch);
  const marketHistory = recorded.filter(point => knownNumber(point.value)).length < 2
    ? marketSpreads(opportunity,ids,basis) : [];
  const history = [
    {label:sourceLabel(mode) + " · " + priceLabel(basis),points:marketHistory},
    {label:"监控采样 · " + (watch.spec.basis === "auto" ? "自动口径" : priceLabel(basis)),points:recorded},
  ];
  const status = available ? observed.status : "UNAVAILABLE";
  const state = available ? observed.label : "监控参考读取失败";
  const previous = !current && at;
  const latest = at ? `${previous ? "上次有效 " : ""}${time(at)} 北京时间` : "";
  const annotation = [state,snapshot ? priceLabel(basis) : "",latest].filter(Boolean).join(" · ");
  const title = current && snapshot ? "当前监控价差 · 参考" : "监控价差 · 参考";

  return {
    current:`<span>${title}</span><strong>${signedValue(snapshot?.spread_bp,"BP",6)}</strong>
      <small data-monitor-observation-status="${esc(status)}"${previous ? " data-monitor-last-valid" : ""}>${esc(annotation)}</small>`,
    detail:`<table class="trade-monitor-legs">
      <thead><tr><th scope="col">${current ? "监控采样" : previous ? "上次有效采样" : "监控采样待核对"}</th><th scope="col">左腿</th><th scope="col">右腿</th></tr></thead>
      <tbody><tr><th scope="row">价格</th>${values.map(row => `<td>${row.price}</td>`).join("")}</tr>
      <tr><th scope="row">单期资金费</th>${values.map(row => `<td>${row.funding}</td>`).join("")}</tr></tbody>
    </table>
    ${marketHistoryChart({title:"历史价差",unit:"BP",series:history,step,zero:true})}`,
  };
}
