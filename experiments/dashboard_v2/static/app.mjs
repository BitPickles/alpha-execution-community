import { badge, esc, heading, link } from "./ui.mjs";
import {dashboardVersion,pageVersionLabel} from "./dashboard-version.mjs";
import { ackKey, normalizeSnapshot, routeFor, scenarios } from "./model.mjs";
import * as overview from "./overview.mjs";
import * as strategies from "./strategies.mjs";
import * as strategyWorkspace from "./strategy-workspace.mjs";
import * as liveStrategies from "./live-strategies.mjs";
import * as agentConnections from "./agent-connections.mjs";
import * as windowsStartup from "./windows-startup.mjs";
import * as capital from "./capital.mjs";
import * as execution from "./execution.mjs";
import * as incidents from "./incidents.mjs";
import * as system from "./system.mjs";
import { captureMotion, renderWithStableReturns } from "./monitor.mjs";
import { demoFrames } from "./monitor-data.mjs";
import { demoStream } from "./demo-stream.mjs";
import { bindTradeGlow, createFillPreview } from "./fill-timeline.mjs";
import { celebrateDailyProfit } from "./daily-celebration.mjs";
import { icon as visualIcon } from "./visuals.mjs";
import { m4Access, m4ExecutionBadge, m4Snapshot, readOrderAlerts, storeOrderAlerts } from "./m4-source.mjs";
import {strategyChannelBadge} from "./order-channel.mjs";
import { watchM4Runtime } from "./m4-feed.mjs";
import { bindM4Launch } from "./m4-launch.mjs";
import { bindWorkspaceOwner, dashboardAccess, dashboardFetch, loginDashboard, logoutDashboard, onDashboardAccessChange,
  refreshDashboardAccess, syncDashboardTabs } from "./dashboard-auth.mjs";
import * as market from "./market-monitor.mjs";
import * as accounts from "./account-center.mjs";
import * as terminal from "./trade-terminal.mjs";
import {readOperationalState, riskBanner, riskCenter, riskCoverageIncomplete} from "./local-operations.mjs";
import {watchActivities} from "./strategy-activity.mjs";
import * as liveBoard from "./live-board.mjs";

const modules = [overview, strategies, capital, execution, incidents, system];
const views = new Map();
for (const module of modules) {
  for (const [name, view] of Object.entries(module.views)) {
    if (views.has(name)) throw new Error("模块路由重复：" + name);
    views.set(name, view);
  }
}

const menu = [
  ["overview", "总览", "M3 10h4V4H3zM11 14h4V4h-4zM3 14h4v-1H3z"],
  ["strategies", "我的策略", "m9 2 7 4-7 4-7-4zm7 8-7 4-7-4m14 4-7 4-7-4"],
  ["funds", "资金与风险", "M9 2 3 5v4c0 3 3 5 6 7 3-2 6-4 6-7V5zm-3 7 2 2 4-4"],
  ["records", "交易记录", "M5 2h6l3 3v11H5zm2 6h5m-5 3h5"],
  ["perpetuals", "市场监控", "M2 13 7 8l3 2 5-6m-4 0h4v4"],
  ["trade-terminal", "交易终端", "M3 5h12M3 13h12m-9-3-3 3 3 3m6-14 3 3-3 3"],
  ["account-center", "资产查询", "M3 5V4h10v2M3 5v8h12V6H4a1 1 0 0 1-1-1zm12 3h-4v3h4"],
  ["account-management", "账户管理", "M3 4h12v10H3zm3 3h2m-2 4h2m2-4h3m-3 4h3"],
  ["system", "系统", "M9 2v3m0 8v3M2 9h3m8 0h3M4 4l2 2m6 6 2 2m0-10-2 2m-6 6-2 2m5-6a1 1 0 1 0 0 2 1 1 0 0 0 0-2"],
];

const localSettings = new Set(["agent-access", "workspace-startup"]);
const section = ({name, tab}) => {
  const marketSection = market.section(name);
  if (marketSection) return marketSection;
  if (terminal.isPage(name)) return "trade-terminal";
  if (name === "account-detail") return tab === "overview" ? "account-center" : "account-management";
  if (localSettings.has(name)) return "system";
  if (["library", "import", "create", "strategy", "live-strategies"].includes(name)) return "strategies";
  if (["group", "intent", "order"].includes(name)) return "records";
  if (["incident", "incidents"].includes(name)) return "system";
  return name;
};
const groups = [
  ["overview", "总览", "M3 10h4V4H3zM11 14h4V4h-4zM3 14h4v-1H3z"],
  ["opportunities", "市场", "M2 13 7 8l3 2 5-6m-4 0h4v4"],
  ["live-strategies", "策略", "m9 2 7 4-7 4-7-4zm7 8-7 4-7-4m14 4-7 4-7-4"],
  ["account-center", "持仓", "M3 5V4h10v2M3 5v8h12V6H4a1 1 0 0 1-1-1zm12 3h-4v3h4"],
  ["account-management", "设置", "M3 5h12M3 13h12M6 3v4m6 4v4"],
];
const subgroups = {
  "account-management": [["account-management", "交易所 API"], ["risk-center", "风险与通知"], ["system", "工作台设置"]],
};

function workbenchRoute(route) {
  const {name, id, tab} = route;
  if (name === "system" || localSettings.has(name)) return ["account-management", "system"];
  if (["monitor-events","monitor-event","monitor-report","monitor-overview","incidents","incident","risk-center"].includes(name))
    return ["account-management", "risk-center"];
  if (name === "account-management" || name === "account-detail" && tab !== "overview")
    return ["account-management", "account-management"];
  if (accounts.isPage(name) || name === "funds" || terminal.isPage(name)) return ["account-center", name];
  if (market.section(name) === "perpetuals") return ["opportunities", name];
  if (section(route) === "strategies" || name === "trades" && id?.startsWith("ls-")) return ["live-strategies", name];
  return ["overview", name];
}

const icon = path => `<svg viewBox="0 0 18 18" aria-hidden="true" width="18" height="18"><path d="${path}"></path></svg>`;
const main = document.getElementById("main");
const versionBadge = document.querySelector("[data-page-version]");
const loadedVersion = pageVersionLabel(document.querySelector('meta[name="alpha-dashboard-ui-revision"]')?.content);
versionBadge.textContent = "v" + dashboardVersion;
versionBadge.title = "当前页面 " + loadedVersion;
versionBadge.closest("a").setAttribute("aria-label","Alpha Quant 工作台总览，当前页面 " + loadedVersion);
const drawer = document.getElementById("strategy-drawer");
const warning = document.getElementById("critical-warning");
warning.querySelector(".warning-emblem").innerHTML = visualIcon("alert");
const nav = document.getElementById("primary-nav");
const header = document.getElementById("global-status");
const localRisk = document.getElementById("local-risk-status");
const riskAnnouncement = document.getElementById("workbench-risk-announcement");
const subnav = document.getElementById("workbench-subnav");
const workbenchMarkup = new WeakMap();
const fullscreen = document.querySelector("[data-home-fullscreen]");
const search = new URLSearchParams(location.search);
const production = document.documentElement.hasAttribute("data-m4-runtime");
const nativeWorkspace = production && document.documentElement.hasAttribute("data-local-workspace");
const demoHost = document.documentElement.hasAttribute("data-local-demo");
const workspaceHost = !demoHost && (!production || nativeWorkspace);
const isolatedDemo = document.documentElement.hasAttribute("data-isolated-demo");
if (nativeWorkspace) document.title = "Alpha Execution · 本机工作台";
else if (production) document.title = `Alpha Execution · 本机${isolatedDemo ? "模拟" : "实盘"}工作台`;
const access = production ? m4Access() : null;
if (nativeWorkspace) bindWorkspaceOwner(access);

