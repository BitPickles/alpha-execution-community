import { demoEquityBounds, equityStats, MONITOR_TIMEZONE, periods } from "./monitor-data.mjs";
import { esc, time } from "./ui.mjs";

const formatters = [0, 1, 2].map(digits => new Intl.NumberFormat("en-US", {
  minimumFractionDigits: digits, maximumFractionDigits: digits,
}));
const money = (value, digits = 2) => value === null ? "—" : formatters[digits].format(value);
const signed = (value, digits = 2) => value === null ? "—" :
  Math.abs(value) < .005 ? money(0, digits) : (value > 0 ? "+" : "") + money(value, digits);
const tone = value => value === null || Math.abs(value) < 0.005 ? "m-neutral" : value < 0 ? "m-loss" : "m-gain";
const fullDate = new Intl.DateTimeFormat("zh-CN", { timeZone: MONITOR_TIMEZONE, year: "numeric", month: "2-digit", day: "2-digit" });
const chartDate = new Intl.DateTimeFormat("en-US", { timeZone: MONITOR_TIMEZONE, month: "2-digit", day: "2-digit" });
const chartHour = new Intl.DateTimeFormat("en-GB", { timeZone: MONITOR_TIMEZONE, hour: "2-digit", minute: "2-digit" });
const graph = { width: 912, height: 309, left: 88, right: 895, top: 25, bottom: 267 };
const DAY = 86_400_000;
const SHANGHAI_OFFSET = 8 * 3_600_000;

function settlementStats(net, rows) {
  // The portfolio's top-level settledCount is lifetime. Only its contribution rows use today's ledger boundary.
  let count = null;
  if (net !== null && Array.isArray(rows) && rows.every(row => Number.isSafeInteger(row?.settledCount) && row.settledCount >= 0)) {
    const total = rows.reduce((sum, row) => sum + row.settledCount, 0);
    if (Number.isSafeInteger(total) && (total > 0 || net === 0)) count = total;
  }
  if (count === 0) return '<span class="board-settlement-empty" data-board-settlements>今日暂无已结算交易</span>';
  const average = count === null ? null : net / count;
  return `<span class="board-settlement-stats" data-board-settlements>
    <span><small>今日已结算</small><b>${count === null ? "待核对" : money(count, 0) + " 组"}</b></span>
    <span><small>平均每组净收益</small><b class="${tone(average)}">${average === null ? "待核对" : signed(average) + " USDT"}</b></span></span>`;
}

export function profit(daily, asOf, beforeAlert = false, {showAccountEquity=true,settlementsOnly=false,contributions=null,settledRows=null}={}) {
  const parts = [
    ["已实现盈亏", daily?.realized ?? null, daily?.source ? "生产账本已实现净盈亏" : "确认毛收益，手续费另列"],
    ["未实现盈亏", daily?.unrealized ?? null, "今日未实现盈亏变动"],
    ["手续费", daily?.fees ?? null, daily?.source ? "独立折算的今日手续费待核对" : "只在演示净盈亏中扣除一次"],
    ...(showAccountEquity ? [["账户总权益", daily?.equity ?? null, "全账户权益，非可用余额"]] : []),
  ];
  const day = Number.isFinite(Date.parse(asOf)) ? fullDate.format(Date.parse(asOf)) : null;
  const net = daily?.net ?? null;
  const amountTag=contributions===null ? "p" : "span";
  const amount = `<${amountTag} class="monitor-hero-number ${tone(net)}"><strong data-home-net data-value="${net ?? ""}" aria-hidden="true">${signed(net)}</strong><span aria-hidden="true">USDT</span>
      ${daily ? `<small class="monitor-sr" data-net-description>${signed(net)} USDT</small>` : '<small class="monitor-note">尚未核实今日收益</small>'}</${amountTag}>`;
  const dayNote = daily?.source ? esc(daily.source) :
    `${day ? esc(day) + " · " : ""}${beforeAlert && daily ? "告警前模拟估值" : "北京时间 · UTC+8"}`;
  return `<section class="monitor-profit" aria-labelledby="monitor-profit-title">
    <h2 id="monitor-profit-title">${settlementsOnly ? "今日已实现盈亏" : "今日净盈亏"}</h2>
    ${contributions === null ? amount : `<details class="board-profit-detail" data-board-contributions><summary>${amount}
      ${settlementStats(net, settledRows)}<span class="board-profit-footer"><span class="monitor-day">${dayNote}</span>
      <span class="board-detail-label">查看策略贡献</span></span></summary>${contributions}</details>`}
    ${settlementsOnly ? "" : `<dl class="monitor-profit-breakdown">${parts.map(([name, value, description], index) =>
      `<div><dt title="${esc(description)}">${name}</dt><dd class="${index === 3 ? "" : tone(value)}"><strong>${index === 3 ? money(value, 0) : signed(value)}</strong><span>USDT</span></dd></div>`).join("")}</dl>`}
    ${contributions === null ? `<p class="monitor-day">${dayNote}</p>` : ""}
  </section>`;
}

