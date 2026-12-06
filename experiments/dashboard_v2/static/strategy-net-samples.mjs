import {knownNumber} from "./trade-display.mjs";
import {browserStorage,sampleWindow,visitStored} from "./strategy-sample-storage.mjs";

export const netStep = 10000, netWindow = sampleWindow;
const prefix = "3dquant.strategy.net.v1.";
const bucket = at => Math.floor(at / netStep);

// Each direction and its threshold can arrive separately. Preserve the last real observation of each.
function anchorParts(raw) {
  try {
    return Object.entries(JSON.parse(raw)).flatMap(([id,q]) =>
      ["net","threshold"].filter(k=>Number.isFinite(q?.[k])).map(k=>id+"/"+k));
  } catch { return []; }
}
const storageWindow = {keepAnchor:true,anchorParts};

function rememberOpening(history,at,values) {
  for (const [id,quote] of Object.entries(values)) {
    const edge = history.opening.get(id) ?? {};
    for (const k of ["net","threshold"]) {
      if (Number.isFinite(quote[k]) && at > (edge[k]?.at ?? 0)) edge[k]={at,value:quote[k],opening:true};
    }
    history.opening.set(id,edge);
  }
}

export function recordNetSample(samples,progress,now,directions) {
  const cutoff = now - netWindow;
  if (samples.length && samples[0].at <= cutoff) samples = samples.filter(row => row.at > cutoff);
  const at = progress?.observedAtMs, last = samples.at(-1);
  if (!Number.isSafeInteger(at) || at <= cutoff || at > now || !Array.isArray(progress?.directions) ||
      last && at < last.at) return samples;
  const recorded = new Set();
  for (let i=samples.length-1; i>=0 && bucket(samples[i].at)===bucket(at); i--) {
    for (const id of Object.keys(samples[i].values)) recorded.add(id);
  }
  const values = {};
  for (const quote of progress.directions) {
    if (!knownNumber(quote?.netEdgeBp)) continue;
    const direction = quote.buy_venue+"/"+quote.sell_venue;
    if (recorded.has(direction) || directions && !directions.has(direction)) continue;
    values[direction] = {net:Number(quote.netEdgeBp),threshold:knownNumber(quote.inventoryThresholdBp) ? Number(quote.inventoryThresholdBp) : null};
  }
  if (!Object.keys(values).length) return samples;
  if (last?.at===at) return [...samples.slice(0,-1),{at,values:{...last.values,...values}}];
  return [...samples,{at,values}];
}

export function openNetHistory(scope,legs,now,storage=browserStorage()) {
  const directions = new Set();
  if (legs.length === 2 && legs[0].venue !== legs[1].venue) {
    directions.add(legs[0].venue+"/"+legs[1].venue);
    directions.add(legs[1].venue+"/"+legs[0].venue);
  }
  const history = {scope,directions,storage,samples:[],opening:new Map(),pruneAt:now+60000,denied:false};
  if (!storage) return history;
  const slots = new Map();
  try {
    visitStored(history,prefix,now,(key,at) => {
      let saved;
      try { saved = JSON.parse(storage.getItem(key)); } catch { /* Discard unreadable samples. */ }
      const values = {};
      for (const direction of directions) {
        const q = saved?.[direction];
        if (Number.isFinite(q?.net)) values[direction] = {net:q.net,threshold:Number.isFinite(q.threshold) ? q.threshold : null};
      }
      if (!Object.keys(values).length) { storage.removeItem(key); return; }
      if (at <= now-netWindow) { rememberOpening(history,at,values); return; }
      for (const [id,value] of Object.entries(values)) {
        const slot=bucket(at)+"/"+id;
        if (!slots.has(slot) || at<slots.get(slot).at) slots.set(slot,{at,id,value});
      }
    },storageWindow);
    for (const {at,id,value} of [...slots.values()].sort((a,b)=>a.at-b.at)) {
      if (history.samples.at(-1)?.at!==at) history.samples.push({at,values:{}});
      history.samples.at(-1).values[id]=value;
    }
  } catch { history.storage = null; }
  return history;
}

export function observeNetHistory(history,progress,now,denied=false) {
  if (denied) {
    if (!history.denied) {
      history.samples = [];
      history.opening.clear();
      try { if (history.storage) visitStored(history,prefix,now,key => history.storage.removeItem(key),storageWindow); } catch { history.storage = null; }
    }
    history.denied = true;
    return;
  }
  history.denied = false;
  const previous = history.samples;
  for (const sample of previous) {
    if (sample.at > now-netWindow) break;
    rememberOpening(history,sample.at,sample.values);
  }
  history.samples = recordNetSample(previous,progress,now,history.directions);
  const latest = history.samples.at(-1);
  if (!latest || latest === previous.at(-1)) return;
  if (!history.storage) return;
  try {
    if (now >= history.pruneAt) {
      visitStored(history,prefix,now,null,storageWindow);
      history.pruneAt = now+60000;
    }
    for (const [id,quote] of Object.entries(latest.values)) {
      history.storage.setItem(prefix+latest.at+":"+history.scope+"\0"+id,JSON.stringify({[id]:quote}));
    }
  } catch { history.storage = null; }
}
