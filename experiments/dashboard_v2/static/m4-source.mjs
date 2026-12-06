import { equityStats, numberOrNull } from "./monitor-data.mjs";
import { esc } from "./ui.mjs";
import {channelBadge} from "./order-channel.mjs";
import { ownerStrategyDisplay, readOnlyVenue, M4_STATUS_MAX_AGE_MS, M4_HEARTBEAT_MAX_AGE_MS } from './m4-permissions.mjs';

export const M4_RUNTIME_POLL_MS = 2000;
export { M4_STATUS_MAX_AGE_MS, M4_HEARTBEAT_MAX_AGE_MS };
export const M4_ACCOUNT_MAX_AGE_MS = 30000;

const source = "交易后台 · OpenAI";
const strategyId = "m4-openai-spot";
const alertCacheKey = "m4-order-channel-alerts";
const groupAlias = value => typeof value === "string" && /^grp-[a-f0-9]{20}$/.test(value) ? value : null;
// The OpenAI production journal admits one active pair at a time.
const activePairLimit = 1;
const venues = [
  { id: "bitget", name: "Bitget", asset: "PREOPAI", feeAsset: "BGB", instrument: "PREOPAIUSDT" },
  { id: "gate", name: "Gate", asset: "OPENAI", feeAsset: "GT", instrument: "OPENAI_USDT" },
];
const stopReasons = {
  FEE_MARK_EXPIRED: "手续费折算报价过期",
  FEE_MARK_UNAVAILABLE: "手续费折算报价暂不可用",
  FEE_MARK_DEPTH_UNAVAILABLE: "手续费折算报价深度不足",
  FEE_MARK_DEPTH_UNVERIFIED: "手续费折算报价无法核验",
  PRODUCTION_FRESH_ACTIVATION_REQUIRED: "当前进程缺少有效的实盘启动授权",
  PRODUCTION_WRITE_AUTHORIZATION_EXPIRED: "实盘授权已过期",
  PRODUCTION_WRITE_AUTHORIZATION_REVOKED: "实盘授权已撤回",
  WORKSPACE_CREDENTIAL_SIGNING_REQUIRED: "当前凭据无法核验，后台已停止发送委托。请到账户页复核",
  WORKSPACE_LEASE_EXPIRED: "本机执行服务与账户中心的核验超时。可在策略详情查看恢复状态。",
  VENUE_REQUEST_UNCONFIRMED: "此前有一笔交易所请求未取得可确认的回执。请在策略详情查看原因和处理入口。",
  PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED: "交易服务重启后等待重新授权",
  PRODUCTION_ACCOUNT_LEDGER_MISMATCH: "交易所余额与本地账本不一致，触发风控冻结",
  PRODUCTION_HEDGE_TERMS_REJECTED: "第一腿已成交，第二腿未通过下单前检查",
  PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE: "暂时找不到同时满足保本要求、少赚预算和交易所限价的补腿价格",
  PRODUCTION_HEDGE_SHORTFALL_LIMIT: "少赚累计已达 5 USDT，已暂停新单",
  PRODUCTION_HEDGE_PRICE_BAND_UNAVAILABLE: "交易所限价暂无法核实，等待复查",
  PRODUCTION_HEDGE_PRICE_BAND_EXPIRED: "交易所限价已过期，等待复查",
  PRODUCTION_HEDGE_NET_LOSS: "补腿扣费后出现实际亏损，已暂停新单",
  PRODUCTION_HEDGE_CANCEL_PENDING: "等待交易所确认撤单和最后成交",
  PRODUCTION_HEDGE_LOCK_UNVERIFIED: "补腿的资金或库存冻结量待核对",
  PRODUCTION_HEDGE_FEE_UNVERIFIED: "补腿的挂单及成交费率待核对",
  PRODUCTION_HEDGE_NET_QUANTITY_UNVERIFIED: "当前扣费方式无法保证补腿净数量",
  PRODUCTION_HEDGE_ORDER_ENDED: "补腿已结束，仍有敞口待处理",
  PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED: "自动补腿授权待核对",
  PRODUCTION_OPEN_ORDERS_REMAIN: "交易所仍有挂单",
  PRODUCTION_VENUE_PERMISSION_DENIED: "交易所拒绝了当前执行所需的请求，后台已暂停新单",
  PRODUCTION_STRATEGY_CAPITAL_LIMIT: "当前策略已达到资金额度",
  PRODUCTION_ACCOUNT_SNAPSHOT_EXPIRED: "账户回报已过期，后台正在重新对账",
  PRODUCTION_REALIZED_LOSS_PAUSE: "已实现亏损触发了策略的暂停条件",
  GATE_WS_DISCONNECTED: "Gate 行情连接中断",
  PUBLIC_MARKET_RATE_LIMITED: "行情接口限频，等待重试",
  GATE_SYNCING: "Gate 盘口正在同步",
  GATE_SEQUENCE_GAP: "Gate 行情更新不连续",
  PAIR_UNSYNCHRONIZED: "两边盘口暂未同步",
  PRODUCTION_CAPITAL_LIMIT: "资金占用超出授权上限",
  PRODUCTION_LOSS_LIMIT: "亏损风险超出授权上限",
  ORDER_CHANNEL_STATUS_UNAVAILABLE: "交易服务心跳中断，无法确认下单状态",
  ORDER_CHANNEL_RECOVERY_REQUIRED: "后台已通报禁写",
};
const hedgeChecks = {
  ACCOUNT_EXPIRED: "账户快照过期",
  MARKET_UNAVAILABLE: "该市场暂不可买入",
  VENUE_MINIMUM: "订单低于交易所最小数量或金额",
  DEPTH_INSUFFICIENT: "原限价内的盘口深度不足",
  ORIGINAL_PRICE_LIMIT: "价格超过原限价",
  ORIGINAL_QUANTITY_LIMIT: "数量超过原委托范围",
  QUOTE_INSUFFICIENT: "策略可用资金不足",
  ORIGINAL_COST_LIMIT: "成本超出原订单批准范围",
  MINIMUM_NET_PROFIT: "扣费后的净利润未达到配平要求",
  NET_QUANTITY_MISMATCH: "扣费后净数量与敞口不符",
};

