import { badge, empty, esc, fmt, panel, time } from "./ui.mjs";
import { balanceBars, fillRail, reading } from "./visuals.mjs";

const reasonLabels = {
  PAIR_UNSYNCHRONIZED: "两地盘口未通过同步检查",
  BITGET_SNAPSHOT_TOO_OLD: "Bitget 快照超时",
  PUBLIC_MARKET_RATE_LIMITED: "行情接口限频，等待重试",
  BITGET_TIMING_UNVERIFIED: "Bitget 时间或盘口无法核验",
  BITGET_RESPONSE_OUTSIDE_REQUEST_WINDOW: "Bitget 响应时间超出请求窗口",
  BITGET_LOCAL_CLOCK_INCONSISTENT: "Bitget 观测时间不一致",
  GATE_WS_DISCONNECTED: "Gate 行情连接断开",
  GATE_SYNCING: "Gate 盘口正在同步",
  GATE_SEQUENCE_GAP: "Gate 序号出现跳号",
  GATE_PONG_TIMEOUT: "Gate 行情心跳超时",
  MARKET_ESTIMATE_UNVERIFIED: "套利估算无法核验",
  OBSERVATION_UNAVAILABLE: "本轮行情采样不可用",
};

function levels(rows) {
  return Array.isArray(rows) ? rows.slice(0, 20).flatMap(row => {
    if (!Array.isArray(row) || row.length !== 2) return [];
    const [price, qty] = row.map(reading);
    return price > 0 && qty > 0 ? [{ price: row[0], qty: row[1], notional: price * qty }] : [];
  }) : [];
}

function side(label, rows, scale, tone, unit) {
  const total = rows.reduce((sum, row) => sum + row.notional, 0);
  return `<div class="m4-depth-side"><h4>${label} · ${rows.length} 档</h4>
    <p class="data-meta">挂单金额合计约 ${fmt(total, "USDT", 2)}</p>
    <table class="m4-depth-table"><thead><tr><th scope="col">价格</th><th scope="col">挂单量</th></tr></thead>
    <tbody>${rows.map(row => `<tr><td>${esc(row.price)}</td><td>
      <div class="m4-depth-quantity"><span>${esc(row.qty)}</span>
      ${fillRail(row.qty, scale, `${label} ${row.price} USDT 的挂单量 ${row.qty} ${unit}`, tone)}</div></td></tr>`).join("")}
    </tbody></table></div>`;
}

function orderBook(name, venue, unit, row) {
  const bitget = venue === "bitget";
  const bids = row?.state === "FRESH" ? levels(row.bids) : [];
  const asks = row?.state === "FRESH" ? levels(row.asks) : [];
  const ready = bids.length > 0 && asks.length > 0;
  const scale = Math.max(0, ...[...bids, ...asks].map(level => reading(level.qty)));
  const seq = bitget ? "REST 快照 · 无更新序号" :
    row?.sequence == null ? "WebSocket · 序号待核对" : `WebSocket · 更新序号 ${row.sequence}`;
  const stamp = time(row?.observedAtMs ?? row?.receivedAtMs);
  const exchangeTime = time(row?.sourceAtMs);
  return `<section class="m4-order-book" data-market-book="${venue}">
    <div class="m4-market-heading"><h3>${name} <small>${esc(row?.symbol ?? "")}</small></h3>
      ${badge(row?.state ?? "UNAVAILABLE", ready ? "盘口有效" : "深度待核对")}</div>
    <p class="data-meta">${esc(seq)} · 最近观测 ${esc(stamp)}</p>
    <p class="data-meta">${bitget ? "撮合时间" : "最后更新事件时间"} ${esc(exchangeTime)}（北京时间）</p>
    <dl class="monitor-profit-breakdown"><div><dt>买一</dt><dd>${fmt(row?.bid, "USDT")}</dd></div>
      <div><dt>卖一</dt><dd>${fmt(row?.ask, "USDT")}</dd></div></dl>
    ${ready ? `<div class="m4-depth-sides">${side("买盘", bids, scale, "gain", unit)}
      ${side("卖盘", asks, scale, "loss", unit)}</div>` : empty("暂无有效多档盘口")}
  </section>`;
}

export function marketDepth(markets) {
  return `<div class="m4-market-depth"><h2>盘口深度</h2>
    <p class="data-meta">同一市场的买卖柱按挂单量共用刻度。价格以 USDT 计，数量以该市场的基础资产计。</p>
    <div class="monitor-lower">${orderBook("Bitget", "bitget", "PREOPAI", markets?.bitget)}
      ${orderBook("Gate", "gate", "OPENAI", markets?.gate)}</div></div>`;
}

export function marketSampling(data, refreshMs) {
  const { samples, validSamples: valid, invalidSampleReasons: reasons, sampleIntervalMs } = data;
  const verified = Number.isSafeInteger(samples) && Number.isSafeInteger(valid) && valid >= 0 && samples >= valid;
  const invalid = verified ? samples - valid : null;
  const ratio = verified && samples > 0 ? valid / samples * 100 : null;
  const breakdown = Object.entries(reasons ?? {}).filter(([, count]) => Number.isSafeInteger(count) && count > 0)
    .sort((a, b) => b[1] - a[1]);
  const gateWake = data.rules?.gateWakeMinIntervalMs;
  const values = [["采样轮次", verified ? samples : null, "轮"], ["通过", verified ? valid : null, "轮"],
    ["未通过", invalid, "轮"], ["通过率", ratio, "%"],
    ...(gateWake == null ? [] : [["Gate 推送决策最短间隔", gateWake, "毫秒"]]),
    [gateWake == null ? "后台每轮基础等待" : "无推送时兜底检查", data.rules?.pollSeconds, "秒"],
    ["相邻两轮实际间隔", sampleIntervalMs == null ? null : sampleIntervalMs / 1000, "秒"],
    ["连续盘口失败最长等待", data.marketRetryMaxSeconds, "秒"], ["本页每次读取后等待", refreshMs / 1000, "秒"]];
  return panel("行情采样与刷新", `<dl class="monitor-profit-breakdown">${values.map(([label, value, unit]) =>
    `<div><dt>${label}</dt><dd>${fmt(value, unit, 2)}</dd></div>`).join("")}</dl>
    ${verified && samples > 0 ? balanceBars([
      { label: "通过", value: valid }, { label: "未通过", value: invalid, tone: "loss" },
    ], "轮", "通过与未通过的采样轮次") : ""}
    ${breakdown.length ? `<h3>未通过原因</h3>${balanceBars(breakdown.map(([code, count]) =>
      ({ label: reasonLabels[code] ?? code, value: count, tone: "loss" })), "轮", "每轮主要未通过原因")}` :
      invalid > 0 ? '<p class="data-meta">当前采样记录没有逐轮原因统计。</p>' : ""}
    <p class="data-meta">按当前进程的采样轮次累计。每轮记录一个主要未通过原因。实际间隔还包括取数和处理时间。</p>`,
  { className: "m4-market-sampling" });
}