function selectedHash() {
  const hash = location.hash || "#overview";
  const {name, id} = routeFor(hash);
  if ((nativeWorkspace || dashboardAccess().mode === "local") && document.body.hasAttribute("data-local-workbench") && search.get("layout") !== "legacy"
      && !search.has("scenario") && !search.has("demo") && !search.has("mode")) {
    const next = name === "overview" && id === "live" ? "#overview"
      : name === "strategies" && !id ? "#live-strategies"
      : name === "funds" && !id ? "#account-center" : null;
    if (next) {
      history.replaceState(history.state, "", next);
      return next;
    }
  }
  if (nativeWorkspace && name === "legacy-overview") {
    location.replace("/demo#legacy-overview");
    return "#overview";
  }
  if (name === "windows-startup") {
    history.replaceState(history.state, "", "#workspace-startup");
    return "#workspace-startup";
  }
  if (name !== "observation-devices" && name !== "runtime-source") return hash;
  const local = name === "observation-devices" || !id ? "#system"
    : id === "strategy" ? "#strategies" : id === "overview" ? "#overview" : "#records";
  history.replaceState(history.state, "", local);
  return local;
}
const firstHash = selectedHash();
const m4Monitoring = Boolean(access && document.documentElement.hasAttribute("data-m4-monitoring"));
let productionFeed;
let nativeStrategyId = null;
const liveControl = bindM4Launch(header, access, () => productionFeed?.publish());
const state = {
  mode: production ? "PRODUCTION" : search.get("mode") === "replay" ? "REPLAY" : "FIXTURE",
  scenario: production ? null : search.get("scenario") || null,
  explicitScenario: !production && search.has("scenario"),
  snapshot: null, loading: true, error: null, route: routeFor(firstHash),
  fundingWarnings: [],
  orderAlerts: access ? readOrderAlerts() : {},
  demo: !production && search.get("demo") === "motion" && search.get("scenario") === "normal" && search.get("mode") !== "replay"
    ? { frame: "start", marketFrame: "start", playing: false } : null,
  stream: !production && search.get("demo") === "stream" && search.get("scenario") === "normal" && search.get("mode") !== "replay"
    ? { frame: "start", status: "connecting" } : null,
  fillPreview: !production && search.get("demo") === "fills" && search.get("scenario") === "normal" && search.get("mode") !== "replay"
    ? createFillPreview() : null,
};
const scrollPositions = new Map();
const ackStorageKey = "alpha-dashboard-v2-acknowledgments-v1";
const warningHistory = new Map();
let ackLog = loadAcknowledgments();
let currentHash = firstHash;
let origin = "#strategies";
let opener = null;
let request = null;
let terminalInfo = null;
let toastTimer = 0;
let renderedPage;
let renderedDrawer;
let accessBusy = false;
let ops = {loading: true};
let opsRequest = null;
let channelReadTimer, channelExpiryTimer;
let pointerInWorkbench = false;
let operationalRedrawPending = false;
let researchModel = null, researchRequest = null;

function workbenchEnabled() {
  return workspaceHost && document.body.hasAttribute("data-local-workbench")
    && (production || search.get("layout") !== "legacy") && dashboardAccess().mode === "local";
}

const explicitDemo = () => state.mode === "REPLAY" || state.demo || state.stream || state.fillPreview
  || (state.explicitScenario && state.scenario && state.scenario !== "normal") || state.route.name === "legacy-overview";

const localSystem = () => workbenchEnabled() && state.route.name === "system" && !state.route.id && !explicitDemo();
const operationalPage = () => workbenchEnabled() && state.route.name === "risk-center";
const boardInbox = () => operationalPage() && state.route.id === "messages" && !explicitDemo();
const localHome = () => workbenchEnabled() && state.route.name === "overview" && !state.route.id && !explicitDemo();
const tradesPage = () => workbenchEnabled() && state.route.name === "trades" && !explicitDemo();
const workspaceFunds = () => workbenchEnabled() && state.route.name === "funds" && !state.route.id && !explicitDemo();
const hasNativeExecution = () => nativeWorkspace ? Boolean(ops.operations?.sources?.m4)
  : production && Boolean(state.snapshot?.production?.revision);

const inStrategyWorkspace = () => workspaceHost && dashboardAccess().mode === "local" && dashboardAccess().authenticated
  && !state.explicitScenario && !explicitDemo();
const workspaceRoute = () => inStrategyWorkspace() && strategyWorkspace.handles(state.route);
const researchRoute = () => inStrategyWorkspace() && (
  state.route.name === "strategies" && state.route.id === "research"
  || state.route.name === "strategy" && state.route.id?.startsWith("catalogue:"));

function nativePageTitle({name,id}) {
  const titles = {records:"实盘交易记录",group:"实盘执行组",order:"实盘订单",intent:"实盘执行意图",
    incidents:"实盘异常",incident:"实盘异常"};
  if (titles[name]) return titles[name];
  if (name === "strategy" && id === "m4-openai-spot") return "实盘策略";
  return ({"overview/live":"实盘运行","strategies/runtime":"实盘运行","system/runtime":"实盘服务","funds/live":"实盘策略资金"})[`${name}/${id}`];
}

async function readResearch() {
  if (researchRequest || researchModel) return;
  const controller = new AbortController();
  researchRequest = controller;
  let rows = null;
  try {
    const response = await dashboardFetch("/api/operations/v1/research-catalogue", {
      signal:AbortSignal.any([controller.signal,AbortSignal.timeout(6500)]),
    });
    if (response.ok) {
      const data = await response.json();
      if (Array.isArray(data.strategyCatalogue)) rows = data.strategyCatalogue;
    }
  } catch { /* The catalogue view exposes the unavailable state and a retry. */ }
  if (controller.signal.aborted) return;
  researchRequest = null;
  researchModel = {mode:"RESEARCH", strategyCatalogue:rows, strategies:[], definitions:[], events:[], incidents:[]};
  if (researchRoute()) render();
}

function needsSnapshot() {
  const name = state.route.name;
  if (inStrategyWorkspace() && name === "live-strategies") return false;
  if (researchRoute() || workbenchEnabled() && !production && !explicitDemo() && nativePageTitle(state.route)) return false;
  if (workspaceRoute() || localSystem() || workspaceFunds() || workspaceHost && localSettings.has(name)) return false;
  return production || !workbenchEnabled() || Boolean(explicitDemo()) || (!operationalPage() && !localHome()
    && !terminal.isPage(name) && !market.isPage(name) && !accounts.isPage(name));
}

function renderOperational() {
  const focused = document.activeElement;
  const fold = "details[data-operation-fold], details[data-m4-read-receipt], details[data-m4-group-ledger]";
  const key = el => el?.dataset.operationFold ?? el?.dataset.m4ReadReceipt ?? el?.dataset.m4GroupLedger;
  const open = new Set([...main.querySelectorAll(fold)].filter(el=>el.open).map(key));
  const focusInMain = main.contains(focused);
  const refreshFocused = focusInMain && focused.matches("[data-local-refresh]");
  const focusFold = focusInMain && focused.matches("summary") ? key(focused.parentElement) : null;
  const focusHref = focusInMain ? focused.getAttribute("href") : null;
  main.setAttribute("aria-busy", String(ops.loading));
  setWorkbenchMarkup(main, riskCenter(ops, attentionOffset()));
  for (const detail of main.querySelectorAll(fold)) {
    if (open.has(key(detail))) detail.open = true;
    if (focusFold && key(detail) === focusFold) detail.querySelector("summary")?.focus({preventScroll:true});
  }
  if (refreshFocused) main.querySelector("[data-local-refresh]")?.focus({preventScroll:true});
  else if (focusHref) [...main.querySelectorAll("a")].find(a => a.getAttribute("href") === focusHref)?.focus({preventScroll:true});
}

function attentionOffset() {
  return state.route.name === "risk-center" && /^[0-9]{1,7}$/.test(state.route.id ?? "") ? Number(state.route.id) : 0;
}