function stopReason(code, pair = null) {
  const reason = Object.hasOwn(stopReasons, code) ? stopReasons[code] :
    typeof code === "string" && /^[A-Z][A-Z0-9_]{1,79}$/.test(code) ? `后台阻断原因（${code}）` : "后台尚未提供具体原因";
  const checks = pair?.failedChecks;
  if (code !== "PRODUCTION_HEDGE_TERMS_REJECTED" || !Array.isArray(checks)) return reason;
  const names = checks.filter(check => Object.hasOwn(hedgeChecks, check)).map(check => hedgeChecks[check]);
  return names.length ? `第二腿未通过检查，${names.join("、")}` : reason;
}

export function m4PendingPairNote(pair) {
  if (!pair) return "";
  if (pair.state === "ORIGINAL_ORDER_UNKNOWN") {
    const first = venues.find(venue => venue.id === pair.firstVenue);
    const side = {BUY:"买入", SELL:"卖出"}[pair.firstSide];
    const quantity = pair.confirmedFirstFill;
    const fill = first && side && typeof quantity === "string" && /^\d+(?:\.\d+)?$/.test(quantity) &&
      Number.isFinite(Number(quantity)) && Number(quantity) > 0
      ? `${first.name} 首腿已报${side}成交 ${quantity} ${first.asset}。` : "";
    return fill + "原订单状态待核对，暂时无法确认敞口。";
  }
  if (pair.hedge) {
    const first = venues.find(venue => venue.id === pair.firstVenue);
    const hedge = m4HedgeNote(pair.hedge);
    const fill = numberOrNull(pair.confirmedFirstFill);
    return first && fill > 0 ? `${first.name} 首腿已${pair.firstSide === "BUY" ? "买入" : "卖出"} ${pair.confirmedFirstFill} ${first.asset}。${hedge}` : hedge;
  }
  const sell = venues.find(venue => venue.id === pair.sell);
  const buy = venues.find(venue => venue.id === pair.buy);
  if (!sell || !buy || typeof pair.confirmedFirstFill !== "string" ||
      !/^\d+(?:\.\d+)?$/.test(pair.confirmedFirstFill) || Number(pair.confirmedFirstFill) <= 0)
    return "这组双腿订单还在核对。";
  return `${sell.name} 已卖出 ${pair.confirmedFirstFill} ${sell.asset}，${buy.name} 的对冲尚未确认。`;
}

export function m4HedgeNote(hedge) {
  if (!hedge) return "";
  const venue = venues.find(item => item.id === hedge.venue);
  const state = {
    CHECKING: "正在核对原单和补腿回执",
    WORKING: "交易所已确认挂单",
    CANCEL_PENDING: "等待撤单及最后成交确认",
    WAITING_TERMS: "等待符合保本要求和交易所限价的价格",
    UNKNOWN: "补腿回执待核对",
    PAUSED: "补腿已暂停",
    REVIEW_REQUIRED: "剩余敞口待处理",
  }[hedge.state] ?? "等待补腿确认";
  const remaining = numberOrNull(hedge.remainingQty);
  return [state, venue && `${venue.name} ${hedge.side === "SELL" ? "卖出" : "买入"}`,
    remaining !== null && `剩余待配 ${hedge.remainingQty}`,
    numberOrNull(hedge.limitPrice) > 0 && `限价 ${hedge.limitPrice} USDT`,
    numberOrNull(hedge.shortfallRemainingUsdt) !== null && `少赚预算剩余 ${hedge.shortfallRemainingUsdt} USDT`].filter(Boolean).join(" · ");
}

function timestamp(ms) {
  return Number.isSafeInteger(ms) && ms > 0 && ms < 8.64e15 ? new Date(ms).toISOString() : null;
}

function fresh(ms, now, maxAge) {
  return timestamp(ms) !== null && now - ms >= -2000 && now - ms <= maxAge;
}

export function currentM4Runtime(raw, now = Date.now()) {
  return fresh(raw?.lastSampleAtMs, now, M4_HEARTBEAT_MAX_AGE_MS) ? raw : null;
}

