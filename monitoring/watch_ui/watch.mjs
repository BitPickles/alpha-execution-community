const form = document.querySelector("#auth");
const status = document.querySelector("#status");
const view = document.querySelector("#view");
let token = "";
let generation=0;
const labels={HEALTHY:"正常",DEGRADED:"部分服务异常",UNREACHABLE:"未收到响应",RECOVERED:"已恢复",UNKNOWN:"待核实",
  OPEN:"待处理",OPENED:"发现异常",ACKNOWLEDGED:"已知悉",UPGRADED:"等级提高",REMINDER:"再次提醒",
  ACCEPTED:"渠道已接收",RETRY:"等待重试",SIMULATED:"本地模拟",FAILED:"未送达",UNAVAILABLE:"渠道未配置",PENDING:"等待发送",CANCELED:"已取消"};
const label=value=>labels[value]??"待核对";
const service=value=>({host:"工作台",notifications:"通知服务",execution:"执行服务",market:"行情服务",dashboard:"工作台页面"}[value]??"受监测服务");
const when = value => value ? new Intl.DateTimeFormat("zh-CN",{dateStyle:"short",timeStyle:"medium",timeZone:"Asia/Shanghai"}).format(value) + " 北京时间" : "未知";
const make = (tag,text,parent=view) => {
  const node = document.createElement(tag);
  node.textContent = text;
  parent.append(node);
  return node;
};
async function api(path, body, key) {
  const headers = {"Authorization":"Bearer " + token};
  if (body) Object.assign(headers,{"Content-Type":"application/json","Idempotency-Key":key});
  const res = await fetch("/v1/" + path,{headers,method:body ? "POST" : "GET",body:body ? JSON.stringify(body) : undefined,
    cache:"no-store",signal:AbortSignal.timeout(8000)});
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "暂不可用");
  return data;
}
async function render() {
  if (!token) return;
  const current=++generation;
  const id = decodeURIComponent(location.hash.match(/^#monitor-event\/(.+)$/)?.[1] ?? "");
  try {
    const summary = await api("status");
    const detail = id ? await api("incidents/" + encodeURIComponent(id)+"/summary") : null;
    if (generation!==current) return;
    const opened=new Set([...view.querySelectorAll("details[open]")].filter(node=>node.dataset.event===id).map(node=>node.dataset.kind));
    view.replaceChildren();
    status.textContent = summary.mode === "FIXTURE" ? "本机模拟" : "独立健康状态";
    make("h2","监测服务 · " + label(summary.gorkbot));
    make("p","交易服务最近响应 " + when(summary.last_m4));
    const targets = make("ul","");
    for (const row of summary.targets) make("li",service(row.target)+" · "+label(row.status)+" · "+when(row.changed_at),targets);
    for (const incident of summary.incidents) {
      const article = make("article","");
      const a = make("a",service(incident.service) + " · " + label(incident.status),article);
      a.href = "#monitor-event/" + encodeURIComponent(incident.id);
      make("p",incident.level + " · " + when(incident.observed_at) + (incident.ack_at ? " · 已知悉" : ""),article);
    }
    if (!detail) return;
    const article = make("article","");
    make("h2","事件详情",article);
    make("p","当前仓位与量化保护状态未知 · 检测 " + when(detail.started_at),article);
    if (detail.status === "OPEN" && !detail.ack_at) {
      const ack = make("button","我已知悉",article);
      const retry = crypto.randomUUID();
      ack.addEventListener("click",async () => {
        ack.disabled = true;
        try { await api("incidents/" + encodeURIComponent(id) + "/ack",{revision:detail.revision},retry); render(); }
        catch(error) { status.textContent = error.message; ack.disabled = false; }
      });
    }
    const fold=(key,title)=>{
      const element=make("details","",article);
      element.dataset.event=id; element.dataset.kind=key;
      make("summary",title,element);element.open=opened.has(key);
      return element;
    };
    const timeline=fold("timeline","状态变化");
    for (const row of detail.timeline) make("p",label(row.phase)+" · "+when(row.at),timeline);
    const deliveries=fold("delivery","通知送达");
    for (const row of detail.deliveries) make("p",(row.channel==="telegram" ? "Telegram" : "Bark")+" · "+label(row.state)+" · "+when(row.created_at),deliveries);
  } catch (error) {
    if (generation!==current) return;
    view.replaceChildren();
    status.textContent = error instanceof TypeError || error.name==="TimeoutError" ? "暂时无法连接，请稍后重试。" : error.message;
  }
}
form.addEventListener("submit",event => {
  event.preventDefault();
  token = form.elements.token.value.trim();
  generation++;
  view.replaceChildren();
  form.reset();
  render();
});
window.addEventListener("hashchange",render);
setInterval(() => { if (!document.hidden) render(); },30000);
