import {confirmChange, esc, heading} from "./ui.mjs";
import {dashboardFetch, onDashboardAccessChange} from "./dashboard-auth.mjs";
import {conditionEditor, details, navigation, opportunities, opportunity, perpetualDetail, perpetuals, sourceLabel, watchDetail, watchForm, watchListTable, watchPanels, watches} from "./market-views.mjs";
import {monitorObservation} from "./monitor-observation.mjs";
import {eventDetail, eventList, operations, reportDetail} from "./market-events.mjs";

const prefix = "/api/monitoring/v1/";
const pages = new Set(["opportunities","perpetuals","perpetual-detail","opportunity-detail","watches","watch-new","watch-edit","watch-detail",
  "monitor-events","monitor-event","monitor-overview","monitor-report"]);
const marketTabs = new Set(["opportunities","perpetuals","perpetual-detail","opportunity-detail","watches","watch-new","watch-edit","watch-detail"]);
const liveViews = new Set(["opportunities","opportunity-detail","perpetuals","perpetual-detail","watches","watch-detail","monitor-events","monitor-event","monitor-overview"]);
let info = null, checking = true, session = null, mode = null, current = null, historyStep = "fast", lastUpdate = 0;
let watchSnapshot = null;
let monitorFetch = dashboardFetch;
onDashboardAccessChange((access, previous) => {
  if (access.role !== previous.role) {
    session = null;
    mode = null;
    watchSnapshot = null;
  }
});

export const active = () => info?.enabled === true;
export const availability = () => checking ? "loading" : active() ? "ready" : "unavailable";
export const isPage = name => pages.has(name);
export const section = name => marketTabs.has(name) || name === "monitor-overview" ? "perpetuals"
  : name.startsWith("monitor-event") || name === "monitor-report" ? "system" : null;
export const globalState = () => active() ? {
  mode:mode?.observed_at && Date.now() - mode.observed_at <= 180_000 ? mode.mode : "UNKNOWN",
  source:sourceLabel(info.mode),
} : null;
export function detach() {
  current?.abort();
  current = null;
  watchSnapshot = null;
}

export async function initialize(callback, fetcher = dashboardFetch) {
  monitorFetch = fetcher;
  try {
    const response = await monitorFetch(prefix + "info",{signal:AbortSignal.timeout(5000)});
    info = response.ok ? await response.json() : null;
  } catch {
    info = {enabled:false};
  }
  checking = false;
  callback();
}

async function request(path, signal, mutation = null, key = null) {
  const headers = {};
  if (mutation !== null) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  let r;
  try {
    r = await monitorFetch(prefix + path,{headers,method:mutation === null ? "GET" : "POST",
      body:mutation === null ? undefined : JSON.stringify(mutation),
      signal:AbortSignal.any([signal,AbortSignal.timeout(12000)])});
  } catch (error) {
    if (signal.aborted) throw error;
    throw new Error("监控服务暂不可用，请重试。");
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || "监控请求失败");
  return data;
}

const pathId = id => encodeURIComponent(id ?? "");
const pairQuery = (route, history = "fast") => new URLSearchParams({
  long:route.id ?? "",short:route.tab ?? "",history,funding_view:"single_period",
});
const watchQuery = route => new URLSearchParams({q:route.id?.split("/").at(-1) ?? "",limit:"120"});
const filterForm = "[data-opportunity-filters], [data-perpetual-filters]";
const deferRefresh = root => root.querySelector("[data-filter-draft], [data-watch-more][open], [data-watch-dialog][open], [data-history-interactive]:focus")
  || (root.contains(document.activeElement)
    && document.activeElement.matches("input:not([type=checkbox]):not([data-perpetual-search]),select,textarea"));

function setPerpetualVenues(params, form) {
  const boxes = [...form.querySelectorAll("[data-perpetual-venue]")];
  const checked = boxes.filter(box => box.checked).map(box => box.value);
  if (checked.length !== boxes.length) params.set("venues",checked.join(","));
}