function orderAlertRecords(data, raw, now, previous, armed, checking) {
  const old = Array.isArray(previous.records) ? previous.records : [];
  const isRecord = row => /^(?:[a-f0-9]{32}|telemetry-\d+)$/.test(row?.id) && timestamp(row.openedAtMs);
  const records = new Map(old.filter(isRecord).map(row => [row.id, row]));
  const history = Array.isArray(data?.orderChannelAlertHistory) ? data.orderChannelAlertHistory : [];
  for (const row of [...history, data?.orderChannelAlert].filter(isRecord)) {
    const balanceResolved = row.balanceResolved === true && row.reason === "PRODUCTION_ACCOUNT_LEDGER_MISMATCH" &&
      row.reconciledAtMs === row.resolvedAtMs;
    const close = timestamp(row.resolvedAtMs) && row.resolvedAtMs >= row.openedAtMs &&
      row.resolvedAtMs <= data.lastSampleAtMs && (balanceResolved || timestamp(row.recoveredSnapshotAtMs) &&
      row.recoveredSnapshotAtMs < row.resolvedAtMs);
    if (records.get(row.id)?.resolvedAtMs && !close) continue;
    records.set(row.id, {
      id: row.id, openedAtMs: row.openedAtMs, reason: row.reason, blocker: row.blocker,
      groupId: groupAlias(row.groupId) ?? groupAlias(records.get(row.id)?.groupId),
      reconciledAtMs: timestamp(row.reconciledAtMs) ? row.reconciledAtMs : null,
      resolvedAtMs: close ? row.resolvedAtMs : null,
      balanceResolved,
      recoveredSnapshotAtMs: timestamp(row.recoveredSnapshotAtMs) ? row.recoveredSnapshotAtMs : null,
    });
  }
  const expected = data ? data.executionExpected ?? (data.mode === "PROTECTED_EXECUTION") :
    previous.expected === true || raw?.executionExpected === true || raw?.mode === "PROTECTED_EXECUTION";
  const lastHeartbeatAtMs = data?.lastSampleAtMs ?? raw?.lastSampleAtMs ?? previous.lastHeartbeatAtMs;
  const heartbeatLost = !checking && !data && timestamp(lastHeartbeatAtMs) && now - lastHeartbeatAtMs >= M4_HEARTBEAT_MAX_AGE_MS;
  let fallback = previous.fallback ?? null;
  const open = [...records.values()].some(row => !row.resolvedAtMs);
  const knownHedge = data?.executionState === "HEDGE_WORKING" && data.unfinishedPair?.hedge?.state === "WORKING" ||
    data?.executionState === "HEDGE_CHECKING" && data.unfinishedPair?.hedge?.state === "CHECKING";
  const stop = data && !knownHedge && data.state !== "STARTING" && data.executionState !== "STARTING" && data.writeEnabled === false;
  if (open) fallback = null;
  else if ((stop && (expected || data.durableHalt)) || (expected && heartbeatLost)) {
    const reason = data?.durableHalt || data?.executionReason ||
      (data ? "ORDER_CHANNEL_RECOVERY_REQUIRED" : "ORDER_CHANNEL_STATUS_UNAVAILABLE");
    fallback = { id: fallback?.id ?? `telemetry-${now}`, openedAtMs: fallback?.openedAtMs ?? now,
      reason: fallback?.reason ?? reason, blocker: reason, recoveredSnapshotAtMs: null };
  } else if (fallback && armed) {
    if (fallback.recoveredSnapshotAtMs && data.lastSampleAtMs > fallback.recoveredSnapshotAtMs) {
      records.set(fallback.id, { ...fallback, blocker: null, resolvedAtMs: data.lastSampleAtMs });
      fallback = null;
    }
    else if (!fallback.recoveredSnapshotAtMs) fallback = { ...fallback, recoveredSnapshotAtMs: data.lastSampleAtMs };
  } else if (fallback) fallback = { ...fallback, recoveredSnapshotAtMs: null };
  return { expected, lastHeartbeatAtMs, fallback, records: [...records.values()].sort((a, b) => b.openedAtMs - a.openedAtMs)
    .filter((row, index) => index < 16 || !row.resolvedAtMs) };
}

function orderIncidents({ records, fallback }, data, now, events) {
  const mismatch = data?.balanceMismatch;
  const assets = fresh(mismatch?.observedAtMs, now, 30000) ? venues.flatMap(venue => {
    const list = mismatch.assetsByVenue?.[venue.id];
    return Array.isArray(list) && list.length ? [`${venue.name} ${list.join("、")}`] : [];
  }) : [];
  return [...(fallback ? [fallback] : []), ...records].map(row => {
    const id = `m4-order-channel-${row.id}`;
    const firstAt = timestamp(row.openedAtMs);
    const lastAt = timestamp(row.resolvedAtMs);
    const resolutionEventId = lastAt ? `${id}-verified` : null;
    const current = row === fallback || row.id === data?.orderChannelAlert?.id;
    const activeGroup = m4Recovery(data)?.group;
    const groupId = groupAlias(row.groupId) ?? (!lastAt && current && data?.executionState === "ORDER_RECOVERY" &&
      data.unfinishedPair?.state === "ORIGINAL_ORDER_UNKNOWN" ? activeGroup : null);
    const currentBlocker = lastAt ? row.reason : (current ? data?.durableHalt : null) || row.blocker || row.reason;
    const pending = current && (!groupId || groupId === activeGroup)
      ? data?.unfinishedPair : null;
    const pairNote = m4PendingPairNote(pending);
    const progress = lastAt ? row.balanceResolved ? "已把核验后的资金变化写入余额基线。" : "交易后台已经确认下单通道恢复。" : !data ? "后台状态待核对，停写告警继续保留。" :
      pairNote ? pairNote + "原单处理完毕前暂停新单。" :
      row.recoveredSnapshotAtMs ? "已收到首次恢复信号，等待下一次独立确认。" :
      row.reconciledAtMs ? `双腿已对账。${row.blocker !== row.reason ? stopReason(row.blocker) + "。" : ""}下单恢复待确认。` :
      row.blocker !== row.reason ? `${stopReason(row.blocker)}，下单恢复待确认。` : "下单恢复待确认。";
    if (lastAt) events.push({ id: resolutionEventId, instanceId: strategyId, groupId, type: "RISK_CLEARED", at: lastAt,
      source, summary: row.balanceResolved ? "余额变化已核对并确认" : "实盘下单通道恢复已核验", details: { reconciled: true } });
    const version = row.blocker === "PRODUCTION_HEDGE_TERMS_REJECTED" && row.reason !== row.blocker ? 2 : 1;
    const heartbeatLost = row.reason === "ORDER_CHANNEL_STATUS_UNAVAILABLE";
    return { id, version, instanceId: strategyId, groupId, priority: "P0", severity: "CRITICAL", requiresAck: true,
      status: lastAt ? "RESOLVED" : "OPEN", title: lastAt ? row.balanceResolved ? "余额对账异常已解除" : "实盘下单已恢复" :
        heartbeatLost ? "实盘下单状态失联" : "实盘下单已停止",
      source, firstAt, lastAt: lastAt ?? firstAt, resolutionEventId,
      eventIds: lastAt ? [resolutionEventId] : [],
      facts: row.balanceResolved ? "资金流水与两边余额已核对。" : row.reason === "ORDER_CHANNEL_STATUS_UNAVAILABLE" ? "监控暂时无法确认后台是否可以下单。" :
        "交易后台暂停接受新的双腿订单。", reason: stopReason(currentBlocker, lastAt ? null : pending),
      systemAction: "后台核对原单与账户，并验证下单授权和风险限额。", residualRisk: progress,
      nextStep: !lastAt && currentBlocker === "PRODUCTION_ACCOUNT_LEDGER_MISMATCH"
        ? `${assets.length ? `余额待核对的资产为 ${assets.join("；")}。` : ""}核对交易所的资金流水和成交记录。` : undefined,
    };
  });
}