function refreshOperational() {
  if (!workbenchEnabled() || !dashboardAccess().authenticated || opsRequest) return;
  const controller = new AbortController();
  opsRequest = controller;
  void readOperationalState(controller.signal, {attentionOffset:attentionOffset()}).then(data => {
    if (opsRequest !== controller) return;
    ops = {...ops, ...data, loading: false};
    opsRequest = null;
    renderOperationalUpdate();
    scheduleChannelRead();
  });
}

function scheduleChannelRead() {
  clearTimeout(channelReadTimer);
  clearTimeout(channelExpiryTimer);
  const rows = ops.operations?.liveStrategySummary?.channels ?? [];
  if ((!rows.length && !ops.statusUnavailable) || !workbenchEnabled() || explicitDemo() || document.hidden) return;
  const now = Date.now();
  const deadlines = rows.map(row=>row.validUntilMs).filter(at=>Number.isSafeInteger(at) && at>now);
  const remaining = deadlines.length ? Math.min(...deadlines)-now : 0;
  channelReadTimer = setTimeout(() => {if (!document.hidden) refreshOperational();},
    remaining ? Math.max(350,Math.min(2000,Math.floor(remaining/2))) : 1500);
  if (remaining) channelExpiryTimer = setTimeout(chrome,remaining+1);
}

function renderOperationalUpdate() {
  operationalRedrawPending = pointerInWorkbench;
  chrome();
  if (operationalRedrawPending) return;
  if (boardInbox() || localHome()) render({background:true});
  else if (operationalPage()) renderOperational();
  else if (nativeWorkspace && nativePageTitle(state.route)) render({background:true});
}

if (workspaceHost) {
  document.addEventListener("pointerdown",event => {
    pointerInWorkbench = event.button === 0 && Boolean(event.target.closest?.("a,button,summary"));
  });
  const releasePointer = () => setTimeout(() => {
    pointerInWorkbench = false;
    if (operationalRedrawPending && dashboardAccess().authenticated) renderOperationalUpdate();
  },0);
  window.addEventListener("pointerup",releasePointer);
  window.addEventListener("pointercancel",releasePointer);
  window.addEventListener("blur",releasePointer);
}

function setWorkbenchMarkup(element, markup) {
  if (element && workbenchMarkup.get(element) !== markup) {
    element.innerHTML = markup;
    workbenchMarkup.set(element, markup);
  }
}

function markCurrentLink(container, route) {
  for (const anchor of container?.querySelectorAll(":scope > a") ?? []) {
    if (route && anchor.hash === "#" + route) {
      if (anchor.getAttribute("aria-current") !== "page") anchor.setAttribute("aria-current", "page");
    } else {
      anchor.removeAttribute("aria-current");
    }
  }
}

function loadAcknowledgments() {
  try {
    const rows = JSON.parse(localStorage.getItem(ackStorageKey) || "[]");
    if (Array.isArray(rows)) return rows.filter(row => row && typeof row.key === "string" && typeof row.at === "string").slice(-500);
  } catch { /* local audit storage can be unavailable in a restricted browser */ }
  return [];
}

function toast(message) {
  const node = document.getElementById("toast");
  node.textContent = message;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 4200);
}

function acknowledgment(id) {
  const event = state.snapshot?.incidents.find(row => row.id === id);
  return event ? ackLog.find(row => row.key === ackKey(state.mode, event)) ?? null : null;
}

function acknowledge(id) {
  const event = state.snapshot?.incidents.find(row => row.id === id);
  if (!event || event.status !== "OPEN" || acknowledgment(id)) return false;
  const next = [...ackLog, { key: ackKey(state.mode, event), id: event.id, version: event.version,
    scenario: state.snapshot.scenario, source: state.snapshot.source, mode: state.mode,
    at: new Date().toISOString(), action: "ACKNOWLEDGED" }].slice(-500);
  let persisted = true;
  try { localStorage.setItem(ackStorageKey, JSON.stringify(next)); } catch { persisted = false; }
  ackLog = next;
  render();
  toast(persisted ? "已记录本机已阅。风险状态保持原样。" : "仅当前会话记录已阅。风险状态保持原样。");
  return true;
}

function navigate(hash) {
  const target = hash.startsWith("#") ? hash : "#" + hash;
  if (location.hash === target) return;
  location.hash = target;
}

function openDrawer(id, trigger = document.activeElement) {
  const inSnapshot = state.snapshot?.strategies.some(row => row.id === id);
  if (!inSnapshot) return;
  stopDemo();
  origin = currentHash;
  opener = trigger;
  drawer.dataset.instance = id;
  renderedDrawer = strategies.renderDrawer(ctx, id);
  drawer.innerHTML = renderedDrawer;
  drawer.showModal();
  document.body.classList.add("drawer-open");
  strategies.bind?.(ctx, drawer);
  drawer.querySelector("[data-close-drawer]")?.focus({ preventScroll: true });
}

function closeDrawer() {
  if (drawer.open) drawer.close();
}

function renderAccessGate() {
  const access = dashboardAccess();
  const screen = access.unavailable ? "unavailable" : access.mode === "remote"
    ? access.loginAvailable ? "login" : "disabled" : "loading";
  if (main.dataset.dashboardGate === screen) return;
  main.dataset.dashboardGate = screen;
  nav.replaceChildren();
  header.replaceChildren();
  workbenchMarkup.delete(nav);
  workbenchMarkup.delete(header);
  if (subnav) subnav.hidden = true;
  if (localRisk) localRisk.hidden = true;
  setWorkbenchMarkup(riskAnnouncement,"");
  document.documentElement.classList.remove("local-workbench");
  fullscreen.hidden = true;
  main.setAttribute("aria-busy", String(screen === "loading"));
  if (screen === "login") {
    main.innerHTML = `<section class="page-state dashboard-access">
      <h1>登录 Dashboard</h1>
      <form method="post" data-dashboard-login>
        <label>访问密码<input name="password" type="password" required autocomplete="current-password"></label>
        <button type="submit" class="button-primary">登录</button>
        <p class="dashboard-access-error" data-dashboard-login-error role="alert" hidden></p>
      </form>
    </section>`;
    main.querySelector("[name=password]").focus({preventScroll:true});
    return;
  }
  if (screen === "loading") {
    main.innerHTML = '<section class="page-state"><h1>正在连接 Dashboard</h1></section>';
    return;
  }
  const title = screen === "disabled" ? "当前浏览器无法访问本机工作台" : "Dashboard 暂不可用";
  const help = nativeWorkspace ? "从这台设备的「打开工作台」入口进入本人会话。已从该入口打开时，可在此重试。"
    : "请确认本机工作台已运行，然后重试。";
  main.innerHTML = `<section class="page-state dashboard-access" role="alert">
    <h1>${title}</h1><p>${help}</p><button type="button" data-dashboard-access-retry>重试</button></section>`;
}

function suspendPreview() {
  researchRequest?.abort();
  researchRequest = null;
  researchModel = null;
  agentConnections.detach();
  windowsStartup.detach();
  opsRequest?.abort();
  opsRequest = null;
  clearTimeout(channelReadTimer);
  clearTimeout(channelExpiryTimer);
  liveBoard.detach();
  ops = {loading: true};
  request?.abort();
  request = null;
  state.snapshot = null;
  state.error = null;
  state.loading = true;
  stopDemo();
  if (state.demo) state.demo = {frame:"start", marketFrame:"start", playing:false};
  if (state.stream) {
    state.stream.connection?.close();
    state.stream = {frame:"start", status:"connecting"};
  }
  if (state.fillPreview) state.fillPreview = createFillPreview();
  closeDrawer();
  drawer.replaceChildren();
  if (warning.open) warning.close();
  warning.querySelector(".warning-message").textContent = "";
  market.detach();
  accounts.detach();
  terminal.detach();
  delete main.dataset.marketRoute;
  delete main.dataset.accountRoute;
  delete main.dataset.tradeRoute;
}

