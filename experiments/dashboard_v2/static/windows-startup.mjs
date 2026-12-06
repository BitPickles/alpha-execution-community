import {dashboardAccess, dashboardFetch} from "./dashboard-auth.mjs";
import {heading, link} from "./ui.mjs";

const endpoint = "/api/operations/v1/startup";
let current;

export function detach() {
  current?.abort();
  current = null;
}

export function mount(root) {
  if (current && root.querySelector("[data-windows-startup]")) return;
  detach();
  const {signal} = current = new AbortController();
  const back = link("返回系统", "#system", "text-link");
  if (dashboardAccess().mode !== "local" || dashboardAccess().role !== "owner") {
    root.innerHTML = back + heading("工作台启动", "启动设置需要本机所有者权限。");
    return;
  }
  root.setAttribute("aria-busy", "false");
  root.innerHTML = `<section class="agent-access" data-windows-startup>${back}
    ${heading("工作台启动", "")}
    <section><h2>工作台入口</h2><p data-menu-state role="status">正在核对…</p>
      <button type="button" data-menu-add hidden>添加工作台入口</button></section>
    <h2>登录后自动启动</h2>
    <h2 data-startup-state>正在核对…</h2><p data-startup-policy></p>
    <p role="status" aria-live="polite" data-startup-message></p>
    <div class="actions"><button type="button" data-startup-enable hidden>开启登录后启动</button>
      <button type="button" data-startup-disable hidden>关闭登录后启动</button>
      <button type="button" data-startup-refresh>重新读取</button></div>
    <details data-startup-details hidden><summary>查看运行记录</summary><p data-startup-last></p></details>
  </section>`;
  const page = root.querySelector("[data-windows-startup]");
  const menuState = page.querySelector("[data-menu-state]"), addMenu = page.querySelector("[data-menu-add]");
  async function menu(add = false) {
    addMenu.disabled = true;
    try {
      const response = await dashboardFetch("/api/operations/v1/start-menu", {
        signal:add ? AbortSignal.timeout(12000) : AbortSignal.any([signal,AbortSignal.timeout(12000)]),
        ...(add && {method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}),
      });
      const data = await response.json();
      if (signal.aborted) return;
      if (!response.ok) throw new Error(data.error);
      const location = data.location || "系统应用入口";
      const labels = {INSTALLED:`可从${location}打开「${data.name}」。`,
        ABSENT:`添加入口后，可从${location}打开当前工作台。`,
        UPDATE:"工作台入口指向先前的安装位置。",CONFLICT:"同名入口已被其他工作区使用。",
        UNAVAILABLE:"当前系统未提供可用的工作台入口。"};
      menuState.textContent = data.message || labels[data.state] || "工作台入口待核对。";
      addMenu.hidden = !["ABSENT","UPDATE"].includes(data.state);
      addMenu.textContent = data.state === "UPDATE" ? "更新工作台入口" : "添加工作台入口";
    } catch (error) {
      if (!signal.aborted) menuState.textContent = error.message || "工作台入口暂不可用，可重新读取。";
    } finally { addMenu.disabled = false; }
  }
  addMenu.addEventListener("click",()=>void menu(true),{signal});
  void menu();
  const state = page.querySelector("[data-startup-state]"), policy = page.querySelector("[data-startup-policy]");
  const message = page.querySelector("[data-startup-message]");
  const enable = page.querySelector("[data-startup-enable]"), disable = page.querySelector("[data-startup-disable]");
  const refresh = page.querySelector("[data-startup-refresh]");
  let busy = false;
  function render(data) {
    const labels = {ABSENT:"已关闭", DISABLED:"已关闭", CHANGED:"已登记的启动配置与当前工作台不同",
      CONFLICT:"此启动项已由其他工作区使用", UNAVAILABLE:"当前工作台未接入系统启动服务"};
    state.textContent = data.state === "ENABLED"
      ? (data.schedulerState === "RUNNING" ? "系统正在运行工作台" : "已开启，下次登录后自动启动") : labels[data.state] || "启动状态待核对";
    const canSet = data.supported && data.state !== "CONFLICT";
    enable.hidden = !canSet || data.state === "ENABLED";
    enable.textContent = data.state === "CHANGED" ? "更新为当前工作台" : "开启登录后启动";
    disable.hidden = !canSet || !["ENABLED","CHANGED"].includes(data.state);
    policy.textContent = !data.supported ? data.reason : data.state === "CONFLICT" ? "请核对使用此启动项的工作区。" :
      data.policy || `登录时启动当前工作台。${Number.isFinite(data.retryMinutes) ? "系统每 " + data.retryMinutes + " 分钟检查一次，后台退出后会重新启动。" : "后台意外退出后由系统重新启动。"}关闭此设置后本次运行会继续。`;
    page.querySelector("[data-startup-details]").hidden = !data.lastRunAt;
    if (data.lastRunAt) {
      const recorded = new Date(data.lastRunAt).toLocaleString("zh-CN", {hour12:false});
      page.querySelector("[data-startup-last]").textContent = "上次启动 " + recorded +
        (data.lastExitCode && data.schedulerState !== "RUNNING" ? " · 系统状态码 " + data.lastExitCode : "");
    }
  }
  async function update(enabled) {
    if (busy) return;
    busy = true;
    refresh.disabled = enable.disabled = disable.disabled = true;
    message.textContent = "";
    try {
      const timeout = AbortSignal.timeout(12000);
      const response = await dashboardFetch(endpoint, enabled == null ? {signal:AbortSignal.any([signal,timeout])}
        : {method:"POST", signal:timeout, headers:{"Content-Type":"application/json"}, body:JSON.stringify({enabled})});
      const data = await response.json();
      if (signal.aborted) return;
      if (!response.ok) throw new Error(data.error || "暂时无法核对后台启动。");
      render(data);
      if (enabled === true) message.textContent = "已登记当前工作台。";
      if (enabled === false) message.textContent = "已关闭登录后启动。";
    } catch (error) {
      if (!signal.aborted) {
        state.textContent = "启动设置待核对";
        message.textContent = error.message;
        enable.hidden = disable.hidden = true;
      }
    } finally {
      busy = false;
      refresh.disabled = enable.disabled = disable.disabled = false;
    }
  }
  enable.addEventListener("click", () => void update(true), {signal});
  disable.addEventListener("click", () => void update(false), {signal});
  refresh.addEventListener("click", () => { void menu(); void update(); }, {signal});
  void update();
}