function unverified(reason, label = "尚无有效下单回报") {
  return { label, reason, tone: "warning", runStatus: "UNKNOWN", writeEnabled: null };
}

export function m4ExecutionStatus(raw, now = Date.now(), error = null) {
  const data = currentM4Runtime(raw, now);
  if (!data) return unverified(error ?? (raw?.lastSampleAtMs ? "后台心跳已过期" : "等待后台确认"));
  if (!fresh(data.lastSampleAtMs, now, M4_STATUS_MAX_AGE_MS)) return unverified("下单状态心跳未及时更新");
  const { state, executionState, liveEnabled, writeEnabled, orderChannel, mode, operator } = data;
  const paused = (label, reason, tone = "warning", runStatus = "PAUSED") =>
    ({ label, reason, tone, runStatus, writeEnabled: false });
  const reason = data.durableHalt || data.executionReason;
  const blocker = reason || data.blockers?.[0];
  const detail = blocker ? stopReason(blocker, data.unfinishedPair) : null;
  if (state === "STOPPED") return paused("交易服务已停止", detail, "muted", "STOPPED");
  if (reason==="WORKSPACE_LEASE_EXPIRED" && !data.unfinishedPair && operator?.ownerPauseRecorded!==true) {
    return paused(data.durableHalt ? "本机账户核验超时 · 需要处理" : "本机账户核验超时 · 暂缓新开仓",
      data.durableHalt ? detail : "系统正在重试本机账户连接。");
  }
  if (reason==="VENUE_REQUEST_UNCONFIRMED" && (data.durableHalt || executionState==="FROZEN")) {
    if (data.unfinishedPair) return paused("原单回执待核对 · 已暂停新开仓",
      "请打开这组交易，核对原委托、成交及剩余数量。", "danger");
    return paused("交易所回执待核对 · 已暂停新开仓", detail, "danger");
  }
  if (data.durableHalt || executionState === "FROZEN") return paused("风控冻结 · 禁止下单", detail, "danger");
  if (reason === "PRODUCTION_VENUE_PERMISSION_DENIED") return paused("暂停新单", detail, "danger");
  const hedge = data.unfinishedPair?.hedge;
  if (executionState === "HEDGE_WORKING" && hedge?.state === "WORKING")
    return paused("第二腿已挂单 · 暂停新单", m4HedgeNote(hedge));
  if (executionState === "HEDGE_CHECKING" && hedge?.state === "CHECKING")
    return paused("正在确认补腿 · 暂停新单", m4HedgeNote(hedge));
  if (data.unfinishedPair || executionState === "ORDER_RECOVERY")
    return paused(data.unfinishedPair ? "原单待核对 · 暂停新单" : "后台正在复查 · 暂停新单",
      detail ?? (m4PendingPairNote(data.unfinishedPair) || "等待订单和账户核对"));
  if (state === "STARTING" || executionState === "STARTING")
    return paused("交易服务启动中", detail, "muted", "VALIDATING");
  const readOnly = readOnlyVenue(data,now);
  if (readOnly) return paused("暂停新单",`${readOnly} 已明确报告这组 API 只有读取权限。`);
  if (executionState === "LOSS_PAUSED" || data.lossPauseUntilMs > now) return paused("亏损复核中 · 暂停下单", detail);
  if (executionState === "ACCOUNT_PAUSED") return paused("账户核验中 · 暂停下单", detail);
  if (state === "MARKET_FROZEN" || executionState === "MARKET_PAUSED") return paused("行情异常 · 暂停下单", detail);
  if (executionState === "READ_ONLY_DEGRADED") return paused("只读监控 · 下单关闭", detail, "warning", "DISABLED");
  if (writeEnabled === false && orderChannel === "DISABLED") {
    if (operator?.preference === "PAUSED") return paused("策略已暂停 · 下单关闭", detail ?? "后台已确认暂停");
    if (data.executionExpected === true || mode === "PROTECTED_EXECUTION") return paused("下单通道已关闭",
      detail || (data.authorization?.state === "REVIEW" ? "策略尚未完成实盘开启确认。" : "执行服务尚未回报具体的关闭原因。"));
    return paused("只读监控 · 下单关闭", detail, "muted", "DISABLED");
  }
  if (state !== "WAITING" || executionState !== "WAITING" || mode !== "PROTECTED_EXECUTION" ||
      writeEnabled !== true || liveEnabled !== true || orderChannel !== "ARMED" || reason ||
      data.executionExpected === false || data.blockers?.length) {
    return unverified(detail ?? "后台未返回一致的下单通道状态");
  }
  if ((operator || data.authorization) && (operator?.technicalReady !== true || operator.preference !== "RUN" ||
      data.authorization?.state !== "ACTIVE")) return unverified("正在等待授权与后台门禁核验");
  if (!fresh(data.accountObservedAtMs, now, M4_ACCOUNT_MAX_AGE_MS) ||
      !venues.every(venue => data.accounts?.[venue.id] === "已核对")) return unverified("两边账户待重新核对");
  const zeroExposure = value => value === 0 || typeof value === "string" && /^0(?:\.0+)?$/.test(value);
  if (data.orders !== 0 || data.unfinishedPair !== null ||
      !zeroExposure(data.exposureUsdt) || !zeroExposure(data.exposureQuantity) ||
      data.dashboardLedger?.production?.groups?.some(row => row.status === "RECOVERY_REQUIRED"))
    return unverified("订单、成交与敞口待核对");
  return { label: "实盘下单已开启", reason: null, tone: "good", runStatus: "RUNNING", writeEnabled: true };
}