function renderM4Chrome() {
  const inboxOpen = Boolean(header.querySelector(".event-inbox[open]"));
  const execution = m4ExecutionBadge(state.snapshot?.health.executionStatus, state.snapshot?.health.lastHeartbeatAt);
  const mode = isolatedDemo ? "本机隔离模拟" : "本机实盘";
  if (!header.firstElementChild) header.innerHTML = `<span class="mode-badge"></span>
    <span class="mode-badge" data-global-market hidden></span>
    <span data-global-execution></span>${liveControl.trigger}<span data-global-inbox></span>`;
  header.firstElementChild.textContent = mode;
  const marketSource = market.isPage(state.route.name) && market.globalState()?.source;
  const marketBadge = header.querySelector("[data-global-market]");
  marketBadge.hidden = !marketSource;
  marketBadge.textContent = marketSource || "";
  const status = header.querySelector("[data-global-execution]");
  if (status.innerHTML !== execution) status.innerHTML = execution;
  const inbox = header.querySelector("[data-global-inbox]");
  const alerts = incidents.inbox(ctx, inboxOpen);
  if (inbox.dataset.markup !== alerts) {
    const inside = inbox.contains(document.activeElement);
    const target = inside ? document.activeElement.getAttribute("href") : null;
    inbox.dataset.markup = alerts;
    inbox.innerHTML = alerts;
    if (inside) {
      const link = [...inbox.querySelectorAll("a")].find(node => node.getAttribute("href") === target);
      (link ?? inbox.querySelector("summary")).focus({ preventScroll: true });
    }
  }
}

function chrome() {
  const workbench = workbenchEnabled();
  document.documentElement.classList.toggle("local-workbench", workbench);
  if (workbench) {
    const [group, tab] = workbenchRoute(state.route);
    setWorkbenchMarkup(nav, groups.map(([name, label, path]) =>
      `<a href="#${name}">${icon(path)}<span>${label}</span></a>`).join(""));
    markCurrentLink(nav, group);
    const snapshotView = explicitDemo();
    const nativeKnown = hasNativeExecution();
    const statusUnknown = ops.statusUnavailable || nativeWorkspace && !ops.operations;
    const source = snapshotView ? (state.mode === "REPLAY" ? "只读回放" : "离线演示")
      : statusUnknown ? "运行状态待核对" : ops.loading ? "正在核对运行状态" : "实盘未启用";
    const portfolio = ops.operations?.liveStrategySummary;
    const multiple = !snapshotView && portfolio?.total > 1;
    const selected = state.route.name==="live-strategies" ? state.route.id : null;
    const scoped = !snapshotView && strategyChannelBadge(portfolio,{id:selected,online:navigator.onLine});
    const ownsControl = !multiple && (!selected || selected===nativeStrategyId)
      && (!portfolio?.total || portfolio.channels?.[0]?.id===nativeStrategyId);
    const mode = scoped || (nativeKnown && production && !snapshotView && !statusUnknown && !multiple && ops.operations?.sources?.live?.quality!=="UNAVAILABLE"
      ? m4ExecutionBadge(state.snapshot?.health.executionStatus,state.snapshot?.health.lastHeartbeatAt)
      : `<span class="live-lock live-lock-muted" data-workspace-mode>${multiple || ops.operations?.sources?.live?.quality==="UNAVAILABLE" ? "正在读取策略下单状态" : source}</span>`);
    setWorkbenchMarkup(header, `<span data-workbench-execution></span>
      ${nativeKnown && !snapshotView && ownsControl ? liveControl.trigger : ""}
      <a class="local-risk-entry" href="#risk-center">${visualIcon("bell")}<span>风险与通知</span><b data-workbench-attention hidden></b></a>`);
    markCurrentLink(header, tab);
    const execution = header.querySelector("[data-workbench-execution]");
    const wasOpen = execution.querySelector("details")?.open;
    setWorkbenchMarkup(execution,mode);
    if (wasOpen && execution.firstElementChild?.matches("details")) execution.firstElementChild.open=true;
    const count = ops.operations?.attentionCount;
    const partial = riskCoverageIncomplete(ops);
    const indicator = header.querySelector("[data-workbench-attention]");
    indicator.hidden = !partial && !(count > 0);
    if (!indicator.hidden) setWorkbenchMarkup(indicator,count > 0 ? count > 99 ? "99+" : String(count) : "?");
    const riskLabel = ["风险与通知",count > 0 ? `${count} 项需要你处理` : "", partial ? "部分状态待核对" : ""].filter(Boolean).join("，");
    indicator.parentElement.setAttribute("aria-label",riskLabel);
    indicator.parentElement.title = riskLabel;
    setWorkbenchMarkup(riskAnnouncement,(localHome() || operationalPage()) && (count > 0 || partial) ? riskLabel : "");
    const tabs = subgroups[group] ?? [];
    const visibleTabs = tabs.filter(([name]) => !["overview/live","incidents"].includes(name) || nativeKnown || name === tab);
    if (subnav) subnav.hidden = visibleTabs.length < 2;
    setWorkbenchMarkup(subnav, visibleTabs.map(([name,label]) =>
      `<a href="#${name}">${label}</a>`).join(""));
    markCurrentLink(subnav, tab);
    const banner = localHome() || operationalPage() ? "" : riskBanner(ops,{includeUnavailable:false});
    if (localRisk) localRisk.hidden = !banner;
    setWorkbenchMarkup(localRisk, banner);
    updateFullscreen();
    return;
  }
  if (subnav) subnav.hidden = true;
  if (localRisk) localRisk.hidden = true;
  setWorkbenchMarkup(riskAnnouncement, "");
  const page = section(state.route);
  const enabled = {"perpetuals": market.active(), "account-center": workspaceHost,
    "account-management": workspaceHost && accounts.active(), "trade-terminal": workspaceHost && terminal.canManage()};
  document.documentElement.classList.toggle("account-center-enabled", enabled["account-center"]);
  document.documentElement.classList.toggle("trade-terminal-enabled", enabled["trade-terminal"]);
  setWorkbenchMarkup(nav, menu.filter(([name]) => enabled[name] !== false).map(([name, label, path]) =>
    `<a href="#${name}"${page === name ? ' aria-current="page"' : ""}>${icon(path)}<span>${label}</span></a>`).join(""));
  document.documentElement.classList.toggle("market-workbench-enabled", enabled.perpetuals);
  if (production) {
    renderM4Chrome();
    updateFullscreen();
    return;
  }
  const marketMode = market.isPage(state.route.name) && market.globalState();
  const logout = dashboardAccess().mode === "remote"
    ? '<button type="button" data-dashboard-logout>退出登录</button>' : "";
  const restoreLogoutFocus = document.activeElement?.matches("[data-dashboard-logout]");
  if (marketMode) {
    header.innerHTML = link("事件与通知", "#monitor-events", "pending-link")
      + badge("INFO", marketMode.source)
      + badge(marketMode.mode === "LIVE" ? "HEALTHY" : "INFO",
        marketMode.mode === "UNKNOWN" ? "量化状态未知" : marketMode.mode) + logout;
    if (restoreLogoutFocus) header.querySelector("[data-dashboard-logout]")?.focus({preventScroll:true});
    updateFullscreen();
    return;
  }
  const inboxOpen = Boolean(header.querySelector(".event-inbox[open]"));
  const restoreInboxFocus = header.contains(document.activeElement);
  const tradePage = terminal.isPage(state.route.name);
  const execution = `<span class="live-lock">${tradePage ? "LIVE DISABLED" : "NOT READY / LIVE DISABLED"}</span>`;
  const source = tradePage ? (terminal.active() ? "本机模拟" : terminal.availability() === "loading" ? "核对模拟终端…" : "模拟终端暂不可用")
    : state.mode === "REPLAY" ? "底座只读回放" : "DEMO DATA";
  header.innerHTML = `<span class="mode-badge">${source}</span>
    ${execution}${incidents.inbox(ctx, inboxOpen)}${logout}`;
  if (restoreLogoutFocus) header.querySelector("[data-dashboard-logout]")?.focus({preventScroll:true});
  else if (restoreInboxFocus) header.querySelector(".inbox-trigger").focus({ preventScroll: true });
  updateFullscreen();
}