function bindPerpetualSuggestions(form, signal) {
  const input = form.querySelector("[data-perpetual-search]");
  const list = form.querySelector("#perpetual-suggestions");
  let timer, pending, selected = -1;
  const close = () => {
    clearTimeout(timer);
    pending?.abort();
    list.hidden = true;
    list.replaceChildren();
    input.setAttribute("aria-expanded","false");
    input.removeAttribute("aria-activedescendant");
    selected = -1;
  };
  const choose = option => {
    input.value = option.textContent;
    form.elements.match.value = "exact";
    close();
    form.requestSubmit();
  };

  input.addEventListener("input",() => {
    form.elements.match.value = "";
    close();
    const q = input.value.trim();
    const query = new URLSearchParams({q});
    setPerpetualVenues(query,form);
    if (!q || query.get("venues") === "") return;
    timer = setTimeout(async () => {
      const lookup = new AbortController();
      pending = lookup;
      try {
        const data = await request("perpetuals/suggestions?" + query,AbortSignal.any([signal,lookup.signal]));
        if (signal.aborted || lookup.signal.aborted || !data.suggestions.length) return;
        list.replaceChildren(...data.suggestions.map((term,index) => {
          const option = document.createElement("li");
          option.id = "perpetual-suggestion-" + index;
          option.setAttribute("role","option");
          option.setAttribute("aria-selected","false");
          option.textContent = term;
          return option;
        }));
        list.hidden = false;
        input.setAttribute("aria-expanded","true");
      } catch { /* Typed searches remain available without suggestions. */ }
    },170);
  });
  input.addEventListener("keydown",event => {
    if (list.hidden || event.isComposing) return;
    if (event.key === "Escape") {
      close();
    } else if (event.key === "Enter" && selected >= 0) {
      choose(list.children[selected]);
    } else if (["ArrowDown","ArrowUp"].includes(event.key)) {
      const length = list.children.length;
      const step = event.key === "ArrowDown" ? 1 : -1;
      list.children[selected]?.setAttribute("aria-selected","false");
      selected = selected < 0 && step < 0 ? length - 1 : (selected + step + length) % length;
      const option = list.children[selected];
      option.setAttribute("aria-selected","true");
      input.setAttribute("aria-activedescendant",option.id);
      option.scrollIntoView({block:"nearest"});
    } else return;
    event.preventDefault();
  });
  input.addEventListener("blur",close);
  list.addEventListener("pointerdown",event => {
    if (event.target.closest('[role="option"]')) event.preventDefault();
  });
  list.addEventListener("click",event => {
    const option = event.target.closest('[role="option"]');
    if (option) choose(option);
  });
  form.addEventListener("submit",close);
}

function bindWatchControls(root) {
  root.querySelectorAll("[data-watch-open]").forEach(trigger => trigger.addEventListener("click",() => {
    const dialog = root.querySelector('[data-watch-dialog="' + trigger.dataset.watchOpen + '"]');
    if (!dialog || dialog.open) return;
    const menu = trigger.closest("[data-watch-more]");
    const opener = menu?.querySelector("summary") ?? trigger;
    if (menu) menu.open = false;
    dialog.addEventListener("close",() => {
      if (opener.isConnected) opener.focus({preventScroll:true});
    },{once:true});
    dialog.showModal();
  }));
  root.querySelectorAll("[data-watch-close]").forEach(button => button.addEventListener("click",() => {
    button.closest("dialog")?.close();
  }));
  const chart = root.querySelector("[data-history-interactive]");
  if (!chart) return;
  const points = [...chart.querySelectorAll("[data-history-point]")]
    .sort((a,b) => Number(a.dataset.historyAt) - Number(b.dataset.historyAt));
  if (!points.length) return;
  const reading = root.querySelector("[data-history-reading]");
  let selected = points.length;
  const show = index => {
    points[selected]?.removeAttribute("data-history-selected");
    selected = Math.max(0,Math.min(index,points.length - 1));
    const point = points[selected];
    point.setAttribute("data-history-selected","");
    reading.textContent = point.dataset.historyPoint;
  };
  chart.addEventListener("keydown",event => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    show(selected + (event.key === "ArrowLeft" ? -1 : 1));
  });
  chart.addEventListener("click",event => {
    const direct = points.indexOf(event.target.closest("[data-history-point]"));
    const index = direct >= 0 ? direct : points.reduce((best,point,i) => {
      const box = point.getBoundingClientRect();
      const distance = Math.hypot(event.clientX - box.x - box.width / 2,event.clientY - box.y - box.height / 2);
      return distance < best.distance ? {index:i,distance} : best;
    },{index:0,distance:Infinity}).index;
    chart.focus({preventScroll:true});
    show(index);
  });
}