export function m4ExecutionBadge(status = m4ExecutionStatus(null), asOf = null) {
  return channelBadge(status,asOf);
}

export function m4UsdtWarnings(raw, now = Date.now(), previous = []) {
  const data = currentM4Runtime(raw, now);
  const accountAt = data && fresh(data.accountObservedAtMs, now, M4_ACCOUNT_MAX_AGE_MS) ? timestamp(data.accountObservedAtMs) : null;
  const minimum = numberOrNull(data?.rules?.minLegUsdt);
  return venues.flatMap(venue => {
    const id = `m4-low-usdt-${venue.id}`;
    const prior = previous.find(row => row.id === id);
    const balance = data?.balances?.[venue.id]?.USDT?.available;
    const available = numberOrNull(balance);
    if (!accountAt || data?.accounts?.[venue.id] !== "已核对" || !(minimum > 0) || available === null || available < 0) {
      return prior ? [{ ...prior, title: `${venue.name} 上次核验 USDT 不足`, dataStatus: "STALE",
        residualRisk: "当前余额待核对。等待新的账户对账结果确认是否已恢复。" }] : [];
    }
    if (available >= minimum) return [];
    return [{
      id, version: 1, instanceId: strategyId, accountId: venue.id, priority: "P1", severity: "WARNING", status: "OPEN",
      title: `${venue.name} 可用 USDT 不足`, source, dataStatus: "FRESH",
      firstAt: prior?.firstAt ?? accountAt, lastAt: accountAt,
      facts: `可用余额 ${balance} USDT，低于策略最低单腿名义金额 ${data.rules.minLegUsdt} USDT。`,
      reason: "按该侧已对账的可用余额判断。",
      systemAction: "Dashboard 显示 P1 提醒，实际下单仍由交易服务的资金检查决定。",
      residualRisk: "这侧当前无法覆盖一笔最低金额的买单。",
      nextStep: "请在交易所核对余额。手动划转后须完成账户与生产账本对账。",
    }];
  });
}

export function m4Access() {
  const entry = new URLSearchParams(location.hash.slice(1));
  const token = entry.get("access");
  let access = token;
  try {
    if (/^[a-f0-9]{64}$/.test(token ?? "")) sessionStorage.setItem("m4-dashboard-access", token);
    access = sessionStorage.getItem("m4-dashboard-access");
  } catch { /* The fragment remains usable when session storage is unavailable. */ }
  if (token !== null) {
    history.replaceState(null, "", location.pathname + "#overview");
  }
  return /^[a-f0-9]{64}$/.test(access ?? "") ? access : null;
}

export function readOrderAlerts() {
  try { return JSON.parse(localStorage.getItem(alertCacheKey)) ?? {}; }
  catch { return {}; }
}

export function storeOrderAlerts(alerts, previous) {
  const serialized = JSON.stringify(alerts);
  if (serialized === JSON.stringify(previous)) return;
  try { localStorage.setItem(alertCacheKey, serialized); }
  catch { /* The current page retains its incident history. */ }
}