function showCriticalWarning() {
  if (workbenchEnabled() && !explicitDemo() && !hasNativeExecution() || !state.snapshot || state.error) return;
  if (production && liveControl.trigger) return;
  const scope = state.stream ? "stream-demo" : state.demo ? "motion-demo" : state.snapshot.mode;
  const storageKey = "alpha-dashboard-v2-critical-v1:" + scope;
  if (!warningHistory.has(scope)) {
    let saved = [];
    try {
      const parsed = JSON.parse(sessionStorage.getItem(storageKey) ?? "[]");
      if (Array.isArray(parsed)) saved = parsed.filter(key => typeof key === "string");
    } catch { /* deduplication still works during the current page session */ }
    warningHistory.set(scope, saved);
  }
  const rows = incidents.criticalAlerts(state.snapshot);
  const keys = rows.map(row => ackKey(state.snapshot.mode, row));
  const previous = warningHistory.get(scope);
  const fresh = keys.some(key => !previous.includes(key));
  if (!keys.length && warning.open) warning.close();
  if (fresh || (warning.open && keys.length)) {
    warning.querySelector("[data-warning-source]").textContent = state.stream ? "模拟推送" :
      isolatedDemo || state.snapshot.mode === "FIXTURE" ? "模拟场景" : production ? "本机实盘" : "本机只读回放";
    warning.querySelector(".warning-message").textContent = incidents.criticalMessage(rows);
    if (!warning.open) {
      const inbox = header.querySelector(".event-inbox[open]");
      if (inbox) inbox.open = false;
      warning.showModal();
    }
  }
  if (fresh || previous.length !== keys.length) {
    warningHistory.set(scope, keys);
    try { sessionStorage.setItem(storageKey, JSON.stringify(keys)); } catch { /* memory fallback */ }
  }
}

function renderKeepingFilters(markup, filters) {
  const template = document.createElement("template");
  template.innerHTML = markup;
  const next = template.content.querySelector(".strategy-filter, [data-execution-filter]");
  if (filters.matches("[data-execution-filter]")) {
    const select = filters.elements.strategy;
    const options = next.elements.strategy;
    const value = select.value;
    if (select.innerHTML !== options.innerHTML) {
      select.replaceChildren(...options.options);
      select.value = Array.from(select.options).some(option => option.value === value) ? value : "";
    }
  }
  // Refresh the results in place so typing, including IME composition, can continue.
  while (filters.previousSibling) filters.previousSibling.remove();
  while (filters.nextSibling) filters.nextSibling.remove();
  while (next.previousSibling) filters.before(next.previousSibling);
  let tail = filters;
  while (next.nextSibling) {
    const sibling = next.nextSibling;
    tail.after(sibling);
    tail = sibling;
  }
}

function refreshMain() {
  if (state.snapshot) render({ background: true });
}

