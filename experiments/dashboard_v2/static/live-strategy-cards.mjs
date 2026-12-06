import {esc,link,venueNames} from "./ui.mjs";
import {customId,pairFacts} from "./custom-live-strategy.mjs";
import {strategyRunState,strategyRunStatus} from "./strategy-run-status.mjs";

export function strategyCard(item, options={}) {
  const obs=item.execution, state=strategyRunState(item,options), progress=state.progress;
  const current=Boolean(progress);
  const legs=item.legs.map((l,i)=>`<div class="live-card-leg"><span>${esc(l.side ? (l.side==="BUY"?"买入":"卖出") : "市场 "+(i+1))}</span>
    <strong>${esc(l.symbol)}</strong><small>${esc(venueNames[l.venue]??l.venue)} · ${l.product==="SPOT"?"现货":"永续"}</small></div>`).join("");
  const rules=item.templateId===customId ? pairFacts(item).filter(([label])=>["两腿配量","入场净价差","补腿最低净价差"].includes(label)).map(([k,v])=>[k,v]) :
    [["入场条件","按成交后库存调整净价差"],["每腿上限",item.settings.maxLegUsdt?item.settings.maxLegUsdt+" USDT":"待填写"],
     ...(item.settings.hedgeFloorBp!=null?[["补腿底线",item.settings.hedgeFloorBp+" BP"]]:[])];
  const paused=current && ["PAUSED","OWNER_PAUSED","STOPPED"].includes(obs.state);
  const positions=paused && Array.isArray(obs.positions) ? obs.positions : null;
  const held=!paused?"":positions===null?"剩余仓位待核对":positions.length ? "剩余仓位 · "+positions.map(p=>
    [p.marketId ?? [p.venue,p.symbol].filter(Boolean).join(" "),({BUY:"净买入",SELL:"净卖出"})[p.side],p.quantity].filter(v=>v!=null).join(" ")).join("、") : "已核对，无剩余仓位";
  return `<article class="strategy-card live-strategy-card" data-strategy-id="${esc(item.id)}">
    <header><div><small>${item.origin?"监控单次开仓":item.templateId===customId?"自定义双腿":"跨所现货库存"}</small>
      <h2>${link(item.name,"#live-strategies/"+item.id)}</h2></div><span data-live-card-status>${strategyRunStatus(state)}</span></header>
    ${legs?'<div class="live-card-legs">'+legs+'</div>':'<p>两腿市场待选择</p>'}
    <dl class="live-facts">${rules.map(([k,v])=>`<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>
    <div data-live-card-summary>${progress?.summary && progress.summary!==state.label && progress.summary!==state.detail ? `<p>${esc(progress.summary)}</p>` : ""}</div>
    ${held?"<p>"+esc(held)+"</p>":""}<div class="actions">${link(item.status==="DRAFT"&&item.archivedAt==null?"继续草稿":"查看策略","#live-strategies/"+item.id,"strategy-button")}
    ${link("全部交易","#trades/"+item.id,"strategy-link")}
    ${item.archivedAt==null && (item.status==="DRAFT"||current&&obs.canArchive===true)?link("归档","#live-strategies/"+item.id+"/archive","strategy-link"):""}</div></article>`;
}

export function liveCards(catalog,options={}) {
  const rows=catalog.strategies.map(item=>strategyCard(item,options)).join("");
  const archived=catalog.archivedStrategies ?? [];
  return (rows?'<div class="live-card-grid">'+rows+'</div>':'<div class="strategy-empty"><strong>还没有实盘策略</strong><p>选择首腿和补腿，保存这份策略的配量与价差条件。</p></div>')+
    (archived.length?`<details class="strategy-details"><summary>已归档策略（${archived.length}）</summary><div class="live-card-grid">${archived.map(item=>strategyCard(item,options)).join("")}</div></details>`:"");
}

export function refreshLiveCards(target,catalog,{online,readError,pressed=false}) {
  const options={online,readError};
  const markup=liveCards(catalog,options);
  if (target.cardMarkup===markup) return;
  if (!pressed && !target.contains(document.activeElement)) {
    const open=target.querySelector("details")?.open;
    target.innerHTML=markup;
    target.cardMarkup=markup;
    if (open && target.querySelector("details")) target.querySelector("details").open=true;
    return;
  }
  // A live update must not replace a link under the pointer or keyboard focus.
  // Its execution evidence, however, still expires at the original deadline.
  const byId=new Map([...catalog.strategies,...(catalog.archivedStrategies ?? [])].map(item=>[item.id,item]));
  for (const card of target.querySelectorAll("[data-strategy-id]")) {
    const item=byId.get(card.dataset.strategyId);
    const state=strategyRunState(item ?? {},options);
    const status=card.querySelector("[data-live-card-status]");
    const html=strategyRunStatus(state);
    if (status.renderedStatus!==html) {status.innerHTML=html;status.renderedStatus=html;}
    const summary=card.querySelector("[data-live-card-summary]");
    const description=state.progress?.summary;
    const copy=description && description!==state.label && description!==state.detail ? description : "";
    if (summary.textContent!==copy) summary.textContent=copy;
  }
  target.cardMarkup=null;
}
