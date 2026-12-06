import {badge, confirmChange, empty, esc, fmt, heading, link, panel, time, urlId, venueNames as venues} from "./ui.mjs";
import {confirmDashboardAction, dashboardAccess, dashboardFetch} from "./dashboard-auth.mjs";
import {credentialForDraft, noteNewCredential, pickNewCredential} from "./live-strategies.mjs";

const prefix = "/api/account-center/v1/";
const pages = new Set(["account-center", "account-management", "account-detail"]);
const permissionDocs = {
  binance:"https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/account#get-api-key-permission-user_data",
  gate:"https://www.gate.com/docs/developers/apiv4/en/account/#query-all-main-account-key-information",
  bybit:"https://bybit-exchange.github.io/docs/v5/user/apikey-info",
  okx:"https://www.okx.com/docs-v5/en/#overview-api-key-api-key-permissions",
  hyperliquid:"https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint",
  aster:"https://asterdex.github.io/aster-api-website/asterCode/endpoints/#get-agents-user_data",
};
const profiles = {standard:"标准账户", unified:"统一账户", address:"地址观察"};
const fields = {apiKey:"API Key", secret:"Secret Key", passphrase:"Passphrase", walletAddress:"账户地址", privateKey:"交易所 API Agent 私钥"};
const walletNames = {spot:"现货", funding:"资金账户", perpetual:"永续合约", unified:"统一账户", margin:"保证金账户"};
const fixtureValues = {apiKey:"fixture-main-a", secret:"fixture-secret", passphrase:"fixture-passphrase",
  walletAddress:"0x" + "0".repeat(38) + "a1", privateKey:"0x" + "0".repeat(63) + "1"};
const errorLabels = {
  AUTH_INVALID:"交易所认证失败，请核对 API Key 与 Secret Key。",
  AUTH_SCOPE_UNCONFIRMED:"交易所回执未能确认这组凭据的权限。",
  PASSPHRASE_INVALID:"Passphrase 校验失败，请核对交易所设置。",
  IP_RESTRICTED:"交易所拒绝当前出口 IP，请核对 API 白名单。",
  PERMISSION_DENIED:"交易所拒绝了本次读取请求。",
  RATE_LIMIT:"交易所正在限流，请稍后再试。",
  UNAVAILABLE:"账户数据暂不可用，请稍后重试。",
  UNSUPPORTED:"该账户类型的部分数据暂不支持。",
  INVALID_RESPONSE:"交易所返回的数据格式暂无法核验。",
  WRITE_PERMISSION:"检测到写入权限，请使用独立的只读凭据。",
};
const statusLabels = {
  UNVERIFIED:["UNKNOWN","待验证"], CONNECTED:["HEALTHY","已连接"], NOT_QUERIED:["UNKNOWN","尚未查询"],
  PARTIAL:["PARTIAL","部分数据"], STALE:["STALE","历史数据"], ERROR:["UNAVAILABLE","查询失败"],
  DISABLED:["DISABLED","已停用"], CURRENT:["FRESH","查询成功"],
  OBSERVE_ONLY:["INFO","观察参考"], REVIEW_ONLY:["INFO","权限参考"],
  BLOCKED_CREDENTIAL:["UNAVAILABLE","凭据不可用"], NEEDS_REVIEW:["PENDING","参考待更新"],
  VERIFIED:["HEALTHY","验证成功"], FAILED:["UNAVAILABLE","验证失败"],
};
let info, current = null;
const connectStorageKey = "alpha-account-connect-pending-v1";
let pendingConnectKey = null;

function connectRequestKey() {
  if (pendingConnectKey) return pendingConnectKey;
  try {
    pendingConnectKey = sessionStorage.getItem(connectStorageKey);
  } catch { /* memory fallback */ }
  if (pendingConnectKey) return pendingConnectKey;
  pendingConnectKey = crypto.randomUUID();
  try {
    sessionStorage.setItem(connectStorageKey,pendingConnectKey);
  } catch { /* memory fallback */ }
  return pendingConnectKey;
}

function clearConnectRequest() {
  pendingConnectKey = null;
  try {
    sessionStorage.removeItem(connectStorageKey);
  } catch { /* memory fallback */ }
}

export const active = () => info?.enabled === true;
export const availability = () => info === undefined ? "loading" : active() ? "enabled" : "disabled";
export const isPage = name => pages.has(name);

export async function initialize(callback) {
  try {
    const response = await dashboardFetch(prefix + "info", {signal:AbortSignal.timeout(5000)});
    info = response.ok ? await response.json() : null;
  } catch { info = null; }
  callback();
}

export function detach() {
  current?.abort();
  current = null;
}

const display = (map, value, fallback = "未知") => Object.hasOwn(map, value) ? map[value] : fallback;
const array = value => Array.isArray(value) ? value : [];
const clock = value => Number.isSafeInteger(value) && value > 0 ? time(new Date(value)) : "未知";
const venueName = venue => display(venues, venue);
const profileName = profile => display(profiles, profile, "账户");
const modeName = mode => ({FIXTURE:"模拟数据", PRIVATE_READONLY:"私有只读"})[mode] ?? "状态未知";
const accountEnvironment = mode => ({FIXTURE:"本机模拟", PRIVATE_READONLY:"交易所正式环境"})[mode] ?? "环境待核对";
const cacheSource = mode => ({FIXTURE:"本机模拟账户缓存", PRIVATE_READONLY:"交易所只读账户缓存"})[mode] ?? "账户来源待核验";
const managementSource = mode => ({FIXTURE:"本机模拟账户配置", PRIVATE_READONLY:"本机账户配置"})[mode] ?? "账户来源待核验";
const detailPath = (id, from = "") => "#account-detail/" + urlId(id) + (from ? "/" + from : "");
const err = item => display(errorLabels, item?.error_code, item?.error || "");
const scalar = (value, unit = "", digits = 8) => value === null || value === undefined
  ? "未知" : fmt(value, unit, digits);
const stateTag = status => badge(...display(statusLabels, status, ["UNKNOWN","待核验"]));
const option = (value, label, selected = false) => `<option value="${esc(value)}"${selected ? " selected" : ""}>${esc(label)}</option>`;
const fold = (title, id, body, open = false) => `<details class="account-fold" data-account-fold="${esc(id)}"${open ? " open" : ""}>
  <summary>${title}</summary><div class="account-fold-body">${body}</div></details>`;
const action = (title, name, id = "") => `<button type="button" data-account-action="${esc(name)}"${id ? ` data-account-target="${esc(id)}"` : ""}>${esc(title)}</button>`;
const message = text => `<p class="account-message" role="status" data-account-message>${esc(text ?? "")}</p>`;