function render({ background = false } = {}) {
  const workspacePage = workspaceRoute();
  const livePage = inStrategyWorkspace() && state.route.name === "live-strategies";
  if (!livePage && main.dataset.liveStrategyRoute) {
    liveStrategies.detach();
    delete main.dataset.liveStrategyRoute;
  }
  if (!workspacePage && main.dataset.strategyWorkspaceRoute) {
    strategyWorkspace.detach();
    delete main.dataset.strategyWorkspaceRoute;
  }
  if (workspaceHost && !dashboardAccess().authenticated) {
    liveBoard.detach();
    renderAccessGate();
    return;
  }
  const board = localHome() || tradesPage() || boardInbox();
  if (!board) liveBoard.detach();
  if (workspaceHost && dashboardAccess().mode === "local" && localSettings.has(state.route.name)) {
    const available = state.route.name === "agent-access" ? dashboardAccess().agentAccess : dashboardAccess().workspaceStartup;
    if (!available) {
      location.replace("#system");
      return;
    }
  }
  const systemDetails = main.querySelectorAll("[data-system-detail]");
  if (systemDetails.length) {
    state.systemDetails = new Set(Array.from(systemDetails).filter(node => node.open).map(node => node.dataset.systemDetail));
  }
  const catalogue = main.querySelector(".catalogue-directory");
  if (catalogue && state.strategyList) state.strategyList.catalogueOpen = catalogue.open;
  chrome();
  if (state.route.name !== "workspace-startup") windowsStartup.detach();
  if (workspacePage || livePage) {
    accounts.detach();
    market.detach();
    terminal.detach();
    agentConnections.detach();
    delete main.dataset.tradeRoute;
    delete main.dataset.marketRoute;
    delete main.dataset.accountRoute;
    main.setAttribute("aria-busy", "false");
    if (livePage && main.dataset.liveStrategyRoute !== currentHash) {
      main.dataset.liveStrategyRoute = currentHash;
      liveStrategies.mount(ctx, main, state.route);
    } else if (workspacePage && main.dataset.strategyWorkspaceRoute !== currentHash) {
      main.dataset.strategyWorkspaceRoute = currentHash;
      strategyWorkspace.mount(ctx, main, state.route);
    }
    return;
  }
  if (workspaceHost && localSettings.has(state.route.name)) {
    accounts.detach();
    market.detach();
    terminal.detach();
    delete main.dataset.accountRoute;
    delete main.dataset.marketRoute;
    delete main.dataset.tradeRoute;
    if (state.route.name === "workspace-startup") {
      agentConnections.detach();
      windowsStartup.mount(main);
    } else {
      agentConnections.mount(main, hasNativeExecution());
    }
    return;
  }
  agentConnections.detach();
  if (background && (main.matches(":active") || state.route.name === "import" && main.querySelector("[data-validate-package]"))) return;
  if (workspaceHost && terminal.isPage(state.route.name)) {
    delete main.dataset.accountRoute;
    delete main.dataset.marketRoute;
    accounts.detach();
    market.detach();
    const page = currentHash + ":" + terminal.availability();
    if (main.dataset.tradeRoute !== page) {
      main.dataset.tradeRoute = page;
      terminal.mount(ctx,main,state.route);
    }
    showCriticalWarning();
    return;
  }
  delete main.dataset.tradeRoute;
  terminal.detach();
  if ((workspaceHost || m4Monitoring) && market.isPage(state.route.name)) {
    delete main.dataset.accountRoute;
    accounts.detach();
    const page = currentHash + ":" + market.availability() + ":" + ctx.workspaceWritable;
    if (main.dataset.marketRoute !== page) {
      main.dataset.marketRoute = page;
      market.mount(ctx, main, state.route);
    }
    const tradingAlerts = main.querySelector("[data-trading-alerts]");
    if (tradingAlerts) setWorkbenchMarkup(tradingAlerts, hasNativeExecution() ? incidents.tradingAlerts(ctx) : "");
    showCriticalWarning();
    return;
  }
  delete main.dataset.marketRoute;
  market.detach();
  if (workspaceHost && (accounts.isPage(state.route.name) || workspaceFunds())) {
    const page = currentHash + ":" + accounts.availability();
    if (main.dataset.accountRoute !== page) {
      main.dataset.accountRoute = page;
      accounts.mount(ctx, main, state.route);
    }
    return;
  }
  delete main.dataset.accountRoute;
  accounts.detach();
  if (board) {
    main.setAttribute("aria-busy", "false");
    liveBoard.mount(main,ctx,state.route,ops);
    return;
  }
  if (localSystem()) {
    main.setAttribute("aria-busy", "false");
    setWorkbenchMarkup(main, system.localSettings(nativeWorkspace));
    return;
  }
  if (operationalPage()) {
    renderOperational();
    return;
  }
  const nativeTitle = nativePageTitle(state.route);
  if (nativeTitle && workbenchEnabled() && !explicitDemo() && !hasNativeExecution()) {
    const waiting = nativeWorkspace && ops.loading;
    const message = waiting ? "正在核对本机实盘服务。" : nativeWorkspace && !ops.operations
      ? "暂时无法核对本机工作区的实盘服务。" : "当前工作台尚未接入可核验的实盘执行服务。";
    main.setAttribute("aria-busy",String(waiting));
    setWorkbenchMarkup(main, heading(nativeTitle,message,link("管理实盘策略","#live-strategies","button")));
    return;
  }
  const research = researchRoute();
  if (research && !researchModel) {
    main.setAttribute("aria-busy","true");
    setWorkbenchMarkup(main, heading("研究策略目录","正在读取本机规则资料。"));
    void readResearch();
    return;
  }
  if (research && !researchModel.strategyCatalogue) {
    main.setAttribute("aria-busy","false");
    setWorkbenchMarkup(main,heading("研究策略目录","本机规则资料暂不可读。",'<button type="button" data-research-retry>重新读取</button>'));
    return;
  }
  main.setAttribute("aria-busy", String(!research && state.loading));
  if (!research && state.loading && !state.snapshot) {
    renderedPage = null;
    main.innerHTML = `<section class="page-state" aria-label="加载状态"><h1>正在加载本机快照</h1><p>读取策略、风险和异常数据。</p><div class="skeleton" aria-hidden="true"></div></section>`;
    return;
  }
  if (!research && state.error && !(state.route.name === "overview" && state.snapshot)) {
    renderedPage = null;
    main.innerHTML = `<section class="page-state error-state" role="alert">${badge("UNAVAILABLE")}
      ${heading("无法读取本机快照", state.error)}
      <p>资金、仓位与收益暂不可用。收到可核对的新快照后才显示这些数字。</p>
      <div class="actions"><button type="button" data-refresh>重新读取</button>
        ${production ? (nativeWorkspace ? link("Agent 接入", "#agent-access", "button") : "") : '<button type="button" data-demo-normal>打开正常演示</button>'}</div>
    </section>`;
    return;
  }
  const view = views.get(state.route.name === "legacy-overview" ? "overview" : state.route.name);
  const markup = view ? view(ctx, state.route) : heading("找不到这个页面", "此视图在当前工作台中不可用。", link("返回总览", "#overview", "button"));
  if (background && markup === renderedPage) return;
  renderedPage = markup;
  const previous = captureMotion(main);
  const openHome = new Set(Array.from(main.querySelectorAll("[data-home-detail][open]"), node => node.dataset.homeDetail));
  const openFills = new Set(Array.from(main.querySelectorAll("[data-fill-id]:has(details[open])"), node => node.dataset.fillId));
  const runtimeDetails = "[data-runtime-detail], .strategy-view details";
  const detailKey = node => node.dataset.runtimeDetail ?? node.dataset.ruleId ??
    (node.id || node.querySelector(":scope > summary")?.textContent);
  const savedDetails = new Set();
  let focusedDetail = null;
  if (production) for (const node of main.querySelectorAll(runtimeDetails)) {
    const key = detailKey(node);
    if (key && node.open) savedDetails.add(key);
    if (key && document.activeElement === node.querySelector(":scope > summary")) focusedDetail = key;
  }
  const filters = production ? main.querySelector(".strategy-filter, [data-execution-filter]") : null;
  const filterOpen = filters?.querySelector(".strategy-filters-extra")?.open;
  const focused = production && main.contains(document.activeElement) ? document.activeElement : null;
  const focusedUrl = focused?.getAttribute("href");
  const focusKey = focused && ["data-open-strategy", "data-pin-strategy", "data-open-live", "data-system-open",
    "data-system-refresh", "data-incident-ack", "data-incident-filter"].find(key => focused.hasAttribute(key));
  if (background && filters) renderKeepingFilters(markup, filters);
  else if (production && state.route.name === "overview") renderWithStableReturns(main, markup);
  else main.innerHTML = markup;
  if (!background && filterOpen) {
    const next = main.querySelector(".strategy-filters-extra");
    if (next) next.open = true;
  }
  const nextCatalogue = main.querySelector(".catalogue-directory");
  if (background && catalogue && nextCatalogue) nextCatalogue.open = catalogue.open;
  if (background && focused && !focused.isConnected && (focusedUrl || focusKey)) {
    const target = focusedUrl
      ? [...main.querySelectorAll("a[href]")].find(node => node.getAttribute("href") === focusedUrl)
      : [...main.querySelectorAll(`[${focusKey}]`)].find(node => node.getAttribute(focusKey) === focused.getAttribute(focusKey));
    target?.focus({ preventScroll: true });
  }
  if (production) bindTradeGlow(main);
  for (const detail of main.querySelectorAll("[data-home-detail]")) {
    if (openHome.has(detail.dataset.homeDetail)) detail.open = true;
  }
  if (production) for (const row of main.querySelectorAll("[data-fill-id]")) {
    if (openFills.has(row.dataset.fillId)) row.querySelector("details").open = true;
  }
  if (production) for (const node of main.querySelectorAll(runtimeDetails)) {
    const key = detailKey(node);
    if (savedDetails.has(key)) node.open = true;
    if (focusedDetail === key) node.querySelector(":scope > summary")?.focus({ preventScroll: true });
  }
  for (const module of modules) module.bind?.(ctx, main, previous);
  showCriticalWarning();
}

function setSource(mode, scenario = state.scenario) {
  if (production) return;
  if (!["FIXTURE", "REPLAY"].includes(mode) || (scenario !== null && !Object.hasOwn(scenarios, scenario))) return;
  stopDemo();
  state.demo = null;
  state.stream?.connection?.close();
  state.stream = null;
  state.fillPreview = null;
  state.mode = mode;
  state.scenario = scenario;
  state.explicitScenario = scenario !== null;
  const next = new URLSearchParams();
  if (search.get("layout") === "legacy") next.set("layout", "legacy");
  if (mode === "REPLAY") next.set("mode", "replay");
  if (scenario !== null) next.set("scenario", scenario);
  history.replaceState(null, "", location.pathname + (next.size ? "?" + next.toString() : "") + location.hash);
  closeDrawer();
  refresh();
}

async function readSnapshot(query, mode, signal = AbortSignal.timeout(6500)) {
  const response = demoHost ? await fetch("/api/snapshot" + query, {signal,credentials:"omit",mode:"same-origin",redirect:"error"})
    : await dashboardFetch("/api/snapshot" + query, {signal});
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.error === "string" ? data.error : "数据服务暂不可用");
  return normalizeSnapshot(data, mode);
}

async function refresh({ background = false } = {}) {
  if (production) return productionFeed?.refresh();
  if (!demoHost && !dashboardAccess().authenticated) return;
  if (state.stream?.base) {
    render();
    return;
  }
  request?.abort();
  const controller = new AbortController();
  request = controller;
  const mode = state.mode;
  if (!background) {
    stopDemo();
    state.loading = true;
    state.error = null;
    state.snapshot = null;
    render();
  }
  try {
    if (mode === "FIXTURE" && state.scenario === null) {
      const config = await terminalInfo;
      if (request !== controller) return;
      state.scenario = config?.enabled === false ? "unpaired" : "normal";
    }
    const query = mode === "REPLAY" ? "?mode=replay" : "?scenario=" + encodeURIComponent(state.scenario);
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(6500)]);
    const data = await readSnapshot(query, mode, signal);
    if (request === controller) {
      state.snapshot = data;
      if (state.demo && data.scenario === "normal") {
        state.demo.base = data;
        state.demo.frame = "start";
        state.demo.marketFrame = "start";
      }
      state.error = null;
    }
  } catch (error) {
    if (request === controller) {
      state.error = error instanceof Error ? error.message : "数据服务暂不可用";
    }
  } finally {
    if (request === controller) {
      request = null;
      state.loading = false;
      render();
      if (state.stream && state.snapshot) void startStream();
    }
  }
}

