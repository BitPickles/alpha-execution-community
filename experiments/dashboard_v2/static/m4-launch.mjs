import { currentM4Runtime, currentM4Recovery, m4ExecutionStatus, m4HedgeNote, m4OriginalObservation, m4OriginalReadFailure, m4Recovery, M4_ACCOUNT_MAX_AGE_MS } from "./m4-source.mjs";
import { esc } from "./ui.mjs";
import { bindOriginalReads } from "./m4-original-reads.mjs";
import { capitalLimit, venueLimit, ownerConfigBound, ownerEvidenceCurrent, readOnlyVenue, M4_STATUS_MAX_AGE_MS } from "./m4-permissions.mjs";

const reasons = {
  "PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED": "交易账户尚未连接。后台正在等待本机钥匙串交接。",
  "PRODUCTION_TECHNICAL_EVIDENCE_REQUIRED": "后台正在核验运行版本和两边账户。",
  "WORKSPACE_CREDENTIAL_SIGNING_REQUIRED": "当前凭据无法核验。请到账户页复核原策略选用的两把 API，再查看原组。",
  "PRODUCTION_BALANCE_REVIEW_CHANGED": "余额已变化。请查看最新差额再确认。",
  "PRODUCTION_MANUAL_BALANCE_NOT_STABLE": "两次账户读数有变化。请等成交或划转入账后重新核对。",
  "PRODUCTION_MANUAL_BALANCE_SCOPE_INVALID": "账户仍有冻结余额，或部分资产缺少可核实的余额。请先核对挂单和流水。",
  "PRODUCTION_MANUAL_BALANCE_REVIEW_UNAVAILABLE": "当前策略没有可单独处理的余额暂停。",
  "PRODUCTION_NATIVE_ORDER_REMAINS": "本机仍有在途委托或未结束的交易组，请到原交易组处理。",
  "PRODUCTION_BALANCE_TRANSFER_EVIDENCE_REQUIRED": "资金流水无法解释差额，余额基线仍待核对。",
  "PRODUCTION_BALANCE_TRANSFER_EVIDENCE_CHANGED": "资金流水仍在变化。请待交易所更新后再核对。",
  "PRODUCTION_OPEN_ORDERS_REMAIN": "交易所仍有挂单。请先核对挂单和成交。",
  "PRODUCTION_ORIGINAL_ORDER_OPEN": "原单仍有挂单，系统正在查询。",
  "DUPLICATE_FILL_CONFLICT": "同一笔成交返回了不同数量、价格或费用。请在本组核对交易所回执。",
  "PRODUCTION_REMAINDER_BELOW_MINIMUM": "按原限价计算，剩余数量低于这项策略的单笔最小金额。",
  "PRODUCTION_REMAINDER_NO_EXACT_QUANTITY": "按原委托剩余额度和数量步长，无法精确配平当前净敞口。",
  "PRODUCTION_REMAINDER_CONFIRMATION_EXPIRED": "本次确认已过期。请核对同组的最新余量后重新确认。",
  "PRODUCTION_REMAINDER_DISPATCH_STOPPED": "补单在发送前被拦截，这次确认已结束。后台将重新核对原组。",
  "PRODUCTION_LOCAL_DISPATCH_CONFLICT": "本机记录显示补单在发送前被拦截，交易所却返回了成交。请核对本组的原始回执。",
  "PRODUCTION_ORIGINAL_RECOVERY_REQUIRED": "请先完成原单恢复和对账。",
  "PRODUCTION_START_REQUEST_REVIEW_CHANGED": "旧版启动请求已停止。请根据当前订单状态选择操作。",
  "VENUE_REQUEST_UNCONFIRMED": "交易所查询回执未核实，挂单、成交或余额仍待确认。",
  "PRODUCTION_VENUE_PERMISSION_DENIED": "交易所拒绝了当前执行所需的请求，后台已暂停新单。",
  "PRODUCTION_ACCOUNT_LEDGER_MISMATCH": "交易所余额与原生账本不一致。",
  "GATE_PERMISSION_API_UNAVAILABLE": "Gate 权限查询暂不可用。",
  "PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED": "账户数据已过期，需要重新核对。",
  "PRODUCTION_RECOVERY_BUY_ACCOUNT_EXPIRED": "账户或手续费估值数据已过期，需要重新核对。",
  "PRODUCTION_RECOVERY_BUY_DEPTH_INSUFFICIENT": "限价内的卖量不足，暂时无法整笔成交。",
  "PRODUCTION_RECOVERY_BUY_GT_FEE_UNVERIFIED": "当前无法确认 Gate 用 GT 扣费，净入数量待核对。",
  "PRODUCTION_RECOVERY_BUY_FEE_RESERVE_UNVERIFIED": "手续费余额不足以保证净入数量。",
  "PRODUCTION_HEDGE_EXACT_QUANTITY_UNAVAILABLE": "扣费后的净数量无法按交易所精度补齐。",
  "PRODUCTION_RECOVERY_BUY_ALREADY_ATTEMPTED": "这次配平的发单机会已使用。请查看订单和成交。",
  "PRODUCTION_RECOVERY_BUY_EXPOSURE_REMAINS": "仍有敞口。请查看原单和恢复单。",
  "PRODUCTION_RECOVERY_BUY_RISK_HALT": "成交已复核，风控仍未放行。请查看事件收件箱。",
  "PRODUCTION_RECOVERY_BUY_RISK_PAUSE": "成交已复核，仍在亏损冷静期或风控复核中。",
  "PRODUCTION_RECOVERY_BUY_ORIGINAL_LIMIT_REQUIRED": "原单缺少可核验的价格上限，请查看执行组。",
  "PRODUCTION_MANAGED_GRANT_UNVERIFIED": "当前策略授权待确认。",
  "PRODUCTION_OPERATOR_INSTALL_UNVERIFIED": "本机实盘控制未安装成功。",
  "PRODUCTION_OPERATOR_UPDATE_UNVERIFIED": "交易后台更新未通过。",
  "PRODUCTION_UPDATE_ORDERS_PENDING": "后台正在核对挂单、成交和敞口。确认结清后可更新。",
  "PRODUCTION_UPDATE_ACCOUNTS_PENDING": "账户数据已过期。等后台重新核对后再更新。",
  "PRODUCTION_HEDGE_SHORTFALL_LIMIT": "少赚累计已达 5 USDT，已暂停新单。",
  "PRODUCTION_HEDGE_PRICE_BAND_UNAVAILABLE": "交易所限价暂无法核实，等待复查。",
  "PRODUCTION_HEDGE_PRICE_BAND_EXPIRED": "交易所限价已过期，等待复查。",
  "PRODUCTION_HEDGE_NET_LOSS": "实盘配平扣费后出现亏损，已暂停新单。",
  "PRODUCTION_HEDGE_CANCEL_UNVERIFIED": "这笔挂单的最新状态需要核对。请查看原单回执。",
  "PRODUCTION_HEDGE_ORDER_ENDED": "原配平挂单已结束，本组仍需核对剩余敞口。",
  "PRODUCTION_HEDGE_REVIEW_CHANGED": "原组委托、成交或可补数量已经变化，请核对后再确认。",
  "PRODUCTION_STRATEGY_SETTINGS_INVALID": "请选择交易方向，并检查金额格式。",
  "PRODUCTION_STRATEGY_SETTINGS_OUTSIDE_SCOPE": "策略额度或单腿金额超出当前账户和交易范围。请查看已核验上限。",
  "PRODUCTION_STRATEGY_SETTINGS_BUSY": "策略有未结束的订单或仍在运行。处理完成并暂停后可修改配置。",
  "PRODUCTION_STRATEGY_SETTINGS_CHANGED": "策略配置或后台范围已变化。请查看当前配置再操作。",
  "PRODUCTION_STRATEGY_TEST_PENDING": "后台正在记录上一轮试跑结果。完成后可再次启动。",
  "PRODUCTION_START_REQUEST_EXPIRED": "启动请求已超过核验时限。请查看当前状态后再启动。",
  "PRODUCTION_CONTROL_STATE_CHANGED": "后台操作状态已变化。请查看最新结果再启动。",
  "PRODUCTION_STRATEGY_CAPITAL_LIMIT": "当前策略资金占用超过保存的总额度。",
  "PRODUCTION_GATE_EXIT_REVIEW_CHANGED": "原单状态或处置方案已变化，请刷新面板。",
  "PRODUCTION_GATE_EXIT_BITGET_ACTIVITY": "Bitget 的订单、成交或资金流水检查未通过。后台尚未确认是哪项，原单仍待处理。",
  "PRODUCTION_GATE_EXIT_BALANCE_UNVERIFIED": "账户余额与原单成交无法对上。交易继续暂停。",
  "PRODUCTION_GATE_EXIT_DEPTH_INSUFFICIENT": "保本价范围内的买量不足。交易继续暂停。",
  "PRODUCTION_GATE_EXIT_WOULD_LOSE_MONEY": "按当前手续费计算会亏损。交易继续暂停。",
  "PRODUCTION_GATE_EXIT_NOT_SETTLED": "卖回单未核实配平。再次复查会查询这笔原单。",
  "PRODUCTION_GATE_EXIT_EVIDENCE_EXPIRED": "盘口、手续费或账户数据已过期。请查看原单状态。",
  "M4_LOCAL_KEYCHAIN_ACCESS_REQUIRED": "本机钥匙串未解锁或未允许读取交易凭据。解锁钥匙串后可重试。",
  "PRODUCTION_OPERATOR_UNAVAILABLE": "本机后台暂不可用。请等待状态刷新后重试。",
  "PRODUCTION_RECOVERY_BUY_GROUP_CHANGED": "待处理的订单组已变化。请查看最新订单。",
  "PRODUCTION_HEDGE_AUTHORIZATION_CHANGED": "现有策略授权已变化，请核对账户和授权范围。",
  "PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED": "当前组的自动配平条件或既有授权待核对。可以先核对原单。",
  "PRODUCTION_RECOVERY_BUY_QUOTE_INSUFFICIENT": "策略可用 USDT 不足，请核对资金池。",
  "PRODUCTION_CAPITAL_LIMIT": "当前占用超过策略资金上限。",
  "PRODUCTION_LOSS_LIMIT": "预计亏损超出已批准的单轮或单日范围。",
  "BITGET_SNAPSHOT_TOO_OLD": "Bitget 行情过期，等待新报价。",
  "PAIR_UNSYNCHRONIZED": "两边行情暂未同步。",
  "FEE_MARK_EXPIRED": "手续费估值报价已过期，等待更新。",
  "FEE_MARK_UNAVAILABLE": "手续费估值报价暂不可用。",
  "ACTION_IN_PROGRESS": "后台正在处理上一次操作。",
};

