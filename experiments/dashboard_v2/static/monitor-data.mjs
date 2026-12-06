import { pendingIncidents } from "./model.mjs";

const DAY = 86_400_000;
export const MONITOR_TIMEZONE = "Asia/Shanghai";
export const periods = Object.freeze({ "24H": 1, "7D": 7, "30D": 30 });
const demoPnl = Object.freeze({ realized: 31020, unrealized: 2640, fees: 814, equity: 2486000 });
const demoStrategies = Object.freeze({ inventory: 18675, directional: 9832, paired: 4339 });
export const demoFrames = Object.freeze({
  start: 900, up: 1450, down: 700, loss: -425,
});
const demoReferenceEquity = 24816;
export const demoEquityBounds = Object.values(demoFrames).map(net => demoReferenceEquity + net / 100);
const lastWeek = [24070.5, 24123, 24167, 24140, 24218, 24295, 24256, 24333, 24301, 24435,
  24512, 24631, 24653, 24630, 24783, 24832, 24816, 24860];
const priorWeeks = [23460, 23534, 23412, 23651, 23729, 23680, 23841, 23926, 23852, 24070.5];

export function dailyPnlDayLabel(timezone) {
  if (timezone === "UTC+08:00") return "北京时间 00:00 起";
  if (timezone === "UTC") return "UTC 日界";
  return "统计日界待核对";
}

