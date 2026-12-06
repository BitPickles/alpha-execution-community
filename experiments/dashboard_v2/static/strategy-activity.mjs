import {esc} from "./ui.mjs";
import {dashboardFetch} from "./dashboard-auth.mjs";

const names={BALANCE:"账户对账",FREEZE:"暂停策略",FINISH:"结束策略",RESUME:"开始策略",CHECK_RESUME:"开始策略",START_NEW_GROUP:"开始新一组"};
export function activitySteps(mode,phase) {
  if (mode==="BALANCE") return [["核对账户与本机账本差异",phase==="VERIFY"?"正在核对":"待你确认"]];
  if (!["FREEZE","FINISH"].includes(mode)) return [["核对账户、挂单与启动条件","等待后台确认"]];
  if (phase==="QUEUED" || phase==="VERIFY") return [[names[mode],phase==="QUEUED"?"待执行":"等待后台确认"]];
  const done=phase==="DONE",choice=phase==="CHOICE",settling=phase==="SETTLING";
  const rows=[["冻结自动下单","✓"],["核对并撤销挂单",done||choice||settling?"✓":phase==="CANCEL"?"等待交易所回报":"核对中"]];
  if (choice || settling) rows.push(["处理剩余敞口",settling?"核对配平成交":"待你确认"]);
  if (done) rows.push([mode==="FINISH"?"策略已结束":"策略已暂停","✓"]);
  return rows;
}

export function activityMarkup(tasks) {
  if (!tasks.length) return '<div class="strategy-activity-idle">当前操作 <small>暂无待办</small></div>';
  return '<details open><summary>当前操作</summary>'+tasks.map(t=>'<article><a href="#live-strategies/'+encodeURIComponent(t.strategyId)+'">'+esc(t.name)+' · '+esc(names[t.mode]??"策略操作")+'</a><ul>'+activitySteps(t.mode,t.phase).map(([label,status])=>'<li><span>'+esc(label)+'</span><b>'+status+'</b></li>').join("")+'</ul></article>').join("")+'</details>';
}

export function watchActivities(target,enabled) {
  let busy=false,epoch=0,html="";
  function reset(){epoch++;target.hidden=true;target.replaceChildren();html="";}
  async function refresh(){
    if (!enabled()){reset();return;}
    if (busy || document.hidden) return;
    busy=true;
    const ticket=epoch;
    try {
      const response=await dashboardFetch("/api/operations/v1/live-strategies/current-operations",{cache:"no-store",signal:AbortSignal.timeout(5000)});
      if (!enabled() || ticket!==epoch) return;
      if ([401,403].includes(response.status)){reset();return;}
      if (!response.ok) throw Error();
      const data=await response.json();
      if (!enabled() || ticket!==epoch) return;
      const next=activityMarkup(data.operations);
      if (next!==html){
        const collapsed=target.querySelector("details")?.open===false;
        target.innerHTML=next;
        if(collapsed && target.querySelector("details")) target.firstElementChild.open=false;
        html=next;
      }
      target.hidden=!next;
      delete target.dataset.offline;
    } catch {if (target.childElementCount) target.dataset.offline="true";}
    finally{busy=false;}
  }
  document.addEventListener("visibilitychange",refresh);
  window.addEventListener("strategy-operation",refresh);
  setInterval(refresh,3000);
  void refresh();
  return reset;
}
