import { esc, fmt, urlId } from './ui.mjs';

const strokes = {
  directional: '<path d="M3 15l4-5 4 2 6-7m-5 0h5v5"/>',
  paired: '<path d="M3 6h13l-3-3m4 11H4l3 3"/>',
  inventory: '<path d="M3 5l7-3 7 3v10l-7 3-7-3zM3 5l7 3 7-3M10 8v10"/>',
  wallet: '<path d="M16 6V4H4a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h12v-3m1-5h-5v5h5z"/><path d="M14 10.5h.01"/>',
  activity: '<path d="M2 10h4l2-5 4 10 2-5h4"/>',
  orders: '<rect x="4" y="3" width="12" height="14" rx="2"/><path d="M7 7h6m-6 3h6m-6 3h3"/>',
  shield: '<path d="M10 2l6 3v4c0 4-2 6-6 9-4-3-6-5-6-9V5z"/><path d="m7 10 2 2 4-4"/>',
  bell: '<path d="M5 8a5 5 0 1 1 10 0c0 3 1 4 2 5H3c1-1 2-2 2-5Zm3 8a2 2 0 0 0 4 0"/>',
  alert: '<path d="m10 2 8 14H2zM10 7v4m0 2.5h.01"/>',
  check: '<circle cx="10" cy="10" r="7"/><path d="m7 10 2 2 4-4"/>',
  lock: '<rect x="4.5" y="8.5" width="11" height="8.5" rx="2"/><path d="M7 8.5V6a3 3 0 0 1 6 0v2.5m-3 3.5v2"/>',
  refresh: '<path d="M16 7a6 6 0 0 0-10-2L3.5 7.5m0-4v4h4m-3.5 5.5a6 6 0 0 0 10 2l2.5-2.5m0 4v-4h-4"/>',
  pin: '<path d="m6 4 8 0-1 3v3l2 2H5l2-2V7zm4 8v5"/>',
  more: '<circle cx="4" cy="10" r="1"/><circle cx="10" cy="10" r="1"/><circle cx="16" cy="10" r="1"/>',
  chart: '<path d="M3 4v12h14M7 12V9m4 3V6m4 6V3"/>',
  filters: '<path d="M3 5h14M5 10h10m-7 5h4"/><circle cx="7" cy="5" r="1.4"/><circle cx="13" cy="10" r="1.4"/>',
  search: '<circle cx="8.5" cy="8.5" r="4.5"/><path d="m12 12 4 4"/>',
  up: '<path d="M5 13l9-9M7 4h7v7"/>',
  down: '<path d="m5 7 9 9m-7 0h7V9"/>',
  chevron: '<path d="m8 5 5 5-5 5"/>',
};

export function icon(name) {
  return `<svg class="viz-icon" width="20" height="20" viewBox="0 0 20 20" aria-hidden="true" focusable="false">${strokes[name] ?? strokes.activity}</svg>`;
}

export function reading(value) {
  if (typeof value !== 'number' && (typeof value !== 'string' || !/^-?(?:\d+(?:\.\d+)?|\.\d+)$/.test(value))) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function moneyTone(value) {
  const number = reading(value);
  return number > 0 ? 'gain' : number < 0 ? 'loss' : 'flat';
}

export function signedValue(value, unit = 'USDT', maxDigits = 8) {
  const number = reading(value);
  const tone = moneyTone(value);
  if (number === null) return '<span class="viz-missing" title="数据待核对">—<span class="viz-sr">待核对</span></span>';
  const mark = tone === 'flat' ? '' : icon(tone === 'gain' ? 'up' : 'down');
  return `<span class="viz-signed viz-${tone}">${mark}<span>${number > 0 ? '+' : ''}${fmt(value, unit, maxDigits)}</span></span>`;
}

export function fillRail(value, limit, label, tone = 'gain') {
  const amount = reading(value), maximum = reading(limit);
  if (amount === null || maximum === null || amount < 0 || maximum <= 0) return '';
  return `<progress class="viz-rail viz-${tone}" aria-label="${esc(label)}" value="${Math.min(amount, maximum)}" max="${maximum}"></progress>`;
}

export function balanceBars(rows, unit, title, { zeroCentered = false } = {}) {
  const known = rows.map(row => ({ ...row, number: reading(row.value) }));
  const available = known.filter(row => row.number !== null);
  if (!available.length) return '';
  const scale = Math.max(1e-30, ...available.map(row => Math.abs(row.number)));
  const showNegative = zeroCentered || available.some(row => row.number < 0);
  const center = showNegative ? 50 : 0;
  const span = showNegative ? 50 : 100;
  return `<figure class="viz-bars" aria-label="${esc(title)}">${known.map(row => {
    if (row.number === null) {
      return `<div class="viz-bar-row"><span>${esc(row.label)}</span><span class="viz-missing">—</span></div>`;
    }
    const size = Math.abs(row.number) / scale * span;
    const from = row.number < 0 ? center - size : center;
    const tone = row.number < 0 ? 'loss' : row.tone ?? 'gain';
    const name = esc(row.label);
    return `<div class="viz-bar-row"><span title="${name}">${row.instanceId ? `<a href="#strategy/${urlId(row.instanceId)}">${name}</a>` : name}</span>
      <svg class="viz-track" viewBox="0 0 100 6" preserveAspectRatio="none" aria-hidden="true">
        <rect class="viz-track-bg" width="100" height="6" rx="1"/>
        <rect class="viz-fill viz-${tone}" x="${from}" width="${size}" height="6" rx="1"/>
        ${showNegative ? '<path class="viz-axis" d="M50 0v6"/>' : ''}
      </svg><strong>${row.signed ? signedValue(row.value, unit) : fmt(row.value, unit)}</strong></div>`;
  }).join('')}</figure>`;
}