function receiveProduction(data, now, error, checking) {
  nativeStrategyId = data?.operator?.workspaceStrategy?.id ?? null;
  state.nativeMarketBooks = data?.source === "M4_SIGNED_SPOT_RUNTIME" && data.markets ? {books:data.markets, at:data.lastSampleAtMs,
    binding:data.operator?.workspaceStrategy, funnel:data.opportunityFunnel,
    state:data.state, estimates:data.opportunities, accountAt:data.accountObservedAtMs,
    accountReady:data.executionState === "WAITING" && !data.durableHalt && !data.unfinishedPair && !data.balanceMismatch &&
      data.accounts?.bitget === "已核对" && data.accounts?.gate === "已核对"} : null;
  const previousAlerts = state.orderAlerts;
  const ledger = data?.dashboardLedger;
  state.strategyEquity = ledger?.ledgerScope === "CURRENT_WORKSPACE" && ledger.sourceRevision === data.sourceRevision
    ? ledger.strategyEquity : null;
  state.snapshot = m4Snapshot(data, now, error, state.fundingWarnings, previousAlerts,
    { pendingPause: liveControl.pausePending, checking });
  state.loading = false;
  state.fundingWarnings = state.snapshot.fundingWarnings;
  state.orderAlerts = state.snapshot.orderAlerts;
  if (access) storeOrderAlerts(state.orderAlerts, previousAlerts);
  liveControl.update(data, state.snapshot.health.executionStatus);
  refreshMain();
  liveStrategies.refreshMarket();
  celebrateDailyProfit(state.snapshot);
  if (drawer.open) {
    const markup = strategies.renderDrawer(ctx, drawer.dataset.instance);
    if (markup === renderedDrawer) return;
    renderedDrawer = markup;
    const focused = drawer.contains(document.activeElement) ? document.activeElement : null;
    const url = focused?.getAttribute("href");
    drawer.innerHTML = markup;
    if (focused) {
      const target = [...drawer.querySelectorAll("a[href]")].find(node => node.getAttribute("href") === url);
      (target ?? drawer.querySelector("[data-close-drawer]"))?.focus({ preventScroll: true });
    }
  }
}

async function startStream() {
  const stream = state.stream;
  stream.connection?.close();
  stream.base ??= state.snapshot;
  state.snapshot = stream.base;
  stream.frame = "start";
  stream.at = null;
  stream.status = "connecting";
  warningHistory.delete("stream-demo");
  try { sessionStorage.removeItem("alpha-dashboard-v2-critical-v1:stream-demo"); } catch { /* optional storage */ }

  const connection = demoStream({
    disconnectRehearsal: search.get("fault") === "disconnect",
    status(status) {
      stream.status = status;
      overview.updateStreamStatus(main, stream);
    },
    valuation({ frame, at }) {
      stream.frame = frame;
      stream.at = at;
      stream.update?.();
    },
    critical() {
      state.snapshot = stream.alert;
      render();
    },
  });
  stream.connection = connection;
  render();
  try {
    stream.alert ??= await readSnapshot("?scenario=unpaired", "FIXTURE");
    if (state.stream === stream && stream.connection === connection && stream.status !== "paused") connection.connect();
  } catch {
    if (state.stream === stream && stream.connection === connection) {
      stream.status = "unavailable";
      overview.updateStreamStatus(main, stream);
    }
  }
}

function stopDemo() {
  const demo = state.demo;
  if (!demo) return;
  clearTimeout(demo.timer);
  demo.playing = false;
  const button = main.querySelector("[data-demo-play]");
  if (button) button.textContent = "播放演示";
}

function showDemo(frame) {
  const demo = state.demo;
  if (!demo || state.route.name !== "overview" || state.mode !== "FIXTURE") return;
  const snapshot = frame === "alert" ? demo.alert : Object.hasOwn(demoFrames, frame) ? demo.base : null;
  if (!snapshot) return;
  closeDrawer();
  demo.frame = frame;
  if (frame !== "alert") demo.marketFrame = frame;
  state.snapshot = snapshot;
  state.scenario = snapshot.scenario;
  const focused = document.activeElement?.closest("[data-demo-play], [data-demo-frame]");
  const selection = focused?.dataset.demoFrame;
  render();
  if (focused) main.querySelector(selection ? `[data-demo-frame="${selection}"]` : "[data-demo-play]")?.focus({ preventScroll: true });
}

function playDemo() {
  const demo = state.demo;
  if (!demo?.base || state.route.name !== "overview") return;
  if (demo.playing) {
    stopDemo();
    return;
  }
  const frames = ["start", "up", "start", "down", "loss", ...(demo.alert ? ["alert"] : [])];
  demo.playing = true;
  function next() {
    if (!demo.playing || demo !== state.demo) return;
    const frame = frames.shift();
    if (!frames.length) stopDemo();
    showDemo(frame);
    if (demo.playing) demo.timer = setTimeout(next, 1550);
  }
  next();
}

async function prepareDemo() {
  const demo = state.demo;
  if (!demo?.base) return;
  try {
    demo.alert = await readSnapshot("?scenario=unpaired", "FIXTURE");
  } catch {
    demo.unavailable = true;
  }
  if (state.demo === demo && state.route.name === "overview") {
    const alertButton = main.querySelector('[data-demo-frame="alert"]');
    if (alertButton && demo.alert) alertButton.disabled = false;
    else if (demo.unavailable) render();
  }
}

function updateFullscreen() {
  const active = Boolean(document.fullscreenElement);
  fullscreen.hidden = !["overview","legacy-overview"].includes(state.route.name) || (workspaceHost && !dashboardAccess().authenticated);
  fullscreen.setAttribute("aria-pressed", String(active));
  fullscreen.querySelector("span").textContent = active ? "退出全屏" : "全屏";
}

function previewRequest(path, options) {
  if (demoHost) return fetch(path, {...options,credentials:"omit",mode:"same-origin",redirect:"error"});
  return production ? fetch(path, options) : dashboardFetch(path, options);
}

const ctx = {
  state, get snapshot() { return researchRoute() ? researchModel : state.snapshot; }, get workbench() { return workbenchEnabled(); }, nativeWorkspace,
  get workspaceEnabled() { return inStrategyWorkspace(); },
  get workspaceWritable() { return inStrategyWorkspace() && dashboardAccess().role === "owner"; },
  get liveControlSupported() { return Boolean(liveControl.trigger) && (!nativeWorkspace || hasNativeExecution()); },
  navigate, render, openDrawer, closeDrawer, toast, refresh, acknowledge, acknowledgment, updateMonitorChrome: chrome,
  liveStrategyReturn: liveStrategies.accountReturn,
  get notificationCenter() { return production && market.active() ? "#monitor-events" : "#incidents"; },
  get tradingAlerts() { return production && (!nativeWorkspace || hasNativeExecution()) ? () => incidents.tradingAlerts(ctx) : null; },
  isAcknowledged: id => Boolean(acknowledgment(id)),
  acknowledgmentLog: () => ackLog.filter(row => row.mode === state.mode).slice().reverse(),
  returnList: () => navigate(origin),
  selectScenario: scenario => setSource("FIXTURE", scenario),
  selectMode: mode => setSource(mode, Object.hasOwn(scenarios, state.scenario) ? state.scenario : null),
  async validatePackage(raw) {
    const response = await previewRequest("/api/validate-package", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: raw, signal: AbortSignal.timeout(6500),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "策略包校验未通过");
    return data;
  },
  async loadSamplePackage(kind) {
    const response = await previewRequest("/api/sample-package?kind=" + encodeURIComponent(kind), {
      cache: "no-store", signal: AbortSignal.timeout(6500),
    });
    if (!response.ok) throw new Error("本机样例不可用");
    return response.json();
  },
};