function axisStep(spread) {
  const target = spread * 1.28 / 6;
  const base = 10 ** Math.floor(Math.log10(target));
  return ([1, 2, 2.5, 5, 10].find(value => value * base >= target) ?? 10) * base;
}

function chartGeometry(points, demo, realized, frame) {
  const { left, right, top, bottom } = frame;
  const values = points.map(p => p.value).concat(demo ? demoEquityBounds : []);
  const low = Math.min(...values), high = Math.max(...values);
  const spread = Math.max(high - low, 1);
  const step = axisStep(spread);
  const padding = realized && high === low ? step * 2 : 0;
  const minimum = Math.floor((low - padding) / step) * step;
  const maximum = Math.ceil((high + spread * .18 + padding) / step) * step;
  const first = points[0].at, duration = points.at(-1).at - first;
  return {
    x: point => left + (right - left) * (point.at - first) / duration,
    y: value => bottom - (bottom - top) * (value - minimum) / (maximum - minimum),
    ticks: Array.from({ length: Math.round((maximum - minimum) / step) + 1 }, (_, i) => minimum + i * step),
  };
}

function chart(points, period, { demo, realized, detailHref, frame=graph }) {
  if (points.length < 2) return realized
    ? '<div class="monitor-chart-empty"><strong>收益记录待核对</strong><span>等待完整的生产结算记录</span></div>'
    : '<div class="monitor-chart-empty"><strong>暂无权益快照</strong><span>历史权益序列接入后在此显示</span></div>';
  const { width, height, left, right, top, bottom } = frame;
  const { x, y, ticks } = chartGeometry(points, demo, realized, frame);
  const line = points.map((point, index) => {
    const xx = x(point).toFixed(2), yy = y(point.value).toFixed(2);
    return realized && index > 0 ? `H${xx} V${yy}` : `${index === 0 ? "M" : "L"}${xx} ${yy}`;
  }).join(" ");
  const start = points[0].at, end = points.at(-1).at;
  const firstMidnight = Math.ceil((start + SHANGHAI_OFFSET) / DAY) * DAY - SHANGHAI_OFFSET;
  const days = period === "7D" ? 1 : 5;
  const labels = period === "24H"
    ? Array.from({ length: 5 }, (_, i) => start + (end - start) * i / 4)
    : Array.from({ length: Math.max(0, Math.floor((end - firstMidnight) / (days * DAY)) + 1) },
      (_, i) => firstMidnight + i * days * DAY);
  const stride = Math.max(1,Math.ceil(labels.length*58/(right-left)));
  const vertical = labels.filter((_,i)=>i%stride===0).map((at, i, shown) => {
    const xx = x({ at });
    const anchor = i === 0 ? "start" : i === shown.length - 1 ? "end" : "middle";
    return `<line class="m-chart-grid" x1="${xx}" y1="${top}" x2="${xx}" y2="${bottom}"/>
      <text class="m-chart-label" x="${xx}" y="${height - 12}" text-anchor="${anchor}">${esc((period === "24H" ? chartHour : chartDate).format(at))}</text>`;
  }).join("");
  return `<a class="monitor-plot-link" href="${esc(detailHref)}" aria-label="${realized ? "收益" : "权益"}曲线。左右方向键查看采样点，回车查看${detailHref==="#trades"?"成交明细":"资金明细"}">
    <svg data-monitor-plot viewBox="0 0 ${width} ${height}" aria-hidden="true">
      <defs><linearGradient id="monitor-area" x1="0" x2="0" y1="0" y2="1" gradientUnits="objectBoundingBox"><stop class="m-area-top" offset="0%"/><stop class="m-area-bottom" offset="100%"/></linearGradient></defs>
      ${vertical}${ticks.map(tick => `<line class="m-chart-grid" x1="${left}" y1="${y(tick)}" x2="${right}" y2="${y(tick)}"/>
        <text class="m-chart-label" x="${left - 12}" y="${y(tick) + 6}" text-anchor="end">${money(tick, tick % 1 ? 1 : 0)}</text>`).join("")}
      <path class="m-chart-axis" d="M${left} ${top}V${bottom}H${right}"/>
      <path class="m-chart-fill" d="${line} L${right} ${bottom} H${left} Z"/>
      <path class="m-chart-line" d="${line}"/>
      <circle class="m-chart-end" data-monitor-end cx="${x(points.at(-1))}" cy="${y(points.at(-1).value)}" r="4.7"/>
      <line data-monitor-guide class="m-chart-guide" y1="${top}" y2="${bottom}" hidden/>
      <circle data-monitor-point class="m-chart-point" r="7"/>
      <g data-monitor-tooltip class="m-chart-tooltip"><rect height="39" rx="8"/><text y="25" text-anchor="middle"></text></g>
    </svg>
    <span data-monitor-chart-description class="monitor-sr" aria-live="polite"></span>
  </a>`;
}

