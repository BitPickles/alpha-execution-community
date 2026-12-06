const prefix = "/api/dashboard/v1/";
const listeners = new Set();
let access = {mode:null, authenticated:false, role:null, loginAvailable:false, unavailable:false};
let csrf = null;
let sessionRequest = null;
let sessionVersion = 0;
let channel = null;
let workspaceOwner = null;

export const dashboardAccess = () => access;

export function bindWorkspaceOwner(token) {
  const nativeWorkspace = document.documentElement.matches("[data-m4-runtime][data-local-workspace]");
  workspaceOwner = nativeWorkspace && typeof token === "string" && /^[a-f0-9]{64}$/.test(token) ? token : null;
}

export function onDashboardAccessChange(listener) {
  listeners.add(listener);
}

function publish(next, csrfToken) {
  csrf = csrfToken;
  sessionVersion++;
  if (Object.keys(next).every(key => access[key] === next[key])) return;
  const previous = access;
  access = next;
  for (const listener of listeners) listener(access, previous);
}

function applySession(data) {
  const authenticated = data.authenticated === true;
  if (!["local","remote"].includes(data.mode) || (authenticated
    && (!["owner","mobile"].includes(data.role) || typeof data.csrf !== "string" || !data.csrf))) {
    throw new Error("Dashboard 会话响应无效。");
  }
  publish({mode:data.mode, authenticated, role:authenticated ? data.role : null,
    agentAccess:authenticated && data.agent_access === true, workspaceStartup:authenticated && data.workspace_startup === true,
    loginAvailable:data.login_available === true, unavailable:data.mode === "local" && !authenticated},
    authenticated ? data.csrf : null);
}

function send(path, {headers, ...options} = {}) {
  if (!path.startsWith("/api/") || path.includes("\\")) throw new Error("Dashboard 请求地址无效。");
  const requestHeaders = new Headers(headers);
  requestHeaders.delete("X-Alpha-Workspace-Owner");
  const pathname = new URL(path, location.origin).pathname;
  if (workspaceOwner && /^\/api\/(?:dashboard|operations|account-center|trade-terminal|monitoring)\/v1\//.test(pathname)) {
    requestHeaders.set("X-Alpha-Workspace-Owner",workspaceOwner);
  }
  requestHeaders.set("X-Dashboard-Request","browser");
  return fetch(path, {...options, headers:requestHeaders, credentials:"same-origin",
    mode:"same-origin", cache:"no-store", redirect:"error"});
}

const authOptions = (payload, signal = AbortSignal.timeout(6500)) => ({
  method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload), signal,
});

export function refreshDashboardAccess() {
  if (sessionRequest) return sessionRequest;
  const version = sessionVersion;
  sessionRequest = send(prefix + "session", {signal:AbortSignal.timeout(6500)}).then(async response => {
    if (!response.ok) throw new Error("Dashboard 会话暂不可用。");
    const data = await response.json();
    if (version === sessionVersion) applySession(data);
  }).catch(() => {
    if (version === sessionVersion) publish({mode:access.mode, authenticated:false, role:null,
      loginAvailable:false, unavailable:true}, null);
  }).finally(() => { sessionRequest = null; });
  return sessionRequest;
}

export function syncDashboardTabs() {
  if (typeof BroadcastChannel !== "function") return;
  try { channel = new BroadcastChannel("alpha-dashboard-access-v1"); }
  catch { return; }
  channel.addEventListener("message", event => {
    if (event.data === "updated") void refreshDashboardAccess();
  });
}

export async function loginDashboard(password) {
  const response = await send(prefix + "login", authOptions({password})).catch(() => null);
  if (response?.status === 401) throw new Error("密码错误，请重试。");
  if (response?.status === 429) throw new Error("尝试次数过多，请稍后再试。");
  if (!response?.ok) throw new Error("登录暂不可用，请稍后重试。");
  const data = await response.json().catch(() => ({}));
  if (!data.authenticated) throw new Error("登录暂不可用，请稍后重试。");
  applySession(data);
  channel?.postMessage("updated");
}

export async function logoutDashboard() {
  await refreshDashboardAccess();
  if (!access.authenticated || access.mode !== "remote") return;
  const options = authOptions({});
  options.headers["X-Dashboard-CSRF"] = csrf;
  const response = await send(prefix + "logout", options).catch(() => null);
  if (response?.status === 401) {
    await refreshDashboardAccess();
    return;
  }
  if (!response?.ok) throw new Error("退出暂未完成，请重试。");
  publish({...access, authenticated:false, role:null}, null);
  channel?.postMessage("updated");
}

export async function dashboardFetch(path, options = {}) {
  const mutable = !["GET","HEAD"].includes((options.method ?? "GET").toUpperCase());
  const headers = new Headers(options.headers);
  if (mutable) {
    // The shared cookie may have been renewed in another tab.
    await refreshDashboardAccess();
    options.signal?.throwIfAborted();
    if (!access.authenticated || !csrf) throw new Error("Dashboard 会话暂不可用，请重试。");
    headers.set("X-Dashboard-CSRF",csrf);
  }
  const version = sessionVersion;
  const response = await send(path, {...options, headers});
  if (response.status !== 401 || !access.authenticated) return response;
  options.signal?.throwIfAborted();
  if (version === sessionVersion) await refreshDashboardAccess();
  options.signal?.throwIfAborted();
  if (!mutable && access.authenticated) return send(path, {...options, headers});
  return response;
}

export async function confirmDashboardAction(path, signal) {
  const deadline = AbortSignal.any([signal,AbortSignal.timeout(6500)]);
  const response = await dashboardFetch(prefix + "confirm", authOptions({path}, deadline));
  if (!response.ok) throw new Error("无法确认本次操作，请重试。");
  const {confirmation} = await response.json().catch(() => ({}));
  if (typeof confirmation !== "string" || !confirmation) throw new Error("无法确认本次操作，请重试。");
  return confirmation;
}
