import {esc,heading,link,panel,venueNames} from "./ui.mjs";
import {dashboardFetch} from "./dashboard-auth.mjs";

export const customId = "custom-two-leg";
const labels = {totalUsdt:"策略总额度",firstLegUsdt:"首腿上限",secondLegUsdt:"补腿上限",
  maxRoundLossUsdt:"单轮亏损上限",maxDailyLossUsdt:"每日亏损上限"};
const number = (name,title,value,suffix="") => `<label>${esc(title)}${suffix ? "（"+esc(suffix)+"）" : ""}<input name="${name}" value="${esc(value ?? "")}" inputmode="decimal" maxlength="30" autocomplete="off"></label>`;
const select = (name,items,selected,disabled=false) => `<select name="${esc(name)}"${disabled ? " disabled" : ""}>${items.map(([v,title])=>
  `<option value="${esc(v)}" ${v===selected?"selected":""}>${esc(title)}</option>`).join("")}</select>`;
const title = leg => {
  const [venue,kind,...symbol] = (leg.marketId ?? "").split("/");
  return `${venueNames[venue] ?? venue} · ${kind==="SPOT"?"现货":"永续"} · ${symbol.join("/")}`;
};
export {title as legTitle};
const names = ["首腿","补腿"];
const marketTitle = market => title({marketId:market.id}) + (market.orderChannel==="MARKET_DATA_ONLY" ? " · 仅行情" : "");
const facts = rows => `<dl class="live-facts">${rows.map(([k,v])=>`<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>`;
const ref = (x,y) => x && y && x.accountId===y.accountId && x.credentialId===y.credentialId && x.generation===y.generation;

export function blankPair() {
  return {name:"",templateId:customId,legs:[],settings:{executionMode:"",sizing:{mode:""},entry:{mode:""},
    hedge:{minNetBp:""},limits:{},recovery:{mode:"WAIT_OR_FLATTEN_AT_BREAKEVEN"}}};
}

export function pairFacts(strategy,accounts=[],checks=[]) {
  const {sizing,entry,executionMode,hedge,limits} = strategy.settings;
  const rows = strategy.legs.map((leg,i)=>{
    const account=accounts.find(a=>ref(a,leg)), permission=checks.find(c=>c.id==="leg"+(i+1));
    return [names[i]+" · "+(leg.side==="BUY"?"买入":"卖出"),title(leg)+" · "+
      (account ? account.accountName+" · "+account.credentialName+" · 第 "+account.generation+" 版" : leg.credentialId ? "原选凭据第 "+leg.generation+" 版" : "账户待选择")+
      (permission?.tradePermission==="UNKNOWN" ? " · 交易权限无法预查" : "")];
  });
  rows.push(["运行方式",({ONE_SHOT:"本次只开一组",CONTINUOUS:"持续按条件开仓"})[executionMode] ?? "待选择"],
    ["两腿配量",sizing.mode==="EQUAL_NOTIONAL" ? "首腿每次 "+(sizing.firstNotionalUsdt || "待填")+" USDT，按首腿实际成交金额和本组补腿限价换算，向下取到交易所数量步长" :
      sizing.mode==="QUANTITY_RATIO" ? "首腿每次 "+(sizing.firstQuantity || "待填")+" 单位，每实际成交 1 单位，补腿 "+(sizing.secondPerFirst || "待填")+" 单位" : "待填写"],
    ["入场净价差",entry.mode==="INVENTORY_BP" ? (entry.minNetBp || "待填")+" 至 "+(entry.maxNetBp || "待填")+" BP，按成交后库存调整；首腿目标占比 "+(entry.targetFirstShare || "待填") :
      entry.mode==="FIXED_BP" ? (entry.minNetBp || "待填")+" BP" : "待填写"],
    ["补腿最低净价差",(hedge.minNetBp || "待填")+" BP"],
    ["补腿未达到条件","等待原补腿；原首腿反向成交可覆盖实际费用时允许平回。"]);
  for (const [key,label] of Object.entries(labels)) {
    if (key==="maxRoundLossUsdt" || key==="maxDailyLossUsdt") rows.push([label,(limits[key] || "0")+" USDT"]);
    else if (limits[key]) rows.push([label,limits[key]+" USDT"]);
  }
  if (![limits.totalUsdt,limits.firstLegUsdt,limits.secondLegUsdt].some(Boolean)) rows.push(["策略额度","未另设上限，执行时按实际可用资金及交易所限制核对。"]);
  return rows;
}

export function pairOutline(s) {
  return panel("双腿与执行条件",facts(pairFacts(s.detail.strategy,s.catalog.accounts,s.detail.checks)));
}

export async function searchMarkets(s,index) {
  const form=s.root.querySelector("[data-live-form]");
  if (!form) return;
  const q=form.elements["marketSearch"+index].value.trim(), el=form.elements["market"+index];
  const sequence=(s.marketSequence ??= [0,0]);
  const mark=++sequence[index];
  const args=q?{q,limit:60}:{limit:60};
  const res=await dashboardFetch("/api/operations/v1/call",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({name:"list_live_markets",arguments:args}),signal:s.controller.signal});
  const data=await res.json();
  if (!res.ok) throw new Error(data.error ?? data.message ?? "市场目录暂时不可读。");
  if (mark!==sequence[index] || !el.isConnected) return;
  (s.marketLists ??= [[],[]])[index]=data.markets;
  const selected=el.value, options=[new Option("选择市场","")];
  if (selected && !data.markets.some(m=>m.id===selected)) options.push(new Option(title({marketId:selected}),selected));
  for (const m of data.markets) options.push(new Option(marketTitle(m),m.id));
  el.replaceChildren(...options); el.value=selected;
  const message=form.querySelector(`[data-market-count="${index}"]`);
  message.textContent=data.markets.length ? "找到 "+data.markets.length+" 个市场"+(data.nextOffset!=null?"，可缩小搜索范围":"") : "当前目录没有匹配市场";
}

export function pairEditor(s) {
  const f=s.draft, r=f.settings, pinned=Boolean(f.origin);
  const legs=[0,1].map(i=>{
    const leg=f.legs[i], mid=leg?.marketId ?? "", venue=mid.split("/")[0], options=(s.marketLists?.[i]??[]).map(m=>[m.id,marketTitle(m)]);
    if (mid && !options.some(([k])=>k===mid)) options.unshift([mid,title(leg)]);
    const ids=s.catalog.accounts.map((a,k)=>[a,k]).filter(([a])=>a.venue===venue && a.state==="ACTIVE");
    const picked=ids.find(([a])=>ref(a,leg)), missing=leg?.credentialId && !picked;
    const sole=ids.length===1 && !missing ? ids[0]:null;
    const linked=picked?.[0] ?? sole?.[0];
    return `<article class="live-leg" data-pair-leg="${i}"><h3>${names[i]}</h3>${!pinned ? `<label>搜索市场<input name="marketSearch${i}" maxlength="120" value="${esc(s.marketQueries?.[i] ?? "")}" placeholder="币种或交易所"></label>
      <button type="button" class="strategy-button" data-pair-search="${i}">搜索市场</button><small data-market-count="${i}" role="status"></small>` : ""}
      <label>交易市场${select("market"+i,[["","选择市场"],...options],mid,pinned || i===1&&!f.legs[0])}</label>
      <label>方向${select("side"+i,[["BUY","买入"],["SELL","卖出"]],leg?.side ?? (i===1?"SELL":"BUY"),pinned)}</label>
      ${sole ? `<p>使用 ${esc(sole[0].accountName)} · ${esc(sole[0].credentialName)}</p><input type="hidden" name="key${i}" value="${sole[1]}">` :
        ids.length || missing ? `<label>账户与 API 凭据${select("key"+i,[["","自动使用适用凭据"],...(missing?[["previous","原选第 "+leg.generation+" 版，请核对"]]:[]),
        ...ids.map(([a,k])=>[String(k),a.accountName+" · "+a.credentialName+" · 第 "+a.generation+" 版"])],picked?String(picked[1]):missing?"previous":"")}</label>` : ""}
      ${link(linked?"查看所用凭据":venue?"录入对应交易所的账户":"管理账户",linked?"#account-detail/"+linked.accountId+"/credential/"+linked.credentialId:venue?"#account-management/"+venue+"/strategy-credential":"#account-management","strategy-link")}</article>`;
  });
  return heading(f.origin?"从监控单次开仓":s.detail?"编辑双腿策略":"新建双腿策略")+
    (f.origin && !s.detail ? link("‹ 返回这条监控","#watch-detail/"+f.origin.id,"strategy-back") :
      link("‹ 返回策略",s.detail?"#live-strategies/"+s.detail.strategy.id:"#strategies","strategy-back"))+
    `<form class="strategy-form live-form" data-live-form><input type="hidden" name="templateId" value="${customId}">
    ${panel("策略设置",`<div class="live-inputs"><label>策略名称<input name="name" maxlength="64" required value="${esc(f.name)}"></label><label>运行方式
    ${select("executionMode",[["","选择运行方式"],["ONE_SHOT","单次开仓"],["CONTINUOUS","持续运行"]],r.executionMode,pinned)}</label></div>`)}
    ${panel("市场与账户",'<div class="live-legs">'+legs.join("")+'</div>')}
    ${panel("两腿配量",`<label>配量方式${select("sizingMode",[["","选择配量方式"],["EQUAL_NOTIONAL","按成交金额等额配平"],["QUANTITY_RATIO","按实际成交数量比例配平"]],r.sizing.mode)}</label>
      <div class="live-inputs">${r.sizing.mode==="EQUAL_NOTIONAL"?number("firstNotionalUsdt","每次首腿金额",r.sizing.firstNotionalUsdt,"USDT"):
        r.sizing.mode==="QUANTITY_RATIO"?number("firstQuantity","每次首腿数量",r.sizing.firstQuantity)+number("secondPerFirst","首腿每成交 1 单位对应的补腿数量",r.sizing.secondPerFirst):""}</div>`)}
    ${panel("入场与补腿",`<label>入场条件${select("entryMode",[["","选择入场条件"],["FIXED_BP","固定净价差"],["INVENTORY_BP","按成交后库存调整净价差"]],r.entry.mode)}</label>
      <div class="live-inputs">${r.entry.mode?number("entryBp",r.entry.mode==="INVENTORY_BP"?"最低入场净价差":"入场净价差",r.entry.minNetBp,"BP"):""}
      ${r.entry.mode==="INVENTORY_BP"?number("maxNetBp","最高入场净价差",r.entry.maxNetBp,"BP")+number("targetFirstShare","首腿目标库存占比",r.entry.targetFirstShare,"0 至 1"):""}
      ${number("hedgeBp","补腿最低净价差",r.hedge.minNetBp,"BP")}</div><p>补腿时按首腿的实际成交配量。无法按条件补腿时等待，或按含费用的回本条件平回原腿。</p>`)}
    <details class="strategy-details" data-live-details="limits"${Object.values(r.limits).some(Boolean)?" open":""}><summary>策略额度与亏损上限（选填）</summary>
      <div class="live-inputs">${Object.entries(labels).map(([k,t])=>number(k,t,r.limits[k],"USDT")).join("")}</div>
      <p>资金额度留空表示不限。亏损上限留空按 0 USDT 执行。</p></details>
    <div class="actions">${s.watchCanOpen ? '<button class="strategy-button strategy-button--primary" type="submit" value="review">查看实盘确认单</button><button class="strategy-button" type="submit">仅保存草稿</button>' :
      '<button class="strategy-button strategy-button--primary" type="submit">保存草稿</button>'}</div></form>`;
}

export function capturePair(s,form) {
  const f=s.draft,r=f.settings,v=k=>form.elements[k]?.value ?? "", previous=f.legs;
  f.name=v("name");r.executionMode=v("executionMode");
  (s.marketQueries ??= [null,null]).forEach((_,i)=>s.marketQueries[i]=v("marketSearch"+i));
  f.legs=[];
  for (const i of [0,1]) {
    const mid=v("market"+i), k=v("key"+i);
    if (!mid) break;
    const a=k==="previous"?previous[i]:/^\d+$/.test(k)?s.catalog.accounts[Number(k)]:null;
    const leg={marketId:mid,side:v("side"+i)};
    if (a && (a.venue ?? a.marketId?.split("/")[0])===mid.split("/")[0]) {
      for (const key of ["accountId","credentialId","generation"]) leg[key]=a[key];
    }
    f.legs.push(leg);
  }
  r.sizing={mode:v("sizingMode")};
  for (const k of r.sizing.mode==="EQUAL_NOTIONAL"?["firstNotionalUsdt"]:r.sizing.mode==="QUANTITY_RATIO"?["firstQuantity","secondPerFirst"]:[]) r.sizing[k]=v(k);
  r.entry={mode:v("entryMode")};
  if (r.entry.mode) r.entry.minNetBp=v("entryBp");
  if (r.entry.mode==="INVENTORY_BP") {r.entry.maxNetBp=v("maxNetBp");r.entry.targetFirstShare=v("targetFirstShare");}
  r.hedge={minNetBp:v("hedgeBp")};r.limits=Object.fromEntries(Object.keys(labels).map(k=>[k,v(k)]));
}