const actionNames = {
  install: "启用本机控制", update: "更新交易后台", authorize: "确认持续授权", pause: "暂停策略",
  "check-original": "核对原单", "resume-hedge": "继续本组配平", recover: "提交限价配平",
  "take-over": "接管本组", "cancel-hedge": "撤补腿挂单",
  "configure-strategy": "保存策略配置",
  "test-strategy": "实盘试跑一轮",
  "accept-balance": "核对流水并记账", continue: "启动交易",
};
const groupActions = ["check-original", "take-over", "cancel-hedge", "resume-hedge", "recover"];
const checking = {
  "check-original": "查询原订单、成交及余额并核对账本。",
  "take-over": "等待后台确认本组已交给人工处理。",
  "cancel-hedge": "核对这笔挂单和已成交量，再提交撤单。",
  "configure-strategy": "核验策略参数和可用账户范围。",
  "resume-hedge": "按既有授权复核当前组，准备继续自动配平。",
  recover: "核对原单、账户、实时盘口和手续费，满足条件后提交限价配平单。",
  "accept-balance": "核对账户余额、挂单和资金流水。",
  continue: "核对账户、未完成订单和风控，确认后开启下单通道。",
  "test-strategy": "核验账户和策略配置，准备按当前条件试跑一组。",
};
const busyStatuses = ["CHECKING", "WAITING"];
const ambiguousReplies = ["STATUS_UNAVAILABLE", "PRODUCTION_OPERATOR_UNAVAILABLE"];
const confirmationWindowMs = 18_000;
const pendingKey = "m4-dashboard-pending-operator";
const lastGroupRequestKey = "m4-dashboard-group-receipt";

function groupRequest(body) {
  return Boolean(body && groupActions.includes(body.action) && /^[a-f0-9]{32}$/.test(body.id ?? "")
    && /^grp-[a-f0-9]{20}$/.test(body.group ?? ""));
}

function sameReceipt(body, job) {
  return job?.id === body.id && job.action === body.action && job.group === body.group;
}

function stillApplies(body, runtime) {
  const plan = currentM4Recovery(runtime);
  if (!plan || plan.group !== body.group) return false;
  if (body.action === "check-original") return plan.canCheckOriginal === true;
  if (body.action === "take-over") return plan.canTakeOver === true;
  if (runtime.operator.technicalReady !== true) return false;
  if (body.action === "cancel-hedge") return plan.controlledBy === "USER" && plan.cancelOrder === body.order;
  if (body.action === "recover") return plan.action === "CHECK" && plan.review === body.review;
  return runtime.authorization?.state === "ACTIVE" && runtime.operator.preference === "PAUSED" &&
    plan.canResumeHedge === true && plan.endedOrder === body.order;
}

const recentGroupLimit = 32;

function safeGroupRefs(rows) {
  const groups = new Map();
  for (const row of rows) {
    if (groupRequest(row) && !groups.has(row.group)) {
      groups.set(row.group, {id:row.id,group:row.group,action:row.action});
      if (groups.size === recentGroupLimit) break;
    }
  }
  return [...groups.values()];
}

function sessionGroupRefs() {
  try {
    const stored = JSON.parse(sessionStorage.getItem(lastGroupRequestKey));
    return safeGroupRefs(Array.isArray(stored) ? stored : [stored]);
  } catch { return []; }
}

export function lastM4GroupRequest(group, native = []) {
  return safeGroupRefs(Array.isArray(native) ? native : []).find(row=>row.group === group) ??
    sessionGroupRefs().find(row=>row.group === group) ?? null;
}

function rememberGroupRequest(body) {
  try { sessionStorage.setItem(lastGroupRequestKey,JSON.stringify(safeGroupRefs([body,...sessionGroupRefs()]))); }
  catch { /* The signed owner heartbeat and pending request remain available. */ }
}

export function reasonText(reason) {
  if (Object.hasOwn(reasons, reason)) return reasons[reason];
  if (typeof reason === "string" && (reason.startsWith("GATE_WS_") || reason.startsWith("PRODUCTION_FINAL_BOOK_"))) {
    return "实时盘口暂未核验。";
  }
  return reason ? `后台检查未通过（${reason}）。请查看关联订单或事件。` : "";
}

function hedgeFillsMarkup(runtime, now = Date.now()) {
  const pair = runtime?.unfinishedPair;
  const at = runtime?.accountObservedAtMs;
  if (!pair || pair.state === "ORIGINAL_ORDER_UNKNOWN" || !Number.isSafeInteger(at) ||
      now - at < -2000 || now - at > M4_ACCOUNT_MAX_AGE_MS) return "";
  const plan = m4Recovery(runtime);
  const rows = plan?.secondFilled !== undefined ?
    [["首腿成交", plan.firstFilled], ["第二腿成交", plan.secondFilled],
     plan.netRemaining ? ["剩余净敞口", plan.netRemaining] : ["待补买", plan.quantity]] :
    [["首腿成交", pair.confirmedFirstFill], ["配平成交", pair.hedge?.confirmedHedgeFill]];
  if (rows.some(([,qty]) => typeof qty !== "string" || !/^\d{1,14}(?:\.\d{1,16})?$/.test(qty))) return "";
  const scale = Math.max(...rows.map(([,qty]) => Number(qty)));
  if (scale === 0) return "";
  return rows.map(([label,qty]) => `<div><span>${label}</span><meter aria-label="${label}数量"
    min="0" max="${scale}" value="${qty}"></meter><strong>${qty}</strong></div>`).join("");
}

