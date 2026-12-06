import {esc,fmt} from "./ui.mjs";

export const spotFundingLabel = "不适用（现货）";
export const groupOutcomes = {HEDGED:"已配平",PAIRED:"已配平",MATCHED:"已配平",BITGET_COVERED:"已补齐",FIRST_VENUE_CLOSED:"首腿已反向平掉",
  OWNER_RETAINED:"人工接手剩余敞口",VERIFIED_ZERO_FILL:"已核对无成交",NEVER_DISPATCHED:"未发单",FLAT:"已平仓",UNWOUND:"首腿已反向平掉",
  RECOVERY_REQUIRED:"正在核对配平",NO_FILL:"未成交",CANCELED:"已撤单",CANCELLED:"已撤单",WORKING:"执行中"};

export const knownNumber = value => (typeof value === "string" || typeof value === "number")
  && String(value).trim() !== "" && Number.isFinite(Number(value));

export function valueTone(value, cost = false) {
  if (!knownNumber(value) || Number(value) === 0) return "neutral";
  return (Number(value) > 0) !== cost ? "positive" : "negative";
}

export function signedValue(value, unit = "", digits = 4, {cost = false, missing = "待核对"} = {}) {
  const label = knownNumber(value) ? (Number(value) > 0 ? "+" : "") + fmt(value,unit,digits) : esc(missing);
  return `<span class="value-tone" data-tone="${valueTone(value,cost)}">${label}</span>`;
}

export function bpScale(quote, trigger, floor) {
  const rows = [
    {label:"当前毛 BP",className:"current",value:quote},
    {label:"触发门槛",className:"trigger",value:trigger},
    {label:"配平底线",className:"floor",value:floor},
  ];
  const domain = Math.max(20,...rows.filter(row => knownNumber(row.value)).map(row => Math.abs(Number(row.value)))) * 1.12;
  const center = 203;
  const x = value => center + Number(value) * 161 / domain;
  const chart = `<svg class="trade-bp-scale" viewBox="0 0 406 79" aria-hidden="true">
      <line class="trade-bp-zero" x1="${center}" x2="${center}" y1="13" y2="73"/>
      <text x="42" y="10">负</text><text x="${center}" y="10" text-anchor="middle">0 BP</text>
      <text x="364" y="10" text-anchor="end">正</text>
      ${rows.map((row,index) => {
        const y = 26 + 19 * index;
        const p = x(row.value);
        const mark = !knownNumber(row.value) ? "" : index === 0
          ? `<circle cx="${p}" cy="${y}" r="5"/>` : index === 1
          ? `<rect x="${p - 4}" y="${y - 4}" width="8" height="8" rx="1"/>`
          : `<path d="M ${p} ${y - 5} l 5 5 -5 5 -5 -5 Z"/>`;
        return `<line class="trade-bp-track" x1="42" x2="364" y1="${y}" y2="${y}"/>
          <g class="trade-bp-mark ${row.className}" data-tone="${valueTone(row.value)}">${mark}</g>`;
      }).join("")}
    </svg>`;
  return `<figure class="trade-bp-chart" aria-label="毛价差与两条门槛的零线对比">
    ${chart}<figcaption>${rows.map(row => `<div><span class="trade-bp-key ${row.className}" aria-hidden="true"></span>
      <span>${row.label}</span><strong>${signedValue(row.value,"BP",3)}</strong></div>`).join("")}</figcaption></figure>`;
}

export function planTriggerChart(quote, trigger) {
  const current = knownNumber(quote) ? Number(quote) : null;
  const edge = knownNumber(trigger) ? Number(trigger) : null;
  const gap = current === null || edge === null ? null : Math.max(0,edge - current);
  const points = [current,edge].filter(value => value !== null);
  const low = points.length ? Math.min(...points) : -1;
  const high = points.length ? Math.max(...points) : 1;
  const pad = Math.max(high - low,2) * .14;
  const x = value => 24 + (value - low + pad) * 384 / (high - low + 2 * pad);
  const gapLabel = gap === null ? "待核对" : gap > 0 && gap < .0001 ? "&lt; 0.0001 BP" : fmt(gap,"BP",4);
  return `<figure class="trade-trigger-chart" data-trade-trigger-chart aria-label="当前毛 BP 与触发门槛">
    <figcaption>
      <div><span>当前毛 BP</span><strong class="trade-quote-number" data-trade-current-bp>${signedValue(quote,"BP",4)}</strong></div>
      <div><span>触发门槛</span><strong data-trade-trigger-bp>${signedValue(trigger,"BP",4)}</strong></div>
      <div><span>${gap === 0 ? "已达到门槛" : "还差"}</span><strong data-trade-bp-gap data-met="${gap === 0}">${gapLabel}</strong></div>
    </figcaption>
    ${points.length ? `<svg viewBox="0 0 432 46" aria-hidden="true">
      <line class="trade-bp-track" x1="24" x2="408" y1="23" y2="23"/>
      ${gap > 0 ? `<line class="trade-trigger-distance" x1="${x(current)}" x2="${x(edge)}" y1="23" y2="23"/>` : ""}
      ${edge !== null ? `<path class="trade-trigger-edge" d="M${x(edge)} 10v26"/>` : ""}
      ${current !== null ? `<circle class="trade-trigger-current value-tone" data-tone="${valueTone(quote)}" cx="${x(current)}" cy="23" r="5.4"/>` : ""}
    </svg>` : ""}
  </figure>`;
}

