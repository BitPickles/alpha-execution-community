import { esc } from "./ui.mjs";

const endpoint = "/api/live/original-reads";
const time = value => new Date(value).toLocaleString("zh-CN", { timeZone:"Asia/Shanghai", hour12:false }) + " 北京时间";
const venues = { bitget:"Bitget", gate:"Gate" };
const statusNames = { ACCEPTED:"挂单中", PARTIALLY_FILLED:"部分成交", FILLED:"全部成交",
  CANCELED:"已撤单", REJECTED:"已拒绝", EXPIRED:"已过期" };
const failures = { GROUP_CHANGED:"本组状态或后台版本已变化。请刷新后选择当前待处理组。",
  READ_ONLY_PREFLIGHT_REQUIRED:"已安装运行器的只读前置条件未满足。本次未查询交易所。",
  INSTALLED_BUILD_REQUIRED:"本机已安装的交易后台与本组版本待核验。",
  LOCAL_KEYCHAIN_REQUIRED:"未能取得本机钥匙串授权。",
  WORKSPACE_CREDENTIALS_REQUIRED:"本组原有凭据或核验结果已变化。请在账户页核对这两把 API，再回本组查询。",
  NATIVE_LEDGER_REQUIRED:"本机账本中的账户、委托或回执身份待核验。",
  PROTECTED_READER_UNAVAILABLE:"本机受保护的只读程序未能完成核验。" };

export function originalReadFailureText(reason) {
  return failures[reason] ?? failures.PROTECTED_READER_UNAVAILABLE;
}

function permissionText(venue, permission, now) {
  if (!permission?.atMs || permission.atMs > now && permission.freshness !== "LAST_OBSERVED" ||
      permission.validUntilMs !== permission.atMs + 30000)
    return null;
  const label = {
    VERIFIED:venue === "bitget" ? "已确认 UTA 管理及交易权限" : "已确认 OPENAI_USDT 现货读写、币对和 IP 限制",
    READ_ONLY:venue === "bitget" ? "该 Key 仅有只读权限" : "该 Key 的现货权限为只读",
  }[permission.state];
  if (!label) return null;
  const history = now > permission.validUntilMs || permission.freshness === "LAST_OBSERVED";
  return (history ? "上次核验 · " : "") + label +
    " · " + time(permission.atMs);
}

function missing(proof) {
  if (proof.state === "LOCAL_RECEIPT_CONFLICT") return "交易所回报与本机已入账的原单或成交冲突 · " + time(proof.atMs);
  const http = proof.httpStatus ? "，HTTP " + proof.httpStatus : "";
  return proof.atMs ? "未取得可确认的证据" + http + " · " + time(proof.atMs) : "尚无本次采样";
}

export function originalReadRows(receipt, now = Date.now()) {
  const rows = [];
  if (receipt?.status !== "OBSERVED") return rows;
  for (const [key, name] of Object.entries(venues)) {
    const venue = receipt.venues[key];
    rows.push([name + " 账户", venue.account.state === "VERIFIED" ? "已核对绑定账户 · " + time(venue.account.atMs) : missing(venue.account)]);
    const permission = permissionText(key, venue.permission, now);
    if (permission) rows.push([name + " Key 权限", permission]);
    if (!venue.orders.length) rows.push([name + " 原单", "本组账本未记录该交易所的委托。"]);
    for (const [index, leg] of venue.orders.entries()) {
      const title = name + (venue.orders.length > 1 ? " " + (index + 1) : "") + (leg.side === "BUY" ? " 买单" : " 卖单");
      const keyLabel = leg.queryBy === "VENUE_ID" ? "按交易所订单号" : "按原始客户订单号";
      let text;
      if (leg.order.state === "VERIFIED")
        text = keyLabel + "核对 · " + (statusNames[leg.order.status] ?? "已受理") + "，累计 " +
          leg.order.filledQuantity + (key === "gate" ? " OPENAI" : " PREOPAI") + " · " + time(leg.order.atMs);
      else if (leg.order.state === "NOT_DISPATCHED") text = "本组原生账本记录为尚未发送。";
      else if (leg.order.state === "LOCAL_ID_CONFLICT") text = "本机原单与已保存的回执身份冲突，未向交易所查询。";
      else text = (leg.queryBy ? keyLabel + "查询，" : "") + missing(leg.order);
      rows.push([title, text]);
      rows.push([name + " 逐笔成交", leg.fills.state === "VERIFIED" ?
        leg.fills.count + " 笔，与该原单累计成交量一致 · " + time(leg.fills.atMs) : missing(leg.fills)]);
    }
  }
  return rows;
}