export function m4StartChecks(runtime, launch, verifiedWrites, now = Date.now()) {
  if (!runtime || verifiedWrites === null) return { blocker: "正在等待后台最新状态。", rows: [] };
  if (["STARTING","STOPPED"].includes(runtime.state) ||
      Number.isSafeInteger(runtime.lastSampleAtMs) && !ownerEvidenceCurrent(runtime,now,M4_STATUS_MAX_AGE_MS)) {
    return {blocker:"等待后台的当前运行和授权状态。",rows:[
      ["本人运行授权","待核验。"],["新组下单通道","待后台确认。"]]};
  }
  const { operator, unfinishedPair, executionReason, durableHalt, orders } = runtime;
  const waitingForKeychain = executionReason === "PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED";
  const pairUnknown = unfinishedPair?.state === "ORIGINAL_ORDER_UNKNOWN";
  const originalFailure = runtime.lastReadFailure?.operation === "original-order";
  const readFailure = originalFailure ? m4OriginalReadFailure(runtime.lastReadFailure, runtime.lastSampleAtMs, m4Recovery(runtime)?.group) : runtime.lastReadFailure;
  const venueName = { bitget: "Bitget", gate: "Gate" }[readFailure?.venue];
  const readOperation = originalFailure ? "原单查询" : "查询";
  const readDetail = venueName && Number.isInteger(readFailure.httpStatus)
    ? ` ${readFailure.scope === "GROUP" ? "本组" : "后台"} ${venueName} ${readOperation}返回 HTTP ${readFailure.httpStatus}。` +
      (readFailure.scope === "RUNTIME" ? "这次查询的订单组归属待核对。" : "") : "";
  const unsettled = unfinishedPair ? (pairUnknown ? reasonText(executionReason) + readDetail : "仍有原单等待处理。") : "";
  const orderBlocker = unfinishedPair ? (unsettled || "原单状态待核对。") : orders > 0 ? `交易所仍有 ${orders} 笔挂单。` : "";
  const accountAt = runtime.accountObservedAtMs;
  const accountsFresh = Number.isSafeInteger(accountAt) && now - accountAt >= -2000 && now - accountAt <= M4_ACCOUNT_MAX_AGE_MS;
  const accountNote = runtime.balanceMismatch || runtime.balanceReview ? reasonText("PRODUCTION_ACCOUNT_LEDGER_MISMATCH") : "";
  const accountsReady = accountsFresh && runtime.accounts?.bitget === "已核对" && runtime.accounts?.gate === "已核对";
  const exposure = runtime.exposureQuantity;
  const flat = exposure === 0 || typeof exposure === "string" && /^0(?:\.0+)?$/.test(exposure);
  const observedExposure = runtime.originalOrderAudit?.groupExposureQuantity;
  const historical = observedExposure && Number.isSafeInteger(runtime.originalOrderAudit.endMs) ?
    ` 北京时间 ${new Date(runtime.originalOrderAudit.endMs).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false})} 的历史核验曾记录 +${observedExposure} OPENAI。` : "";
  const exposureBlocker = pairUnknown ? "当前剩余敞口待确认。" + historical : exposure != null && !flat
    ? `剩余敞口 ${exposure} OPENAI。` : unfinishedPair ? "剩余敞口待确认。" : "";
  const saved = operator?.strategySettings;
  const configured = ownerConfigBound(operator);
  const authorized = runtime.authorization?.state === "ACTIVE";
  const canAuthorizeOnStart = configured && runtime.authorization?.state === "REVIEW";
  const supportsSettings = Object.hasOwn(operator ?? {}, "strategySettings");
  const settingChanged = saved && !configured;
  const readOnly = readOnlyVenue(runtime,now);
  const authBlocker = waitingForKeychain ? reasonText(executionReason) :
    settingChanged ? reasonText("PRODUCTION_STRATEGY_SETTINGS_CHANGED") :
    supportsSettings && !configured ? "请保存策略配置后启动。" :
    !authorized && !canAuthorizeOnStart ? "持续授权尚未生效。" :
    executionReason === "PRODUCTION_VENUE_PERMISSION_DENIED" ? reasonText(executionReason) + readDetail :
    readOnly ? `${readOnly} 已明确报告这组 API 只有读取权限。` : "";
  const riskBlocker = runtime.lossPauseUntilMs > now
    ? `亏损暂停到北京时间 ${new Date(runtime.lossPauseUntilMs).toLocaleTimeString("zh-CN", { timeZone: "Asia/Shanghai" })}。`
    : durableHalt && !operator?.needsRecoveryReview ? reasonText(durableHalt) : "";
  const runningVersion = runtime.sourceRevision?.slice(0, 7);
  const targetVersion = launch?.targetRevision?.slice(0, 7);
  const versionLabel = runningVersion ? `当前 ${runningVersion}。` : "";
  const versionBlocker = operator?.technicalReady === true ? "" : "后台版本尚未通过核验。";
  const updateNote = launch?.updateAvailable ? ` 有可选更新${targetVersion ? `至 ${targetVersion}` : ""}。` : "";

  const rows = [
    ["策略配置", settingChanged ? "当前账户范围与已保存版本需要重新核对。" : configured ? `已保存版本 ${operator.strategySettings.version.slice(0,8)}。`
      : supportsSettings ? "待本人选择买入方向和额度。" : "当前后台未报告固定策略配置。"],
    ["本人运行授权", authorized ? "已授权。开启新组仍由后台检查当前状态。" : canAuthorizeOnStart ? "待本人确认本次授权并启动。" :
      runtime.authorization?.state === 'REVIEW' ? "待本人确认。" : "授权状态待核验。"],
    ["原单与挂单", orderBlocker || (accountsFresh && orders === 0 ? "当前无挂单及待处理原单。" : "交易所挂单待核对。")],
    ["双边对账", accountNote || (accountsReady ? "Bitget、Gate 余额已核对。" : "等待 Bitget、Gate 余额核验。")],
    ["剩余敞口", exposureBlocker || (accountsFresh && flat ? "0 OPENAI。" : "待交易所成交和余额确认。")],
    ["风险检查", riskBlocker || (verifiedWrites ? "下单门禁已放行。" : "启动时复核盘口、手续费、资金和损失限额。")],
    ["交易后台版本", versionLabel + (versionBlocker || "版本已核验。") + updateNote],
  ];
  const blocker = verifiedWrites === true ? "下单通道已开启。" : authBlocker || orderBlocker ||
    exposureBlocker || riskBlocker || versionBlocker || (operator?.preference !== "PAUSED" ? "后台正在复查启动状态。" : null);
  return { blocker, rows };
}

export function m4OriginalAuditRows(audit, failure) {
  const beijing = ms => new Date(ms).toLocaleString("zh-CN", {timeZone:"Asia/Shanghai", hour12:false}) + "（北京时间）";
  const venue = failure?.venue === "bitget" ? "Bitget" : "Gate";
  const recent = failure ? [[`${failure.scope === 'GROUP' ? '本组' : '后台'}最近一次 ${venue} 原单查询`,
    `HTTP ${failure.httpStatus}。原单受理、成交和剩余敞口均待核对。` + (failure.scope === 'RUNTIME' ? "该次查询的订单组归属待核对。" : "")],
    ["查询时间", beijing(failure.atMs)]] : [];
  if (!audit) return recent;
  const { details, checks } = audit;
  const code = details?.businessCode;
  const httpStatus = details?.httpStatus;
  const lookup = httpStatus ? `HTTP ${httpStatus}` : "待核验";
  const business = code === "25204" ? "，25204（交易所查无该单）" : code ? `，业务码 ${code}` : "，交易所业务码待读回";
  const records = (name, row) => Number.isInteger(row?.pairRows) ? `${row.pairRows} 条 ${name}，已读 ${row.pages} 页。` : `${name}待核验。`;
  const fills = checks.fills;
  const usdt = checks.USDT;
  const summary = [
    ...recent, ["历史核验结束", beijing(audit.endMs)],
    ["Bitget 单笔查询", details?.found ? "核验当时已在交易所读到原单。" : `核验当时 ${lookup}${business}。原单受理回执缺失。`],
    ["挂单 / 历史", records("现挂", checks.open) + records("历史委托", checks.history) + (audit.gateOpenZero ? "核验当时 Gate 无挂单。" : "")],
    ["Bitget 成交", records("PREOPAIUSDT 成交", fills) + (fills?.firstPageBlocksRecovery
      ? `当时全现货成交检查受阻${fills.otherSymbols?.USDCUSDT ? `，其中有 ${fills.otherSymbols.USDCUSDT} 笔 USDCUSDT 成交` : ""}。` : "")],
    ["Bitget 资金流水", usdt?.status === "PASS" ? `USDT ${usdt.rows} 条${usdt.dealtInRows
      ? `，其中 ${usdt.dealtInRows} 笔成交入账合计 ${usdt.tradedIn} USDT` : ""}。${usdt.firstPageBlocksRecovery ? "核验当时流水检查也未通过。" : ""}` +
      (checks.PREOPAI?.rows === 0 && checks.BGB?.rows === 0 ? " PREOPAI、BGB 各 0 条。" : "") : "待核验。"],
  ];
  return summary;
}

function loadPending() {
  try {
    const row = JSON.parse(sessionStorage.getItem(pendingKey));
    if (row && Object.hasOwn(actionNames, row.body?.action) && Number.isSafeInteger(row.at)) {
      return { ...row, phase: row.phase === "sending" || row.phase === "unresolved" && groupRequest(row.body) ? "confirming" : row.phase };
    }
  } catch { /* In-flight state remains available while the panel is open. */ }
  return null;
}

function settledRequest(request, runtime, launch) {
  const { action, id } = request.body;
  if (action === "update") {
    return launch?.action?.action === "update" && (request.phase === "installing" ||
      ["AUTHORIZING","UPDATING","OPERATOR_UPDATED"].includes(launch.action.status) ||
      launch.action.status !== request.previous);
  }
  if (!runtime) return false;
  const job = runtime.operator?.job;
  if (id) return job?.id === id;
  if (action === "authorize") return runtime.authorization?.state === "ACTIVE";
  const status = launch?.action?.status;
  return runtime.launchControl?.setupAvailable === false || Boolean(status &&
    (status === "AUTHORIZING" || request.phase !== "sending" && status !== request.previous));
}

