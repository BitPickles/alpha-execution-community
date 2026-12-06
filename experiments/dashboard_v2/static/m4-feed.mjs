import { M4_ACCOUNT_MAX_AGE_MS, M4_HEARTBEAT_MAX_AGE_MS, M4_RUNTIME_POLL_MS, M4_STATUS_MAX_AGE_MS } from "./m4-source.mjs";

const ledgerPollMs = 5000;
const requestTimeoutMs = 3000;

async function read(path, access, controller) {
  const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(requestTimeoutMs)]);
  const response = await fetch(path, { cache: "no-store", signal, headers: { Authorization: `Bearer ${access}` } });
  if (response.status === 401) throw new Error("工作台会话已失效，请重新打开工作台");
  if (!response.ok) throw new Error("交易后台暂不可达");
  return response.json();
}

export function watchM4Runtime(access, onUpdate) {
  let runtime = null, ledger = null, catalogue = null, revision = null, lastHeartbeat = null;
  let runtimeRequest, ledgerRequest, runtimeTimer, ledgerTimer, expiryTimer;
  let error = null;
  let checking = false;

  function publish() {
    clearTimeout(expiryTimer);
    const now = Date.now();
    const deadlines = checking ? [] : [lastHeartbeat + M4_HEARTBEAT_MAX_AGE_MS + 1];
    if (runtime) deadlines.push(runtime.lastSampleAtMs + M4_STATUS_MAX_AGE_MS + 1,
      runtime.accountObservedAtMs + M4_ACCOUNT_MAX_AGE_MS + 1);
    const future = deadlines.filter(at => Number.isFinite(at) && at > now);
    if (future.length) expiryTimer = setTimeout(publish, Math.min(...future) - now);
    onUpdate({ ...runtime, strategyCatalogue: catalogue,
      dashboardLedger: ledger?.sourceRevision === revision ? ledger : null }, now, error, checking);
  }

  const available = () => Boolean(access && !document.hidden && navigator.onLine);

  async function refresh() {
    clearTimeout(runtimeTimer);
    if (!available() || runtimeRequest) return;
    const controller = new AbortController();
    runtimeRequest = controller;
    try {
      const incoming = await read("/api/runtime", access, controller);
      if (runtimeRequest !== controller) return;
      const at = incoming?.lastSampleAtMs;
      // A launch receipt may arrive before the restarted process reports a heartbeat.
      if (!Number.isSafeInteger(at) && !incoming?.launchControl) throw new Error("后台快照无法核对");
      if (Number.isSafeInteger(at) && (at < lastHeartbeat || at > Date.now() + 2000))
        throw new Error("后台快照时间无法核对");
      if (Number.isSafeInteger(at)) {
        lastHeartbeat = at;
        revision = incoming.sourceRevision;
        catalogue = incoming.strategyCatalogue ?? null;
      }
      runtime = incoming;
      error = null;
    } catch (failure) {
      if (runtimeRequest !== controller) return;
      runtime = null;
      error = failure.name === "TimeoutError" ? "读取交易后台超时" : failure.message;
    }
    if (runtimeRequest === controller) {
      checking = false;
      runtimeRequest = null;
      runtimeTimer = setTimeout(refresh, M4_RUNTIME_POLL_MS);
      publish();
    }
  }

  async function refreshLedger() {
    if (!available() || ledgerRequest) return;
    const controller = new AbortController();
    ledgerRequest = controller;
    try {
      const result = await read("/api/ledger", access, controller);
      if (ledgerRequest !== controller) return;
      if (result?.production || !ledger || result?.sourceRevision !== ledger.sourceRevision ||
          result?.ledgerScope !== ledger.ledgerScope) ledger = result;
    } catch { /* The last native ledger is historical evidence. It cannot confirm that the channel is open. */ }
    if (ledgerRequest === controller) {
      ledgerRequest = null;
      ledgerTimer = setTimeout(refreshLedger, ledgerPollMs);
      publish();
    }
  }

  function reset(message, waiting = true) {
    clearTimeout(runtimeTimer);
    clearTimeout(ledgerTimer);
    runtimeRequest?.abort();
    ledgerRequest?.abort();
    runtimeRequest = ledgerRequest = null;
    runtime = null;
    error = message;
    checking = waiting;
    publish();
  }

  function reconnect() {
    reset(!navigator.onLine ? "浏览器连接已断开" : "正在重新读取后台状态", navigator.onLine);
    void refresh();
    void refreshLedger();
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) reset("返回页面后自动复查后台状态");
    else reconnect();
  });
  window.addEventListener("offline", () => reset("浏览器连接已断开", false));
  window.addEventListener("online", reconnect);
  window.addEventListener("pagehide", () => reset("正在等待后台确认"));
  window.addEventListener("pageshow", event => { if (event.persisted) reconnect(); });
  if (access) reconnect();
  else reset("请从本机工作台的所有者入口打开");
  return { refresh, publish };
}
