import {dashboardAccess, dashboardFetch} from "./dashboard-auth.mjs";
import {confirmChange, heading, link} from "./ui.mjs";

const endpoint = "/api/operations/v1/connections";
const scopes = {
  "operations.read": "查看交易与恢复进度", "strategies.read": "读取策略",
  "accounts.read": "查看已保存的账户余额与持仓",
  "markets.read": "查看监控与最近触发",
  "incidents.read": "查看风险事件与通知诊断",
  "strategies.create": "创建策略与实例", "simulation.run": "操作本机模拟",
  "live-strategies.read": "查看实盘策略、额度和脱敏账户引用", "live-strategies.draft": "创建和编辑实盘策略草稿",
};
let current = null;
const scopeLabel = (scope, localExecution) => {
  if (localExecution && scope === "operations.read") return "查看本机实盘与模拟的交易和恢复进度";
  if (localExecution && scope === "live-strategies.read") return "查看实盘策略与当前执行阶段";
  return scopes[scope] ?? scope;
};

export function detach() {
  if (!current) return;
  current.abort();
  current = null;
}

function renderConnections(container, rows) {
  if (!rows.length) {
    if (!container.querySelector(".agent-empty")) container.innerHTML = '<p class="agent-empty">还没有已授权的 Agent。</p>';
    return;
  }
  let list = container.querySelector("ul");
  if (!list) {
    list = document.createElement("ul");
    list.className = "agent-list";
    container.replaceChildren(list);
  }
  const existing = new Map([...list.children].map(item => [item.querySelector("[data-revoke]").dataset.revoke, item]));
  const wanted = new Set(rows.map(row => row.id));
  for (const [id, item] of existing) if (!wanted.has(id)) item.remove();
  rows.forEach((row, index) => {
    let item = existing.get(row.id);
    if (!item) {
      item = document.createElement("li");
      item.innerHTML = '<div><strong></strong><small></small><small></small></div>' +
        '<div class="actions"><button type="button" data-allow-execution hidden>允许查看实盘进度</button><button type="button" data-revoke>撤销</button></div>';
      item.querySelector("[data-revoke]").dataset.revoke = row.id;
    }
    const info = item.firstElementChild, [name, grants] = info.children, accessed = info.lastElementChild;
    const labels = row.scopes.flatMap(scope => scope === "accounts.read"
      ? [row.readsAccountAssets !== false && scopes[scope], row.readsAccountVerification && "查看已保存的凭据核验"].filter(Boolean)
      : scopeLabel(scope,row.readsLocalExecution)).join(" · ");
    const when = row.lastUsedAt ? "最近访问 " + new Date(row.lastUsedAt).toLocaleString("zh-CN",{hour12:false}) : "等待首次连接";
    if (name.textContent !== row.name) name.textContent = row.name;
    if (grants.textContent !== labels) grants.textContent = labels;
    if (accessed.textContent !== when) accessed.textContent = when;
    const allow = item.querySelector("[data-allow-execution]");
    allow.hidden = !row.localExecutionTarget;
    allow.dataset.allowExecution = row.id;
    const notice = info.querySelector("[data-installation-notice]");
    if (row.readsLocalExecution === false && !notice) {
      const warning = document.createElement("small");
      warning.dataset.installationNotice = "";
      warning.textContent = "此连接尚未获准读取当前实盘进度。";
      info.insertBefore(warning,accessed);
    } else if (row.readsLocalExecution !== false && notice) notice.remove();
    if (list.children[index] !== item) list.insertBefore(item,list.children[index] ?? null);
  });
}