export function numberOrNull(value) {
  if (typeof value !== "number" && (typeof value !== "string" || !/^-?\d+(?:\.\d+)?$/.test(value))) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function sampleSegment(anchors, start, end, interval) {
  const steps = Math.round((end - start) / interval);
  return Array.from({ length: steps + 1 }, (_, i) => {
    const at = start + i * interval;
    const position = i * (anchors.length - 1) / steps;
    const lower = Math.floor(position);
    const fraction = position - lower;
    const noise = Math.sin(Math.PI * fraction) * Math.sin(i * 1.37) * 21;
    const value = anchors[lower] + fraction * ((anchors[lower + 1] ?? anchors[lower]) - anchors[lower]) + noise;
    return { at, value: Math.round(value * 100) / 100 };
  });
}

export function demoEquity(asOf) {
  const end = Date.parse(asOf);
  if (!Number.isFinite(end)) return [];
  const week = end - DAY * 7;
  return [
    ...sampleSegment(priorWeeks, end - DAY * 30, week, DAY / 4).slice(0, -1),
    ...sampleSegment(lastWeek, week, end, DAY / 12),
  ];
}

export function equityWindow(points, period) {
  const last = points.at(-1);
  if (!last || !Object.hasOwn(periods, period)) return [];
  return points.filter(point => point.at >= last.at - periods[period] * DAY);
}

export function equityStats(points) {
  if (points.length < 2 || points[0].value <= 0) return { change: null, drawdown: null, drawdowns: [] };
  let peak = points[0].value;
  const drawdowns = points.map(({ at, value }) => {
    peak = Math.max(peak, value);
    return { at, value: (value - peak) / peak * 100 };
  });
  return { change: (points.at(-1).value / points[0].value - 1) * 100,
    drawdown: drawdowns.reduce((worst, { value }) => Math.max(worst, -value), 0), drawdowns };
}

export function realizedWindow(snapshot, period) {
  const end = Date.parse(snapshot.asOf);
  const total = numberOrNull(snapshot.summary.realizedNetUsdt);
  if (!Number.isFinite(end) || total === null || !Object.hasOwn(periods, period)) return [];
  const orders = snapshot.orders.filter(row => row.dataset === "production");
  if (snapshot.production.nativeOrders !== orders.length) return [];
  const groups = new Map(snapshot.groups.filter(row => row.dataset === "production").map(row => [row.id, row]));
  if (orders.some(row => !groups.has(row.groupId))) return [];

  const settlements = [...groups.values()].filter(row => row.status !== "RECOVERY_REQUIRED")
    .map(row => ({ at: Date.parse(row.at), value: numberOrNull(row.realizedPnlUsdt) }))
    .sort((a, b) => a.at - b.at);
  if (settlements.some(row => !Number.isFinite(row.at) || row.at > end || row.value === null)) return [];
  const settledTotal = settlements.reduce((sum, row) => sum + row.value, 0);
  if (Math.abs(settledTotal - total) > 1e-8) return [];

  const start = end - periods[period] * DAY;
  const points = [{ at: start, value: 0 }];
  for (const row of settlements) {
    const last = points.at(-1);
    const value = last.value + row.value;
    if (row.at <= last.at) last.value = value;
    else if (row.value !== 0) points.push({ at: row.at, value });
  }
  if (points.at(-1).at < end) points.push({ at: end, value: total });
  else points.at(-1).value = total;
  return points;
}

export function realizedDisplay(snapshot, period, previous) {
  const revision = snapshot?.production?.revision;
  const sameSource = !revision || revision === previous?.revision;
  const prior = sameSource && previous?.period === period ? previous : null;
  const points = snapshot ? realizedWindow(snapshot, period) : [];
  if (!points.length && prior?.points.length) return { ...prior, delayed: true };
  const end = points.at(-1)?.at;
  // The trailing time moves on each poll. Redraw on a new minute or settlement.
  const key = JSON.stringify([period, revision, Math.floor(end / 60000),
    points[0]?.value, points.slice(1, -1), points.at(-1)?.value]);
  return { period, revision, key, points: prior?.key === key ? prior.points : points,
    verifiedAt: points.length ? snapshot.asOf : null, delayed: false };
}

export function monitorData(snapshot, frame) {
  // The performance sample exists only in the explicitly normal demo. Replay
  // has no daily P&L or equity series. Its cumulative P&L cannot fill that gap.
  const demo = snapshot.mode === "FIXTURE" && snapshot.scenario === "normal";
  const production = snapshot.mode === "PRODUCTION";
  const motion = demo && Object.hasOwn(demoFrames, frame);
  const net = motion ? demoFrames[frame] : demoPnl.realized + demoPnl.unrealized - demoPnl.fees;
  const parts = motion ? { inventory: 400, directional: net - 350, paired: -50 } : demoStrategies;
  const byStrategy = snapshot.strategies.map(strategy => {
    const observed = production ? numberOrNull(strategy.metrics?.dailyNetUsdt) : null;
    return { id: strategy.id, name: strategy.name, status: strategy.runStatus,
      pnlCents: demo ? parts[strategy.id] ?? null : observed === null ? null : observed * 100 };
  });
  const totalMovement = byStrategy.reduce((sum, row) => sum + Math.abs(row.pnlCents ?? 0), 0);
  const strategies = byStrategy.map(row => ({
    ...row, pnl: row.pnlCents === null ? null : row.pnlCents / 100,
    share: row.pnlCents === null || !totalMovement ? null : row.pnlCents / totalMovement * 100,
  })).sort((a, b) => Math.abs(b.pnlCents ?? 0) - Math.abs(a.pnlCents ?? 0));
  const realized = motion ? 200 : demoPnl.realized;
  const fees = motion ? 50 : demoPnl.fees;
  const equity = demo ? demoEquity(snapshot.asOf) : production ? snapshot.production.equity ?? [] : [];
  if (motion && equity.length) {
    // Keep the demo history fixed, with a tighter range for small valuation changes.
    for (const point of equity) {
      point.value = Math.round((demoReferenceEquity + (point.value - demoReferenceEquity) * .035) * 100) / 100;
    }
    equity.at(-1).value = demoReferenceEquity + net / 100;
  }
  const daily = demo ? {
    net: net / 100, realized: realized / 100, unrealized: (net - realized + fees) / 100,
    fees: -fees / 100, equity: equity.at(-1)?.value ?? null,
  } : production ? { net: snapshot.production.dailyNet, realized: snapshot.production.dailyNet,
    unrealized: null, fees: null,
    equity: Date.parse(snapshot.asOf) - equity.at(-1)?.at <= 2 * 3600000 ? equity.at(-1).value : null,
    source: `OpenAI 已实现净盈亏 · ${dailyPnlDayLabel(snapshot.production.dailyPnlTimezone)}` } : null;
  return {
    daily, strategies, equity,
    exposure: numberOrNull(snapshot.summary.exposureUsdt),
    running: numberOrNull(snapshot.summary.running), count: strategies.length,
    critical: pendingIncidents(snapshot).filter(row => row.severity === "CRITICAL"),
  };
}
