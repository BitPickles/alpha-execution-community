import {esc} from "./ui.mjs";
import {knownNumber} from "./trade-display.mjs";

const legNames = {binance:"Binance",bitget:"Bitget",gate:"Gate",hyperliquid:"Hyperliquid",aster:"Aster"};

const waitingReasons = {
  BELOW_MINIMUM:"当前选定数量低于最小订单要求。",
  INVENTORY:"现货自有库存限制尚未满足，核验可用库存后才能执行。",
  MARKET_UNAVAILABLE:"反向盘口待核对，收到有效盘口后才能执行。",
  ACCOUNT_UNAVAILABLE:"等待最新的账户与订单对账结果。",
  OTHER_LIMIT:"当前拆单上限或其他执行条件待核对，满足后才能执行。",
};

const legEntries = constraints => Object.entries(constraints?.legs ?? {});
const amount = (value, unit) => knownNumber(value) ? `${value}${unit ? " " + unit : ""}` : "待核对";
const legTitle = (key, leg) => `${key} 腿 · ${legNames[leg.venue] ?? leg.venue ?? "交易所待核对"}`;
const failedLegs = (constraints, field) => legEntries(constraints)
  .filter(([,leg]) => leg[field]?.status === "BELOW_MINIMUM");

function describeMinimum(leg, unit) {
  return [
    knownNumber(leg.min_qty) ? `最小数量 ${amount(leg.min_qty,unit)}` : "",
    knownNumber(leg.min_notional) ? `最小名义额 ${amount(leg.min_notional,leg.quote_currency)}` : "",
  ].filter(Boolean).join(" · ");
}

function describeRequested(leg, unit) {
  const row = leg.requested;
  if (row?.status !== "BELOW_MINIMUM") return "";
  return [
    row.below_min_qty ? `本次数量 ${amount(row.quantity,unit)}` : "",
    row.below_min_notional ? `估算名义额 ${amount(row.notional,leg.quote_currency)}` : "",
  ].filter(Boolean).join(" · ");
}

function describeBlocked(key, leg, field, unit) {
  const row = leg[field];
  const constraints = [
    `数量 ${amount(row.quantity,unit)}`,
    row.below_min_qty ? `最小数量 ${amount(leg.min_qty,unit)}` : "",
    row.below_min_notional
      ? `估算名义额 ${amount(row.notional,leg.quote_currency)}，最小名义额 ${amount(leg.min_notional,leg.quote_currency)}` : "",
  ].filter(Boolean);
  return `${legTitle(key,leg)} 不足最小订单要求${constraints.length ? "（" + constraints.join(" · ") + "）" : ""}`;
}

function inventoryLimits(constraints, unit) {
  if (constraints?.status !== "INVENTORY") return [];
  return legEntries(constraints).filter(([,leg]) => knownNumber(leg.free_base)).map(([key,leg]) =>
    `${legTitle(key,leg)} 可用现货 ${amount(leg.free_base,unit)}，本次 ${amount(leg.requested?.quantity,unit)}`);
}

export function closeWaitingReason(constraints) {
  return waitingReasons[constraints?.status] ?? "";
}

export function closeConstraintPanel(constraints, unit) {
  const limits = legEntries(constraints).map(([key,leg]) => [
    legTitle(key,leg),[describeMinimum(leg,unit),describeRequested(leg,unit)].filter(Boolean).join(" · "),
  ])
    .filter(([,limit]) => limit);
  const requested = failedLegs(constraints,"requested");
  const remaining = failedLegs(constraints,"remaining");
  const inventory = inventoryLimits(constraints,unit);
  if (!limits.length && !requested.length && !remaining.length && !inventory.length) return "";
  return `<section class="trade-close-constraints" aria-label="当前最小订单限制">
    ${limits.length ? `<h3>当前最小订单限制</h3><dl${requested.length ? " data-close-requested-limit" : ""}>${limits.map(([name,limit]) =>
      `<div><dt>${esc(name)}</dt><dd>${esc(limit)}</dd></div>`).join("")}</dl>` : ""}
    ${inventory.length ? `<ul class="trade-close-constraint-warning" data-close-inventory-limit>${inventory.map(value =>
      `<li>${esc(value)}</li>`).join("")}</ul>` : ""}
    ${remaining.length ? `<div class="trade-close-constraint-warning" data-close-residual-limit>
      <p>按当前盘口，以下预计余仓低于最小订单要求。</p>
      <ul>${remaining.map(([key,leg]) => `<li>${esc(describeBlocked(key,leg,"remaining",unit))}</li>`).join("")}</ul>
    </div>` : ""}
  </section>`;
}

export function closeConstraintFacts(constraints, unit) {
  if (!constraints) return [];
  const reason = closeWaitingReason(constraints);
  const requested = failedLegs(constraints,"requested");
  const remaining = failedLegs(constraints,"remaining");
  return [
    ["本次完成后预计剩余配对量（每腿）",amount(constraints.remaining_quantity,unit)],
    ...(reason ? [["当前执行约束",reason]] : []),
    ...requested.map(([key,leg]) => ["本次数量限制",describeBlocked(key,leg,"requested",unit)]),
    ...inventoryLimits(constraints,unit).map(value => ["可用现货",value]),
    ...remaining.map(([key,leg]) => ["预计余仓限制",describeBlocked(key,leg,"remaining",unit)]),
  ];
}