export function returnSource(display) {
  return display?.delayed ? `账本同步中 · 上次核对 ${time(display.verifiedAt)}` : "累计已实现净收益 · USDT";
}

export function performanceCurve(points, period, { demo, realized, display, detailHref="#funds", frame }) {
  const title = realized ? "收益曲线" : "权益曲线";
  const change = realized ? (points.length < 2 ? null : points.at(-1).value - points[0].value) : equityStats(points).change;
  return `<section class="monitor-equity" aria-labelledby="monitor-equity-title"${display ? ` data-return-key="${esc(display.key)}"` : ""}>
    <div class="monitor-section-head"><h2 id="monitor-equity-title"><a href="${esc(detailHref)}">${title} <span>（${period === "24H" ? "近 24 小时" : "近 " + periods[period] + " 天"}）</span></a></h2>
      <div class="monitor-chart-actions"><div class="monitor-ranges" role="group" aria-label="${title}时间范围">
        ${Object.keys(periods).map(value => `<button type="button" data-monitor-period="${value}" aria-pressed="${period === value}">${value}</button>`).join("")}
      </div><strong data-monitor-change class="${tone(change)}">${change === null ? "—" : signed(change) + (realized ? " USDT" : "%")}</strong></div>
    </div>${realized ? `<p class="monitor-day" data-return-source>${esc(returnSource(display))}</p>` : ""}${chart(points, period, { demo, realized, detailHref, frame })}
  </section>`;
}