function contribution(value, debit = false) {
  if (!knownNumber(value)) return null;
  const parts = /^([+-]?)(\d+(?:\.\d*)?|\.\d+)([eE][+-]?\d+)?$/.exec(String(value).trim());
  if (!parts) return null;
  const [,sign,digits,exponent = ""] = parts;
  const zero = !/[1-9]/.test(digits);
  const negative = (sign === "-") !== debit;
  return {
    label:(zero ? "" : negative ? "-" : "+") + digits + exponent,
    tone:zero ? "neutral" : negative ? "negative" : "positive",
    magnitude:Math.abs(Number(value)),
  };
}

export function bookedFundingAmount(actual, subtotal) {
  const partial = !knownNumber(actual) && contribution(subtotal)?.tone === "positive";
  return {value:partial ? subtotal : actual, partial};
}

function ledgerValue(amount, unit) {
  const value = amount ? esc(amount.label) + (unit ? ` <span class="unit">${esc(unit)}</span>` : "") : "待核对";
  return `<span class="value-tone" data-tone="${amount?.tone ?? "neutral"}">${value}</span>`;
}

function earningsScale(amount, maximum) {
  const width = amount && maximum > 0 ? 56 * (amount.magnitude / maximum) : 0;
  const bar = width > 0
    ? `<rect class="trade-earnings-bar" x="${amount.tone === "negative" ? 60 - width : 60}"
        y="4" width="${width}" height="6" rx="1"/>`
    : amount?.tone === "neutral" ? '<circle class="trade-earnings-zero" cx="60" cy="7" r="2.6"/>' : "";
  return `<svg class="trade-earnings-scale" viewBox="0 0 120 14" preserveAspectRatio="none" aria-hidden="true">
    <line class="trade-earnings-track" x1="4" x2="116" y1="7" y2="7"/>
    <line class="trade-earnings-axis" x1="60" x2="60" y1="0" y2="14"/>${bar}</svg>`;
}

export function earningsBreakdown(data, unit) {
  const booked = data.known_booked_subtotals;
  const received = bookedFundingAmount(data.actual_funding_received,booked?.funding_received);
  const paid = bookedFundingAmount(data.actual_funding_paid,booked?.funding_paid);
  const groups = [
    {basis:"booked",title:"已记账（模拟）", rows:[
      ["已实现价差盈亏",contribution(data.realized_pnl)],
      ["已发生交易费",contribution(data.actual_fee_total,true)],
      [received.partial ? "已收资金费（已入账部分）" : "已收资金费",contribution(received.value)],
      [paid.partial ? "已付资金费（已入账部分）" : "已付资金费",contribution(paid.value,true)],
    ]},
    {basis:"estimate",title:"按当前退出盘口估计", rows:[
      ["未实现盈亏（估计）",contribution(data.unrealized_pnl)],
      ["预计平仓手续费",contribution(data.exit?.fees,true)],
    ]},
  ];
  const maximum = Math.max(0,...groups.flatMap(({rows}) => rows.map(([,amount]) => amount?.magnitude ?? 0)));
  return `<figure class="trade-earnings-chart" aria-label="已记账与估计金额的收益影响">
    <figcaption><strong>收益影响</strong><span>零线左侧扣减，右侧增加</span></figcaption>
    <div class="trade-earnings-groups">${groups.map(({basis,title,rows}) => `
      <section class="trade-earnings-group" data-earnings-basis="${basis}">
        <h3>${title}</h3><dl>${rows.map(([label,amount]) => `
          <div class="trade-earnings-row" data-tone="${amount?.tone ?? "neutral"}"
              data-amount-state="${!amount ? "unknown" : amount.tone === "neutral" ? "zero" : "known"}">
            <dt>${label}</dt><dd>${ledgerValue(amount,unit)}</dd>
            <dd class="trade-earnings-graphic" aria-hidden="true">${earningsScale(amount,maximum)}</dd>
          </div>`).join("")}</dl>
      </section>`).join("")}</div>
  </figure>
  <dl class="trade-facts trade-exit-net"><div><dt>全部退出预估净盈亏</dt><dd>${ledgerValue(contribution(data.exit?.net),unit)}</dd></div></dl>`;
}