function actionProgress(runtime, job, request, feedback, launch) {
  if (request) {
    const { body, phase } = request;
    const details = {
      sending: ["正在提交", "正在把操作送到本机后台。"],
      checking: ["后台已接收", checking[body.action] ?? "正在等待后台更新状态。"],
      confirming: ["正在确认回执", "正在读取后台记录，确认这次操作是否已接收。"],
      notReceived: ["后台尚无此请求", "原组的操作条件仍然满足，可以使用同一个请求号重试。"],
      receiptUnavailable: ["回执暂不可读", "工作台会继续查询这次操作的原始回执。"],
      unresolved: ["回执待确认", body.id ? "可重试这次请求，后台会核对原回执。" : "后台暂未确认，请重新核对状态。"],
      authorized: ["授权已保存", "等待后台载入授权。"],
      installing: ["等待本机确认", "请在本机的系统弹窗中确认。"],
      previous: ["后台正在处理", "正在读取上一笔操作的最新进度。"],
    };
    const [label, detail] = details[phase];
    return { action: body.action, label, detail, busy: !["unresolved","notReceived","receiptUnavailable"].includes(phase) };
  }
  if (feedback?.receiptNotice) return {action:feedback.action, label:"原请求待核对", detail:feedback.receiptNotice};
  if (job?.status === "INTERRUPTED") return {action:job.action, label:"处理已中断",
    detail:"另一项操作已接手。原组成交、挂单和敞口仍以交易所核对结果为准。"};
  if (feedback?.reason) {
    return { action: feedback.action, label: "未通过", detail: reasonText(feedback.reason), tone: "danger" };
  }
  if (feedback?.action === "authorize" && runtime?.authorization?.state === "ACTIVE") {
    return { action: "authorize", label: "已完成", detail: "持续授权已生效。", tone: "good" };
  }
  const setup = launch?.action;
  if (setup?.action === "update") {
    if (setup.status === "AUTHORIZING") {
      return { action: "update", label: "等待本机确认", detail: "请在本机的系统弹窗中确认更新。", busy: true };
    }
    if (setup.status === "UPDATING") {
      return { action: "update", label: "正在更新", detail: "后台核对未完成订单、验证安装包并切换版本。", busy: true };
    }
    if (setup.status === "OPERATOR_UPDATED" && !launch.updateVerified) {
      return { action: "update", label: "正在复查", detail: "在新版本上复查账户、风控和下单通道。", busy: true };
    }
    if (setup.status === "CANCELLED") return { action: "update", label: "已取消", detail: "可在此重新发起更新。" };
    if (setup.status !== "OPERATOR_UPDATED" && launch?.updateAvailable) {
      return { action: "update", label: "未通过",
        detail: reasonText(setup.reason ?? "PRODUCTION_OPERATOR_UPDATE_UNVERIFIED"), tone: "danger" };
    }
    if (setup.status === "OPERATOR_UPDATED" && launch.updateVerified && !job &&
        (runtime?.writeEnabled || runtime?.operator?.preference === "PAUSED")) {
      return { action: "update", label: "已完成", detail: "新版本已通过启动核验。", tone: "good" };
    }
  }
  if (!runtime) return null;
  if (setup?.status === "AUTHORIZING") {
    return { action: "install", label: "等待本机确认", detail: "请在本机的系统弹窗中确认安装。完成后后台会核验账户。", busy: true };
  }
  if (busyStatuses.includes(job?.status)) {
    const recovering = job.action === "recover";
    const plan = runtime.operator?.recovery;
    if (recovering && (plan?.action === "QUERY_ONLY" || !runtime.unfinishedPair)) {
      return { action: job.action, label: "核对成交与余额", detail: "正在确认配平单的成交、账户和风控。", busy: true };
    }
    if (job.status === "WAITING") {
      return { action: job.action, label: "等待复查", detail: reasonText(job.reason) + " 后台会自动复查。", busy: true };
    }
    return { action: job.action, label: "后台正在核对", detail: checking[job.action], busy: true };
  }
  if (job?.status === "BLOCKED" && job.action === "recover" && job.evidence?.outcome === "PAIRED")
    return {action:job.action, label:"本组已配平，策略暂停",
      detail:`补单成交 ${job.evidence.quantity}，净敞口为 0。${reasonText(job.reason)}`, tone:"warning"};
  if (job?.status === "BLOCKED") return { action: job.action, label: "未通过", detail: reasonText(job.reason), tone: "danger" };
  if (job?.status === "DONE" && job.action === "check-original") {
    const pairPending = job.evidence?.pairPending;
    return { action: job.action, label: "核对完成",
      detail: pairPending === true ? "订单、成交和余额已复核。本组仍有待处理事项。" :
        pairPending === false ? "订单、成交和余额已复核。本组已结清。" : "请查看当前订单组和对账状态。",
      tone: "good" };
  }
  if (!groupActions.includes(job?.action) && runtime.operator?.preference === "RUN" && runtime.writeEnabled !== true &&
    ["ACCOUNT_PAUSED","MARKET_PAUSED","ORDER_RECOVERY","LOSS_PAUSED"].includes(runtime.executionState)) {
    const action = runtime.unfinishedPair ? "resume-hedge" : "continue";
    return { action, label: "后台自动复查",
      detail: reasonText(runtime.executionReason) || "正在核对成交、账户和风控。", busy: true };
  }
  if (job?.status === "DONE") {
    if (job.action === "cancel-hedge") {
      if (job.evidence?.status === "CANCEL_REQUESTED")
        return { action: job.action, label: "撤单已提交", detail: "继续查询这笔订单，等待交易所终态及最后成交。" };
      return { action: job.action, label: "原单状态已变化",
        detail: job.evidence?.pairPending === false ? "原单已更新，本组已结清。" : "请查看最新成交、挂单及剩余敞口。" };
    }
    if (job.action === "continue") {
      if (runtime.operator?.preference === "PAUSED") {
        return { action: job.action, label: "策略已暂停", detail: "当前下单通道处于暂停状态。" };
      }
      return m4ExecutionStatus(runtime).writeEnabled === true
        ? { action: "continue", label: "已启动", detail: "后台已确认下单通道开启。", tone: "good" }
        : { action: "continue", label: "等待实盘确认", detail: "后台仍在核对启动条件。", busy: true };
    }
    if (job.action === "resume-hedge") {
      if (job.evidence?.pairPending === false) {
        return { action: job.action, label: "本组已结清", detail: "已核对本组成交、订单和余额。", tone: "good" };
      }
      return { action: job.action, label: "已接续", detail: runtime.unfinishedPair
        ? "正在跟踪原单与敞口。" : "已收到本组接续决定，结清结果待原生账本确认。", tone: "good" };
    }
    if (job.action === "recover" && job.evidence?.originalSecondFilled && job.evidence?.quantity) {
      return {action:job.action, label:"本组已配平",
        detail:`第二腿原成交 ${job.evidence.originalSecondFilled}，补单成交 ${job.evidence.quantity}。两地订单、余额已核对，策略保持暂停。`, tone:"good"};
    }
    const result = {
      recover: "原单已配平，对账和风控已通过。",
      "configure-strategy": "已保存本策略范围和额度。启用前会核验当前账户和风控。",
      "test-strategy": "已登记一轮试跑。进度以订单、成交和对账为准。",
      "take-over": "本组后续自动配平已暂停。已挂出的订单仍按交易所状态更新。",
      "accept-balance": "新余额已入账，对账异常已解除。",
      pause: "暂停请求已生效。",
    };
    return { action: job.action, label: "已完成", detail: result[job.action], tone: "good" };
  }
  if (setup?.status === "CANCELLED") return { action: "install", label: "已取消", detail: "可在此重新启用。" };
  if (setup?.status === "BLOCKED" || setup?.status === "NATIVE_AUTHORIZATION_FAILED") {
    return { action: "install", label: "未通过", detail: reasonText(setup.reason || "PRODUCTION_OPERATOR_INSTALL_UNVERIFIED"), tone: "danger" };
  }
  if (setup?.status === "OPERATOR_INSTALLED") {
    const ready = runtime.operator?.technicalReady;
    return { action: "install", label: ready ? "已完成" : "核验后台", tone: ready ? "good" : "", busy: !ready,
      detail: ready ? "本机控制已启用。" : "正在核对运行版本和交易账户。" };
  }
  return null;
}

function reviewMarkup(review, rules) {
  if (!review) return "";
  const limits = review.limits;
  const loss = limits.realizedLossPolicy;
  const floor = rules?.hedgeFloorBp;
  const wait = rules?.hedgeRepriceWaitMs;
  const reprice = floor == null || wait == null ? "挂单后按补腿底线复查价格。"
    : `交易所确认挂单满 ${esc(wait / 1000)} 秒后，换价须满足扣费后至少 ${esc(floor)} BP。`;
  return `<dl class="live-control-facts">
    <div><dt>策略</dt><dd>OpenAI 盘前库存套利</dd></div>
    <div><dt>账户与品种</dt><dd>Bitget · 尾号 ${esc(review.accountSuffixes.bitget)} · PREOPAIUSDT<br>Gate · 尾号 ${esc(review.accountSuffixes.gate)} · OPENAI_USDT</dd></div>
    <div><dt>交易所额度</dt><dd>Bitget ${esc(venueLimit(limits.quoteByVenue.bitget))} · Gate ${esc(venueLimit(limits.quoteByVenue.gate))}</dd></div>
    <div><dt>总资金 / 敞口上限</dt><dd>${esc(capitalLimit(limits.totalCapitalUsdt))} / ${esc(limits.maxExposureUsdt)} USDT</dd></div>
    <div><dt>单轮 / 单日亏损上限</dt><dd>${esc(limits.maxRoundLossUsdt)} / ${esc(limits.maxDailyLossUsdt)} USDT</dd></div>
    ${loss ? `<div><dt>亏损暂停</dt><dd>小额亏损上限 ${esc(loss.smallLossUsdt)} USDT，暂停 ${esc(loss.pauseSeconds)} 秒，连续亏损 ${esc(loss.maxConsecutiveLosses)} 次触发冻结</dd></div>` : ""}
    <div><dt>订单恢复</dt><dd>${limits.hedgePolicy === "DEPTH_FIRST_BOUNDED_GTC"
      ? `薄的一边先下单。首腿确认成交后按原限价挂补腿。${reprice}少赚累计达到 5 USDT 时停单并提醒。`
      : "点击「提交限价配平」后，在已批准限价内提交一笔 FOK。"}</dd></div>
  </dl>`;
}

