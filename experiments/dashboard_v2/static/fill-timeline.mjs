import { badge, esc, fmt, time } from "./ui.mjs";
import { icon, moneyTone, reading, signedValue } from "./visuals.mjs";

const samples = [
  { symbol: "PREOPAI", venue: "Bitget", buy: false, quantity: 1.5, price: 8.11, fee: .012165, entry: 8.42, entryFee: .01263,
    quoteUsd: 1, netAssets: [{ asset: "PREOPAI", amount: -.06, usd: 8.11 }, { asset: "GT", amount: -.000639, usd: 5 }] },
  { symbol: "BTC-PERP", venue: "离线永续", funding: true, notional: 8196, rateBp: 1, intervalHours: 8,
    netAssets: [{ asset: "BTC", amount: .000012, usd: null }] },
  { symbol: "OPENAI", venue: "Gate", buy: false, quantity: 2, price: 8.12, fee: .01652, entry: 7.84, entryFee: .01568,
    quoteUsd: 1, netAssets: [{ asset: "OPENAI", amount: .065, usd: 8.12 }] },
  { symbol: "BTC", venue: "离线撮合", buy: true, quantity: .0003, price: 68520, fee: .020556 },
  { symbol: "BTC-PERP", venue: "离线永续", funding: true, notional: 1500, rateBp: 1, intervalHours: 8,
    netAssets: [{ asset: "USDT", amount: .15, usd: 1 }] },
];
const seedOffsets = [31_000_000, 28_800_000, 8000];
const demoSequence = [samples[2], samples[0], samples[1], samples[3], samples[4]];
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const fourDigits = new Intl.NumberFormat("en-US", { minimumFractionDigits: 4, maximumFractionDigits: 4 });
const zeroUsd = fourDigits.format(0);
const newTradeWindowMs = 60_000;
const quoteSources = { FIXTURE: "模拟补发报价", COINBASE_PUBLIC: "Coinbase BTC/USD 公开成交" };
const pendingQuotes = new WeakSet();

export function createFillPreview() {
  const now = Date.now();
  return { rows: seedOffsets.map((offset, id) =>
    ({ ...samples[id], id, at: new Date(now - offset) })).reverse() };
}

function signed(value, unit, digits = 4) {
  return `${value > 0 ? "+" : ""}${fmt(value, unit, digits)}`;
}

function usdAmount(value) {
  const magnitude = fourDigits.format(Math.abs(value));
  const sign = magnitude === zeroUsd ? "" : value < 0 ? "-" : "+";
  return sign + magnitude;
}

const pnlSign = value => value > 0 ? "profit" : value < 0 ? "loss" : "flat";

function resultSummary(label, value, gross) {
  return `<span class="fill-pnl" data-pnl-sign="${pnlSign(value)}">
    <small class="fill-pnl-label">${label}</small>
    ${value === null ? '<span class="fill-pnl-pending">待估值</span>' :
      `<strong class="fill-pnl-value" aria-hidden="true"><span class="fill-approx">≈</span>
        <span data-fill-counter="${value}">${usdAmount(value)}</span><span class="unit">USD</span></strong>
      <span class="monitor-sr">约 ${usdAmount(value)} USD</span>`}
    ${gross === null ? "" : `<small class="fill-pnl-gross">毛利 ≈ ${usdAmount(gross)} USD</small>`}
  </span>`;
}

function nativeSummary(assets, funding) {
  const primary = assets[0];
  const label = funding ? (primary.amount < 0 ? "实际扣费" : "实际到账") : "原币收支";
  return `<span class="fill-native">
    <small>${label}</small>
    <span class="fill-native-line">
      ${assets.slice(0, 2).map(({ asset, amount }) => `<span class="fill-native-chip">
        <span class="fill-coin" data-asset="${esc(asset)}" aria-hidden="true">${asset === "BTC" ? "₿" : esc(asset[0])}</span>
        <b>${signed(amount, asset, 8)}</b></span>`).join("")}
      ${assets.length > 2 ? `<span class="fill-more-assets">另 ${assets.length - 2} 种</span>` : ""}
    </span>
  </span>`;
}

function tradeAmount(fill, unlinked) {
  return `<span class="fill-pnl">
    <small class="fill-pnl-label">成交金额</small>
    <strong class="fill-pnl-value fill-trade-value">${fourDigits.format(fill.quantity * fill.price)} <span class="unit">USDT</span></strong>
    ${unlinked ? "" : "<small>净利待核算</small>"}
  </span>`;
}