function table(labels, rows, title) {
  return `<div class="account-scroll" role="region" aria-label="${esc(title)}" tabindex="0">
    <table class="account-table"><thead><tr>${labels.map(label => `<th scope="col">${esc(label)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(row => `<tr>${row.map(value => `<td>${value}</td>`).join("")}</tr>`).join("")}</tbody></table>
  </div>`;
}

const assetStatus = account => account.asset_status ?? (account.last_success_at
  ? account.status === "CONNECTED" ? "CURRENT" : account.status : "NOT_QUERIED");
const connectionStatus = account => account.connection_status ?? account.status;
const accountError = (account, assets) => assets || !Object.hasOwn(account, "connection_status") ? err(account)
  : err({error_code:account.connection_error_code, error:account.connection_error});
const eligibleAccounts = (accounts, selection) => accounts.filter(account => account.asset_query_available
  && (!selection || account.id === selection));

function refreshScopeNote(accounts, selection) {
  const eligible = eligibleAccounts(accounts,selection);
  if (!eligible.length) return "请在设置中检查 API。";
  if (!selection && eligible.length < accounts.length) {
    return `将查询 ${eligible.length} 个可用账户，另有 ${accounts.length - eligible.length} 个当前不可查询。`;
  }
  return "";
}

function refreshForm(accounts, selection, workbench = false) {
  if (!accounts.length) return `<p class="account-muted">添加账户后即可查询资产。${link("前往设置","#account-management")}</p>`;
  return `<form method="post" class="account-query-form" data-account-form="asset-refresh"${workbench ? ' aria-describedby="account-query-note"' : ""}>
    <label>${workbench ? "刷新范围" : "查询账户"}<select name="account_id">
      <option value="">全部账户</option>${accounts.map(account =>
        `<option value="${esc(account.id)}"${account.id === selection ? " selected" : ""}>${esc(account.name)} · ${esc(venueName(account.venue))}</option>`).join("")}
    </select></label>
    <button type="submit" class="button-primary"${eligibleAccounts(accounts,selection).length ? "" : " disabled"}>刷新资产</button>
    ${workbench ? `<p class="account-query-note account-muted" id="account-query-note" aria-live="polite" data-account-query-note>${refreshScopeNote(accounts,selection)}</p>` : ""}
  </form>${workbench || accounts.some(account => account.asset_query_available) ? "" :
    `<p class="account-muted">API 具有读取权限后即可查询。${link("前往设置","#account-management")}</p>`}`;
}

const moneyList = rows => array(rows).filter(row => row?.amount != null)
  .map(row => scalar(row.amount,row.currency)).join(" + ") || "未取得";

function loanView(rows, detail = false) {
  if (!array(rows).length) return "借贷数据未取得";
  const scope = {cross:"全仓", isolated:"逐仓", loan:"独立借贷", uta_margin:"统一账户保证金借款", account_margin:"账户保证金借款"};
  const terms = {current:"活期", fixed:"定期"};
  const states = {none:"暂无借款", unavailable:"未取得", partial:"结果不完整", not_applicable:"不适用"};
  return array(rows).map(row => {
    const label = [scope[row.scope] ?? "借贷", terms[row.term], row.instrument].filter(Boolean).map(esc).join(" · ");
    if (row.status !== "observed") return `<div>${label} · ${esc(states[row.status] ?? "未知")}</div>`;
    return `<div>${label} · 负债 ${moneyList([row.debt])} · 当前质押率 ${row.ltv_pct == null ? "未取得" : scalar(row.ltv_pct,"%")}
      ${row.liquidation_pct != null ? " · 清算线 " + scalar(row.liquidation_pct,"%") : row.scope === "loan" ? " · 清算线未取得" : ""}
      ${detail ? `<small>抵押品 ${moneyList([row.collateral])} · ${esc(row.source)}${row.liquidation_source ? " · 清算线来源 " + esc(row.liquidation_source) : ""}</small>` : ""}</div>`;
  }).join("");
}

function strategyPositions(account,catalogue) {
  if (!catalogue) return "";
  const rows = [];
  for (const strategy of [...array(catalogue.strategies),...array(catalogue.archivedStrategies)]) {
    const snapshot = strategy.execution;
    if (!Number.isFinite(snapshot?.validUntilMs) || snapshot.validUntilMs < Date.now()) continue;
    for (const position of array(snapshot.positions)) {
      const market = strategy.legs.find(leg => leg.accountId===account.id &&
        (leg.marketId || [leg.venue,leg.product==="SPOT"?"SPOT":"PERP",leg.symbol].join("/"))===position.marketId);
      if (!market) continue;
      rows.push(`<li>${link(strategy.name,"#live-strategies/"+urlId(strategy.id),"text-link")}${strategy.archivedAt!=null?" · 已归档":""}
        <small>${esc(market.symbol)} · ${position.side==="BUY"?"净买入":"净卖出"} ${esc(position.quantity)}</small></li>`);
    }
  }
  return rows.length ? fold("策略仓位归属","positions-"+account.id,`<ul class="account-attribution">${rows.join("")}</ul>`):"";
}

export function overviewView(data, owner = false, selection = "", workbench = false, catalogue = null) {
  const accounts = array(data.accounts);
  const venues = new Map();
  for (const account of accounts) {
    if (!venues.has(account.venue)) venues.set(account.venue, []);
    venues.get(account.venue).push(account);
  }
  const totals = new Map(array(data.venues).map(row => [row.venue,row]));
  const cards = [...venues].map(([venue, entries]) => {
    const accountCards = entries.map(account => {
    const h = account.holdings ?? {}, valuation = account.valuation ?? {};
    const state = stateTag(assetStatus(account));
    const nativeEquity = moneyList(h.equity);
    const equity = valuation.total != null ? scalar(valuation.total,valuation.currency,2) : nativeEquity;
    const positions = h.position_count == null ? "未取得" : h.position_count ? h.position_count + " 项" : h.positions_complete ? "当前空仓" : "持仓数据不完整";
    return `<article class="account-position-card"><header><h3>${esc(account.name)}</h3>${state}</header>
      <dl class="account-facts"><div><dt>账户权益</dt><dd>${equity}</dd></div><div><dt>可用资金</dt><dd>${moneyList(h.available)}</dd></div>
      <div><dt>实际持仓</dt><dd>${positions}</dd></div></dl>
      <div class="account-risk">${h.known_debt_value ? `<strong>已读负债折合 ${moneyList([h.known_debt_value])}</strong>`
        : array(h.debt_valuation?.missing).length ? `<strong>负债折合未取得</strong><small>缺少同期汇率 · ${h.debt_valuation.missing.map(esc).join("、")}</small>` : ""}
        ${loanView(h.loans)}</div>
      ${array(h.maintenance).length ? `<p>维持保证金 · ${moneyList(h.maintenance)}</p>` : ""}
      ${strategyPositions(account,catalogue)}
      <footer>${h.observed_at ? esc(clock(h.observed_at)) + " 北京时间" : "尚无资金快照"}
        ${link("查看余额与持仓",detailPath(account.id,"overview"),"text-link")}</footer></article>`;
    }).join("");
    const total = totals.get(venue);
    if (entries.length < 2 || !total) return panel(venueName(venue),accountCards);
    const summary = `<dl class="account-facts"><div><dt>已读账户权益</dt><dd>${moneyList(total.equity)}</dd></div>
      <div><dt>已读可用资金</dt><dd>${moneyList(total.available)}</dd></div><div><dt>已读负债折合</dt><dd>${moneyList(total.known_debt_value)}${total.loan_coverage_partial ? " · 数据不完整" : ""}</dd></div></dl>`;
    return panel(venueName(venue),(total.partial ? "<p>资金数据不完整</p>" : "") + summary + fold("查看 " + entries.length + " 个账户","holdings-" + venue,accountCards));
  }).join("");
  return heading("持仓","",link("API 设置","#account-management","button"))
    + (owner ? refreshForm(accounts,selection,workbench) : "")
    + (cards || empty("暂无已连接账户","在设置中添加交易所 API 即可查询余额和持仓。"));
}


function purposeNote(profile, mode, venue) {
  const prefix = mode === "FIXTURE" ? "请使用测试资料。" : "";
  if (profile?.id === "address") return prefix + "输入主账户、子账户或金库的公开地址。保存时查看余额和持仓。";
  const hint = {
    binance: "使用 HMAC Key，按现货、合约和资金开关分别核验。",
    bitget: profile?.id === "unified" ? "统一账户按读写类型和权限组核验，管理权限涉及站内划转。" : "经典账户按这把 Key 的现货和合约下单权限分别核验。",
    gate: "分别核验这把 Key 的现货和永续读写授权。",
    bybit: "使用 Bybit 国际站统一交易账户的 HMAC Key。只读模式与各市场的下单授权分别核验。",
    okx: "使用 OKX 国际站正式账户的 Key。OKX 的交易权限同时允许资金划转。",
    aster: "输入主钱包地址和 Aster API 钱包的专用私钥。工作台会核对授权地址及有效期。",
  }[venue] ?? "";
  return prefix + hint + "保存时核验账户、交易权限、余额、持仓和订单读取。";
}

function accountForm(catalog, mode, strategyVenue) {
  const supported = array(catalog.venues);
  const venue = supported.find(row => row.id === strategyVenue) ?? supported[0];
  const accountTypes = array(venue?.profiles);
  if (!accountTypes.length) return empty("暂无法添加账户", "交易所目录不可用。");
  const inputs = materialInputs(accountTypes[0]);
  return `<form class="account-form" method="post" autocomplete="off" data-account-form="connect">
    <label>交易所<select name="venue" required>${supported.map(row => option(row.id, row.name, row.id === venue.id)).join("")}</select></label>
    <label>账户类型<select name="profile" required>${accountTypes.map(row => option(row.id, row.label)).join("")}</select></label>
    <label>账户名称<input name="name" required maxlength="80" autocomplete="off"></label>
    <p class="account-muted" data-account-purpose-note>${purposeNote(accountTypes[0],mode,venue.id)}</p>
    <div class="account-materials" data-account-materials>${inputs}</div>
    <p class="account-muted">连接环境 · ${accountEnvironment(mode)}</p>
    <div class="actions">${mode === "FIXTURE" ? action("填入测试凭据","sample") : ""}
    <button type="submit" class="button-primary"${inputs ? "" : " disabled"}>保存并测试连接</button></div>
  </form>`;
}

function managementView(data, catalog, owner, allowMaterial, workbench = false, strategyVenue) {
  const accounts = array(data.accounts);
  const cards = accounts.flatMap(account => {
    const credentials = array(account.credentials);
    if (!credentials.length) return [`<article class="account-api-card"><h3>${esc(account.name)}</h3>
      <p>尚无 API</p>${link("录入 API",detailPath(account.id,"credential"))}</article>`];
    return credentials.map(row => {
      const checks = row.verification_checks ?? {};
      const auth = credentialAuthentication(row,account.venue === "gate",checks,account.venue === "hyperliquid");
      const valid = row.verification === "VERIFIED" && row.state === "ACTIVE";
      const trade = tradeVerification(account.venue,valid ? row.permissions : {},valid ? checks : {},"未确认");
      const status = row.state === "DISABLED" ? "已停用" : auth[1];
      const [reads] = readResult(checks.balances,account.venue,"未取得");
      const scope = account.profile === "address" ? "公开地址" : trade.summary;
      const scopeNote = account.venue === "gate" && row.state === "ACTIVE" && auth[0] === "passed"
        && trade.details.some(([, ,state]) => state === "unknown")
        ? "Gate 未返回完整的交易权限明细。策略沿用这组 API 的核验记录。" : "";
      const href = detailPath(account.id,"credential") + "/" + urlId(row.id);
      return `<article class="account-api-card"><header><h3>${esc(account.name)} · ${esc(row.label)}</h3>
        <span>${checkIcon(row.state === "DISABLED" ? "unknown" : auth[0])}${esc(status)}</span></header>
        <small>${esc(venueName(account.venue))} · ${esc(profileName(account.profile))}</small>
        <dl><div><dt>余额读取</dt><dd>${esc(reads)}</dd></div><div><dt>交易权限</dt><dd>${esc(scope)}</dd></div></dl>
        ${scopeNote ? `<p class="account-muted">${esc(scopeNote)}</p>` : ""}
        ${row.error ? `<p class="account-caution">${esc(row.error)}</p>` : ""}
        <footer><small>${row.verified_at || checks.checked_at ? "最近核验 " + esc(clock(checks.checked_at ?? row.verified_at)) : "尚未核验"}</small>
        ${link("管理这组 API",href,"text-link")}</footer></article>`;
    });
  });
  return heading("设置","")
    + (allowMaterial ? fold("添加交易所 API","account-add",accountForm(catalog,data.mode,strategyVenue),Boolean(strategyVenue) || !accounts.length) : "")
    + panel("交易所 API",cards.length ? `<div class="account-api-grid">${cards.join("")}</div>` : empty("尚未录入 API"));
}

function accountId(value) {
  const displayId = value.length > 18 ? "尾号 " + value.slice(-8) : value;
  return `<span class="account-id" title="${esc(value)}">${esc(displayId)}</span>`;
}

function identityView(account, valuation, assets = false) {
  const identity = account.identity ?? {};
  const kind = {main:"主账户", sub:"子账户", unknown:"账户归属未核验"}[identity.kind] ?? "账户归属未核验";
  const issue = accountError(account,assets);
  return `<dl class="account-facts"><div><dt>${assets ? "数据状态" : "连接状态"}</dt>
    <dd>${stateTag(assets ? assetStatus(account) : connectionStatus(account))}</dd></div>
    ${assets ? `<div><dt>上次成功查询</dt><dd>${account.last_success_at ? esc(clock(account.last_success_at)) : "—"}</dd></div>
    ${(account.last_attempt_at ?? 0) > (account.last_success_at ?? 0)
      ? `<div><dt>最近查询尝试</dt><dd>${esc(clock(account.last_attempt_at))}</dd></div>` : ""}` : ""}
    ${valuation ? `<div><dt>账户净资产</dt><dd>${scalar(valuation.total,valuation.currency,2)}
      ${valuation.total == null && valuation.known_total != null ? `<small>已估值部分 ${scalar(valuation.known_total,valuation.currency,2)}</small>` : ""}</dd></div>` : ""}
    <div><dt>交易所账户</dt><dd>${esc(kind)}${identity.uid ? " · " + accountId(identity.uid) : ""}</dd></div>
    ${identity.parent_uid ? `<div><dt>所属主账户</dt><dd>${accountId(identity.parent_uid)}</dd></div>` : ""}</dl>
    ${issue ? `<p class="account-caution" role="status">${esc(issue)}</p>` : ""}`;
}

function liquidationDistance(row) {
  const mark = Number(row.mark_price), liquidation = Number(row.liquidation_price);
  if (!(mark > 0 && liquidation > 0) || !["long","short"].includes(row.side)) return "未取得";
  const distance = (row.side === "long" ? mark-liquidation : liquidation-mark) / mark;
  return scalar(100 * distance,"%");
}

function snapshotView(snapshot) {
  if (!snapshot) return panel("账户资产", empty("尚无资产记录", "刷新后显示交易所返回的资产和持仓。"));
  const warnings = array(snapshot.warnings);
  const positions = array(snapshot.positions);
  const loans = array(snapshot.loans);
  const positionGap = warnings.some(warning => warning.startsWith("POSITIONS_"));
  const wallets = array(snapshot.wallets);
  const observed = snapshot.observed_at ?? snapshot.last_success_at;
  const quality = snapshot.stale ? "STALE" : snapshot.status;
  return `${panel("账户资产", `<div class="account-strip">${stateTag(quality)}
      <span>采集时间 ${esc(clock(observed))} · 北京时间</span>
      <span>${esc(snapshot.source || "来源待核验")}${snapshot.source_at ? " · 源数据 " + esc(clock(snapshot.source_at)) : ""}</span>
      <span>${snapshot.verified === true ? "账户归属已核验" : "账户归属待核验"}</span>
    </div>
    ${snapshot.stale ? '<p class="account-caution">以下资产与持仓为上次可信记录。</p>' : ""}
    ${loans.length ? fold("负债与质押率","account-loans",loanView(loans,true)) : ""}
    ${wallets.length ? wallets.map(walletView).join("") : empty("钱包数据未知")}
    ${warnings.length ? fold("数据来源与缺口", "snapshot-warnings",
      `<ul>${[...new Set(warnings.map(warningName))].map(warning => `<li>${esc(warning)}</li>`).join("")}</ul>`) : ""}`)}
    ${panel("持仓", (positionGap ? '<p class="account-caution">持仓数据未完整返回。</p>' : "") +
      (positions.length ? fold("查看 " + positions.length + " 项持仓", "positions",
      table(["合约", "方向", "数量", "名义价值", "保证金", "维持保证金", "标记价", "强平价", "距强平", "未实现盈亏", "来源与时间"], positions.map(row => [
        esc(row.symbol), esc(({long:"多", short:"空", LONG:"多", SHORT:"空"})[row.side] ?? row.side ?? "未知"),
        scalar(row.quantity, row.quantity_unit), scalar(row.notional, row.notional_currency), scalar(row.margin, row.currency),
        scalar(row.maintenance_margin,row.currency), scalar(row.mark_price), scalar(row.liquidation_price),
        liquidationDistance(row), scalar(row.unrealized_pnl, row.currency), `${esc(row.source || "未知")}${row.source_at ? `<small>${esc(clock(row.source_at))} 北京时间</small>` : ""}`,
      ]), "账户持仓")) : positionGap ? "" : empty("未返回可显示的持仓")))}`;
}

const warningLabels = {
  IDENTITY_UNVERIFIED:"交易所未提供可核验的账户标识",
  WALLET_PARTIAL:"钱包字段不完整",
  POSITIONS_UNSUPPORTED:"持仓查询暂不支持",
  POSITIONS_UNAVAILABLE:"交易所暂未返回持仓数据",
  POSITIONS_PAGINATION_LIMIT:"持仓仅返回部分页",
  PERMISSIONS_UNKNOWN:"交易所未提供可核验的权限信息",
};
const warningName = warning => display(warningLabels, warning, "账户数据覆盖不完整");

function walletView(wallet) {
  const rows = array(wallet.assets);
  const label = display(walletNames, wallet.kind, "其他钱包");
  const quality = ({ok:"已读取", partial:"部分数据", unsupported:"不支持", error:"查询失败"})[wallet.state] ?? "未知";
  const count = {BALANCES:"按钱包净余额计入", EQUITY:"按账户权益计入", EXCLUDED:"明细参考"}[wallet.count_mode];
  const parts = [quality, wallet.source || "来源待核验", wallet.source_at ? clock(wallet.source_at) + " 北京时间" : "",
    ["ok","partial"].includes(wallet.state) ? count : ""].filter(Boolean);
  const history = wallet.history_at ? "历史数据 · " + clock(wallet.history_at) : "";
  const metric = wallet.equity?.amount != null && !history ? ` <small>账户权益</small><b>${scalar(wallet.equity.amount, wallet.equity.currency)}</b>` : "";
  const qty = rows.length ? `<small>${rows.length} 项资产</small>` : "";
  const content = `<p class="account-muted">${esc(parts.join(" · "))}</p>
    ${history ? `<p class="account-caution">${esc(history)} 北京时间</p>` : ""}
    ${rows.length ? table(["币种", "钱包余额", "可用", "冻结或占用", "负债", "未实现盈亏", "权益", "保证金"],
      rows.map(row => [esc(row.asset), scalar(row.total), scalar(row.available), scalar(row.locked), scalar(row.debt),
        scalar(row.unrealized_pnl), scalar(row.equity), scalar(row.margin)]), label + "资产") : empty("本次未返回资产明细")}`;
  return fold(`${esc(label)}${metric} ${qty} <small>${esc(history ? "查询失败 · 历史数据" : quality)}</small>`, "wallet-" + wallet.kind, content);
}

function materialInputs(profile) {
  const required = array(profile?.fields);
  if (!required.length || required.some(key => !Object.hasOwn(fields, key))) return "";
  return required.map(key => `<label>${fields[key]}<input type="password" name="${key}" data-account-material
    maxlength="512" required autocomplete="new-password" autocapitalize="none" spellcheck="false"></label>`).join("");
}

const credentialOperationNames = {enable:"启用凭据", disable:"停用凭据", delete:"删除凭据"};
const replacementButton = credential => credential.state === "DISABLED" ? "保存替换" : "替换并复测";

function credentialChoices(credentials, operation) {
  if (operation === "enable") return credentials.filter(row => row.state === "DISABLED");
  if (operation === "disable") return credentials.filter(row => row.state === "ACTIVE");
  return credentials;
}

function credentialPicker(credentials) {
  return `<label>选择凭据<select name="credential_id" required>
    ${credentials.map(row => option(row.id,row.label)).join("")}</select></label>`;
}

function materialForm(profile, mode, venue, credentials = []) {
  const inputs = materialInputs(profile);
  if (!inputs) return empty("暂无法录入凭据", "此账户类型的录入字段不可用。");
  const credential = credentials[0];
  const purpose = credential ? (credentials.length > 1 ? credentialPicker(credentials)
    : `<input type="hidden" name="credential_id" value="${esc(credential.id)}">
      <p class="account-muted">${esc(credential.label)}</p>`)
    : `<label>凭据名称<input name="label" maxlength="80" required autocomplete="off"></label>`;
  return `<form method="post" autocomplete="off" class="account-form" data-account-form="${credential ? "replace" : "credential"}">
    ${purpose}<p class="account-muted" data-account-purpose-note>${purposeNote(profile,mode,venue)}</p>${inputs}
    <div class="actions">${mode === "FIXTURE" ? action("填入测试凭据","sample") : ""}
    <button type="submit" class="button-primary">${credential ? replacementButton(credential) : "保存并测试连接"}</button></div>
  </form>`;
}

const internalTransferAllowed = row => row.permissions?.source === "Bitget /api/v3/account/info"
  && row.verification_checks?.permissions === "OK" && (row.verification_checks.internal_transfer === "allowed"
    || (row.verification_checks.live_scope?.coverage === "UTA_TRADING" && row.verification_checks.live_scope.restricted));
const hasSensitivePermission = credential => credential.permissions?.withdraw === "allowed"
  || credential.permissions?.transfer === "allowed" || internalTransferAllowed(credential);

const checkSymbols = {passed:"✓", testing:"", unknown:"?", partial:"◐", failed:"×", disabled:"−"};
const checkIcon = state => `<span class="account-check-icon" data-check-state="${state}" aria-hidden="true">${checkSymbols[state]}</span>`;
const permissionState = value => ({allowed:"passed", denied:"disabled"})[value] ?? "unknown";

function checkList(label, rows) {
  return `<dl class="account-facts account-checklist" aria-label="${esc(label)}">${rows.map(([name,value,state]) =>
    `<div data-account-check="${esc(name)}"><dt>${checkIcon(state)}${esc(name)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>`;
}

const verificationLabels = {
  OK:"可读取", PARTIAL:"可读取，数据不完整", PERMISSION_DENIED:"未获准读取",
  AUTH_INVALID:"交易所拒绝凭据认证", AUTH_SCOPE_UNCONFIRMED:"回执未能确认权限",
  PASSPHRASE_INVALID:"交易所拒绝 Passphrase", IP_RESTRICTED:"交易所拒绝当前出口 IP",
  LOCAL_REQUEST_REJECTED:"系统未通过请求校验", RATE_LIMIT:"交易所限流",
  UNAVAILABLE:"暂未收到有效响应", UNSUPPORTED:"当前市场不支持此项查询", INVALID_RESPONSE:"返回的数据无法识别",
  UNCONFIRMED:"本次未能确认", NOT_APPLICABLE:"当前账户不适用", SETTLEMENT_NOT_OPEN:"结算账户未开通",
  ACCOUNT_PREREQUISITE:"主钱包未满足 Aster 入金前置条件", SIGNER_NOT_LISTED:"未找到当前 API 钱包授权",
  SIGNER_EXPIRED:"API 钱包授权已过期", ACCESS_BLOCKED:"访问被拦截，权限原因未确认",
  KEY_EXPIRED:"API Key 已过期",
  CLOCK_SKEW:"请求时间超出交易所窗口", ENVIRONMENT_MISMATCH:"API 所属环境不符",
  IDENTITY_UNVERIFIED:"账户身份待确认", IDENTITY_MISMATCH:"回执所指账户不一致",
};
const verificationMarkets = {...walletNames, perpetual:"USDT 永续",
  perpetual_usdc:"USDC 永续", perpetual_coin:"币本位永续", perpetual_usd1:"USD1 永续",option:"期权"};

function verificationState(outcome) {
  if (outcome === "OK") return "passed";
  if (outcome === "PARTIAL") return "partial";
  if (["NOT_APPLICABLE","SETTLEMENT_NOT_OPEN","UNSUPPORTED"].includes(outcome)) return "disabled";
  if (["PERMISSION_DENIED","AUTH_INVALID","IP_RESTRICTED","LOCAL_REQUEST_REJECTED","PASSPHRASE_INVALID",
    "IDENTITY_MISMATCH","SIGNER_EXPIRED","ENVIRONMENT_MISMATCH","KEY_EXPIRED"].includes(outcome)) return "failed";
  return "unknown";
}

function readMarketName(venue, kind) {
  const perpetual = {binance:"U 本位永续", hyperliquid:"永续合约", aster:"永续合约"};
  if (kind === "perpetual" && perpetual[venue]) return perpetual[venue];
  return display(verificationMarkets,kind,"其他市场");
}

function readResult(group, venue, emptyLabel) {
  const entries = Object.entries(group ?? {});
  if (!entries.length) return [emptyLabel,"unknown"];
  const applicable = entries.filter(([,outcome]) => !["NOT_APPLICABLE","SETTLEMENT_NOT_OPEN"].includes(outcome));
  if (!applicable.length) {
    return [entries.every(([,outcome]) => outcome === "SETTLEMENT_NOT_OPEN") ? "结算账户未开通" : "当前账户不适用","disabled"];
  }
  const outcomes = applicable.map(([,outcome]) => outcome);
  if (applicable.length < entries.length && outcomes.every(outcome => outcome === "OK")) {
    return [applicable.map(([kind]) => readMarketName(venue,kind)).join("、") + "可读","passed"];
  }
  if (new Set(outcomes).size === 1) return [display(verificationLabels,outcomes[0],"本次未能确认"),verificationState(outcomes[0])];
  const readable = applicable.filter(([,outcome]) => outcome === "OK");
  if (readable.length || outcomes.includes("PARTIAL")) {
    const groups = new Map();
    for (const [kind,outcome] of applicable) {
      const label = outcome === "OK" ? "可读" : display(verificationLabels,outcome,"本次未能确认");
      if (!groups.has(label)) groups.set(label,[]);
      groups.get(label).push(readMarketName(venue,kind));
    }
    return [[...groups].map(([label,markets]) => markets.join("、") + label).join("，"),"partial"];
  }
  return ["本次未读到数据",outcomes.some(outcome => verificationState(outcome) === "failed") ? "failed" : "unknown"];
}

function readCheckDetails(checks, venue) {
  const reads = [["positions","持仓"],["balances","余额"],["orders","委托读取"],["fills","成交读取"]].flatMap(([group,label]) =>
    Object.entries(checks[group] ?? {}).map(([kind,outcome]) =>
      [readMarketName(venue,kind) + label,display(verificationLabels,outcome,"本次未能确认"),verificationState(outcome)]));
  return reads.length ? checkList("各市场读取结果",reads) : "";
}

function tradeMethod(venue, profile) {
  switch (venue) {
    case "gate": return "Gate 分别设置现货和永续的读写授权。";
    case "bitget": return profile === "unified" ? "Bitget 统一账户按读写类型和统一交易授权核验。"
      : "Bitget 经典账户分别授权现货和合约下单。";
    case "binance": return "Binance 分别核验现货和标准合约开关，现货还需账户允许交易。";
    case "bybit": return "Bybit 核对这把 Key 的只读模式、现货交易和合约下单授权。";
    case "okx": return "OKX 按交易授权和账户模式核验，交易授权同时涵盖资金划转。";
    case "aster": return "Aster 按当前 API 钱包的现货、永续授权和有效期核验。";
    default: return "";
  }
}

function tradeVerification(venue, permissions, checks, emptyLabel) {
  const markets = {spot:"现货",perpetual:venue === "binance" ? "标准合约" : "永续"};
  const current = permissions.source && (!checks.permissions || checks.permissions === "OK");
  const scope = current ? checks.trade ?? {} : {};
  const bothDenied = current && permissions.trade === "denied";
  const grants = Object.entries(markets).map(([kind,market]) => {
    const value = scope[kind] ?? (bothDenied ? "denied" : "unknown");
    if (checks.execution_denials?.[kind]) return [market,"交易所已拒绝下单","failed"];
    if (venue === "binance" && kind === "spot" && checks.account_trade?.spot === "denied") return [market,"受账户限制","failed"];
    if (value === "allowed") return [market,"已授权","passed"];
    if (value === "denied") return [market,"未开启","disabled"];
    return [market,emptyLabel,"unknown"];
  });
  const [[first, firstLabel, firstState],[second, secondLabel, secondState]] = grants;
  let summary, state;
  if (firstState === secondState) {
    state = firstState;
    summary = firstState === "unknown" ? emptyLabel : first + "、" + second + firstLabel;
    if (state === "unknown" && current && permissions.trade === "allowed") {
      summary = "已报告交易授权，具体市场未确认";
      state = "partial";
    }
    if (firstState === "passed" && venue === "bitget" && checks.live_scope?.coverage === "UTA_TRADING") {
      summary = "统一账户已授权现货和永续";
    }
  } else {
    summary = first + firstLabel + "，" + second + secondLabel;
    state = firstState === "failed" || secondState === "failed" ? "failed"
      : grants.some(([, ,status]) => status === "unknown") ? "partial"
      : grants.some(([, ,status]) => status === "passed") ? "passed" : "disabled";
  }
  return {summary,state,details:grants.map(([market,label,status]) => [market + "交易",label,status])};
}

function credentialAuthentication(row, gate, access, address) {
  if (row.state === "DISABLED") return ["disabled","已停用"];
  if (row.error_code === "IDENTITY_MISMATCH" || row.verification_checks?.identity_conflict) return ["failed","账户身份不一致"];
  if (["KEY_EXPIRED","SIGNER_EXPIRED"].includes(row.error_code)) return ["failed","授权已过期"];
  if (address) {
    if (["ADDRESS_IS_AGENT","ADDRESS_NOT_FOUND"].includes(row.error_code)) return ["failed","未识别为可观察的账户地址"];
    return access.address_verified || (access.authenticated && access.permissions === "NOT_APPLICABLE")
      ? ["passed","已识别公开账户地址"] : ["unknown",row.last_attempt_at || row.verified_at ? "本次未能确认地址" : "地址尚未测试"];
  }
  if (row.verification === "VERIFIED" || access.authenticated === true) return ["passed","已通过"];
  if (["UNAVAILABLE","RATE_LIMIT","UNSUPPORTED","PERMISSION_DENIED","AUTH_SCOPE_UNCONFIRMED","ACCESS_BLOCKED",
    "ACCOUNT_PREREQUISITE","CLOCK_SKEW","SIGNER_NOT_LISTED","INVALID_RESPONSE"].includes(row.error_code)) {
    return ["unknown","本次认证未确认"];
  }
  if (!gate && row.verification === "FAILED") return ["failed","验证失败"];
  if (gate && row.error_code === "AUTH_INVALID") {
    const checks = Object.values(row.gate_checks ?? {});
    if (!checks.some(check => check.outcome === "OK") && checks.some(check => check.outcome === "AUTH_INVALID" && check.status)) {
      return ["failed","Gate 拒绝凭据认证"];
    }
  }
  return row.last_attempt_at ? ["unknown","本次认证未确认"] : ["unknown","凭据尚未测试"];
}

function gateCredentialNext(row) {
  const checks = row.gate_checks ?? {};
  const values = Object.values(checks);
  if (row.error_code === "AUTH_INVALID") {
    if (values.some(check => check.outcome === "OK")) return "本次 Gate 认证回执不一致。保留当前凭据，重新测试。";
    const rejection = values.find(check => check.outcome === "AUTH_INVALID");
    if (!rejection?.status) return "本次没有 Gate 的认证回执。请核对录入资料的格式，再重新测试。";
    if (rejection?.label === "INVALID_KEY") return "Gate 返回 API Key 无效。请核对这把 Key 是否在 Gate 有效，以及是否选了它所属的环境。";
    if (rejection?.label === "INVALID_SIGNATURE") return "Gate 拒绝签名。请核对 API Key 和 Secret Key 是否为同一组，再重新测试。";
    return "Gate 拒绝了凭据认证。请核对这组 API Key、Secret Key 和连接环境。";
  }
  if (row.error_code === "UNAVAILABLE") {
    return values.some(check => check.outcome === "UNAVAILABLE" && !check.status)
      ? "这次未收到 Gate 响应，可稍后重新测试。" : "Gate 暂时不可用，可稍后重新测试。";
  }
  return "";
}

function credentialNext(row, gateHint, venue) {
  if (row.state === "DISABLED") return "启用后会自动核验。";
  if (venue === "hyperliquid") return row.error_code ? err(row)
    : row.verification === "VERIFIED" ? "前往「查看资产」刷新这个公开地址的余额和持仓。" : "点「测试连接」核对公开地址。";
  if (venue === "okx" && row.permissions?.transfer === "allowed") return "OKX 的交易授权同时允许资金划转。";
  if (venue === "binance" && row.verification_checks?.account_trade?.spot === "denied") return "Binance 反馈此账户的现货交易受限。请在 Binance 核对账户状态。";
  if (["SIGNER_EXPIRED","CLOCK_SKEW","ENVIRONMENT_MISMATCH","ACCESS_BLOCKED"].includes(row.error_code)) return err(row);
  if (row.verification_checks?.permissions === "SIGNER_NOT_LISTED") return "在 Aster 核对这个 API 钱包是否属于所填的主钱包。";
  if (row.error_code === "FUND_SCOPE_UNCONFIRMED") return "请在 Bitget 的 API 管理核对这组凭据的读写类型和资金权限。";
  if (row.error_code === "IP_RESTRICTED") return "更新交易所白名单后，点「测试连接」。";
  if (row.error_code === "AUTH_SCOPE_UNCONFIRMED" && venue === "bybit") return "核对这把 Key 是否属于 Bybit 国际站正式环境，并查看统一账户的 API 设置。";
  if (row.error_code === "AUTH_SCOPE_UNCONFIRMED" && venue === "binance") return "在 Binance 核对这把 Key、出口 IP 白名单和读取开关，然后复测。";
  if (row.error_code === "WRITE_PERMISSION" || row.error_code === "SENSITIVE_PERMISSION") {
    return "按本凭据的用途调整交易所权限，再测试连接。使用新的 API 时可替换后复测。";
  }
  if (["IDENTITY_MISMATCH","IDENTITY_UNVERIFIED"].includes(row.error_code)) return err(row);
  if (gateHint) return gateHint;
  if (row.error_code === "RATE_LIMIT" || row.error_code === "UNAVAILABLE") return "稍后点「测试连接」。";
  if (row.error_code || row.verification === "FAILED") return "核对上面的失败原因。更换资料时，使用「替换凭据」复测。";
  if (row.verification !== "VERIFIED") return "点「测试连接」核对账户身份和权限。";
  return "";
}

function credentialView(row, profile, mode, owner, open, venue, allowMaterial) {
  const gate = venue === "gate";
  const address = venue === "hyperliquid";
  const previousAccess = row.verification_checks ?? {};
  const needsRetest = row.verification === "FAILED" && previousAccess.checked_at < row.last_attempt_at;
  const mismatch = row.error_code === "IDENTITY_MISMATCH" || previousAccess.identity_conflict === true;
  const access = needsRetest || mismatch ? {} : previousAccess;
  const perms = !mismatch && row.verification === "VERIFIED" ? (row.permissions ?? {}) : {};
  const failed = row.verification === "FAILED" || Boolean(row.error_code);
  const [authState,authText] = credentialAuthentication(row,gate,access,address);
  const risk = hasSensitivePermission(row);
  const attempted = Boolean(row.last_attempt_at || row.verified_at || access.checked_at || failed || row.verification === "VERIFIED");
  const emptyLabel = attempted ? "本次未能确认" : "尚未测试";
  const [balances,balanceState] = readResult(access.balances,venue,emptyLabel);
  const [positions,positionState] = readResult(access.positions,venue,emptyLabel);
  const trade = tradeVerification(venue,perms,access,emptyLabel);
  const checks = checkList("凭据核验结果",[
    [address ? "地址核验" : "凭据认证",authText,authState],
    ...(address ? [] : [["API 交易权限",trade.summary,trade.state]]),
    ["余额读取",balances,balanceState],["持仓读取",positions,positionState],
  ]);
  const gateHint = gate && !needsRetest ? gateCredentialNext(row) : "";
  const issue = gateHint && !risk && !["IDENTITY_MISMATCH","IDENTITY_UNVERIFIED"].includes(row.error_code) ? "" : err(row);
  const controls = owner ? '<div class="actions">'
    + (row.state === "ACTIVE" ? action(row.verification === "VERIFIED" && !failed ? "重新测试" : "测试连接","verify",row.id) : "")
    + (allowMaterial ? action("替换","replace-one",row.id) : "")
    + action(row.state === "ACTIVE" ? "停用" : "启用",row.state === "ACTIVE" ? "disable" : "enable",row.id) + "</div>" : "";
  const summary = `<small class="account-credential-summary">${checkIcon(authState)}${esc(authText)}</small>`;
  const window = row.live_verification;
  const denials = Object.entries(access.execution_denials ?? {});
  const expires = row.state === "ACTIVE" && ["CURRENT","EXPIRED"].includes(window?.state) &&
    Number.isSafeInteger(window.valid_until) ? window.valid_until : null;
  const expired = expires != null && (window.state === "EXPIRED" || Date.now() >= expires);
  const riskLabel = internalTransferAllowed(row) && perms.withdraw !== "allowed" && perms.transfer !== "allowed" ? "允许站内划转" : "敏感权限";
  const next = credentialNext(row,gateHint,venue);
  const help = venue === "bitget" ? (profile?.id === "unified" ? "https://www.bitget.com/docs/catalog/account/account-settings"
    : "https://www.bitget.com/legacy-docs/classic/spot/account/Get-Account-Info") : permissionDocs[venue];
  return fold(`${esc(row.label)} ${summary} ${risk ? badge("WARNING",riskLabel) : ""}`, "credential-" + row.id,
    `${expires != null ? `<p class="account-muted" data-live-verification-until="${expires}"${expired ? "" : " hidden"}>显示的是上次账户核验的结果。</p>` : ""}
    <div class="account-verification" data-account-verification="${esc(row.id)}">${checks}</div>
    ${denials.map(([market,receipt]) => `<p class="account-caution">${esc(market.replace("perpetual","永续").replace("spot","现货"))} · 交易所拒绝${receipt.code === "PAIR_EXCLUDED" ? "该币对" : "该市场"}下单 · ${esc(clock(receipt.at))}</p>`).join("")}
    ${fold("查看核验明细","permission-" + row.id,
      `${readCheckDetails(access,venue)}
      ${address ? "" : `<p class="account-muted">${esc(tradeMethod(venue,profile?.id ?? access.checked_profile))}</p>${checkList("分市场交易权限",trade.details)}`}
      ${gate && attempted && authState === "passed" && trade.state === "unknown"
        ? '<p class="account-muted">Gate 本次未提供这把 Key 的下单授权结果。可在 Gate「API 管理」核对现货和永续的读写设置。</p>' : ""}
      ${!address && perms.source ? checkList("资金权限",["transfer","withdraw"].map(key => {
        const internal = key === "transfer" && perms.transfer !== "allowed" && internalTransferAllowed(row);
        return [key === "transfer" ? "划转" : "提现",internal ? "允许站内划转，其他范围未确认"
          : display({allowed:"已开启",denied:"未开启"},perms[key],"本次未能确认"),internal ? "partial" : permissionState(perms[key])];
      })) : ""}
      <dl class="account-facts account-credential-meta">
        <div><dt>最近测试</dt><dd>${esc(clock(row.last_attempt_at ?? access.checked_at ?? row.verified_at))}</dd></div>
        ${typeof access.ip_bound === "boolean" ? `<div><dt>IP 白名单</dt><dd>${access.ip_bound ? "已绑定" : "未绑定"}</dd></div>` : ""}
        ${Number.isSafeInteger(access.key_expires_at) ? `<div><dt>API 到期</dt><dd>${esc(clock(access.key_expires_at))}</dd></div>` : ""}
        ${venue === "aster" && Number.isSafeInteger(access.signer_expires_at) ? `<div><dt>API 钱包授权到期</dt><dd>${esc(clock(access.signer_expires_at))}</dd></div>` : ""}
        <div><dt>连接环境</dt><dd>${accountEnvironment(mode)}</dd></div>
        ${gate && row.verified_at && row.verification === "FAILED"
          ? `<div><dt>上次认证通过</dt><dd>${esc(clock(row.verified_at))}</dd></div>` : ""}
      </dl>
      ${needsRetest ? `<p class="account-muted">上次读取记录 · ${esc(clock(previousAccess.checked_at))}</p>${readCheckDetails(previousAccess,venue)}` : ""}
      ${help ? `<a href="${esc(help)}" target="_blank" rel="noopener noreferrer">${esc(venueName(venue))} 官方${address ? "账户说明" : "权限说明"}</a>` : ""}`)}
    ${issue ? `<p class="account-caution">${esc(issue)}</p>` : ""}
    ${next && next !== issue ? `<p class="account-next">${esc(next)}</p>` : ""}
    ${controls}`, open);
}

const accountProfile = (catalog, account) => array(array(catalog.venues).find(row => row.id === account.venue)?.profiles)
  .find(row => row.id === account.profile);

function accountTitleMenu(credentials, allowMaterial) {
  return `<details class="account-title-menu" data-account-menu>
    <summary aria-label="更多账户操作" title="更多账户操作"><span aria-hidden="true">⋯</span></summary>
    <div class="account-menu-options" data-account-menu-options>
      ${action("重命名","rename")}
      ${allowMaterial ? action("录入凭据","credential") + (credentials.length ? action("替换凭据","replace") : "") : ""}
      ${Object.entries(credentialOperationNames).filter(([operation]) => credentialChoices(credentials,operation).length)
        .map(([operation,label]) => action(label,operation)).join("")}
      ${action("删除账户","delete-account")}
    </div></details>`;
}

export function detailView(data, catalog, owner, route, openCredential = "", allowMaterial = owner, workbench = false) {
  const account = data.account;
  const profile = accountProfile(catalog,account);
  const subtitle = venueName(account.venue) + " · " + (profile?.label || profileName(account.profile)) + " · " + modeName(data.mode);
  if (route.tab === "overview") {
    return `<p class="account-back">${link("‹ 返回持仓","#account-center")}</p>
      ${heading(account.name, workbench ? venueName(account.venue) + " · " + cacheSource(data.mode) : subtitle,
        owner && account.asset_query_available ? action("刷新资产","refresh")
          : workbench ? link("检查凭据",detailPath(account.id,"credential"),"button") : "")}
      ${identityView(account,data.valuation,true)}
      ${snapshotView(data.snapshot)}`;
  }
  const credentials = array(data.credentials);
  const credentialBody = credentials.length
    ? credentials.map((row, index) => credentialView(row,profile,data.mode,owner,
      row.id === openCredential || (!openCredential && route.tab === "credential" && index === 0),account.venue,allowMaterial)).join("")
    : empty("尚无凭据");
  const credentialTitle = (account.venue === "hyperliquid" ? "观察地址" : "API 凭据")
    + (credentials.some(hasSensitivePermission) ? " " + badge("WARNING","检测到敏感权限") : "");
  const note = workbench ? venueName(account.venue) + " · " + managementSource(data.mode) : subtitle;
  const assets = account.asset_query_available || data.snapshot ? link("查看资产",detailPath(account.id,"overview"),"button") : "";
  return `<p class="account-back">${link("‹ 返回设置","#account-management")}</p>
    <div class="page-heading"><div class="account-title"><div class="account-title-line">
      <h1>${esc(account.name)}</h1>${owner ? accountTitleMenu(credentials,allowMaterial && Boolean(profile)) : ""}
      </div><p>${esc(note)}</p></div>${assets}</div>
    ${identityView(account)}
    ${fold(credentialTitle,"credentials", credentialBody, route.tab === "credential" || Boolean(openCredential))}
    `;
}

async function request(path, signal, payload, confirmation, idempotencyKey) {
  const method = payload === undefined ? "GET" : "POST";
  const headers = {};
  if (method === "POST") headers["Content-Type"] = "application/json";
  if (confirmation) headers["X-Dashboard-Confirm"] = confirmation;
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
  let response;
  try {
    response = await dashboardFetch(prefix + path, {method,headers,
      body:method === "POST" ? JSON.stringify(payload) : undefined,
      signal:AbortSignal.any([signal,AbortSignal.timeout(method === "POST" ? 55_000 : 10_000)])});
  } catch (error) {
    if (signal.aborted) throw error;
    throw new Error("本机账户服务暂不可用，请重试。");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(err(data) || "账户请求未完成。"), {status:response.status});
  return data;
}

function clearMaterialInputs(root) {
  for (const field of root.querySelectorAll("[data-account-material]")) field.value = "";
}

export function mount(ctx, root, route) {
  detach();
  const controller = new AbortController();
  current = controller;
  const signal = controller.signal;
  const detail = route.name === "account-detail";
  const assetDetail = detail && route.tab === "overview";
  const funds = route.name === "funds";
  const assetList = route.name === "account-center" || funds;
  const assetPage = assetList || assetDetail;
  const title = assetPage ? "持仓" : "设置";
  const workbench = ctx.workbench === true;
  const accountPath = "accounts/" + urlId(route.id);
  let session = null, catalog = {}, dataView = null, busy = false, selection = "";
  let validityTimer, positionOwners;
  const canStoreMaterials = () => session?.role === "owner" && dashboardAccess().mode === "local";

  function updateValidity() {
    clearTimeout(validityTimer);
    let earliest = Infinity;
    const now = Date.now();
    for (const message of root.querySelectorAll("[data-live-verification-until][hidden]")) {
      const until = Number(message.dataset.liveVerificationUntil);
      if (until <= now) message.hidden = false;
      else earliest = Math.min(earliest, until);
    }
    if (Number.isFinite(earliest)) validityTimer = setTimeout(updateValidity, Math.min(earliest-now,2147483647));
  }
  signal.addEventListener("abort",()=>clearTimeout(validityTimer),{once:true});
  document.addEventListener("visibilitychange",()=>{ if (!document.hidden) updateValidity(); },{signal});

  function set(html, loading = false) {
    if (signal.aborted) return;
    const back = !loading && ctx.liveStrategyReturn?.();
    const selection = back && detail && !assetDetail && credentialForDraft(dataView?.account,dataView?.credentials);
    root.innerHTML = '<div class="account-content' + (workbench ? ' account-workbench' : '') + '">' +
      (back ? '<div class="account-back actions" data-live-account-return>' +
        (selection ? action("选用这组 API 并返回草稿","pick-for-draft") : "") +
        link("‹ 返回实盘策略",back,"text-link") + '</div>' : '') + html + "</div>";
    root.setAttribute("aria-busy", String(loading));
    updateValidity();
  }

  function showStatus(text, failed = false, testing = false) {
    const output = root.querySelector("[data-account-editor][open] [data-account-message]")
      ?? root.querySelector("[data-account-message]");
    if (output) {
      output.textContent = text;
      if (testing) output.insertAdjacentHTML("afterbegin", checkIcon("testing"));
      output.classList.toggle("account-caution", failed);
    }
  }

  function fitAccountMenu() {
    const options = root.querySelector("[data-account-menu][open] [data-account-menu-options]");
    if (!options) return;
    options.style.marginInlineStart = "";
    const overhang = options.getBoundingClientRect().right + 12 - document.documentElement.clientWidth;
    if (overhang > 0) options.style.marginInlineStart = `-${overhang}px`;
  }

  function openAccountEditor(title, body) {
    if (root.querySelector("[data-account-editor]")) return;
    const dialog = document.createElement("dialog");
    dialog.className = "account-editor";
    dialog.dataset.accountEditor = "";
    dialog.setAttribute("aria-labelledby","account-editor-title");
    dialog.innerHTML = `<header class="account-editor-header"><h2 id="account-editor-title">${esc(title)}</h2>
      <button type="button" data-account-action="close-editor" aria-label="关闭" title="关闭">×</button></header>
      ${message()}${body}`;
    root.querySelector(".account-content").append(dialog);
    dialog.addEventListener("cancel",event => {
      if (busy) event.preventDefault();
    });
    dialog.addEventListener("close",() => {
      clearMaterialInputs(dialog);
      dialog.remove();
      root.querySelector("[data-account-menu] > summary")?.focus({preventScroll:true});
    },{once:true});
    dialog.showModal();
    const first = dialog.querySelector('form :is(input:not([type="hidden"]),select)');
    first?.focus();
    if (first?.name === "name") first.select();
  }

  function changeCredential(name, id) {
    const credential = array(dataView?.credentials).find(row => row.id === id);
    if (!credential) return;
    const text = {verify:"", enable:"凭据已启用。", disable:"凭据已停用。", delete:"凭据已删除。"};
    const target = `「${dataView.account.name}」的「${credential.label}」`;
    const confirmations = {
      enable:{title:"启用凭据", button:"确认启用", description:`启用${target}并自动核验。`},
      disable:{title:"停用凭据", button:"确认停用", description:`将停用${target}。资产查询及依赖此凭据的策略关联将无法使用它。`},
      delete:{title:"删除凭据", button:"确认删除",
        description:`将从本机删除${target}，依赖此凭据的策略关联会标记为不可用。交易所侧的 API 撤销可在交易所完成。`},
    };
    void mutate(accountPath + "/credentials/" + urlId(id) + "/" + name, {}, text[name],
      {openCredential:id,verify:name === "verify" ? id : null,
        progress:name === "verify" ? "正在测试连接…" : undefined,confirm:confirmations[name]});
  }

  function beginVerification(id) {
    const panel = root.querySelector(`[data-account-verification="${CSS.escape(id)}"]`);
    if (!panel) return null;
    const card = panel.closest("[data-account-fold]");
    const previous = panel.firstElementChild;
    const pendingRows = Array.from(previous.children, (row,index) => {
      const name = row.dataset.accountCheck;
      if (index === 0) return [name,"正在测试…","testing"];
      return [name,"等待本次结果","unknown"];
    });
    card.dataset.accountTesting = "";
    previous.hidden = true;
    previous.insertAdjacentHTML("beforebegin", checkList("凭据核验结果",pendingRows));
    const pending = previous.previousElementSibling;
    return () => {
      pending.remove();
      previous.hidden = false;
      delete card.dataset.accountTesting;
    };
  }

  function show(data, feedback = "", openCredential = "", closedFold = "") {
    dataView = data;
    if (assetList && !array(data.accounts).some(account => account.id === selection)) selection = "";
    const opened = new Set([...root.querySelectorAll("[data-account-fold][open]")].map(el => el.dataset.accountFold));
    const focusedFold = root.querySelector("[data-account-fold] > summary:focus")?.parentElement.dataset.accountFold;
    const returnToMenu = root.querySelector("[data-account-editor][open], [data-account-menu] > summary:focus");
    if (closedFold) opened.delete(closedFold);
    if (openCredential) opened.add("credential-" + openCredential);
    const owner = session.role === "owner";
    const view = detail ? detailView(data,catalog,owner,route,openCredential || route.credentialId,canStoreMaterials(),workbench)
      : assetList ? overviewView(data,owner,selection,workbench,positionOwners)
        : managementView(data,catalog,owner,canStoreMaterials(),workbench,
          route.tab === "strategy-credential" && ["bitget","gate"].includes(route.id) ? route.id : null);
    set(message(feedback) + view);
    for (const el of root.querySelectorAll("[data-account-fold]")) {
      if (opened.has(el.dataset.accountFold)) el.open = true;
      if (el.dataset.accountFold === focusedFold) el.querySelector("summary").focus({preventScroll:true});
    }
    if (returnToMenu) root.querySelector("[data-account-menu] > summary")?.focus({preventScroll:true});
  }

  async function load() {
    if (signal.aborted) return;
    if (availability() === "loading") {
      set(heading(title, "正在读取本机账户服务…"), true);
      return;
    }
    if (!active()) {
      set(heading(title, "账户服务当前未启用。"));
      return;
    }
    root.setAttribute("aria-busy","true");
    try {
      session = await request("session",signal);
      if (workbench && assetList && session.role==="owner") {
        void dashboardFetch("/api/operations/v1/live-strategies",{signal:AbortSignal.any([signal,AbortSignal.timeout(8000)])})
          .then(r=>r.ok?r.json():null).then(owners=>{
            if (signal.aborted) return;
            positionOwners = owners;
            if (dataView && !busy) show(dataView);
          }).catch(()=>{});
      }
      const [nextCatalog,data] = await Promise.all([
        assetPage ? {} : request("catalog",signal), request(detail ? accountPath : "summary",signal),
      ]);
      if (signal.aborted) return;
      catalog = nextCatalog;
      show(data);
    } catch (error) {
      if (signal.aborted) return;
      if (detail && error.status === 404) {
        set(heading(title, error.message) + (assetDetail
          ? link("返回持仓","#account-center","button") : link("返回设置","#account-management","button")));
      } else {
        set(heading(title, error.message) + action("重试","retry"));
      }
    }
  }

  async function mutate(path, payload, feedback, options = {}) {
    if (busy || session?.role !== "owner") return;
    busy = true;
    let controls = [], submittedConnect = false, finishVerification = null;
    try {
      if (options.confirm && !await confirmChange(options.confirm,signal)) {
        if (!signal.aborted) showStatus("已取消操作。");
        return;
      }
      controls = [...root.querySelectorAll("button,input,select")].filter(el => !el.disabled);
      for (const control of controls) control.disabled = true;
      const progress = options.progress ?? "正在处理…";
      showStatus(progress);
      const confirmation = options.confirm || options.protected ? await confirmDashboardAction(prefix + path,signal) : null;
      const requestKey = options.connect ? connectRequestKey() : null;
      if (options.verify) finishVerification = beginVerification(options.verify);
      if (options.connect || (options.verify && !finishVerification)) showStatus(progress,false,true);
      submittedConnect = options.connect === true;
      let data = await request(path,signal,payload,confirmation,requestKey);
      if (options.connect && typeof data.account?.id !== "string") throw new Error("账户保存回执暂不可用。");
      if (options.connect) clearConnectRequest();
      if (signal.aborted) return;
      if (options.deleteAccount) {
        if (!data.deleted || data.account_id !== route.id) throw new Error("暂无法确认删除结果，请返回账户列表核对。");
        ctx.navigate("#account-management");
        ctx.toast("账户已删除。");
      } else if (options.connect) {
        if (route.tab === "strategy-credential") {
          noteNewCredential(ctx.liveStrategyReturn?.(),route.id,data,data.connection?.credential_id);
        }
        ctx.navigate(detailPath(data.account.id,"credential"));
        ctx.toast("账户已保存。" + (data.connection?.status === "DEFERRED" ? err(data.connection) : ""));
      } else {
        let tested = options.verify ?? null;
        let outcome = feedback;
        let failed = false;
        if (options.testSaved) {
          const saved = array(data.credentials).find(row => options.openCredential
            ? row.id === options.openCredential : row.label === payload.label);
          if (saved?.state === "ACTIVE") {
            tested = saved.id;
            if (data.connection?.status === "DEFERRED") {
              outcome += data.connection.error;
              failed = true;
            }
          }
        }
        const result = tested ? array(data.credentials).find(row => row.id === tested) : null;
        if (result && !failed) {
          const issue = err(result);
          failed = Boolean(issue) || result.verification !== "VERIFIED";
          if (failed) outcome += (data.account?.venue === "gate" ? gateCredentialNext(result) : "")
            || issue || "测试未完成，可再试一次。";
          else outcome += "连接核验完成，各项结果见下方。";
        }
        show(data,outcome,tested ?? options.openCredential ?? "",options.closedFold ?? "");
        if (failed) showStatus(outcome,true);
      }
    } catch (error) {
      if (signal.aborted) return;
      if (submittedConnect && (error.status === 409 || !error.status || error.status >= 500)) {
        if (error.status === 409) clearConnectRequest();
        const feedback = error.status === 409
          ? "上次请求已登记。请在账户列表核对后，再添加其他账户或替换凭据。"
          : "保存结果待核对。请先查看账户列表。用相同内容重试会沿用本次请求。";
        showStatus(feedback,true);
        try {
          const saved = await request("summary",signal);
          show(saved);
          showStatus(feedback,true);
        } catch { /* Keep the prior list and recovery message if the service is offline. */ }
      } else {
        showStatus(error.message,true);
      }
    } finally {
      finishVerification?.();
      if (payload.materials) for (const key of Object.keys(payload.materials)) payload.materials[key] = "";
      busy = false;
      for (const control of controls) control.disabled = false;
    }
  }

  async function refreshAssets(selected) {
    if (busy || session?.role !== "owner" || !assetPage) return;
    const accounts = assetDetail ? [dataView.account] : array(dataView?.accounts);
    const targets = eligibleAccounts(accounts,selected);
    if (!targets.length) return;
    busy = true;
    const controlSelector = assetDetail ? '[data-account-action="refresh"]' : '[data-account-form="asset-refresh"] :is(button,select)';
    const controls = [...root.querySelectorAll(controlSelector)].filter(el => !el.disabled);
    for (const control of controls) control.disabled = true;
    let latest = null, successful = 0, partial = 0, firstError = "";
    try {
      for (const [index, account] of targets.entries()) {
        if (signal.aborted) return;
        showStatus(`正在查询资产（${index + 1}/${targets.length}）…`);
        try {
          const result = await request("accounts/" + urlId(account.id) + "/refresh",signal,{});
          if (assetDetail) latest = result;
          const status = assetStatus(result.account);
          if (status === "CURRENT" || status === "PARTIAL") {
            successful++;
            if (status === "PARTIAL") partial++;
          } else {
            firstError ||= err(result.account) || err(result.snapshot) || "交易所未返回可用的资产数据。";
          }
        } catch (error) {
          if (signal.aborted) return;
          firstError ||= error.message;
        }
      }
      const next = assetDetail ? latest ?? await request(accountPath,signal) : await request("summary",signal);
      const skipped = !selected && accounts.length > targets.length
        ? ` ${accounts.length - targets.length} 个账户待验证或不可查询。` : "";
      let outcome;
      if (!selected) {
        outcome = `已刷新 ${successful}/${targets.length} 个账户。${partial ? ` ${partial} 个账户仅返回部分数据。` : ""}${skipped}`;
      } else if (successful) {
        outcome = partial ? "资产已刷新，部分数据待核验。" : "资产已刷新。";
      } else {
        outcome = targets[0].last_success_at ? "查询失败。已保留此前的查询记录。" : "查询失败。暂无成功记录。";
      }
      show(next);
      showStatus(firstError ? outcome + " " + firstError : outcome, Boolean(firstError));
      root.querySelector(assetDetail ? controlSelector : '[data-account-form="asset-refresh"] button')?.focus({preventScroll:true});
    } catch (error) {
      if (!signal.aborted) showStatus("暂时无法读取查询结果，页面保留上次记录。",true);
    } finally {
      busy = false;
      for (const control of controls) control.disabled = false;
    }
  }

  function submittedMaterials(form) {
    const materials = Object.fromEntries([...form.querySelectorAll("[data-account-material]")]
      .map(field => [field.name,field.value.trim()]));
    clearMaterialInputs(form);
    return materials;
  }

  root.addEventListener("submit", event => {
    const form = event.target.closest("[data-account-form]");
    if (!form) return;
    event.preventDefault();
    const kind = form.dataset.accountForm;
    if (busy || session?.role !== "owner") return;
    if (kind === "asset-refresh") {
      selection = form.elements.account_id.value;
      void refreshAssets(selection);
    } else if (kind === "connect" && canStoreMaterials()) {
      const name = form.elements.name.value.trim();
      const venue = form.elements.venue.value;
      const profile = form.elements.profile.value;
      void mutate("accounts/connect", {name,venue,profile,materials:submittedMaterials(form)}, "", {
        connect:true, protected:true, progress:"正在保存并测试连接…",
      });
    } else if (kind === "rename") {
      void mutate(accountPath + "/rename", {name:form.elements.name.value.trim()}, "账户名称已更新。");
    } else if (["credential","replace"].includes(kind) && canStoreMaterials()) {
      const materials = submittedMaterials(form);
      if (kind === "credential") {
        const label = form.elements.label.value.trim();
        void mutate(accountPath + "/credentials", {label,materials}, "凭据已保存。", {
          protected:true, testSaved:true, progress:"正在保存凭据…",
        });
      } else {
        const id = form.elements.credential_id.value;
        void mutate(accountPath + "/credentials/" + urlId(id) + "/replace", {materials}, "凭据已替换。", {
          openCredential:id, protected:true, testSaved:true, progress:"正在替换凭据…",
        });
      }
    } else if (kind === "credential-action") {
      form.closest("dialog").close();
      changeCredential(form.dataset.accountOperation,form.elements.credential_id.value);
    }
  }, {signal});

  root.addEventListener("click", event => {
    const trigger = event.target.closest("[data-account-menu] > summary");
    if (trigger) {
      event.preventDefault();
      if (!busy) {
        const menu = trigger.parentElement;
        menu.open = !menu.open;
        fitAccountMenu();
      }
      return;
    }
    const button = event.target.closest("[data-account-action]");
    if (!button || busy) return;
    const name = button.dataset.accountAction;
    const id = button.dataset.accountTarget;
    const menu = button.closest("[data-account-menu]");
    if (menu) {
      menu.open = false;
      menu.querySelector("summary").focus({preventScroll:true});
    }
    if (name === "pick-for-draft") {
      const selection=credentialForDraft(dataView?.account,dataView?.credentials);
      if (selection && pickNewCredential(selection)) ctx.navigate(selection.back);
      else showStatus("草稿里的账户选择已变化，请返回草稿核对。",true);
    } else if (name === "retry") void load();
    else if (name === "close-editor") button.closest("dialog")?.close();
    else if (menu && session?.role === "owner" && name === "rename") {
      openAccountEditor("重命名账户",`<form method="post" class="account-form" data-account-form="rename">
        <label>账户名称<input name="name" value="${esc(dataView.account.name)}" maxlength="80" required autocomplete="off"></label>
        <div class="actions"><button type="submit" class="button-primary">保存名称</button></div></form>`);
    } else if (name === "replace-one" && id && canStoreMaterials()) {
      const credential = array(dataView.credentials).find(row => row.id === id);
      if (credential) openAccountEditor("替换凭据",materialForm(accountProfile(catalog,dataView.account),session.mode,dataView.account.venue,[credential]));
    } else if (menu && canStoreMaterials() && ["credential","replace"].includes(name)) {
      const profile = accountProfile(catalog,dataView.account);
      const replacing = name === "replace";
      const credentials = replacing ? array(dataView.credentials) : [];
      if (!replacing || credentials.length) {
        openAccountEditor(replacing ? "替换凭据" : "录入凭据",materialForm(profile,session.mode,dataView.account.venue,credentials));
      }
    } else if (name === "sample" && session?.mode === "FIXTURE") {
      const form = button.form;
      const purpose = form.elements.purpose?.value ?? array(dataView?.credentials)
        .find(row => row.id === form.elements.credential_id?.value)?.purpose;
      for (const field of form.querySelectorAll("[data-account-material]")) {
        field.value = field.name === "apiKey" && purpose === "STRATEGY_REFERENCE" ? "fixture-trade" : fixtureValues[field.name];
      }
    }
    else if (name === "refresh" && assetDetail) void refreshAssets(route.id);
    else if (name === "delete-account" && detail && !assetDetail) {
      void mutate(accountPath + "/delete", {}, "", {
        deleteAccount:true,
        confirm:{title:"删除账户", button:"确认删除账户",
          description:`将从当前 Dashboard 删除「${dataView.account.name}」、已保存的凭据、资产缓存和账户策略关联。操作会留存审计。`},
      });
    } else if (id && ["verify","disable","enable"].includes(name) && session?.role === "owner") {
      changeCredential(name,id);
    } else if (menu && session?.role === "owner" && Object.hasOwn(credentialOperationNames,name)) {
      const choices = credentialChoices(array(dataView.credentials),name);
      if (choices.length === 1) changeCredential(name,choices[0].id);
      else if (choices.length > 1) openAccountEditor(credentialOperationNames[name],
        `<form method="post" class="account-form" data-account-form="credential-action" data-account-operation="${esc(name)}">
          ${credentialPicker(choices)}<div class="actions"><button type="submit" class="button-primary">继续</button></div></form>`);
    }
  }, {signal});

  root.addEventListener("toggle", event => {
    if (event.target.matches("[data-account-fold]:not([open])")) clearMaterialInputs(event.target);
  }, {signal,capture:true});
  window.addEventListener("resize",fitAccountMenu,{signal});
  document.addEventListener("click",event => {
    const menu = root.querySelector("[data-account-menu][open]");
    if (menu && !menu.contains(event.target)) menu.open = false;
  }, {signal});
  document.addEventListener("keydown",event => {
    if (event.key !== "Escape") return;
    const menu = root.querySelector("[data-account-menu][open]");
    if (!menu) return;
    menu.open = false;
    menu.querySelector("summary").focus({preventScroll:true});
  }, {signal});

  root.addEventListener("change", event => {
    const field = event.target;
    if (field.form?.dataset.accountForm === "asset-refresh" && field.name === "account_id") {
      selection = field.value;
      const accounts = array(dataView?.accounts);
      field.form.querySelector('[type="submit"]').disabled = !eligibleAccounts(accounts,selection).length;
      const note = field.form.querySelector("[data-account-query-note]");
      if (note) note.textContent = refreshScopeNote(accounts,selection);
    } else if (field.form?.dataset.accountForm === "connect" && ["venue","profile"].includes(field.name)) {
      const form = field.form;
      const venue = array(catalog.venues).find(row => row.id === form.elements.venue.value);
      const profiles = array(venue?.profiles);
      if (field.name === "venue") form.elements.profile.innerHTML = profiles.map(row => option(row.id,row.label)).join("");
      const profile = profiles.find(row => row.id === form.elements.profile.value);
      const inputs = materialInputs(profile);
      clearMaterialInputs(form);
      form.querySelector("[data-account-materials]").innerHTML = inputs;
      form.querySelector("[data-account-purpose-note]").textContent = purposeNote(profile,session.mode,venue?.id);
      form.querySelector('[type="submit"]').disabled = !inputs;
    } else if (field.name === "credential_id" && field.form?.dataset.accountForm === "replace") {
      const credential = dataView.credentials.find(row => row.id === field.value);
      if (!credential) return;
      const form = field.form;
      const profile = accountProfile(catalog,dataView.account);
      clearMaterialInputs(form);
      form.querySelector("[data-account-purpose-note]").textContent = purposeNote(profile,session.mode,dataView.account.venue);
      form.querySelector('[type="submit"]').textContent = replacementButton(credential);

    }
  }, {signal});
  signal.addEventListener("abort",() => clearMaterialInputs(root),{once:true});
  set(heading(title, "正在读取本机记录。"), true);
  void load();
}