function nativeRecords(data) {
  const orders = [], fills = [], groups = [];
  for (const [key, label] of [["production", "持续生产原生账本"], ["acceptance", "一次性真实验收账本"]]) {
    if (key === "acceptance" && data?.ledgerScope === "CURRENT_WORKSPACE") continue;
    const dataset = data?.[key];
    if (!dataset) continue;
    for (const row of dataset.orders) {
      const venue = venues.find(item => item.id === row.venue);
      if (!venue || venue.instrument !== row.instrument || !timestamp(row.atMs)) continue;
      orders.push({ id: row.id, groupId: row.groupId, venue: venue.name, instrument: row.instrument, symbol: venue.asset,
        side: row.side, orderType: row.type, policy: row.policy,
        status: row.inactiveVerified === true ? "已核对无挂单、无成交" : row.attempted ? row.status : "NEVER_DISPATCHED",
        quantity: row.quantity, filledQty: row.filledQty, limitPrice: row.limitPrice, averagePrice: row.averagePrice,
        venueOrderId: row.exchangeId, fees: row.fees, at: timestamp(row.atMs), source: label, dataset: key, instanceId: strategyId });
      for (const fill of row.fills) fills.push({ id: fill.id, tradeId: fill.id, orderId: row.id,
        at: timestamp(fill.atMs), qty: fill.qty, price: fill.price, fees: fill.fees, source: label });
    }
    for (const row of dataset.groups) groups.push({ id: row.id, at: timestamp(row.atMs), status: row.status,
      summary: `${label} · ${row.id}`, realizedPnlUsdt: row.realizedPnlUsdt, firstLegSelection: row.firstLegSelection,
      hedgeTiming: row.hedgeTiming, source: label, dataset: key, instanceId: strategyId });
  }
  return { orders, fills, groups };
}

export function m4Recovery(data) {
  const pending = data?.unfinishedPair, plan = data?.operator?.recovery;
  if (!pending || !groupAlias(plan?.group)) return null;
  return pending.group == null || pending.group === plan.group ? plan : null;
}

export function currentM4Recovery(data, now = Date.now()) {
  return fresh(data?.lastSampleAtMs, now, M4_STATUS_MAX_AGE_MS) ? m4Recovery(data) : null;
}

export function m4OriginalReadFailure(row, observedAtMs, group) {
  return row?.operation === "original-order" && venues.some(venue => venue.id === row.venue) &&
    Number.isInteger(row.httpStatus) && row.httpStatus >= 400 && row.httpStatus <= 599 &&
    timestamp(row.atMs) && row.atMs <= observedAtMs && (row.group === undefined || groupAlias(row.group) && row.group === group)
    ? {venue:row.venue, httpStatus:row.httpStatus, atMs:row.atMs, scope:row.group ? 'GROUP' : 'RUNTIME'} : null;
}

export function m4OriginalObservation(raw) {
  const plan = m4Recovery(raw), pair = raw?.unfinishedPair;
  if (!plan || pair?.state !== "ORIGINAL_ORDER_UNKNOWN" || !timestamp(raw.lastSampleAtMs)) return null;
  return {group:plan.group, observedAtMs:raw.lastSampleAtMs, note:m4PendingPairNote(pair),
    failure:m4OriginalReadFailure(raw.lastReadFailure,raw.lastSampleAtMs,plan.group)};
}