function priceInfo(fill) {
  const leg = (side, price) => `<span class="fill-leg"><small>${side}</small> ${fmt(price)} <small>× ${fmt(fill.quantity)}</small></span>`;
  const entry = fill.entry === undefined ? "" : `${leg("买", fill.entry)}<span class="fill-leg-arrow" aria-hidden="true">→</span>`;
  return `<span class="fill-price fill-price-legs" title="价格以 USDT 计，数量以 ${esc(fill.symbol)} 计">
    ${entry}${leg(fill.buy ? "买" : "卖", fill.price)}</span>`;
}

function fillDetails(facts) {
  return `<dl class="fill-detail">${facts.map(([label, value]) =>
    `<div><dt>${label}</dt><dd>${value}</dd></div>`).join("")}</dl>`;
}

function fillRow(fill, { entering = false, unlinked = false } = {}) {
  const direction = fill.funding ? "资金费结算" : fill.buy ? "买入" : "卖出";
  const rate = fill.funding ? signed(fill.rateBp / 100, "%") : null;
  const assets = fill.quote
    ? [{ ...fill.netAssets[0], usd: Number(fill.quote.priceUsd) }]
    : fill.netAssets ?? [];
  const result = assets.length && assets.every(({ usd }) => Number.isFinite(usd) && usd > 0)
    ? assets.reduce((total, { amount, usd }) => total + amount * usd, 0) : null;
  const gross = fill.entry === undefined || !Number.isFinite(fill.quoteUsd)
    ? null : (fill.price - fill.entry) * fill.quantity * fill.quoteUsd;
  const pnlLabel = fill.funding ? "结算估值" : "净利估值";
  const stamp = clock.format(fill.at);
  const details = fill.funding ? [
    ["交易所", esc(fill.venue)], ["结算费率", rate], ["结算名义金额", fmt(fill.notional, "USDT")],
    ["结算间隔（模拟）", fmt(fill.intervalHours, "小时")],
  ] : [
    ["交易所", esc(fill.venue)], ["成交量", fmt(fill.quantity, fill.symbol)],
    ["成交均价", fmt(fill.price, "USDT")], ["成交金额", fmt(fill.quantity * fill.price, "USDT", 2)],
    ["本笔手续费", fmt(fill.fee, "USDT")],
    ...(fill.entry === undefined ? [] : [["买入手续费", fmt(fill.entryFee, "USDT")]]),
  ];
  if (assets.length) {
    details.push(...assets.map(({ asset, amount, usd }) => [
      `${esc(asset)} 净收益`, `${signed(amount, asset, 8)} · ${usd === null ? "缺少可靠折算价" : fmt(usd, `USD / ${asset}`)}`,
    ]), ["估值时点（模拟）", `${stamp} 北京时间`]);
  }
  if (fill.quote) details.push(["报价来源", quoteSources[fill.quote.source]],
    ["报价时间", `${clock.format(fill.quote.quotedAtMs)} 北京时间`]);
  return `<li class="fill-row${entering ? " fill-row-enter" : ""}" data-fill-id="${fill.id}">
    <div class="fill-track">
      <details class="fill-card ${fill.funding ? "fill-funding" : fill.buy ? "fill-buy" : "fill-sell"}" data-fill-result="${pnlSign(result)}">
        <summary>
          <span class="fill-summary">
            <span class="fill-direction-icon">${icon(fill.funding ? "refresh" : fill.buy ? "up" : "down")}</span>
            <span class="fill-identity">
              <strong>${esc(fill.symbol)}</strong>
              <small class="fill-meta"><span>${esc(fill.venue)}</span><span>${direction}</span>
                <time datetime="${fill.at.toISOString()}" aria-label="${stamp} 北京时间">${stamp}</time></small>
              ${fill.funding ? `<span class="fill-price">结算费率 ${rate}</span>` : priceInfo(fill)}
            </span>
          </span>
          ${assets.length ? nativeSummary(assets, fill.funding) : ""}
          <span class="fill-result">${assets.length ? resultSummary(pnlLabel, result, gross) : tradeAmount(fill, unlinked)}${icon("chevron")}</span>
        </summary>
        ${fillDetails(details)}
      </details>
    </div>
  </li>`;
}

async function readSettlementQuote(at) {
  try {
    const response = await fetch(`/api/demo-fill-quote?at=${at}`, {
      cache: "no-store", signal: AbortSignal.timeout(5000),
    });
    if (response.status !== 200) return null;
    const quote = await response.json();
    const price = Number(quote?.priceUsd);
    return quote?.pair === "BTC-USD" && Object.hasOwn(quoteSources, quote.source) &&
      quote.settledAtMs === at && Number.isSafeInteger(quote.quotedAtMs) &&
      quote.quotedAtMs <= at && at - quote.quotedAtMs <= 30000 &&
      typeof quote.priceUsd === "string" && Number.isFinite(price) && price > 0 ? quote : null;
  } catch {
    return null;
  }
}