document.addEventListener("click", event => {
  if (!(event.target instanceof Element)) return;
  const inbox = header.querySelector(".event-inbox[open]");
  if (inbox && (!inbox.contains(event.target) || event.target.closest("a"))) inbox.open = false;
  if (event.target.closest("[data-strategy-link]")) origin = "#strategies";
  const trigger = event.target.closest("[data-open-strategy]");
  const frame = event.target.closest("[data-demo-frame]");
  if (workspaceHost && event.target.closest("[data-dashboard-access-retry]")) {
    void refreshDashboardAccess();
  } else if (!production && event.target.closest("[data-dashboard-logout]")) {
    if (accessBusy) return;
    accessBusy = true;
    void logoutDashboard().catch(error => toast(error.message)).finally(() => { accessBusy = false; });
  } else if (trigger) {
    event.preventDefault();
    openDrawer(trigger.dataset.openStrategy, trigger);
  } else if (event.target.closest("[data-close-drawer]") || event.target === drawer) {
    closeDrawer();
  } else if (event.target.closest("[data-local-refresh]")) {
    refreshOperational();
  } else if (event.target.closest("[data-refresh]")) {
    refresh();
  } else if (event.target.closest("[data-demo-normal]")) {
    setSource("FIXTURE", "normal");
  } else if (event.target.closest("[data-demo-play]")) {
    playDemo();
  } else if (event.target.closest("[data-stream-toggle]")) {
    if (state.stream.status === "paused") {
      if (state.stream.alert) state.stream.connection.connect();
    } else {
      state.stream.connection.pause();
    }
  } else if (event.target.closest("[data-stream-restart]")) {
    void startStream();
  } else if (frame) {
    stopDemo();
    showDemo(frame.dataset.demoFrame);
  } else if (event.target.closest(".skip-link")) {
    event.preventDefault();
    main.focus();
  }
});

main.addEventListener("submit", async event => {
  if (production || !event.target.matches("[data-dashboard-login]")) return;
  event.preventDefault();
  if (accessBusy) return;
  accessBusy = true;
  const form = event.target;
  const field = form.elements.password;
  const button = form.querySelector("[type=submit]");
  const error = form.querySelector("[data-dashboard-login-error]");
  const password = field.value;
  field.value = "";
  field.disabled = button.disabled = true;
  error.hidden = true;
  error.textContent = "";
  try {
    await loginDashboard(password);
  } catch (failure) {
    error.hidden = false;
    error.textContent = failure.message;
  } finally {
    accessBusy = false;
    field.disabled = button.disabled = false;
    if (field.isConnected) field.focus({preventScroll:true});
  }
});

document.addEventListener("keydown", event => {
  const inbox = header.querySelector(".event-inbox[open]");
  if (!inbox || event.key !== "Escape" || drawer.open) return;
  inbox.open = false;
  inbox.querySelector("summary").focus({ preventScroll: true });
});

warning.querySelector("[data-warning-dismiss]").addEventListener("click", () => warning.close());
warning.querySelector("[data-warning-view]").addEventListener("click", () => {
  warning.close();
  state.incidentFilter = "active";
  if (state.route.name === "incidents") render();
  else navigate("#incidents");
});
warning.addEventListener("close", () => {
  if (!warning.open && document.activeElement === document.body) {
    header.querySelector(".inbox-trigger")?.focus({ preventScroll: true });
  }
});

drawer.addEventListener("close", () => {
  document.body.classList.remove("drawer-open");
  const target = opener?.isConnected ? opener
    : main.querySelector(`[data-open-strategy="${CSS.escape(drawer.dataset.instance ?? "")}"]`);
  target?.focus({ preventScroll: true });
  opener = null;
});

if (production) for (const event of ["pointerup", "pointercancel"])
  main.addEventListener(event, () => setTimeout(refreshMain, 0), { passive: true });

main.addEventListener("click",event => {
  if (event.target.closest("[data-research-retry]")) { researchModel = null; render(); }
});
window.addEventListener("hashchange", () => {
  if (production && new URLSearchParams(location.hash.slice(1)).has("access")) {
    location.reload();
    return;
  }
  workbenchMarkup.delete(main);
  scrollPositions.set(currentHash, window.scrollY);
  const inbox = header.querySelector(".event-inbox[open]");
  if (inbox) inbox.open = false;
  closeDrawer();
  currentHash = selectedHash();
  const wasHome = state.route.name === "overview";
  const previousOffset = attentionOffset();
  const nextRoute = routeFor(currentHash);
  liveStrategies.trackAccountReturn(state.route, nextRoute);
  state.route = nextRoute;
  if (previousOffset !== attentionOffset()) {
    opsRequest?.abort();
    opsRequest = null;
  }
  if (wasHome && state.route.name !== "overview") {
    stopDemo();
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  }
  render();
  if (operationalPage() || localHome()) refreshOperational();
  else if (!production && needsSnapshot() && state.loading && !request) void refresh().then(prepareDemo);
  if (production || dashboardAccess().authenticated) main.focus({ preventScroll: true });
  window.scrollTo(0, scrollPositions.get(currentHash) ?? 0);
});

history.scrollRestoration = "manual";
document.addEventListener("fullscreenchange", updateFullscreen);
fullscreen.addEventListener("click", async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch { toast("当前窗口无法进入网页全屏。可在 Chrome 按 F11。"); }
});
setInterval(() => {
  if (state.route.name === "overview" && state.mode === "REPLAY" && !state.loading && !document.hidden) {
    refresh({ background: true });
  }
}, 30_000);
if (production) {
  productionFeed = watchM4Runtime(access, receiveProduction);
  if (m4Monitoring && !nativeWorkspace) {
    market.initialize(render, (path, options) => {
      const headers = new Headers(options.headers);
      headers.set("Authorization", `Bearer ${access}`);
      return fetch(path, {...options, headers, cache: "no-store", redirect: "error"});
    });
    setInterval(() => market.tick(ctx, main), 15_000);
  }
}
window.addEventListener("pagehide", () => state.stream?.connection?.close());
window.addEventListener("pageshow", event => {
  if (event.persisted && state.stream?.alert && state.stream.status !== "paused") state.stream.connection.connect();
});
if (workspaceHost) {
  const resetActivities=watchActivities(document.querySelector('#strategy-activities'),()=>inStrategyWorkspace() && dashboardAccess().role==='owner');
  onDashboardAccessChange((access, previous) => {
    if (access.authenticated!==previous.authenticated || access.role!==previous.role) resetActivities();
    const changedIdentity = access.authenticated !== previous.authenticated || access.role !== previous.role;
    if (previous.authenticated && changedIdentity) suspendPreview();
    if (access.authenticated && changedIdentity) {
      delete main.dataset.dashboardGate;
      currentHash = selectedHash();
      state.route = routeFor(currentHash);
      market.initialize(render);
      accounts.initialize(render);
      terminalInfo = terminal.initialize(render);
      refreshOperational();
      if (!production && needsSnapshot()) void refresh().then(prepareDemo);
      else render();
    } else if (!access.authenticated) render();
  });
  const checkAccess = () => {
    if (!document.hidden && !accessBusy) void refreshDashboardAccess();
  };
  try { sessionStorage.removeItem("alpha-monitor-session-v1"); } catch { /* optional browser storage */ }
  syncDashboardTabs();
  document.addEventListener("visibilitychange",()=>{ if (!document.hidden) refreshOperational(); });
  document.addEventListener("visibilitychange", checkAccess);
  window.addEventListener("pageshow", event => { if (event.persisted) checkAccess(); });
  setInterval(() => {
    const access = dashboardAccess();
    if (access.authenticated) market.tick(ctx, main);
    if (!document.hidden) {
      refreshOperational();
    }
    if (access.mode === "remote" && access.authenticated) checkAccess();
  }, 15_000);
  render();
  void refreshDashboardAccess();
} else if (demoHost) {
  void refresh().then(prepareDemo);
}