export function renderWithStableReturns(root, markup) {
  const current = root.querySelector("[data-return-key]");
  if (!current) {
    root.innerHTML = markup;
    return;
  }
  const template = document.createElement("template");
  template.innerHTML = markup;
  const next = template.content.querySelector("[data-return-key]");
  if (current.dataset.returnKey !== next?.dataset.returnKey) {
    root.replaceChildren(template.content);
    return;
  }
  const oldView = root.firstElementChild;
  const focused = current.contains(document.activeElement) ? document.activeElement : null;
  const parent = next.parentElement;
  const note = current.querySelector("[data-return-source]");
  const text = next.querySelector("[data-return-source]").textContent;
  if (note.textContent !== text) note.textContent = text;
  root.append(template.content);
  if (parent.moveBefore) parent.moveBefore(current, next);
  else parent.insertBefore(current, next);
  next.remove();
  oldView.remove();
  if (focused && focused !== document.activeElement) focused.focus({ preventScroll: true });
}

const visualValue = node => node?.dataset.value ? Number(node.dataset.value) : null;

export function captureMotion(root) {
  const home = root.querySelector("[data-home-feed]");
  const svg = home?.querySelector("[data-monitor-plot]");
  return { feed: home?.dataset.homeFeed, net: visualValue(home?.querySelector("[data-home-net]")),
    chart: svg?.dataset.series, equity: visualValue(svg) };
}

const animations = new WeakMap();

function glide(node, from, to, update) {
  cancelAnimationFrame(animations.get(node) ?? 0);
  const paint = value => {
    node.dataset.value = value;
    update(value);
  };
  if (!Number.isFinite(from) || from === to || document.hidden || matchMedia("(prefers-reduced-motion: reduce)").matches) {
    paint(to);
    return;
  }
  const container = node.closest(".monitor-hero-number, .monitor-equity");
  container.dataset.pulse = to > from ? "rise" : "fall";
  paint(from);
  const start = performance.now();
  function step(now) {
    if (!node.isConnected) return;
    const t = Math.max(0, Math.min(1, (now - start) / 400));
    paint(t >= 1 ? to : from + (to - from) * t * (2 - t));
    if (t < 1) animations.set(node, requestAnimationFrame(step));
    else animations.delete(node);
  }
  animations.set(node, requestAnimationFrame(step));
}

function bindChart(root, points, period, { demo, realized, frame=graph }, previous) {
  const svg = root.querySelector("[data-monitor-plot]");
  if (!svg) return;
  const layout = chartGeometry(points, demo, realized, frame);
  const tooltip = svg.querySelector("[data-monitor-tooltip]");
  const circle = svg.querySelector("[data-monitor-point]");
  const guide = svg.querySelector("[data-monitor-guide]");
  const live = root.querySelector("[data-monitor-chart-description]");
  const link = svg.closest("a");
  const tail = points.at(-1);
  const end = svg.querySelector("[data-monitor-end]");
  const line = svg.querySelector(".m-chart-line");
  const fill = svg.querySelector(".m-chart-fill");
  const earlier = line.getAttribute("d").slice(0, line.getAttribute("d").lastIndexOf(" L"));
  svg.dataset.series = period;
  function paintTail(from, value) {
    glide(svg, from, value, next => {
      const y = layout.y(next);
      const trace = `${earlier} L${frame.right} ${y.toFixed(2)}`;
      line.setAttribute("d", trace);
      fill.setAttribute("d", `${trace} L${frame.right} ${frame.bottom} H${frame.left} Z`);
      end.setAttribute("cy", y);
    });
  }
  if (!realized) paintTail(previous?.chart === period ? previous.equity : null, tail.value);
  let index = points.length - 1;
  function inspect(next, active, announce = false) {
    index = Math.max(0, Math.min(points.length - 1, next));
    const point = points[index], x = layout.x(point), y = layout.y(point.value);
    circle.setAttribute("cx", x); circle.setAttribute("cy", y);
    circle.toggleAttribute("hidden", !active);
    tooltip.toggleAttribute("hidden", !active);
    guide.toggleAttribute("hidden", !active);
    guide.setAttribute("x1", x); guide.setAttribute("x2", x);
    const width = active ? 170 : 145;
    const left = Math.min(frame.right - width, Math.max(frame.left, x - width / 2));
    tooltip.setAttribute("transform", `translate(${left} ${Math.max(0, y - 55)})`);
    tooltip.querySelector("rect").setAttribute("width", width);
    const labelNode = tooltip.querySelector("text");
    labelNode.setAttribute("x", width / 2);
    labelNode.textContent = money(point.value, active ? 2 : 0) + " USDT";
    const label = time(point.at) + " 北京时间，" + (realized ? "累计净收益 " : "权益 ") + money(point.value) + " USDT";
    svg.setAttribute("data-point-label", label);
    if (announce) live.textContent = label;
  }
  svg.addEventListener("pointermove", event => {
    const matrix = svg.getScreenCTM();
    if (!matrix) return;
    const { x } = new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse());
    const fraction = (x - frame.left) / (frame.right - frame.left);
    const at = points[0].at + fraction * (points.at(-1).at - points[0].at);
    const closest = points.reduce((best, p, i) => Math.abs(p.at - at) < Math.abs(points[best].at - at) ? i : best, 0);
    inspect(closest, true);
  });
  svg.addEventListener("pointerleave", () => inspect(points.length - 1, false));
  link.addEventListener("keydown", event => {
    const next = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: points.length - 1 };
    if (!Object.hasOwn(next, event.key)) return;
    event.preventDefault();
    inspect(next[event.key], true, true);
  });
  link.addEventListener("blur", () => inspect(points.length - 1, false));
  inspect(index, false);
  if (realized) return;
  return value => {
    tail.value = value;
    paintTail(visualValue(svg), value);
    if (index === points.length - 1) inspect(index, !guide.hasAttribute("hidden"));
    const { change } = equityStats(points);
    const changeLabel = root.querySelector("[data-monitor-change]");
    changeLabel.className = tone(change);
    changeLabel.textContent = change === null ? "—" : signed(change) + "%";
  };
}