export function bindOriginalReads(panel, access) {
  const button = panel.querySelector("[data-read-original-now]");
  const install = panel.querySelector("[data-install-read-component]");
  const state = panel.querySelector("[data-read-original-status]");
  const facts = panel.querySelector("[data-read-original-facts]");
  let group, revision, enabled, receipt, message, request, loading, unresolved, nextRead = 0, generation = 0;
  let component;
  const headers = { Authorization:"Bearer " + access };
  const storageKey = () => "m4-original-read/" + group + "/" + revision;
  function previousRequest() {
    try {
      const saved = sessionStorage.getItem(storageKey());
      return /^[a-f0-9]{32}$/.test(saved) ? saved : null;
    } catch { return null; }
  }
  const match = data => data && data.group === group && data.sourceRevision === revision &&
    /^[a-f0-9]{32}$/.test(data.id) && (!request || data.id === request || data.requestedId === request);
  function follow(data) {
    if (request && data?.requestedId === request && data.id !== request) {
      request = data.id;
      try { sessionStorage.setItem(storageKey(), request); } catch { /* Bound in this window. */ }
    }
  }

  function show() {
    button.hidden = !enabled || component?.state !== "READY";
    install.hidden = !enabled || component?.state !== "INSTALL_REQUIRED";
    install.disabled = loading === "post" || component?.phase === "INSTALLING";
    button.disabled = Boolean(loading === "post" || receipt?.status === "CHECKING");
    const summaries = {
      CHECKING:"等待本机确认或交易所回执。可关闭面板，稍后查看。",
      CANCELLED:"已取消本次核验，未取得新的交易所证据。",
      INTERRUPTED:"工作台在核验期间重启，本次缺少完整回执，可重新核验。",
      OBSERVED:receipt?.finishedAtMs ? "本次核验完成 · " + time(receipt.finishedAtMs) + " · 后台 " + receipt.sourceRevision.slice(0, 8) : "",
      UNAVAILABLE:originalReadFailureText(receipt?.reason) + " 本次缺少交易所回执。",
    };
    const setup = component?.state === "INSTALL_REQUIRED" ? ({INSTALLING:"请在系统弹窗中确认安装只读组件。",
      CANCELLED:"已取消安装。",UNAVAILABLE:"本机未能封存已核对的组件版本。"}[component.phase] ??
      "首次使用请安装只读组件，随后可核验本组的账户、委托与成交。") :
      component?.state === "UNVERIFIED" ? "本机的只读组件无法验证，需要核对受保护的安装状态。" : "";
    state.textContent = message || summaries[receipt?.status] || setup || (group ?
      "可核对两地账户、Key 权限、原单和逐笔成交。" : "");
    facts.innerHTML = originalReadRows(receipt).map(([title, detail]) =>
      "<div><dt>" + esc(title) + "</dt><dd>" + esc(detail) + "</dd></div>").join("");
  }

  async function refresh(force = false) {
    if (!group || !panel.open || loading || !force && Date.now() < nextRead) return;
    const turn = generation;
    loading = "get";
    try {
      const path = endpoint + "/" + group + "/" + revision + (request ? "/" + request : "");
      const reply = await fetch(path, { headers, cache:"no-store", redirect:"error", signal:AbortSignal.timeout(5000) });
      if (!reply.ok) throw Error();
      const body = await reply.json();
      if (generation !== turn) return;
      if (body.receipt !== null && !match(body.receipt)) throw Error();
      receipt = body.receipt;
      follow(receipt);
      component = body.component;
      unresolved = Boolean(request && !receipt);
      message = unresolved ? "未查到这个请求的回执，可重新提交同一请求。" : null;
      nextRead = Date.now() + (receipt?.status === "CHECKING" || component?.phase === "INSTALLING" ? 1500 : 15000);
    } catch {
      if (generation === turn) {
        message = "本次核验记录暂时无法读取。";
        nextRead = Date.now() + 5000;
      }
    } finally {
      if (generation === turn) { loading = false; show(); }
    }
  }

  install.addEventListener("click", async () => {
    if (!enabled || install.disabled || component?.state !== "INSTALL_REQUIRED") return;
    const turn = ++generation;
    loading = "post"; message = "等待本机确认安装。"; show();
    try {
      const reply = await fetch(endpoint + "/component", { method:"POST", cache:"no-store", redirect:"error",
        signal:AbortSignal.timeout(6500), headers:{...headers, "Content-Type":"application/json"},
        body:JSON.stringify({id:crypto.randomUUID().replaceAll("-", ""), group, sourceRevision:revision}) });
      const result = await reply.json();
      if (generation !== turn) return;
      if (result.state) component = result;
      message = reply.ok ? null : (failures[result.status] ?? "当前无法开始安装。");
    } catch { if (generation === turn) message = "安装回执暂时无法读取。"; }
    finally { if (generation === turn) { loading = false; nextRead = 0; show(); void refresh(); } }
  });
  button.addEventListener("click", async () => {
    if (!enabled || component?.state !== "READY" || loading === "post" || receipt?.status === "CHECKING") return;
    const turn = ++generation;
    if (!unresolved || !request) request = crypto.randomUUID().replaceAll("-", "");
    try { sessionStorage.setItem(storageKey(), request); } catch { /* The request remains bound in this window. */ }
    unresolved = true;
    loading = "post";
    receipt = null;
    message = "正在请求本机只读核验。";
    show();
    try {
      const reply = await fetch(endpoint, { method:"POST", cache:"no-store", redirect:"error", signal:AbortSignal.timeout(6500),
        headers:{...headers, "Content-Type":"application/json"}, body:JSON.stringify({id:request, group, sourceRevision:revision}) });
      const data = await reply.json();
      if (generation !== turn) return;
      if (reply.ok && match(data)) { receipt = data; follow(data); unresolved = false; message = null; }
      else {
        message = data.status === "READ_IN_PROGRESS" ? "已有一项原单核验正在进行。" :
          failures[data.status] ?? "未能确认本机核验请求。";
      }
    } catch { if (generation === turn) message = "请求回执暂时无法读取，正在查询已提交的记录。"; }
    finally { if (generation === turn) { loading = false; nextRead = Date.now() + 1200; show(); } }
  });
  panel.addEventListener("toggle", () => { if (panel.open) void refresh(true); });
  return (target, currentRevision, available) => {
    if (group !== target || revision !== currentRevision) {
      ++generation;
      group = target; revision = currentRevision;
      request = group && revision ? previousRequest() : null;
      unresolved = Boolean(request); receipt = message = component = null; loading = false; nextRead = 0;
    }
    enabled = available;
    show();
    void refresh();
  };
}