export function balanceMarkup(mismatch, review) {
  if (!mismatch && !review) return "";
  const at = mismatch?.observedAtMs ?? review?.observedAtMs;
  const age = Date.now() - at;
  const sample = Number.isSafeInteger(at) && at > 0 && at <= 8.64e15 && age >= -2000
    ? `采样 ${new Date(at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false })} 北京时间${age > M4_ACCOUNT_MAX_AGE_MS ? " · 已过期" : ""}`
    : "采样时间待核对";
  const heading = `<h3>余额对账差异</h3><p>${esc(sample)}</p>`;
  const balances = mismatch?.balancesByVenue;
  if (balances && Object.keys(balances).length) {
    const names = { bitget: "Bitget", gate: "Gate" };
    const fields = { total: "总额", available: "可用", locked: "冻结" };
    return heading + `<dl class="live-control-facts">${Object.entries(balances).flatMap(([venue, assets]) =>
      Object.entries(assets).map(([asset, row]) =>
        `<div><dt>${esc(names[venue] ?? venue)} · ${esc(asset)}</dt><dd>${Object.entries(fields).filter(([key]) =>
          row.delta?.[key] == null || Number(row.delta[key]) !== 0).map(([key, label]) =>
          `${label} · 账本 ${esc(row.ledger?.[key] ?? "未知")} · 交易所 ${esc(row.exchange?.[key] ?? "未知")} · 差额 ${esc(row.delta?.[key] ?? "待核对")}`
        ).join("<br>")}</dd></div>`)).join("")}</dl>`;
  }
  if (review) return heading + `<dl class="live-control-facts">${Object.entries(review.assets).map(([asset, row]) =>
    `<div><dt>Bitget · ${esc(asset)}</dt><dd>账本 ${esc(row.before)}<br>交易所 ${esc(row.after)}<br>差额 ${esc(row.difference)}</dd></div>`).join("")}</dl>`;
  return heading + "<p>账户读数与账本有差异，差额明细待核对。</p>";
}

function settingsMarkup(review, saved, maxLeg) {
  const limits = review.limits;
  const configured = saved?.settings;
  const amount = (id, label, value, ceiling, optional = false) => `<label>${esc(label)}
    <input type="text" inputmode="decimal" name="${id}" value="${esc(value)}" maxlength="18" ${optional ? "" : "required"}
      aria-describedby="limit-${id}"><small id="limit-${id}">${optional ? "本机已授权范围：" : "上限 "}${esc(capitalLimit(ceiling))}</small></label>`;
  const directions = configured?.buyOn ?? [];
  return `<p>Bitget ${esc(review.scope.bitget)} · 尾号 ${esc(review.accountSuffixes.bitget)}<br>
    Gate ${esc(review.scope.gate)} · 尾号 ${esc(review.accountSuffixes.gate)}</p>
    <div class="live-settings-directions">${[["bitget","买 Bitget · 卖 Gate"],["gate","买 Gate · 卖 Bitget"]]
      .map(([venue, label]) => `<label><input type="checkbox" name="buyOn" value="${venue}"${directions.includes(venue) ? " checked" : ""}>
        ${label}</label>`).join("")}</div>
    <div class="live-settings-fields">
      ${amount("bitgetQuote", "Bitget 额度", configured?.quoteByVenue.bitget ?? "", limits.quoteByVenue.bitget, limits.quoteByVenue.bitget === "")}
      ${amount("gateQuote", "Gate 额度", configured?.quoteByVenue.gate ?? "", limits.quoteByVenue.gate, limits.quoteByVenue.gate === "")}
      ${amount("totalCapital", "策略总额度（选填）", configured?.totalCapitalUsdt ?? "", limits.totalCapitalUsdt, true)}
      ${amount("maxLeg", "入场单腿上限", configured?.maxLegUsdt ?? "", maxLeg)}
    </div>`;
}