const boundReturns = new WeakSet();

export function bindPerformanceCurve(root, points, period, chartOptions, selectPeriod, previous) {
  const returns = root.querySelector("[data-return-key]");
  if (returns && boundReturns.has(returns)) return;
  if (returns) boundReturns.add(returns);
  for (const button of root.querySelectorAll("[data-monitor-period]")) {
    button.addEventListener("click", () => {
      const selected = button.dataset.monitorPeriod;
      selectPeriod(selected);
      root.querySelector(`[data-monitor-period="${selected}"]`)?.focus();
    });
  }
  return bindChart(root, points, period, chartOptions, previous);
}

export function bindMonitor(ctx, root, points, chartOptions, previous) {
  const home = root.querySelector("[data-home-feed]");
  if (!home) return;
  const sameFeed = home.dataset.homeFeed === previous?.feed ? previous : null;
  const number = home.querySelector("[data-home-net]");
  function paintProfit(from, target) {
    home.querySelector("[data-net-description]").textContent = signed(target) + " USDT";
    glide(number, from, target, value => {
      const label = signed(value);
      if (number.textContent !== label) number.textContent = label;
      number.parentElement.classList.remove("m-neutral", "m-gain", "m-loss");
      number.parentElement.classList.add(tone(value));
    });
  }
  const target = visualValue(number);
  if (target !== null) paintProfit(sameFeed?.net, target);
  const period = ctx.state.monitorPeriod ?? "7D";
  const updateTail = bindPerformanceCurve(root, points, period, chartOptions, selected => {
    ctx.state.monitorPeriod = selected;
    ctx.render();
  }, sameFeed);
  return daily => {
    paintProfit(visualValue(number), daily.net);
    const parts = [daily.realized, daily.unrealized, daily.fees, daily.equity];
    home.querySelectorAll(".monitor-profit-breakdown dd").forEach((item, index) => {
      const value = parts[index];
      item.className = index === 3 ? "" : tone(value);
      item.querySelector("strong").textContent = index === 3 ? money(value, 0) : signed(value);
    });
    updateTail?.(daily.equity);
  };
}