async function backfillBtcQuote(root, fill) {
  if (fill.quote || pendingQuotes.has(fill) || fill.netAssets?.length !== 1 ||
      fill.netAssets[0].asset !== "BTC" || fill.netAssets[0].usd !== null) return;
  pendingQuotes.add(fill);
  try {
    const findRow = () => root.querySelector(`[data-fill-id="${fill.id}"]`);
    for (let attempt = 0; attempt < 3 && findRow(); attempt++) {
      const quote = await readSettlementQuote(fill.at.getTime());
      if (quote) {
        fill.quote = quote;
        const row = findRow();
        if (row) {
          const template = document.createElement("template");
          template.innerHTML = fillRow(fill);
          row.querySelector(".fill-pnl").replaceWith(template.content.querySelector(".fill-pnl"));
          row.querySelector(".fill-detail").replaceWith(template.content.querySelector(".fill-detail"));
          row.querySelector(".fill-card").dataset.fillResult = pnlSign(fill.netAssets[0].amount);
          root.querySelector("[data-fill-announcement]").textContent = "BTC 模拟结算报价已补齐";
        }
        return;
      }
      if (attempt < 2) await new Promise(resolve => setTimeout(resolve, 1500));
    }
  } finally {
    pendingQuotes.delete(fill);
  }
}

function nativeLegs(orders, fills, side) {
  const direction = side === "SELL" ? "卖出" : "买入";
  const sameSide = orders.filter(order => order.side === side);
  const byVenue = new Map();
  for (const order of sameSide) {
    const receipts = fills.filter(fill => fill.orderId === order.id && fill.at && reading(fill.qty) > 0 && reading(fill.price) > 0);
    if (!receipts.length) continue;
    const leg = byVenue.get(order.venue) ?? { order, direction, receipts: new Map() };
    for (const fill of receipts) leg.receipts.set(fill.tradeId ?? fill.id, fill);
    byVenue.set(order.venue, leg);
  }
  return byVenue.size ? [...byVenue.values()].map(({ order, receipts }) => ({
    order, direction, fills: [...receipts.values()].sort((a, b) => a.at.localeCompare(b.at)),
  })) : [{ order: sameSide[0], direction, fills: [] }];
}

function legTitle({ order, direction }) {
  return order ? `${order.venue} ${direction}` : direction;
}

function nativeFee(fees) {
  if (!Array.isArray(fees)) return "待核对";
  return fees.map(({ amount, currency, valueUsdt }) => fmt(amount, currency) +
    (currency === "USDT" || valueUsdt == null ? "" : `（折合 ${fmt(valueUsdt, "USDT")}）`)).join(" / ") || "无手续费";
}

function groupCard(group, legs) {
  const covered = group.status === "BITGET_COVERED";
  const firstVenueClosed = group.status === "FIRST_VENUE_CLOSED";
  const settled = covered || firstVenueClosed || group.status === "PAIRED";
  const pnl = settled ? reading(group.realizedPnlUsdt) : null;
  const firstFill = legs[0].fills[0]?.at;
  const hasMissingLeg = legs[0].fills.length && legs.some(leg => !leg.fills.length);
  const status = settled ? "MATCHED" : hasMissingLeg ? "UNPAIRED" : "RECONCILING";
  const count = legs.reduce((total, leg) => total + leg.fills.length, 0);
  return `<li><article class="fill-card trade-group-card" data-trade-group="${esc(group.id)}"${firstFill ? ` data-first-fill-at="${esc(firstFill)}"` : ""}>
    <header class="trade-group-head">
      <h3>${esc(legs.map(legTitle).join(" → "))}</h3>
      <div class="trade-group-meta">${badge(status, covered ? "Bitget 已回补" : firstVenueClosed ? "首腿交易所已平仓" : undefined)}<time datetime="${esc(group.at)}">${esc(time(group.at))} 北京时间</time></div>
    </header>
    <div class="trade-group-pnl"><small>本轮已实现净盈亏</small>
      <strong>${pnl === null ? signedValue(null) : `<span class="viz-${moneyTone(pnl)}">
        <span class="trade-group-amount">${usdAmount(pnl)}</span><span class="unit">USDT</span></span>`}</strong></div>
    <div class="trade-group-body">
      <ol class="trade-group-legs" aria-label="分腿订单">${legs.map((leg, index) => {
        const { order, fills } = leg;
        const filled = fills.reduce((quantity, fill) => quantity + reading(fill.qty), 0);
        const note = fills.length ? `${fills.length} 条成交` : settled ? "明细暂未载入" :
          !order && index === 1 ? "等待第二腿成交" : "暂无已确认成交";
        return `<li class="trade-group-leg"><span class="trade-group-step">第 ${index + 1} 腿</span>
          <strong>${esc(legTitle(leg))}</strong>
          <span>${fills.length ? fmt(filled, order.symbol) : "—"}</span><small>${note}</small></li>`;
      }).join("")}</ol>
      <details class="trade-group-details" data-runtime-detail="trade-group:${esc(group.id)}">
        <summary>${count} 条成交明细 ${icon("chevron")}</summary>
        ${legs.map((leg, index) => leg.fills.length ? `<section aria-label="第 ${index + 1} 腿成交">
          <h4>第 ${index + 1} 腿 · ${esc(legTitle(leg))}</h4>
          <ol>${leg.fills.map(fill => `<li data-trade-fill="${esc(fill.id)}">${fillDetails([
            ["成交数量", fmt(fill.qty, leg.order.symbol)], ["成交价", fmt(fill.price, "USDT")],
            ["手续费", nativeFee(fill.fees)], ["成交时间", esc(time(fill.at))],
          ])}</li>`).join("")}</ol>
        </section>` : "").join("")}
        <a class="text-link" href="/#group/${encodeURIComponent(group.id)}">查看执行组与原始订单</a>
      </details>
    </div>
  </article></li>`;
}