export function bindM4Launch(header, access, publish) {
  const dialog = document.getElementById("m4-live-control");
  const supported = Boolean(access && dialog && document.documentElement.hasAttribute("data-m4-control"));
  const trigger = supported
    ? '<button type="button" class="live-control-trigger" data-open-live aria-haspopup="dialog">实盘控制</button>' : "";
  if (!supported) return { trigger, update() {} };
  const status = dialog.querySelector("#m4-live-status");
  const operation = dialog.querySelector("[data-live-operation]");
  const operationName = operation.querySelector("[data-operation-name]");
  const operationPhase = operation.querySelector("[data-operation-phase]");
  const operationDetail = operation.querySelector("[data-operation-detail]");
  const progress = operation.querySelector("progress");
  const confirm = dialog.querySelector("[data-confirm-operation]");
  const controls = [...dialog.querySelectorAll("[data-operator]")];
  const pair = dialog.querySelector("[data-live-pair]");
  const checksTitle = dialog.querySelector("#m4-start-checks-title");
  const startChecks = dialog.querySelector("#m4-start-checks");
  const checklist = dialog.querySelector("[data-start-checklist]");
  const checksPanel = dialog.querySelector("[data-live-checks]");
  const hedgeQuantities = dialog.querySelector("[data-hedge-quantities]");
  const pauseDetail = dialog.querySelector("[data-live-pause-detail]");
  const auditPanel = dialog.querySelector("[data-original-audit]");
  const auditFacts = dialog.querySelector("[data-original-audit-facts]");
  const updateOriginalReads = bindOriginalReads(auditPanel, access);
  const review = dialog.querySelector("[data-live-review]");
  const balance = dialog.querySelector("[data-live-balance]");
  const recovery = dialog.querySelector("[data-live-recovery]");
  const groupStatus = dialog.querySelector("[data-live-group-status]");
  const testState = dialog.querySelector("[data-live-test-state]");
  const settingsPanel = dialog.querySelector("[data-live-settings-panel]");
  const strategyLink = dialog.querySelector("[data-bound-strategy]");
  const settingsFields = dialog.querySelector("[data-live-settings-fields]");
  const settingsState = dialog.querySelector("[data-live-settings-state]");
  const saveSettings = dialog.querySelector("[data-save-live-settings]");
  let settingsMarkupKey = null;
  let selectedGroup = null;
  let scopedRequest = null, scopedTimer, primaryData = null;
  let primaryVerdict = m4ExecutionStatus(null);
  let returnFocus = null;
  let data = null;
  let execution = m4ExecutionStatus(null);
  let lastJob = null;
  let pending = loadPending();
  let groupReceipt = null, readingReceipt = false, nextReceiptRead = 0;
  let feedback = null;
  let markup = ["",""];
  let checkMarkup = "";
  let auditMarkup = "";
  let fillMarkup = "";
  let checksContext;

  function render() {
    const current = currentM4Runtime(data);
    const scoped = selectedGroup !== null;
    const activePlan = currentM4Recovery(current);
    const observed = m4OriginalObservation(data);
    const history = !scoped || observed?.group === selectedGroup ? observed : null;
    const d = scoped && activePlan?.group !== selectedGroup ? null : current;
    const launch = scoped ? null : data?.launchControl;
    const operator = d?.operator;
    const plan = d && activePlan;
    const job = scoped && current?.operator?.job?.group === selectedGroup ? current.operator.job : operator?.job;
    const closedReceipt = job?.status === "DONE" &&
      (["check-original", "resume-hedge", "cancel-hedge"].includes(job.action) && job.evidence?.pairPending === false ||
       job.action === "recover");
    const original = groupReceipt && (!scoped || groupReceipt.group === selectedGroup) ? groupReceipt : null;
    const latest = scoped && (job?.group !== selectedGroup || !d && !closedReceipt) ? null : job;
    const viewJob = original && (!latest || scoped && latest.id !== original.id) ? original : latest;
    const groupSettled = viewJob?.status === "DONE" && viewJob.group === plan?.group && viewJob.evidence?.pairPending === false;
    const observingCurrent = groupRequest(pending?.body) && sameReceipt(pending.body, viewJob) && busyStatuses.includes(viewJob.status);
    const viewPending = (scoped && pending?.body.group !== selectedGroup || observingCurrent) ? null : pending;
    const grant = d?.authorization;
    const installing = launch?.action?.status === "AUTHORIZING" && launch.action.action !== "update";
    const updating = launch?.action?.action === "update" &&
      ["AUTHORIZING","UPDATING","OPERATOR_UPDATED"].includes(launch.action.status) && !launch.updateVerified;
    const jobBusy = busyStatuses.includes(job?.status);
    const delayed = !scoped && !d && busyStatuses.includes(lastJob?.status);
    const busy = Boolean(pending || installing || updating || jobBusy);
    const hasPair = Boolean(d?.unfinishedPair) && !groupSettled;
    const verified = operator?.technicalReady === true;
    const { blocker: startBlocker, rows } = m4StartChecks(d, launch, execution.writeEnabled);
    const operationState = actionProgress(d ?? (viewJob ? {} : null), viewJob, viewPending,
      scoped && feedback?.group !== selectedGroup ? null : feedback, launch) ?? (delayed ? {
      action: lastJob.action, label: "正在刷新进度", detail: "正在等待后台返回最新状态。", busy: true,
    } : null);
    const detail = execution.writeEnabled === false && d?.executionReason === "PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED"
      ? reasonText(d.executionReason) : execution.reason ? execution.reason.replace(/[。！？]$/, "") + "。" : "";
    const belowMinimum = plan?.reason === "PRODUCTION_REMAINDER_BELOW_MINIMUM";
    const noExactQuantity = plan?.reason === "PRODUCTION_REMAINDER_NO_EXACT_QUANTITY";
    const message = scoped && !d
      ? history ? "上次观测仍有未结原单，当前状态待更新。" : current ? "这一组当前已不是待处置组。请查看原记录。" : "正在等待该组最新状态。"
      : scoped && plan?.review ? "新开仓已暂停，等待你确认本组余量。" :
        scoped && belowMinimum ? "新开仓已暂停，本组余量低于策略单笔最低额。" :
        scoped && noExactQuantity ? "新开仓已暂停，本组余量无法精确配平。" :
        scoped && plan?.remainderAttempted && !plan.remainderDispatchBlocked ? "新开仓已暂停，正在核对本组补单。" :
        scoped && plan?.endedOrder ? "配平已暂停，等待你决定是否继续。" : execution.label + "。" +
        (detail && !["HEDGE_WORKING","HEDGE_CHECKING"].includes(d?.executionState) ? " " + detail : "");
    dialog.querySelector("#m4-live-title").textContent = scoped ? "订单组处置" :
      document.documentElement.hasAttribute("data-local-workspace") ? "策略实盘控制" : "OpenAI 实盘控制";
    if (status.textContent !== message) status.textContent = message;
    status.dataset.tone = scoped && (plan?.review || belowMinimum || noExactQuantity || plan?.remainderAttempted) ? "warning" : execution.tone;

    operation.hidden = !operationState;
    if (operationState) {
      const name = actionNames[operationState.action] ?? "实盘操作";
      if (operationName.textContent !== name) operationName.textContent = name;
      if (operationPhase.textContent !== operationState.label) operationPhase.textContent = operationState.label;
      const detail = operationState.detail ?? "";
      if (operationDetail.textContent !== detail) operationDetail.textContent = detail;
      operation.dataset.tone = operationState.tone ?? "";
      progress.hidden = !operationState.busy;
    }
    const checkOnly = viewPending?.phase === "receiptUnavailable";
    confirm.hidden = !(checkOnly || viewPending?.phase === "notReceived" && stillApplies(viewPending.body, current) ||
      viewPending?.phase === "unresolved" && (!scoped || d) && !groupRequest(viewPending?.body));
    confirm.textContent = checkOnly ? "重新读取回执" : viewPending?.body?.id ? "重试原请求" : "返回操作";

    pair.hidden = !hasPair && !scoped;
    const unresolved = d?.dashboardLedger?.production?.groups?.filter(group => group.status === "RECOVERY_REQUIRED") ?? [];
    const group = selectedGroup ?? plan?.group ?? (unresolved.length === 1 ? unresolved[0].id : null);
    pair.href = group ? "/#group/" + encodeURIComponent(group) : "/#records";
    const context = hasPair || scoped ? group ?? "active" : "startup";
    if (checksContext !== context) {
      checksPanel.open = context === "startup";
      checksContext = context;
    }
    const fills = hedgeFillsMarkup(d);
    if (fillMarkup !== fills) hedgeQuantities.innerHTML = fills;
    fillMarkup = fills;
    hedgeQuantities.hidden = !fills;
    const title = hasPair ? "订单与账户检查" : "启动检查";
    if (checksTitle.textContent !== title) checksTitle.textContent = title;
    const startText = startBlocker ?? "可以提交启动检查。后台复核通过后开启下单。";
    if (startChecks.textContent !== startText) startChecks.textContent = startText;
    startChecks.hidden = hasPair || scoped;
    startChecks.closest("section").hidden = scoped && !d;
    const nextChecks = rows.map(([label, detail]) => `<div><dt>${esc(label)}</dt><dd>${esc(detail)}</dd></div>`).join("");
    if (checkMarkup !== nextChecks) checklist.innerHTML = nextChecks;
    checkMarkup = nextChecks;
    const groupAudit = d?.originalOrderAudit ?? (history ? data?.originalOrderAudit : null);
    const details = m4OriginalAuditRows(groupAudit, history?.failure);
    const nextAudit = details.map(([label, detail]) => `<div><dt>${esc(label)}</dt><dd>${esc(detail)}</dd></div>`).join("");
    if (auditMarkup !== nextAudit) auditFacts.innerHTML = nextAudit;
    auditMarkup = nextAudit;
    const readGroup = selectedGroup ?? plan?.group ?? history?.group;
    updateOriginalReads(readGroup, data?.sourceRevision, Boolean(readGroup && hasPair && plan?.group === readGroup
      && d.mode === "PROTECTED_READ_ONLY" && d.writeEnabled === false && !["STARTING","STOPPED"].includes(d.state)));
    auditPanel.hidden = !details.length && !readGroup;
    const pauseText = operator?.preference === "PAUSED" ? "自动配平已停止。原单和剩余敞口继续待处理。" :
      "停止自动配平会暂停策略，原单和剩余敞口继续待处理。";
    const pendingOrder = hasPair && (d.unfinishedPair.hedge?.state === "WORKING" || d.unfinishedPair.state === "ORIGINAL_ORDER_UNKNOWN");
    const manual = plan?.controlledBy === "USER";
    groupStatus.hidden = !plan?.controlledBy || Boolean(plan.endedOrder) ||
      (plan.review || belowMinimum || noExactQuantity || plan.remainderAttempted) && plan.controlledBy === "WAITING";
    const controlText = {
      USER: "人工接管中。已挂单继续按交易所真实状态更新。",
      SYSTEM: "由系统处理。当前组继续按策略规则核对与配平。",
      WAITING: "本组等待核对或处理。",
    }[plan?.controlledBy] ?? "";
    if (groupStatus.textContent !== controlText) groupStatus.textContent = controlText;
    const pauseNotice = pendingOrder ? pauseText + " 已挂出或状态不明的订单仍需核对。" : pauseText;
    if (pauseDetail.textContent !== pauseNotice) pauseDetail.textContent = pauseNotice;
    pauseDetail.hidden = !hasPair || manual || (operator?.preference === "PAUSED" && !pendingOrder);
    const boundId = operator?.workspaceInstallation?.id ?? operator?.workspaceStrategy?.id;
    const fromWorkspace = typeof boundId === "string" && /^ls-[a-f0-9]{32}$/.test(boundId);
    strategyLink.hidden = scoped || !fromWorkspace;
    if (fromWorkspace) strategyLink.href = "/#live-strategies/" + boundId;
    const supportsSettings = !scoped && !fromWorkspace && Object.hasOwn(operator ?? {}, "strategySettings") &&
      typeof operator?.strategyMaxLegUsdt === "string" && Boolean(grant?.review?.limits);
    const configured = operator?.strategySettings;
    const showReview = !scoped && !fromWorkspace && Boolean(grant?.review?.limits) && grant?.state === "REVIEW";
    const settingsKey = supportsSettings ? `${grant.review.id}:${configured?.version ?? ""}` : null;
    if (settingsKey !== settingsMarkupKey) {
      settingsFields.innerHTML = supportsSettings ? settingsMarkup(grant.review, configured, operator.strategyMaxLegUsdt) : "";
      settingsMarkupKey = settingsKey;
    }
    settingsPanel.hidden = !supportsSettings;
    const editUnavailable = busy || hasPair || !verified || operator?.preference !== "PAUSED";
    settingsFields.disabled = editUnavailable;
    saveSettings.disabled = editUnavailable;
    settingsState.textContent = hasPair || operator?.preference === "RUN"
      ? "本组结束且策略暂停后可修改配置。"
      : !verified ? "后台正在核验运行版本。"
      : configured && operator?.strategySettingsValid === false ? reasonText("PRODUCTION_STRATEGY_SETTINGS_CHANGED")
      : configured ? `已保存版本 ${configured.version.slice(0, 8)}，用于后续新组。`
      : "请选择买入方向并填写额度。保存后可在此核验绑定账户和运行授权。";
    const canTest = supportsSettings && Boolean(configured?.version) && operator?.strategySettingsValid === true;
    const trial = operator?.testRun;
    const trialOutcome = {
      PAIRED: "双腿已配平并对账。",
      BITGET_COVERED: "已有组已处置并对账。",
      FIRST_VENUE_CLOSED: "首腿退出已对账。",
      ZERO_FILL: "交易所确认零成交。",
      NEVER_DISPATCHED: "本组未派单。",
    }[trial?.outcome];
    const trialNote = {
      WAITING: "试跑等待满足策略条件。",
      PROCESSING: "试跑订单组处理中。系统继续核对订单和成交。",
      DONE: trialOutcome ? "试跑已结束。 " + trialOutcome : "试跑已结束。请查看执行组回执。",
      STOPPED: "试跑已暂停。",
      UNVERIFIED: "试跑结果待核对，策略已暂停。",
    }[trial?.status];
    testState.hidden = scoped || !canTest && !trialNote;
    testState.textContent = trialNote ?? (!canTest ? "" : grant?.state !== "ACTIVE" ?
      "实盘试跑使用当前账户和品种已有的实盘能力。此处的能力尚未启用。" :
      `入场计划每腿最多 ${configured.settings.maxLegUsdt} USDT。配平遵循系统风控，处理一组后暂停。`);
    const showBalance = Boolean(d?.balanceMismatch || d?.balanceReview);
    const next = [showReview ? reviewMarkup(grant.review, d.rules) : "",
      showBalance ? balanceMarkup(d.balanceMismatch, d.balanceReview) : ""];
    if (next[0] !== markup[0]) review.innerHTML = next[0];
    if (next[1] !== markup[1]) balance.innerHTML = next[1];
    markup = next;
    review.hidden = !showReview;
    balance.hidden = !showBalance;
    recovery.hidden = !plan && !history;
    const canResumeHedge = verified && grant?.state === "ACTIVE" && hasPair &&
      operator?.preference === "PAUSED" && plan?.canResumeHedge === true;
    const endedHedge = plan?.endedOrder && d?.unfinishedPair?.hedge;
    const hedgeAsset = {gate: "OPENAI", bitget: "PREOPAI"}[endedHedge?.venue];
    const recoveryText = history && (!plan || !Object.hasOwn(plan,"canCheckOriginal")) ?
        history.note + `观测时间 ${new Date(history.observedAtMs).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false})}（北京时间）。` +
         (plan ? "可展开「原单只读核验」重新查询这组委托和成交。" : "正在等待新的原单核对结果。") :
      endedHedge ? `原挂单已${endedHedge.endedStatus === "EXPIRED" ? "到期" : "撤销"}，本系统没有撤单记录。` +
        `剩余待配 ${endedHedge.remainingQty}${hedgeAsset ? " " + hedgeAsset : ""}。继续后按原策略处理，本组结束后保持暂停。` :
      canResumeHedge ? "按既有授权继续本组配平。新订单须等本组结清并通过后台复核。" :
      plan?.remainderDispatchBlocked && plan?.review ?
        `上次补单在发送前被拦截。两腿原单和账户已重新核对。确认后沿用同一委托号，在 ${plan.venue === "gate" ? "Gate" : "Bitget"} 补买 ${plan.quantity}，限价 ${plan.limit} USDT。` :
      plan?.review ? (fills ? "原第二腿已结束。" : `首腿成交 ${plan.firstFilled}，第二腿成交 ${plan.secondFilled} 后已结束。`) +
        `确认后仅在 ${plan.venue === "gate" ? "Gate" : "Bitget"} 补买 ${plan.quantity}，限价 ${plan.limit} USDT。仅尝试一次。` :
      noExactQuantity ?
        `卖出腿基币手续费 ${plan.sellBaseFee} ${plan.venue === "bitget" ? "OPENAI" : "PREOPAI"}，` +
        `买入腿基币手续费 ${plan.buyBaseFee} ${plan.venue === "bitget" ? "PREOPAI" : "OPENAI"}。两腿成交后的净敞口为 ${plan.netRemaining}，尚需净买回。` +
        `原委托最多还可补买 ${plan.originalRemainingCap}，数量步长 ${plan.quantityGrid}，每买入 1 单位预计净入 ${plan.netBuyFactor}。` +
        "在原范围内无法精确配平。策略保持暂停，可用「核对原单」复查两腿成交、费用和账户。" :
      plan?.reason === "PRODUCTION_REMAINDER_BELOW_MINIMUM" ?
        `剩余敞口需补买 ${plan.quantity}。按固定原限价 ${plan.limit} USDT 计算，` +
        (plan.notionalUsdt && plan.minLegUsdt ? `${plan.notionalUsdt} USDT 低于策略的单笔最低金额 ${plan.minLegUsdt} USDT。` : "余量低于策略的单笔最低金额。") +
        "两腿原单均已结束，策略保持暂停。当前只能核对原单。交易所更正成交或手续费记录后，后台会重新计算余量。" :
      plan?.remainderDispatchBlocked ? "补单在本机发送前被拦截。可用「核对原单」重新检查两腿和账户，核对通过后在本组重新确认。" :
      plan?.remainderSubmitted && plan.remainderFilled !== undefined ?
        `本次补单已结束，成交 ${plan.remainderFilled}。本组的一次补单额度已用完，可继续核对原单和净敞口。` :
      plan?.remainderSubmitted ? "本次补单已经发送。后台正在按原单号核对受理及成交。" :
      plan?.remainderAttempted ? "本次补单已登记，交易所回报待核对。后台只查询这笔原单。" :
      plan?.action === "ATTEMPT_CONSUMED" ? "本次补单已结束，成交为零，一次补单额度已用完。可核对本组原单、成交和剩余敞口。" :
      plan?.action === "QUERY_ONLY" ?
        "正在跟踪已发送的原单。可核对两地委托、成交和余额；待核清前不会追加委托。" :
      d?.unfinishedPair?.hedge ? m4HedgeNote(d.unfinishedPair.hedge) :
      plan?.limit ? `${plan.venue === "gate" ? "Gate" : "Bitget"} · ${plan.symbol} · 净入 ${plan.quantity} · 限价上限 ${plan.limit} USDT · FOK` :
      plan ? "原单价格范围待核验。" : "";
    if (recovery.textContent !== recoveryText) recovery.textContent = recoveryText;

    const actions = {
      install: !scoped && launch?.setupAvailable && !grant,
      update: !groupSettled && Boolean(launch?.updateAvailable),
      authorize: showReview && !supportsSettings && verified,
      pause: !scoped && (operator?.preference === "RUN" || jobBusy && ["recover", "resume-hedge", "continue", "test-strategy"].includes(job.action)),
      "check-original": hasPair && plan?.canCheckOriginal === true,
      "take-over": hasPair && plan?.canTakeOver === true && !(plan.review && plan.controlledBy === "WAITING"),
      "cancel-hedge": verified && hasPair && manual && typeof plan?.cancelOrder === "string",
      "resume-hedge": canResumeHedge,
      recover: verified && hasPair && !canResumeHedge && plan?.action === "CHECK" &&
        (!plan.review || grant?.state === "ACTIVE" && operator?.preference === "PAUSED"),
      "accept-balance": !scoped && verified && Boolean(d?.balanceReview) && !hasPair,
      "test-strategy": !scoped && !hasPair && canTest && grant?.state === "ACTIVE",
      continue: !scoped && !hasPair && (!fromWorkspace || operator?.workspaceStrategy?.id === boundId && operator?.preference === "PAUSED"),
    };
    const activeAction = viewPending?.body.action ?? (updating ? "update" : installing ? "install" :
      busyStatuses.includes(viewJob?.status) ? viewJob.action : delayed ? lastJob.action : null);
    for (const button of controls) {
      const action = button.dataset.operator;
      const active = activeAction === action;
      button.hidden = scoped && !d || !actions[action] && !active;
      button.disabled = Boolean(active || updating || busy && (action !== "pause" || pending?.phase === "sending") ||
        action === "update" && (!d || !launch?.updateReady) || ["continue", "test-strategy"].includes(action) && startBlocker);
      button.textContent = active ? (pending?.phase === "sending" ? "正在提交…" : "处理中…") :
        action === "continue" && grant?.state === "REVIEW" && configured ? "确认授权并启动交易" :
        action === "recover" && plan?.review ? (plan.remainderDispatchBlocked ? "重新确认同一笔补单" : "确认仅配平本组余量") :
        action === "resume-hedge" && plan?.endedOrder ? "继续配平本组余量" :
        action === "resume-hedge" && manual ? "交回自动配平" :
        action === "pause" && hasPair ? "停止自动配平" :
        action === "update" && launch?.firstVenueCloseUpgrade ? "启用首腿保本平仓" :
        action === "update" && launch?.depthFirstUpgrade ?
          (grant?.review?.limits?.hedgePolicy === "DEPTH_FIRST_BOUNDED_GTC" ? "更新自动配平" : "更新并启用薄盘优先") : button.dataset.label;
    }
  }

  function followGroup(group) {
    scopedRequest?.abort();
    clearTimeout(scopedTimer);
    scopedRequest = null;
    if (!group) return;
    const controller = new AbortController();
    scopedRequest = controller;
    data = null;
    execution = m4ExecutionStatus(null);
    async function refreshGroup() {
      let snapshot = null;
      try {
        const response = await fetch("/api/live/groups/"+encodeURIComponent(group)+"/runtime",{
          headers:{Authorization:"Bearer "+access},cache:"no-store",redirect:"error",
          signal:AbortSignal.any([controller.signal,AbortSignal.timeout(4500)])});
        if (response.ok) snapshot = await response.json();
      } catch { /* The current observation expires while the group is unavailable. */ }
      if (controller.signal.aborted) return;
      data = snapshot?.operator?.recovery?.group===group ? snapshot : null;
      execution = m4ExecutionStatus(data);
      sync();
      if (dialog.open) render();
      scopedTimer = setTimeout(refreshGroup,2500);
    }
    void refreshGroup();
  }

  function open(button) {
    selectedGroup = button.dataset.liveGroup ?? null;
    followGroup(button.hasAttribute("data-live-scope") ? selectedGroup : null);
    if (!scopedRequest) { data=primaryData; execution=primaryVerdict; }
    returnFocus = button;
    sync();
    const previous = lastM4GroupRequest(selectedGroup,data?.operator?.recentGroupRequests);
    if (previous && pending?.body.group !== selectedGroup) void readGroupReceipt(previous, true);
    render();
    if (button.hasAttribute("data-live-settings") && !strategyLink.hidden) {
      location.assign(strategyLink.href);
      return;
    }
    if (button.hasAttribute("data-live-settings") && !settingsPanel.hidden) settingsPanel.open = true;
    if (!dialog.open) dialog.showModal();
  }

  document.addEventListener("click", event => {
    const button = event.target.closest("[data-open-live]");
    if (button) open(button);
  });
  dialog.addEventListener("close", () => {
    followGroup(null);
    data=primaryData;
    execution=primaryVerdict;
    (returnFocus?.isConnected ? returnFocus : header.querySelector("[data-open-live]"))?.focus({preventScroll:true});
  });
  pair.addEventListener("click", () => dialog.close());
  strategyLink.addEventListener("click", () => dialog.close());

  function savePending(request) {
    pending = request;
    try {
      if (request) sessionStorage.setItem(pendingKey, JSON.stringify(request));
      else sessionStorage.removeItem(pendingKey);
    } catch { /* The current panel still tracks the request. */ }
  }

  function recordGroupReceipt(job) {
    if (!dialog.open || selectedGroup === null || selectedGroup === job.group) groupReceipt = job;
    if (pending?.body.id !== job.id) return;
    if (busyStatuses.includes(job.status)) {
      if (pending.phase !== "checking") savePending({...pending, phase:"checking"});
    } else savePending(null);
  }

  async function readGroupReceipt(body, force = false) {
    if (readingReceipt || !force && Date.now() < nextReceiptRead) return;
    readingReceipt = true;
    nextReceiptRead = Date.now() + 1800;
    try {
      const response = await fetch("/api/live/receipts/" + body.id, {cache:"no-store", redirect:"error",
        headers:{Authorization:"Bearer " + access}, signal:AbortSignal.timeout(3500)});
      const result = await response.json();
      if (!response.ok || result.id !== body.id) throw new Error("unavailable");
      if (pending?.body.id !== body.id && (selectedGroup !== body.group ||
          lastM4GroupRequest(body.group,data?.operator?.recentGroupRequests)?.id !== body.id)) return;
      if (result.state === "RECORDED") {
        if (!sameReceipt(body, result.receipt)) {
          feedback = {action:body.action, group:body.group, receiptNotice:"后台回执与本组请求不符，请核对原组记录。"};
          if (pending?.body.id === body.id) savePending(null);
        } else recordGroupReceipt(result.receipt);
      } else if (result.state === "NOT_FOUND" && result.receipt === null) {
        const runtime = currentM4Runtime(data);
        if (pending?.body.id === body.id && Date.now() >= pending.at + confirmationWindowMs && runtime) {
          if (stillApplies(body, runtime)) savePending({...pending, phase:"notReceived"});
          else {
            feedback = {action:body.action, group:body.group, receiptNotice:"后台没有收录这次请求，原组的操作条件已改变。"};
            savePending(null);
          }
        }
      } else throw new Error("unavailable");
    } catch {
      if (pending?.body.id === body.id && Date.now() >= pending.at + confirmationWindowMs)
        savePending({...pending, phase:"receiptUnavailable"});
    } finally {
      readingReceipt = false;
      if (dialog.open) render();
    }
  }

  function sync() {
    const runtime = currentM4Runtime(data);
    if (!pending) {
      if (dialog.open && groupReceipt?.action === "resume-hedge" && groupReceipt.status === "DONE" &&
          groupReceipt.evidence?.pairPending !== false && runtime && runtime.operator?.recovery?.group !== groupReceipt.group)
        void readGroupReceipt(groupReceipt);
      return;
    }
    const job = runtime?.operator?.job;
    if (groupRequest(pending.body)) {
      if (sameReceipt(pending.body, job)) recordGroupReceipt(job);
      else if (pending.phase !== "sending") void readGroupReceipt(pending.body);
      return;
    }
    const settled = settledRequest(pending, runtime, data?.launchControl);
    if (settled || pending.phase === "previous" && job &&
      (job.id !== pending.previousJob || busyStatuses.includes(job.status))) {
      if (settled && pending.body.action === "authorize") feedback = { action: "authorize" };
      savePending(null);
    } else if (pending.phase !== "sending" && pending.phase !== "unresolved" && Date.now() >= pending.at + confirmationWindowMs) {
      savePending({ ...pending, phase: "unresolved" });
    }
  }

  async function send(request) {
    savePending(request);
    groupReceipt = null;
    if (groupRequest(request.body)) rememberGroupRequest(request.body);
    feedback = null;
    if (request.body.action === "pause") publish();
    else render();
    let result;
    try {
      const response = await fetch("/api/live/operator", { method: "POST", cache: "no-store",
        signal: AbortSignal.timeout(6500), headers: { Authorization: "Bearer " + access, "Content-Type": "application/json" },
        body: JSON.stringify(request.body) });
      const payload = await response.json();
      if (response.status < 500 || payload.id === request.body.id && groupRequest(request.body)) result = payload;
    } catch { /* A lost response does not establish whether the backend accepted the request. */ }
    if (pending !== request) return;
    const phases = { CHECKING: "checking", WAITING: "checking", DONE: "checking", AUTHORIZED: "authorized",
      AUTHORIZING: "installing", START_REQUESTED: "checking", OPERATOR_INSTALLED: "checking" };
    if (groupRequest(request.body) && sameReceipt(request.body, result) &&
        [...busyStatuses,"DONE","BLOCKED","INTERRUPTED"].includes(result.status)) recordGroupReceipt(result);
    else if (Object.hasOwn(phases, result?.status)) savePending({ ...request, phase: phases[result.status] });
    else if (result?.reason === "ACTION_IN_PROGRESS") savePending({ ...request, phase: "previous" });
    else if (!result || ambiguousReplies.includes(result.reason)) savePending({ ...request, phase: "confirming" });
    else {
      feedback = { action: request.body.action, group: request.body.group,
        reason: result.reason ?? "PRODUCTION_OPERATOR_UNAVAILABLE" };
      savePending(null);
    }
    sync();
    if (request.body.action === "pause") publish();
    else render();
  }

  function submit(action) {
    const current = currentM4Runtime(data);
    const plan = currentM4Recovery(current);
    if (selectedGroup !== null && (!groupActions.includes(action) || plan?.group !== selectedGroup)) return;
    if (groupActions.includes(action) && !plan?.group) return;
    const body = { action };
    if (!["install", "update", "authorize"].includes(action)) body.id = crypto.randomUUID().replaceAll("-", "");
    if (action === "authorize") body.review = data?.authorization?.review?.id;
    if (["continue", "test-strategy"].includes(action) && current?.operator?.strategySettings?.version) {
      body.strategyVersion = current.operator.strategySettings.version;
      body.previousJob = current.operator.job?.id ?? null;
    }
    if (action === "accept-balance") body.review = data?.balanceReview?.id;
    if (action === "recover" && plan.review) body.review = plan.review;
    if (groupActions.includes(action)) body.group = plan.group;
    if (action === "cancel-hedge") body.order = plan.cancelOrder;
    if (action === "resume-hedge" && plan.endedOrder) body.order = plan.endedOrder;
    void send({ body, phase: "sending", at: Date.now(), previous: data?.launchControl?.action?.status,
      previousJob: data?.operator?.job?.id });
  }
  saveSettings.addEventListener("click", () => {
    const current = currentM4Runtime(data);
    const operator = current?.operator;
    if (saveSettings.disabled || selectedGroup !== null || !operator || settingsPanel.hidden) return;
    if (!settingsFields.querySelector('[name=buyOn]:checked')) {
      const first = settingsFields.querySelector('[name=buyOn]');
      first.setCustomValidity('请选择至少一个买入方向。');
      first.reportValidity();
      first.setCustomValidity('');
      return;
    }
    for (const input of settingsFields.querySelectorAll('input[required]')) {
      if (!input.reportValidity()) return;
    }
    const value = name => settingsFields.querySelector(`[name="${name}"]`).value.trim();
    const settings = {
      buyOn: [...settingsFields.querySelectorAll('[name="buyOn"]:checked')].map(input => input.value),
      quoteByVenue: { bitget: value("bitgetQuote"), gate: value("gateQuote") },
      totalCapitalUsdt: value("totalCapital"), maxLegUsdt: value("maxLeg"),
    };
    const body = { action: "configure-strategy", id: crypto.randomUUID().replaceAll("-", ""),
      version: operator.strategySettings?.version ?? null, settings };
    void send({ body, phase: "sending", at: Date.now(), previousJob: operator.job?.id });
  });
  confirm.addEventListener("click", () => {
    if (groupRequest(pending?.body)) {
      if (selectedGroup !== null && pending.body.group !== selectedGroup) return;
      if (pending.phase === "receiptUnavailable") void readGroupReceipt(pending.body, true);
      if (pending.phase === "notReceived" && stillApplies(pending.body, currentM4Runtime(data)))
        void send({...pending, phase:"sending", at:Date.now()});
      return;
    }
    if (pending?.phase !== "unresolved") return;
    if (selectedGroup !== null && (pending.body.group !== selectedGroup ||
        currentM4Runtime(data)?.operator?.recovery?.group !== selectedGroup)) return;
    if (!pending.body.id) {
      feedback = { action: pending.body.action, reason: "PRODUCTION_OPERATOR_UNAVAILABLE" };
      savePending(null);
      render();
      return;
    }
    void send({ ...pending, phase: "sending", at: Date.now() });
  });
  for (const button of controls) {
    button.dataset.label = button.textContent;
    button.addEventListener("click", () => { if (!button.disabled && !button.hidden) submit(button.dataset.operator); });
  }
  return { trigger, get pausePending() { return pending?.body.action === "pause"; }, update(snapshot, verdict) {
    primaryData = snapshot;
    primaryVerdict = verdict;
    if (scopedRequest) return;
    if (snapshot && snapshot.operator?.job?.id !== data?.operator?.job?.id) feedback = null;
    if (currentM4Runtime(snapshot)) lastJob = snapshot.operator?.job ?? null;
    data = snapshot;
    execution = verdict;
    sync();
    if (dialog.open) render();
  } };
}
