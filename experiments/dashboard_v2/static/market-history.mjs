import {empty, esc, fmt, time} from "./ui.mjs";
import {knownNumber} from "./trade-display.mjs";

export const historyStepMs = step => step === "hour" || step === "week" ? 3600000 : 300000;
export const priceLabel = basis => ({
  last:"成交价",mark:"标记价",index:"指数价",mid:"中间价",
})[basis] ?? "价格";

export function fundingPeriodLabel(value) {
  if (!knownNumber(value) || Number(value) <= 0) return "待核对";
  const ms = Number(value);
  return ms % 3600000 === 0 ? fmt(ms / 3600000,"小时") : fmt(ms / 60000,"分钟");
}

const readable = point => ["FRESH","RECEIPT_ONLY"].includes(point?.quality);
export const sampledPrice = point => readable(point) && knownNumber(point?.value) && Number(point.value) > 0
  ? Number(point.value) : null;
export const sampledFunding = (point, at) => readable(point) && ["INDICATIVE","FORECAST"].includes(point?.kind)
  && Number(point.next_at) > at && knownNumber(point.value) ? Number(point.value) * 100 : null;

const axisNumber = new Intl.NumberFormat("zh-CN",{notation:"compact",maximumSignificantDigits:4});
const axisLabel = value => value && Math.abs(value) < .0001 ? value.toExponential(2) : axisNumber.format(value);

function sampleRange(points, label, unit) {
  const samples = points.filter(p => !p.opening && knownNumber(p.value));
  let low = samples[0], high = samples[0];
  for (const point of samples) {
    if (Number(point.value) < Number(low.value)) low = point;
    if (Number(point.value) > Number(high.value)) high = point;
  }
  const reading = (name,point) => `<div><dt>${name}</dt><dd>${point ? fmt(point.value,unit,2) : "待采样"}
    <small title="${point ? esc(time(point.at))+" 北京时间" : ""}">${point ? esc(time(point.at).slice(-8)) : ""}</small></dd></div>`;
  return `<dl class="market-sample-range" aria-label="${esc(label)}的采样范围">
    ${reading("采样最低",low)}${reading("采样最高",high)}
    <div><dt>有效采样</dt><dd>${samples.length} 次</dd></div></dl>`;
}