export function m4Snapshot(raw, now = Date.now(), error = null, previousFundingWarnings = [], previousOrderAlerts = {},
                           { pendingPause = false, checking = false } = {}) {
  const data = currentM4Runtime(raw, now);
  const asOf = timestamp(data?.lastSampleAtMs);
  const accountAt = data && fresh(data.accountObservedAtMs, now, M4_ACCOUNT_MAX_AGE_MS) ? timestamp(data.accountObservedAtMs) : null;
  // Confirmed fills come from the separate ledger read, which can advance during an execution tick.
  const ledgerDetail = raw?.dashboardLedger;
  const detail = data?.dashboardLedger;
  const records = nativeRecords(ledgerDetail);
  const equity = (detail?.equity ?? []).flatMap(row => {
    const value = numberOrNull(row.valueUsdt);
    return timestamp(row.atMs) && row.atMs <= now && value !== null && value > 0 ? [{ at: row.atMs, value }] : [];
  });
  const ledger = accountAt ? data : {};
  const dailyNet = numberOrNull(ledger.todayPnlUsdt);
  const channel = m4ExecutionStatus(raw, now, error);
  const orderAlerts = orderAlertRecords(data, raw, now, previousOrderAlerts, channel.writeEnabled === true, checking);
  const pending = data?.unfinishedPair;
  const recoveryState = currentM4Recovery(data, now);
  const recoveryGroup = groupAlias(recoveryState?.group);
  const recovery = recoveryGroup ? {
    group: recoveryGroup, instanceId: strategyId,
    legacyControls: !["controlledBy","canCheckOriginal","canTakeOver","canResumeHedge"].some(key => Object.hasOwn(recoveryState,key)),
    controlledBy: ["SYSTEM", "USER", "WAITING"].includes(recoveryState.controlledBy) ? recoveryState.controlledBy : null,
    canCheckOriginal: recoveryState.canCheckOriginal === true, canTakeOver: recoveryState.canTakeOver === true,
    canResumeHedge: recoveryState.canResumeHedge === true,
  } : null;
  const unknownOrder = pending?.state === "ORIGINAL_ORDER_UNKNOWN";
  const exposure = unknownOrder ? null : numberOrNull(ledger.exposureUsdt);
  const halted = Boolean(data?.durableHalt || data?.executionState === "FROZEN" ||
    pending && !["HEDGE_WORKING","HEDGE_CHECKING"].includes(data?.executionState));
  const channelBlocked = Boolean(orderAlerts.fallback || orderAlerts.records.some(row => !row.resolvedAtMs));
  let executionStatus = channel;
  const launch = raw?.launchControl;
  const updating = launch?.action?.action === "update" && !launch.updateVerified &&
    ["AUTHORIZING", "UPDATING", "OPERATOR_UPDATED"].includes(launch.action.status);
  if (updating && channel.writeEnabled !== false) {
    executionStatus = unverified("等待新版本复查账户和风控", "交易后台更新核验中");
  } else if (pendingPause && channel.writeEnabled !== false) {
    executionStatus = unverified("已请求暂停，正在等待后台回执", "暂停结果待确认");
  } else if (channelBlocked && channel.writeEnabled === true) {
    executionStatus = unverified("等待下一次独立确认，停写事件仍待解除", "下单恢复核验中");
  }
  const { runStatus, writeEnabled } = executionStatus;
  const reason = data?.durableHalt || data?.executionReason || (unknownOrder ? "原订单待核对" : pending ? "双腿待恢复" : null);
  const accountRows = accountAt ? venues.flatMap(venue => {
    const assets = ledger.balances?.[venue.id];
    if (!assets) return [];
    return [{
      id: venue.id, venue: venue.name, instrument: venue.instrument, account: "生产账户", source, asOf: accountAt,
      dataStatus: ledger.accounts?.[venue.id] === "已核对" ? "FRESH" : "RECONCILING",
      availableUsdt: assets.USDT?.available ?? null, lockedUsdt: assets.USDT?.locked ?? null,
      inventoryQty: assets[venue.asset]?.available ?? null, inventoryTotal: assets[venue.asset]?.total ?? null,
      openOrderCheck: ledger.accounts?.[venue.id],
      assets: [venue.asset, "USDT", venue.feeAsset].flatMap(asset => assets[asset] ? [{
        asset, total: assets[asset].total, available: assets[asset].available, locked: assets[asset].locked,
      }] : []),
    }];
  }) : [];
  const events = Array.isArray(data?.events) ? data.events.flatMap(row => {
    const at = timestamp(row?.atMs);
    return at ? [{ id: `m4-state-${row.atMs}-${row.state}`, instanceId: strategyId,
      type: row.state, at, source, summary: [row.state, row.reason].filter(Boolean).join(" · ") }] : [];
  }) : [];
  const channelIncidents = orderIncidents(orderAlerts, data, now, events);
  const orderChannel = writeEnabled === true ? "已确认开启" : writeEnabled === false ? "已关闭" : "待核对";
  const available = accountRows.map(row => numberOrNull(row.availableUsdt));
  const reconciledAt = accountRows.length === venues.length && accountRows.every(row => row.dataStatus === "FRESH") ? accountAt : null;
  const slotIsFree = reconciledAt && data.unfinishedPair === null && ledger.orders === 0 && exposure === 0;
  const activeSlots = pending ? 1 : slotIsFree ? 0 : null;
  const slotReason = pending ? (unknownOrder ? "OpenAI 原单待核对" : "OpenAI 双腿执行组未结束") :
    slotIsFree ? "OpenAI 无未完成执行组" : null;
  const availableUsdt = reconciledAt && available.every(value => value !== null) ? available.reduce((sum, value) => sum + value, 0) : null;
  const reservedUsdt = reconciledAt && !pending ? numberOrNull(detail?.reservedUsdt) : null;
  const marketRows = venues.map(venue => {
    const book = data?.markets?.[venue.id];
    return { id: venue.id, name: venue.name, symbol: venue.instrument, status: book?.state ?? "UNAVAILABLE",
      observedAt: timestamp(book?.observedAtMs ?? book?.receivedAtMs), sequence: book?.sequence };
  });
  const marketReady = data?.state === "WAITING" && marketRows.every(row => row.status === "FRESH");
  const opportunities = reconciledAt && marketReady && !halted && Array.isArray(data?.opportunities)
    ? data.opportunities.flatMap(row => {
      if (row?.estimateSource !== "RECONCILED_ACCOUNT_PROJECTION" ||
          !["ACCOUNT_OBSERVATION", "APPROVED_POOL"].includes(row.fundingBasis)) return [];
      const buy = venues.find(venue => venue.id === row.buy_venue);
      const sell = venues.find(venue => venue.id === row.sell_venue);
      return buy && sell && buy !== sell ? [{ buy: buy.name, sell: sell.name, netBp: row.netEdgeBp,
        thresholdBp: row.inventoryThresholdBp, quantity: row.canonicalQuantity,
        passes: row.passesDynamicBp, fundingBasis: row.fundingBasis }] : [];
    }) : [];
  const fees = venues.flatMap(venue => typeof ledger.fees?.[venue.id] === "string"
    ? [{ name: venue.name, value: ledger.fees[venue.id] }] : []);
  const limits = { capital: data?.approvedCapitalUsdt, exposure: data?.approvedExposureUsdt,
    roundLoss: data?.approvedRoundLossUsdt, dailyLoss: data?.approvedDailyLossUsdt,
    bitgetQuote: data?.approvedQuoteByVenue?.bitget, gateQuote: data?.approvedQuoteByVenue?.gate };
  const startedAt = timestamp(data?.startedAtMs);
  const bitget = accountRows.find(row => row.id === "bitget");
  const gate = accountRows.find(row => row.id === "gate");
  const strategies = data?.strategy ? [{
    id: strategyId, definitionId: "openai-spot-arbitrage", kind: "inventory", name: data.strategy,
    executionSource: "LOCAL_NATIVE", environment: "本机实盘", deployment: "本机", source, asOf,
    buildId: data.sourceRevision, startedAt, heartbeatAt: asOf, implementation: data.mode === "PROTECTED_READ_ONLY" ? "受保护只读" : "受保护执行服务",
    runStatus, runLabel: executionStatus.label, readOnly: data.mode === "PROTECTED_READ_ONLY",
    riskStatus: unknownOrder ? "ORDER_UNKNOWN" : pending ? "UNPAIRED" :
      exposure === null ? "UNKNOWN" : exposure === 0 ? "CLEAR" : "EXPOSED",
    dataStatus: reconciledAt ? "FRESH" : accountAt ? "RECONCILING" : "PARTIAL",
    exposureUsdt: exposure, realizedNetUsdt: ledger.realizedPnlUsdt, reservedUsdt,
    accountIds: accountRows.map(row => row.id), lastEventId: events.at(-1)?.id, pauseReason: executionStatus.reason ?? reason,
    metrics: { dailyNetUsdt: dailyNet, cumulativeNetUsdt: ledger.realizedPnlUsdt, signal: data.executionState,
      drawdownPct: equityStats(equity).drawdown,
      bitgetQty: bitget?.inventoryTotal, gateQty: gate?.inventoryTotal, fees, opportunities },
  }] : [];
  const haltAt = events.findLast(event => event.type === "FROZEN")?.at;
  const incidents = halted && !channelBlocked ? [{
    id: `m4-openai-halt-${haltAt ?? startedAt ?? data.sourceRevision}`, version: 1, instanceId: strategyId,
    groupId: recovery?.group ?? null,
    severity: "CRITICAL", status: "OPEN", title: "OpenAI 执行冻结", source, firstAt: haltAt ?? asOf,
    facts: reason, reason, residualRisk: unknownOrder || exposure === null ? "敞口待核对" : `已核对敞口 ${exposure} USDT`,
  }] : [];
  const fundingWarnings = m4UsdtWarnings(raw, now, previousFundingWarnings);
  incidents.push(...channelIncidents, ...fundingWarnings);
  const recentFills = Array.isArray(ledger.recentFills) ? ledger.recentFills.flatMap((row, index) => {
    const venue = venues.find(item => item.id === String(row?.venue).toLowerCase());
    const price = numberOrNull(row?.price), quantity = numberOrNull(row?.quantity);
    return venue && timestamp(row?.atMs) && ["BUY", "SELL"].includes(row.side)
      && price !== null && price > 0 && quantity !== null && quantity > 0
      ? [{ id: `m4-fill-${row.atMs}-${index}`, at: new Date(row.atMs), venue: venue.name, symbol: venue.asset,
          buy: row.side === "BUY", price, quantity }] : [];
  }) : [];
  return {
    schemaVersion: 1, mode: "PRODUCTION", source, asOf, scenario: null,
    health: {
      status: halted || channelBlocked ? "BLOCKED" : writeEnabled !== null && marketReady && reconciledAt &&
        data.executionState === "WAITING" ? "HEALTHY" :
        data ? "DEGRADED" : "UNAVAILABLE",
      writeEnabled, executionStatus, orderChannel, dataAt: asOf, accountAt, reconciledAt,
      lastHeartbeatAt: timestamp(raw?.lastSampleAtMs ?? orderAlerts.lastHeartbeatAtMs),
      activeLimit: data?.strategy ? activePairLimit : null, slotReason,
      connectors: data ? marketRows : [],
      blockedReason: executionStatus.reason ?? reason,
    },
    summary: { availableUsdt, exposureUsdt: exposure, realizedNetUsdt: ledger.realizedPnlUsdt,
      activeSlots,
      reservedUsdt: detail ? reservedUsdt : undefined,
      running: writeEnabled === null ? null : strategies.filter(row => row.runStatus === "RUNNING").length },
    production: { dailyNet, dailyPnlTimezone: data ? data.todayPnlTimezone ?? "UTC" : null,
      recentFills, fees, limits, rules: data?.rules, pending, recovery, equity,
      strategyControl:ownerStrategyDisplay(data,executionStatus,now),
      originalObservation: m4OriginalObservation(raw),
      recentGroupRequests: Array.isArray(raw?.operator?.recentGroupRequests) ? raw.operator.recentGroupRequests.slice(0,32) : [],
      nativeOrders: ledgerDetail?.production?.totalOrders,
      showAcceptanceLedger: Boolean(ledgerDetail && ledgerDetail.ledgerScope !== "CURRENT_WORKSPACE"),
      acceptanceOrders: ledgerDetail?.ledgerScope === "CURRENT_WORKSPACE" ? null : ledgerDetail?.acceptance?.totalOrders,
      fillsCount: ledger.fills, ordersCount: ledger.orders, revision: data?.sourceRevision,
      exposureQty: data?.exposureQuantity, mode: data?.mode, startedAt, nautilusVersion: data?.nautilusVersion,
      pid: data?.pid, supervisorPid: data?.supervisorPid, samples: data?.samples, validSamples: data?.validSamples,
      sampleIntervalMs: data?.sampleIntervalMs,
      gateKeyScope: data?.gateKeyScope, nativeStartup: data?.nativeStartup,
      blockers: data?.blockers, nextReadRetryAt: timestamp(data?.nextReadRetryAtMs) },
    accounts: accountRows, strategies, events, incidents, fundingWarnings, orderAlerts,
    strategyCatalogue: raw?.strategyCatalogue ?? null,
    definitions: [], monitoringSchemas: [], intents: [], ...records,
  };
}