export function mount(root, nativeWorkspace = false) {
  if (current && root.querySelector("[data-agent-access]")) return;
  detach();
  const controller = new AbortController();
  current = controller;
  const signal = controller.signal;
  const back = link("返回系统", "#system", "text-link");
  if (dashboardAccess().mode !== "local" || dashboardAccess().role !== "owner") {
    root.innerHTML = `<section data-agent-access>${back}${heading("Agent 接入", "请在本机所有者工作台管理连接。")}</section>`;
    return;
  }
  root.setAttribute("aria-busy", "false");
  root.innerHTML = `<section class="agent-access" data-agent-access>${back}
    ${heading("Agent 接入", "为本机 MCP 客户端选择可在当前工作区读取的数据和执行的操作。")}
    <p data-agent-message role="status" aria-live="polite"></p>
    <div data-agent-list aria-label="已授权的连接">正在读取连接…</div>
    <button type="button" data-agent-retry hidden>重新读取</button>
    <details class="agent-create"><summary>添加 Agent 连接</summary>
      <form data-agent-form><label>连接名称<input name="name" maxlength="60" required autocomplete="off" placeholder="例如，策略助手"></label>
      <fieldset><legend>允许的操作</legend>${Object.keys(scopes).map(scope =>
        `<label><input type="checkbox" name="scope" value="${scope}"${["operations.read","strategies.read"].includes(scope) ? " checked" : ""}>${scopeLabel(scope,nativeWorkspace)}</label>` +
        (scope === "accounts.read" ? '<label><input type="checkbox" name="accountVerification">查看已保存的凭据核验</label>' : "")).join("")}</fieldset>
      <button class="button-primary" type="submit" disabled>生成连接配置</button></form>
    </details>
    <section class="agent-config" data-agent-config hidden><h2>连接到 MCP 客户端</h2>
      <p>将配置添加到本机客户端。配置包含这次连接的凭证，仅在当前页面提供。</p>
      <label>客户端格式 <select data-agent-format><option value="json">通用 JSON</option>
        <option value="toml">Codex TOML</option></select></label>
      <button type="button" data-agent-copy>复制连接配置</button>
      <details><summary>查看配置</summary><textarea data-agent-json aria-label="MCP 客户端配置" readonly spellcheck="false"></textarea></details>
      <button type="button" data-agent-finish>完成</button>
    </section></section>`;
  const page = root.querySelector("[data-agent-access]");
  const form = page.querySelector("form");
  const submit = form.querySelector("[type=submit]");
  const message = page.querySelector("[data-agent-message]");
  const retry = page.querySelector("[data-agent-retry]");
  const list = page.querySelector("[data-agent-list]");
  const config = page.querySelector("[data-agent-config]");
  const json = config.querySelector("textarea");
  const format = config.querySelector("[data-agent-format]");
  let client, rows = [], attempt, issued, settings, busy = false, serial = 0;

  async function api(path = "", body) {
    const response = await dashboardFetch(endpoint + path, {signal: AbortSignal.any([signal, AbortSignal.timeout(12000)]),
      ...(body && {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})});
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error || "连接管理暂不可用。"), {status:response.status});
    return data;
  }
  async function read({initial = false} = {}) {
    const sequence = ++serial;
    try {
      const result = await api();
      if (signal.aborted || sequence !== serial) return;
      client = result.client;
      rows = result.connections;
      if (issued && !rows.some(row => row.id === issued)) {
        clearConfig();
        message.textContent = "这份连接配置已撤销。如需再次连接，请添加新连接。";
      }
      renderConnections(list, rows);
      submit.disabled = busy || !client.ready;
      if (initial) page.querySelector(".agent-create").open = !rows.length;
      if (!client.ready) message.textContent = "MCP 组件尚未安装。请用本机 Dashboard 安装程序补齐依赖。";
      else if (!retry.hidden) message.textContent = "";
      retry.hidden = true;
    } catch (error) {
      if (signal.aborted || sequence !== serial) return;
      message.textContent = error.message;
      if (!client) list.textContent = "";
      retry.hidden = false;
    }
  }
  function clearConfig() {
    config.hidden = true;
    json.value = "";
    settings = undefined;
    config.querySelector("details").open = false;
    issued = null;
  }
  function renderConfig() {
    if (!settings) return;
    json.value = format.value === "toml"
      ? ["[mcp_servers.alpha-execution]", "command = " + JSON.stringify(settings.command),
        "args = " + JSON.stringify(settings.args), "", "[mcp_servers.alpha-execution.env]",
        "ALPHA_OPERATIONS_TOKEN = " + JSON.stringify(settings.env.ALPHA_OPERATIONS_TOKEN)].join("\n")
      : JSON.stringify({mcpServers: {"alpha-execution": settings}}, null, 2);
  }
  format.addEventListener("change", renderConfig, {signal});
  form.addEventListener("change", () => {
    const selected = [...form.querySelectorAll("[name=scope]:checked")].map(input => input.value);
    if (selected.includes("live-strategies.draft")) form.querySelector('[value="live-strategies.read"]').checked = true;
    if (selected.some(scope => ["strategies.create", "simulation.run"].includes(scope))) {
      form.querySelector('[value="strategies.read"]').checked = true;
    }
  }, {signal});
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (busy || !client?.ready) return;
    const data = new FormData(form);
    const name = String(data.get("name")).trim(), wanted = data.getAll("scope");
    const verification = data.has("accountVerification"), assets = wanted.includes("accounts.read");
    if (verification && !assets) wanted.push("accounts.read");
    if (!name || !wanted.length) { message.textContent = "请填写连接名称，并选择至少一项操作。"; return; }
    const signature = JSON.stringify([name, wanted, assets, verification]);
    if (attempt?.signature !== signature) {
      const bytes = crypto.getRandomValues(new Uint8Array(32));
      attempt = {signature, token: "alpha_ops_" + Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("")};
    }
    busy = true;
    submit.disabled = true;
    try {
      const result = await api("", {name, scopes: wanted, token: attempt.token,
        ...(wanted.includes("accounts.read") && {includeAccountAssets:assets, includeAccountVerification:verification})});
      if (signal.aborted) return;
      issued = result.connection.id;
      settings = {command: client.command, args: client.args, env: {ALPHA_OPERATIONS_TOKEN: attempt.token}};
      renderConfig();
      attempt = null;
      form.reset();
      page.querySelector(".agent-create").open = false;
      config.hidden = false;
      config.querySelector("details").open = false;
      message.textContent = "已生成「" + name + "」的连接配置。";
      config.querySelector("[data-agent-copy]").focus();
      await read();
    } catch (error) {
      if (!signal.aborted) {
        message.textContent = error.message;
        if (error.status === 409) retry.hidden = false;
      }
    } finally {
      busy = false;
      submit.disabled = !client?.ready;
    }
  }, {signal});
  list.addEventListener("click", async event => {
    const button = event.target.closest("[data-revoke],[data-allow-execution]");
    const allow = button?.hasAttribute("data-allow-execution");
    const row = rows.find(item => item.id === (allow ? button.dataset.allowExecution : button?.dataset.revoke));
    if (!row || busy) return;
    const agreed = await confirmChange(allow ? {title: "允许「" + row.name + "」查看本机实盘进度？",
      description: "这个 Agent 将通过原连接读取已授权范围内的实盘策略状态和执行进度。", button: "允许读取"} : {title: "撤销「" + row.name + "」的连接？",
      description: "撤销后，该 Agent 的下一次工作台请求将被拒绝。", button: "撤销连接"}, signal);
    if (!agreed || signal.aborted) return;
    busy = true;
    try {
      if (allow) {
        await api("/" + row.id + "/local-execution", {installation:row.localExecutionTarget});
        message.textContent = "「" + row.name + "」已可通过原连接查看实盘进度。";
      } else {
        await api("/" + row.id + "/revoke", {});
        if (issued === row.id) clearConfig();
        message.textContent = "已撤销「" + row.name + "」的连接。";
      }
      await read();
    } catch (error) {
      if (!signal.aborted) message.textContent = error.message;
    } finally {
      busy = false;
      submit.disabled = !client?.ready;
    }
  }, {signal});
  config.querySelector("[data-agent-copy]").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(json.value);
      message.textContent = "配置已复制。";
    } catch {
      config.querySelector("details").open = true;
      json.focus();
      json.select();
      message.textContent = "已选中配置，可以手动复制。";
    }
  }, {signal});
  config.querySelector("[data-agent-finish]").addEventListener("click", () => {
    clearConfig();
    page.querySelector(".agent-create summary").focus();
  }, {signal});
  retry.addEventListener("click", () => read({initial: !client}), {signal});
  const timer = setInterval(() => {
    if (!document.hidden && !busy && !page.querySelector(".agent-create").open) void read();
  }, 8000);
  signal.addEventListener("abort", () => { clearInterval(timer); clearConfig(); attempt = null; }, {once:true});
  void read({initial: true});
}