export function marketHistoryChart({title, unit, series, step, zero = false, interactive = false, rangeLabel = "", timeDomain,emptyMessage}) {
  const plotted = series.filter(row => row.points.some(p => knownNumber(p.value)));
  const seriesIndex = (row,index) => timeDomain ? row.line ?? series.indexOf(row) : index;
  const head = `<figcaption>${esc(title)} <small>${esc(unit)}</small></figcaption>
    <ul class="market-history-legend">${(timeDomain ? series : plotted).map((row,index) =>
      `<li data-series="${seriesIndex(row,index)}"${row.kind ? ` data-history-kind="${esc(row.kind)}"` : ""}>${row.quoteLegend ?
        `<span title="${esc(row.label)}">${esc(row.label)}</span><b>${esc(row.quoteLegend.value)}</b><small>${esc(row.quoteLegend.asOf)}</small>` :
        esc(row.legend ?? row.label)}</li>`).join("")}</ul>`;
  const range = rangeLabel ? sampleRange(series[0].points,rangeLabel,unit) : "";
  if (!plotted.length) {
    if (timeDomain) return `<figure class="market-history-chart" aria-label="${esc(title)}">${head}<div class="market-window-empty">${esc(emptyMessage ?? "等待首笔报价")}</div>${range}</figure>`;
    return `<figure class="market-history-chart"><figcaption>${esc(title)}</figcaption>${empty("暂无历史样本")}</figure>`;
  }

  const times = plotted.flatMap(row => row.points.map(p => p.at));
  const values = plotted.flatMap(row => row.points.filter(p => knownNumber(p.value)).map(p => Number(p.value)));
  const first = timeDomain?.from ?? Math.min(...times), last = timeDomain?.to ?? Math.max(...times);
  const width = timeDomain ? Math.max(285,Math.min(1440,Math.round(timeDomain.width) || 430)) : 430;
  const right = width-14, center = (70+right)/2;
  const heldPrices = timeDomain && plotted.every(row => row.kind === "last-price");
  const clipId = heldPrices ? "strategy-price-window-"+plotted.map(seriesIndex).join("-") : timeDomain?.holdClipId;
  const floor = Math.min(...values, ...(zero ? [0] : []));
  const ceiling = Math.max(...values, ...(zero ? [0] : []));
  const margin = (ceiling - floor) * .12 || Math.max(Math.abs(ceiling) * .005, .000001);
  const low = floor - margin, high = ceiling + margin;
  const tickDigits = Math.max(0,Math.min(20,1-Math.floor(Math.log10((high-low)/2))));
  const x = at => first === last ? center : 70 + (at - first) * (right-70) / (last - first);
  const y = value => 114 - (value - low) * 100 / (high - low);
  const ticks = [high, (high + low) / 2, low];

  const traces = plotted.map((row, index) => {
    const {label,points,kind} = row;
    let previous = null;
    const coordinates = [], marks = [];
    for (const point of points) {
      if (!knownNumber(point.value)) {
        previous = null;
        continue;
      }
      const gap = previous && (timeDomain?.maxGapMs ? point.at - previous.at > timeDomain.maxGapMs :
        kind !== "threshold" && step && Math.floor(point.at / step) > Math.floor(previous.at / step) + 1);
      const changedPeriod = previous && point.period !== previous.period;
      const atX = x(clipId ? Math.max(first,point.at) : point.at), atY = y(Number(point.value));
      const connected = previous && !gap && !changedPeriod && !point.breakBefore;
      if (kind === "threshold" && first === last) coordinates.push(`M70 ${atY.toFixed(2)} H${right}`);
      else if (kind !== "hit") coordinates.push(connected && (kind === "threshold" || clipId)
        ? `H${atX.toFixed(2)} V${atY.toFixed(2)}` : `${connected ? "L" : "M"}${atX.toFixed(2)} ${atY.toFixed(2)}`);
      // A round-capped zero-length line keeps an isolated real observation visible.
      if (timeDomain && !connected && kind !== "hit") coordinates.push("h0");
      const hint = [label,time(point.at) + " 北京时间",String(point.value) + " " + unit,point.note].filter(Boolean).join(" · ");
      if (timeDomain || kind !== "threshold" || !connected) {
        const inspect = interactive && kind !== "threshold" ? ` data-history-point="${esc(hint)}" data-history-at="${point.at}"` : "";
        marks.push(`<circle cx="${atX.toFixed(2)}" cy="${atY.toFixed(2)}" r="${kind === "hit" ? 4.3 : 2.3}"${inspect}><title>${esc(hint)}</title></circle>`);
      }
      previous = point;
    }
    const path = coordinates.join(" ");
    const glow = heldPrices && path ? `<path class="market-trace-glow" d="${path}" aria-hidden="true"/>` : "";
    let tail = "", tip = "";
    if (clipId && previous) {
      const atY = y(Number(previous.value)).toFixed(2);
      // The clip reveals the held price as the plot scrolls, for up to one full window.
      const coords = `${heldPrices ? "data-price-tail" : "data-net-tail"} x1="${x(Math.max(first,previous.at)).toFixed(2)}" x2="${right+(right-70)}" y1="${atY}" y2="${atY}"`;
      tail = (heldPrices ? `<line class="market-price-hold market-trace-glow" ${coords}/>` : "")+`<line class="market-price-hold" ${coords}/>`;
      if (heldPrices) tip = `<circle data-price-tip cx="${right}" cy="${atY}" r="2"><title>${esc(label+" · 沿用 "+time(previous.at)+" 的价格 "+previous.value+" "+unit)}</title></circle>`;
    }
    const ink = glow+(path ? `<path d="${path}"/>` : "")+tail+marks.join("");
    const trace = timeDomain ? `<g data-window-trace>${ink}</g>` : ink;
    return `<g data-series="${seriesIndex(row,index)}"${kind ? ` data-history-kind="${esc(kind)}"` : ""}>
      ${clipId ? `<g clip-path="url(#${esc(clipId)})">${trace}</g>${tip}` : trace}</g>`;
  });

  return `<figure class="market-history-chart" aria-label="${esc(title)}">
    ${head}
    <svg viewBox="0 0 ${width} 140" role="img" aria-label="${esc(title + "折线图，横轴为北京时间")}"${timeDomain ? ` data-window-from="${first}" data-window-to="${last}"` : ""}
      ${interactive ? 'tabindex="0" data-history-interactive aria-describedby="watch-history-reading"' : ""}>
      ${ticks.map(value => `<line class="market-history-grid" x1="70" x2="${right}" y1="${y(value)}" y2="${y(value)}"/>
        <text x="63" y="${y(value) + 3}" text-anchor="end">${timeDomain ? String(Number(value.toFixed(tickDigits))) : interactive ? axisLabel(value) : fmt(value,"",6)}</text>`).join("")}
      ${zero ? `<line class="market-history-zero" x1="70" x2="${right}" y1="${y(0)}" y2="${y(0)}"/>` : ""}
      ${clipId ? `<defs><clipPath id="${esc(clipId)}"><rect x="70" y="0" width="${right-70}" height="121"/></clipPath></defs>` : ""}${traces.join("")}
      <text${timeDomain ? ' data-window-label="from"' : ""} x="${first === last ? center : 70}" y="133" text-anchor="${first === last ? "middle" : "start"}">${esc(timeDomain ? time(first).slice(-8) : time(first).replace(/:\d{2}$/,""))}</text>
      ${timeDomain && width >= 420 ? `<text data-window-label="middle" x="${center}" y="133" text-anchor="middle">${esc(time((first+last)/2).slice(-8))}</text>` : ""}
      ${first !== last ? `<text${timeDomain ? ' data-window-label="to"' : ""} x="${right}" y="133" text-anchor="end">${esc(timeDomain ? "现在 "+time(last).slice(-8) : time(last).replace(/:\d{2}$/,""))}</text>` : ""}
    </svg>${range}${interactive ? '<p class="market-muted" id="watch-history-reading" data-history-reading aria-live="polite">点击图中位置或用左右方向键查看采样。</p>' : ""}</figure>`;
}

export function moveHistoryWindow(svg,renderedAt,from,to,smooth) {
  const left = svg.querySelector('[data-window-label="from"]'), right = svg.querySelector('[data-window-label="to"]');
  const span = Number(right.getAttribute("x"))-Number(left.getAttribute("x"));
  const duration = to-from, elapsed = Math.max(0,to-renderedAt);
  for (const trace of svg.querySelectorAll("[data-window-trace]")) {
    const animation = trace.getAnimations()[0];
    if (smooth) {
      const scroll = animation ?? trace.animate([{transform:"translateX(0px)"},{transform:`translateX(-${span}px)`}],
        {duration,easing:"linear",fill:"both"});
      if (!animation || Math.abs(scroll.currentTime-elapsed)>100) scroll.currentTime = elapsed;
    } else {
      animation?.cancel();
      trace.style.transform = `translateX(${-span*elapsed/duration}px)`;
    }
  }
  left.textContent = time(from).slice(-8);
  right.textContent = "现在 "+time(to).slice(-8);
  const middle = svg.querySelector('[data-window-label="middle"]');
  if (middle) middle.textContent = time((from+to)/2).slice(-8);
  svg.dataset.windowFrom = String(from);
  svg.dataset.windowTo = String(to);
}