function productionFillList(snapshot, groupIds) {
  const { groups, orders, fills, production } = snapshot;
  const cards = groups.filter(group => group.dataset === "production" && (!groupIds || groupIds.has(group.id)))
    .sort((a, b) => (b.at ?? "").localeCompare(a.at ?? ""))
    .flatMap(group => {
      const groupOrders = orders.filter(order => order.dataset === "production" && order.groupId === group.id);
      const legs = [...nativeLegs(groupOrders, fills, "SELL"), ...nativeLegs(groupOrders, fills, "BUY")]
        .sort((a, b) => (a.fills[0]?.at ?? "\uffff").localeCompare(b.fills[0]?.at ?? "\uffff"));
      return legs.some(leg => leg.fills.length) ? [groupCard(group, legs)] : [];
    });
  if (cards.length) return `<ol class="fill-list" aria-label="双腿成交组，最新在前">${cards.join("")}</ol>`;
  if (groupIds) return production.nativeOrders == null
    ? '<p class="ops-note">执行组明细暂不可用。</p>' : '<p class="ops-note">暂无匹配的双腿成交。</p>';
  if (production.recentFills.length) return `<p class="ops-note">以下成交等待原生账本归组。</p>
    <ol class="fill-list" aria-label="待归组成交，最新在前">
      ${production.recentFills.map(fill => fillRow(fill, { unlinked: true })).join("")}</ol>`;
  const message = production.nativeOrders === 0 || production.fillsCount === 0 ? "生产账本暂无成交" : "近期成交待核对";
  return `<p class="ops-note">${message}</p>`;
}

export function fillTimeline(preview, snapshot, groupIds = null) {
  const production = snapshot?.production;
  if (!preview && !production) return "";
  return `<section class="fill-timeline" aria-labelledby="fill-timeline-title">
    <header class="monitor-section-head">
      <div class="fill-heading"><h2 id="fill-timeline-title">成交记录</h2><span>${production ? "生产账本" : "模拟"}</span></div>
      ${production ? "" : `<button class="fill-demo-trigger" type="button" data-fill-demo>${icon("activity")}演示一笔</button>`}
    </header>
    ${production ? productionFillList(snapshot, groupIds) : `<ol class="fill-list" reversed aria-label="模拟成交，最新在前">
      ${preview.rows.map(fill => fillRow(fill)).join("")}</ol>`}
    <p class="monitor-sr" role="status" data-fill-announcement></p>
  </section>`;
}

export function bindTradeGlow(root) {
  const now = Date.now();
  for (const card of root.querySelectorAll("[data-first-fill-at]")) {
    const age = now - Date.parse(card.dataset.firstFillAt);
    if (age >= 0 && age < newTradeWindowMs) {
      // Resume at the same point on each poll, including the end of the minute.
      card.style.setProperty("--trade-glow-delay", `${-age}ms`);
      card.classList.add("is-new-trade");
    }
  }
}

export function bindFillTimeline(root, preview) {
  if (!preview) return;
  const button = root.querySelector("[data-fill-demo]");
  const list = root.querySelector(".fill-list");
  if (!button || !list) return;
  button.addEventListener("click", () => {
    const id = preview.rows.length;
    const fill = { ...demoSequence[(id - seedOffsets.length) % demoSequence.length], id, at: new Date() };
    preview.rows.unshift(fill);
    list.insertAdjacentHTML("afterbegin", fillRow(fill, { entering: true }));
    root.querySelector("[data-fill-announcement]").textContent = fill.funding ? `${fill.symbol} 模拟资金费结算` :
      `${fill.symbol} ${fill.buy ? "买入" : "卖出"}模拟成交`;
    void backfillBtcQuote(root, fill);
  });
  for (const fill of preview.rows) void backfillBtcQuote(root, fill);
}