export function mount(ctx, root, selectedRoute, {background = false} = {}) {
  current?.abort();
  const controller = new AbortController();
  current = controller;
  lastUpdate = Date.now();
  const signal = controller.signal;
  const route = selectedRoute;
  const view = details(route.name,route.id,route.tab,route.listQuery);
  const filters = new URLSearchParams(route.id ?? "");
  const perpetual = route.name === "perpetuals";
  const opportunityList = route.name === "opportunities";
  const opportunityView = opportunityList || route.name === "opportunity-detail";
  const fundingList = opportunityList && filters.get("view") !== "spot";
  const watchView = route.name === "watches" || route.name === "watch-detail";
  if (perpetual) filters.delete("hedge");
  if (fundingList) {
    filters.delete("min_funding_bp");
    const sort = filters.get("sort");
    if (sort === "abs_price") filters.set("sort","price");
    if (sort === "both") filters.delete("sort");
  }
  const previousView = root.querySelector("[data-market-content]")?.dataset.marketContent;
  const sameView = previousView === view;
  const chartIndex = sameView ? Number(root.querySelector("[data-watch-history-condition]")?.value ?? 0) : 0;
  const keepPerpetual = perpetual && (previousView === "#perpetuals" || previousView?.startsWith("#perpetuals/"));
  const get = path => request(path,signal);
  const refresh = () => mount(ctx,root,selectedRoute);
  let expiryTimer, watchTimer, bookTimer;
  let rendered = false;
  let refreshDue = false;
  let watchData = sameView && watchSnapshot?.view === view ? watchSnapshot : null;
  function pollBook() {
    const row = watchData?.watch;
    if (!row?.spec.short || row.spec.state !== "ACTIVE" || signal.aborted) return;
    const waiting = ["AWAITING_SAMPLE","AWAITING_VERSION"].includes(row.observation?.status);
    bookTimer = setTimeout(() => {
      if (document.hidden || deferRefresh(root)) pollBook();
      else mount(ctx,root,selectedRoute,{background:true});
    }, waiting ? 2500 : 15000);
  }
  signal.addEventListener("abort",() => clearTimeout(bookTimer),{once:true});

  function scheduleWatchChange() {
    if (!watchData) return;
    const rows = watchData.list?.rows ?? [watchData.watch];
    const changes = rows.map(row => monitorObservation(row,watchData.presentedAt).nextChange).filter(Number.isSafeInteger);
    watchData.next = changes.length ? Math.min(...changes) : null;
    checkWatchChange();
  }

  function checkWatchChange() {
    clearTimeout(watchTimer);
    if (!watchData?.next || root.querySelector("[data-market-content]")?.dataset.marketContent !== view) return;
    const now = Date.now();
    if (watchData.next > now) {
      watchTimer = setTimeout(checkWatchChange,Math.min(watchData.next - now,2147483647));
      return;
    }
    if (watchData.list) {
      const table = root.querySelector("[data-watch-list]");
      const link = table.contains(document.activeElement) ? document.activeElement.getAttribute("href") : null;
      const scroll = table.querySelector(".market-scroll")?.scrollLeft ?? 0;
      table.innerHTML = watchListTable(watchData.list,now);
      if (scroll) table.querySelector(".market-scroll").scrollLeft = scroll;
      if (link) [...table.querySelectorAll("a")].find(node => node.getAttribute("href") === link)?.focus({preventScroll:true});
    } else {
      const panels = watchPanels(watchData.watch,watchData.reference,watchData.mode,now);
      root.querySelector("[data-watch-state]").innerHTML = panels.state;
      root.querySelector("[data-watch-signal]").outerHTML = panels.signals;
      root.querySelector("[data-watch-market-values]").innerHTML = panels.market;
      root.querySelector("[data-watch-market-source]").innerHTML = panels.source;
    }
    watchData.presentedAt = now;
    scheduleWatchChange();
    if (rendered && !document.hidden && !deferRefresh(root)) mount(ctx,root,selectedRoute,{background:true});
  }

  if (watchView) {
    signal.addEventListener("abort",() => clearTimeout(watchTimer),{once:true});
    document.addEventListener("visibilitychange",checkWatchChange,{signal});
    checkWatchChange();
  } else {
    watchSnapshot = null;
  }

  function ageOpportunityFacts() {
    clearTimeout(expiryTimer);
    if (root.querySelector("[data-market-content]")?.dataset.marketContent !== view) return;
    const now = Date.now();
    let nearest = Infinity;
    for (const node of root.querySelectorAll("[data-opportunity-valid-until]")) {
      const until = Number(node.dataset.opportunityValidUntil);
      if (!Number.isSafeInteger(until) || until <= now) {
        const label = node.dataset.opportunityExpiredLabel;
        if (label) {
          node.textContent = label;
          node.classList.add("market-muted");
        } else {
          node.hidden = true;
        }
        node.removeAttribute("data-opportunity-valid-until");
        refreshDue = true;
      } else {
        nearest = Math.min(nearest,until);
      }
    }
    if (refreshDue && rendered && !document.hidden && !deferRefresh(root)) {
      mount(ctx,root,selectedRoute,{background:true});
    } else if (Number.isFinite(nearest)) {
      expiryTimer = setTimeout(ageOpportunityFacts,nearest - now);
    }
  }

  if (opportunityView) {
    signal.addEventListener("abort",() => clearTimeout(expiryTimer),{once:true});
    document.addEventListener("visibilitychange",ageOpportunityFacts,{signal});
    if (sameView) ageOpportunityFacts();
  }
  const set = html => {
    if (!signal.aborted) {
      root.innerHTML = html;
      root.setAttribute("aria-busy","false");
    }
  };

  function loadError(error) {
    if (signal.aborted) return;
    if (sameView || keepPerpetual) {
      root.setAttribute("aria-busy","false");
      const status = root.querySelector("[data-market-stale]");
      if (status) status.textContent = sameView ? "刷新失败，页面仍显示上次结果。请核对数据时间。"
        : "筛选未更新 · " + error.message;
      return;
    }
    set(heading("监控数据暂不可用",error.message) + ' <button type="button" class="button" data-market-refresh>重试</button>');
    root.querySelector("[data-market-refresh]")?.addEventListener("click",refresh);
  }

  if (!background && !sameView) {
    if (!keepPerpetual) root.innerHTML = heading("市场监控","正在读取本机数据。");
    root.setAttribute("aria-busy","true");
  }
  if (!active()) {
    if (availability() === "loading") return;
    set(heading("市场监控", "监控服务暂不可用。"));
    return;
  }

  const mutate = async (form, path, data, output, onSuccess) => {
    const wire = JSON.stringify(data);
    const key = form._lastMutation?.wire === wire ? form._lastMutation.key : crypto.randomUUID();
    form._lastMutation = {wire,key};
    const controls = [...form.querySelectorAll("button,input,select,textarea")].filter(node => !node.disabled);
    for (const control of controls) control.disabled = true;
    if (output) output.textContent = "提交中…";
    try {
      const response = await request(path,signal,data,key);
      if (!signal.aborted) onSuccess(response);
    } catch (error) {
      if (!signal.aborted && output) output.textContent = error.message;
    } finally {
      for (const control of controls) control.disabled = false;
    }
  };

  function bind() {
    const addPair = root.querySelector("[data-watch-pair]");
    addPair?.addEventListener("click", () => {
      const controls = addPair.parentElement;
      mutate(controls, "monitors/watch-pair", {long:addPair.dataset.long,short:addPair.dataset.short},
        controls.querySelector("output"), row => ctx.navigate(details("watch-detail",row.id)));
    });
    root.querySelector("[data-market-refresh]")?.addEventListener("click",event => {
      const menu = event.target.closest("[data-watch-more]");
      if (menu) menu.open = false;
      refresh();
    });
    root.querySelector("[data-watch-history-condition]")?.addEventListener("change",refresh);
    bindWatchControls(root);
    root.querySelectorAll("[data-market-history]").forEach(b => b.addEventListener("click",() => { historyStep = b.dataset.marketHistory; refresh(); }));
    const searchForm = root.querySelector(filterForm);
    searchForm?.addEventListener("input",() => searchForm.dataset.filterDraft = "");
    if (perpetual && searchForm) {
      bindPerpetualSuggestions(searchForm,signal);
      for (const box of searchForm.querySelectorAll("[data-perpetual-venue]"))
        box.addEventListener("change",() => searchForm.requestSubmit());
    }
    searchForm?.addEventListener("submit",event => {
      event.preventDefault();
      const params = new URLSearchParams([...new FormData(searchForm)].filter(([,value]) => value.trim() !== ""));
      if (perpetual) {
        for (const group of searchForm.querySelectorAll("[data-market-range]")) {
          const [low,high] = group.querySelectorAll("input");
          if (low.valueAsNumber > high.valueAsNumber) {
            high.setCustomValidity("上限不能低于下限");
            high.reportValidity();
            high.setCustomValidity("");
            return;
          }
        }
        setPerpetualVenues(params,searchForm);
        const sort = event.submitter?.name === "sort" ? event.submitter.value : filters.get("sort");
        if (sort && sort !== "period_desc") params.set("sort",sort);
        if (filters.has("limit")) params.set("limit",filters.get("limit"));
      }
      if (opportunityList && !params.has("limit") && filters.has("limit")) params.set("limit",filters.get("limit"));
      if (opportunityList && params.get("limit")==="12") params.delete("limit");
      if (fundingList && params.get("sort") === "settlement") params.delete("sort");
      const target = details(route.name,params.toString());
      delete searchForm.dataset.filterDraft;
      if (location.hash === target) refresh();
      else ctx.navigate(target);
    });
    for (const form of root.querySelectorAll("form")) {
      form.addEventListener("invalid",event => {
        const group = event.target.closest("details");
        if (group) group.open = true;
      },true);
    }
    root.querySelectorAll("[data-market-page]").forEach(b => b.addEventListener("click",() => {
      filters.set("offset",b.dataset.marketPage);
      ctx.navigate(details(route.name,filters.toString()));
    }));
    root.querySelector("[data-copy-market-filters]")?.addEventListener("click",async () => {
      const url = location.origin + location.pathname + details("opportunities",filters.toString());
      try { await navigator.clipboard.writeText(url); ctx.toast("筛选链接已复制"); }
      catch { ctx.toast("无法写入剪贴板，可从地址栏复制链接"); }
    });
    const form = root.querySelector("[data-watch-form]");
    if (form) {
      const conditions = form.querySelector("[data-conditions]");
      const windowField = form.querySelector("[data-watch-window-field]");
      const windowNote = form.querySelector("[data-watch-window-note]");
      const fundingHours = form.elements.funding_hours;
      const updateFundingWindow = () => {
        const usesWindow = [...conditions.querySelectorAll("[name=metric]")].some(field => field.value === "FUNDING_WINDOW_BP");
        windowField.hidden = windowNote.hidden = fundingHours.disabled = !usesWindow;
        windowNote.textContent = `当前按 ${fundingHours.value} 小时净资金费窗口观察，各腿按窗口内结算点估算。`;
      };
      const updateKind = () => {
        const kind = form.elements.type.value;
        const composite = kind === "COMPOSITE";
        const firstMetric = kind === "PRICE" ? "PRICE_LONG" : kind === "FUNDING"
          ? form.elements.short.value ? "FUNDING_WINDOW_BP" : "FUNDING_LONG_BP" : "SPREAD_BP";
        if (!composite) {
          [...conditions.children].slice(1).forEach(node => node.remove());
          conditions.querySelector("[name=metric]").value = firstMetric;
        } else if (conditions.children.length === 1) {
          conditions.insertAdjacentHTML("beforeend",conditionEditor("FUNDING_WINDOW_BP",">=",""));
        }
        const optionalShort = ["PRICE","FUNDING"].includes(kind);
        form.elements.short.disabled = kind === "PRICE";
        form.elements.short.closest("label").hidden = kind === "PRICE";
        form.elements.short.required = !optionalShort;
        form.elements.long.required = true;
        form.elements.logic.closest("label").hidden = !composite;
        form.elements.basis.closest("label").hidden = kind === "FUNDING" || kind.endsWith("_SPREAD");
        conditions.querySelectorAll("[name=threshold]").forEach(node => {
          node.required = !kind.endsWith("_SPREAD");
          node.placeholder = node.required ? "" : "选填，设置后可提醒";
        });
        conditions.querySelectorAll("[name=metric]").forEach(metric => metric.disabled = !composite);
        form.querySelector("[data-add-condition]").parentElement.hidden = !composite;
        conditions.querySelectorAll("[data-remove-condition]").forEach(node => node.hidden = !composite || conditions.children.length <= 2);
        updateFundingWindow();
      };
      form.elements.type.addEventListener("change",updateKind);
      form.elements.short.addEventListener("change",updateKind);
      fundingHours.addEventListener("input",updateFundingWindow);
      conditions.addEventListener("change",event => {
        if (event.target.name === "metric") updateFundingWindow();
      });
      form.querySelector("[data-add-condition]").addEventListener("click",() => {
        if (conditions.children.length < 8) conditions.insertAdjacentHTML("beforeend",conditionEditor("FUNDING_WINDOW_BP",">=",""));
        updateKind();
      });
      conditions.addEventListener("click",e => {
        if (e.target.matches("[data-remove-condition]") && conditions.children.length > 2) {
          e.target.closest("fieldset").remove();
          updateKind();
        }
      });
      updateKind();
      for (const choice of form.querySelectorAll("[data-watch-use-funding]")) {
        choice.addEventListener("click",() => {
          const note = form.querySelector("[data-watch-prefill-note]");
          if (Date.now() >= Number(choice.dataset.validUntil)) {
            choice.disabled = true;
            note.textContent = "这条单腿费率观测已过期。可手动填写阈值，或刷新后重新选用。";
            return;
          }
          form.elements.type.value = "FUNDING";
          form.elements.long.value = choice.dataset.watchUseFunding;
          form.elements.short.value = "";
          form.elements.basis.value = "auto";
          form.elements.name.value = choice.dataset.name;
          updateKind();
          const threshold = conditions.querySelector("[name=threshold]");
          threshold.value = choice.dataset.threshold;
          note.textContent = `已预填 ${choice.dataset.label} 的单期资金费，阈值 ${threshold.value} BP。`;
          threshold.focus();
        });
      }
      for (const input of form.querySelectorAll("[data-market-autocomplete]")) {
        let timer = null;
        input.addEventListener("input",() => {
          clearTimeout(timer);
          timer = setTimeout(async () => {
            const search = input.value.trim();
            if (!search || search.includes("/")) return;
            try {
              const data = await get("markets?" + new URLSearchParams({q:search,limit:"80"}));
              if (signal.aborted || input.value.trim() !== search) return;
              input.list.replaceChildren(...data.rows.map(row => {
                const option = document.createElement("option");
                option.value = row.id;
                option.textContent = row.venue + " · " + row.kind + " · " + row.symbol;
                return option;
              }));
            } catch { /* Keep the previous suggestions on a failed query. */ }
          },220);
        });
      }
      form.addEventListener("submit",event => {
        event.preventDefault();
        const data = new FormData(form);
        const epoch = key => data.get(key) ? Date.parse(data.get(key) + "+08:00") : null;
        const spec = {
          name:data.get("name"), note:data.get("note"), type:data.get("type"), long:data.get("long"),
          short:data.get("short") || null, basis:data.get("basis"), timezone:"Asia/Shanghai",
          conditions:[...conditions.children].map(node => ({
            metric:node.querySelector("[name=metric]").value, op:node.querySelector("[name=op]").value,
            threshold:node.querySelector("[name=threshold]").value.trim(),
          })).filter(rule => rule.threshold || !data.get("type").endsWith("_SPREAD")),
          logic:data.get("logic"), consecutive:Number(data.get("consecutive")),
          cooldown_minutes:Number(data.get("cooldown_minutes")),
          funding_hours:Number(fundingHours.disabled ? fundingHours.defaultValue : fundingHours.value),
          active_from:epoch("active_from"),active_to:epoch("active_to"), state:form.dataset.state,
          recording:data.has("recording"), subscriptions:["telegram","bark"].filter(k => data.has(k)),
        };
        const id = form.dataset.id;
        mutate(form,id ? "monitors/" + pathId(id) + "/edit" : "monitors",
          id ? {version:Number(form.dataset.version),spec} : spec,form.querySelector("output"),
          row => ctx.navigate(details("watch-detail",row.id)));
      });
    }
    const target = root.querySelector("[data-watch-target]");
    root.querySelectorAll("[data-watch-operation]").forEach(button => button.addEventListener("click",async () => {
      const action = button.dataset.watchOperation;
      if (action === "delete" && !await confirmChange({title:"删除这条监控？",description:
        `删除「${target.dataset.name}」的盘口跟踪和采样。已发起的交易仍可在交易记录中查看。`,button:"删除监控"},signal)) return;
      mutate(button.parentElement,"monitors/" + pathId(target.dataset.watchTarget) + "/" + action,
        {version:Number(target.dataset.version)},target,row => {
          if (action === "copy") ctx.navigate(details("watch-detail",row.id));
          else if (action === "delete") ctx.navigate("#watches");
          else refresh();
        });
    }));
    const ack = root.querySelector("[data-event-ack]");
    ack?.addEventListener("click",() => mutate(ack.parentElement,"incidents/" + pathId(ack.dataset.eventAck) + "/ack",
      {revision:Number(ack.dataset.revision)},root.querySelector("[data-event-message]"),refresh));
  }

  async function render() {
    try {
      if (!session) {
        const identity = await get("session");
        if (signal.aborted) return;
        if (!["owner","mobile"].includes(identity.role)) throw new Error("当前访问身份无法读取监控。");
        session = identity;
      }
      let html, nextWatch;
      const role = session.role;
      if (opportunityList) {
        const query = new URLSearchParams(filters);
        if (!query.has("limit")) query.set("limit","12");
        if (fundingList) {
          query.set("funding_view","single_period");
          if (!query.get("mapped")) query.set("mapped","yes");
        }
        html = opportunities(await get("opportunities?" + query),filters);
      }
      else if (route.name === "perpetuals") {
        const query = new URLSearchParams(filters);
        if (!query.has("sort")) query.set("sort","period_desc");
        html = perpetuals(await get("perpetuals?" + query),filters);
      } else if (route.name === "perpetual-detail") {
        const [venue,kind,...parts] = (route.id ?? "").split("/");
        const symbol = parts.join("/");
        const back = details("perpetuals",route.tab);
        if (kind !== "PERP" || !symbol) {
          html = perpetualDetail(null,null,role,back);
        } else {
          const query = new URLSearchParams({venue,q:symbol,match:"exact",limit:"100"});
          const data = await get("perpetuals?" + query);
          html = perpetualDetail(data.rows.find(row => row.id === route.id),data.at,role,back);
        }
      } else if (route.name === "opportunity-detail") {
        html = opportunity(await get("opportunity?" + pairQuery(route,historyStep)),role,route.listQuery,historyStep,session.mode);
      }
      else if (route.name === "watches") {
        const list = await get("monitors");
        nextWatch = {view,list,presentedAt:Date.now()};
        html = watches(list,role);
      }
      else if (route.name === "watch-detail") {
        const watchStep = historyStep === "week" ? "hour" : historyStep;
        const query = new URLSearchParams({history:watchStep});
        const watch = await get("monitors/" + pathId(route.id) + "?" + query);
        const spec = watch.spec;
        const current = monitorObservation(watch).sample;
        let reference;
        if (!spec.short && current?.legs?.[0]?.id !== spec.long) {
          const params = new URLSearchParams({q:spec.long,venue:spec.long.split("/")[0],limit:"10"});
          const markets = await get("markets?" + params).catch(() => null);
          reference = {legs:[markets?.rows?.find(row => row.id === spec.long)],at:markets?.meta?.last_scan};
        }
        nextWatch = {view,watch,reference,mode:session.mode,presentedAt:Date.now()};
        html = watchDetail(watch,role,watchStep,ctx.workspaceWritable,reference,session.mode,chartIndex);
      }
      else if (route.name === "watch-new" || route.name === "watch-edit") {
        if (role !== "owner") throw new Error("手机身份只可查看和确认知悉");
        const [row,catalogue,prefill] = await Promise.all([
          route.name === "watch-edit" ? get("monitors/" + pathId(route.id)) : null,
          get("markets?" + watchQuery(route)), route.name === "watch-new" && route.tab ? get("opportunity?" + pairQuery(route)) : null,
        ]);
        html = watchForm(row,catalogue,route,prefill);
      } else if (route.name === "monitor-event") {
        html = eventDetail(await get("incidents/" + pathId(route.id) + "?view=owner"),Date.now(),session.mode);
      } else {
        const summary = await get("summary");
        if (signal.aborted) return;
        mode = summary.platform;
        ctx.updateMonitorChrome();
        html = route.name === "monitor-overview" ? operations(summary) : route.name === "monitor-report"
          ? reportDetail(summary) : eventList(await get("incidents"),summary,ctx.tradingAlerts);
      }
      if (signal.aborted || (background && deferRefresh(root))) return;
      const preserve = sameView || keepPerpetual;
      const draftForm = preserve ? root.querySelector("[data-filter-draft]") : null;
      const draft = draftForm ? new FormData(draftForm) : null;
      const openFolds = preserve ? new Set([...root.querySelectorAll("details[data-market-disclosure][open]")]
        .map(group => group.dataset.marketDisclosure)) : new Set();
      const scrollLeft = sameView ? root.querySelector(".market-compact")?.parentElement.scrollLeft : 0;
      const focus = document.activeElement;
      const focusedFold = sameView ? focus?.closest("summary")?.parentElement.dataset.marketDisclosure : null;
      const focusedControl = root.contains(focus) && (keepPerpetual && focus.id.startsWith("perpetual-")
        || sameView && focus.id === "watch-history-condition") ? focus.id : null;
      const showMarketNav = marketTabs.has(route.name) || !(ctx.workbench || ctx.tradingAlerts);
      const nav = showMarketNav ? navigation(route.name,session) : "";
      const content = `<p data-market-stale class="market-freshness" role="status"></p>
        <div class="market-content" data-market-content="${esc(view)}">${html}</div>`;
      const [existingNav,status,previousContent] = root.children;
      // A refresh can complete while the user is pressing one of the navigation links.
      if (nav && existingNav?.matches(".market-navigation") && existingNav.outerHTML === nav.trim()
          && status?.matches("[data-market-stale]") && previousContent?.matches("[data-market-content]")) {
        status.remove();
        previousContent.remove();
        existingNav.insertAdjacentHTML("afterend",content);
        root.setAttribute("aria-busy","false");
      } else {
        set(nav + content);
      }
      for (const group of root.querySelectorAll("details[data-market-disclosure]")) {
        if (openFolds.has(group.dataset.marketDisclosure)) group.open = true;
        if (focusedFold === group.dataset.marketDisclosure) group.querySelector("summary").focus({preventScroll:true});
      }
      const list = root.querySelector(".market-compact");
      if (list && scrollLeft) list.parentElement.scrollLeft = scrollLeft;
      const searchForm = root.querySelector(filterForm);
      if (draft && searchForm) {
        for (const [name,value] of draft) {
          const field = searchForm.elements.namedItem(name);
          if (field) field.value = value;
        }
        searchForm.dataset.filterDraft = "";
      }
      bind();
      if (focusedControl) document.getElementById(focusedControl)?.focus({preventScroll:true});
      if (opportunityView) {
        refreshDue = false;
        ageOpportunityFacts();
      }
      if (nextWatch) {
        watchData = watchSnapshot = nextWatch;
        scheduleWatchChange();
        pollBook();
      }
      rendered = true;
    } catch (error) {
      loadError(error);
    }
  }
  render();
}

export function tick(ctx, root) {
  if (active()) ctx.updateMonitorChrome();
  if (!active() || !session || !liveViews.has(ctx.state.route.name) || document.hidden || Date.now() - lastUpdate < 45_000) return;
  if (deferRefresh(root)) return;
  mount(ctx,root,ctx.state.route,{background:true});
}
