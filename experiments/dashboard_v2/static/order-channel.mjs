import {esc} from "./ui.mjs";

const clock = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai",hour:"2-digit",
  minute:"2-digit",second:"2-digit",hourCycle:"h23"});

export function channelBadge(status, asOf=null) {
  const stamp = asOf ? `<time datetime="${esc(asOf)}" title="后台最近一次状态快照（北京时间）">快照 ${clock.format(new Date(asOf))}</time>` : "";
  const reason = status.reason && status.reason !== status.label && status.writeEnabled !== true
    ? `<small>${esc(status.reason)}</small>` : "";
  return `<span class="live-lock live-lock-${esc(status.tone)}" title="${esc(status.reason ?? status.label)}"><span class="channel-copy"><span>${esc(status.label)}</span>${reason}</span>${stamp}</span>`;
}

const labels = {REPORTED_OPEN:"实盘下单已开启",DISABLED:"暂停新单",UNKNOWN:"尚无有效下单回报"};

export function strategyChannelBadge(portfolio, {id=null,now=Date.now(),online=true}={}) {
  if (!online) return channelBadge({label:"工作台连接中断",reason:"等待重新连接执行服务。",tone:"warning"});
  if (!Array.isArray(portfolio?.channels) || portfolio.channels.length !== portfolio.total) return "";
  const rows = portfolio.channels.filter(row=>!id || row.id===id).map(row=>{
    const fresh = Number.isSafeInteger(row.validUntilMs) && now < row.validUntilMs;
    const state = fresh && Object.hasOwn(labels,row.state) ? row.state : "UNKNOWN";
    const reason = !fresh ? "尚未收到最新的执行服务回报。" : row.reason;
    return {...row,state,reason};
  });
  if (!rows.length) return id ? channelBadge({label:"本策略尚未开启实盘",tone:"muted"}) : "";
  if (rows.length===1) {
    const {state,reason} = rows[0];
    return channelBadge({label:labels[state],reason,tone:state==="REPORTED_OPEN" ? "good" : "warning"});
  }
  const open = rows.filter(row=>row.state==="REPORTED_OPEN").length;
  const closed = rows.filter(row=>row.state==="DISABLED");
  const unknown = rows.length-open-closed.length;
  const label = open===rows.length ? labels.REPORTED_OPEN : open ? `${open}/${rows.length} 份策略可下单` :
    closed.length===rows.length ? "全部策略暂停新单" : "暂无策略确认可下单";
  const reasons = [...new Set(rows.filter(row=>row.state!=="REPORTED_OPEN").map(row=>row.reason || labels[row.state]))];
  const note = reasons.length===1 ? reasons[0] : reasons.length ? [
    closed.length ? `${closed.length} 份暂停新单` : "",unknown ? `${unknown} 份等待回报` : ""
  ].filter(Boolean).join("，") : null;
  const items = rows.map(row=>`<li><a href="#live-strategies/${encodeURIComponent(row.id)}">${esc(row.name)}</a><span>${esc(row.reason || labels[row.state])}</span></li>`).join("");
  return `<details class="channel-strategies"><summary>${channelBadge({label,reason:note,tone:open===rows.length ? "good" : "warning"})}</summary><ul>${items}</ul></details>`;
}
