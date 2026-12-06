import {knownNumber} from "./trade-display.mjs";

const labels = {
  CURRENT:"运行中",
  UNKNOWN:"部分观测待核对",
  STALE:"采样已过期",
  AWAITING_SAMPLE:"等待首个监控样本",
  AWAITING_VERSION:"等待新规则采样",
  SCHEDULED:"尚未生效",
  ENDED:"已结束",
  PAUSED:"已暂停",
  ARCHIVED:"已归档",
};

const isCurrent = status => status === "CURRENT" || status === "UNKNOWN";

export function monitorObservation(row, now = Date.now()) {
  const {spec, current, observation} = row;
  const at = Math.max(now,observation?.checked_at ?? 0);
  const active = spec.state === "ACTIVE";
  const expires = observation?.sample_expires_at;
  let status = observation?.status ?? "AWAITING_SAMPLE";
  if (!active) status = spec.state;
  else if (spec.active_to != null && at >= spec.active_to) status = "ENDED";
  else if (spec.active_from != null && at < spec.active_from) status = "SCHEDULED";
  else if (status === "SCHEDULED") status = current ? "AWAITING_VERSION" : "AWAITING_SAMPLE";
  else if (isCurrent(status) && expires <= at) status = "STALE";

  const sampled = isCurrent(status) && current?.data;
  const priorTime = observation?.last_valid_at ?? current?.valid_at;
  const lastValidAt = Number.isSafeInteger(priorTime) && priorTime > 0 && priorTime <= at ? priorTime : null;
  const lastSample = current?.sample_at === lastValidAt && current?.data?.valid === true ? current.data : null;
  const deadlines = active ? [spec.active_from,spec.active_to,isCurrent(status) ? expires : null] : [];
  const future = deadlines.filter(value => Number.isSafeInteger(value) && value > at);
  return {
    status,label:labels[status] ?? "观测待核对",sample:sampled || null,
    sampleAt:sampled ? current.sample_at : null,lastValidAt,lastSample,
    nextChange:future.length ? Math.min(...future) : null,
  };
}

export function monitorConditionReading(sample, rule, index) {
  const fact = sample?.conditions?.[index];
  if (fact?.metric === rule.metric && fact.op === rule.op && fact.threshold === rule.threshold && knownNumber(fact.value)) {
    return fact;
  }
  return null;
}

export function monitorHistoryStart(row, index) {
  const scope = spec => {
    const metric = spec?.conditions?.[index]?.metric;
    return [spec?.long,spec?.short,metric,metric?.includes("FUNDING") ? null : spec?.basis,
      metric === "FUNDING_WINDOW_BP" ? spec?.funding_hours : null];
  };
  const expected = JSON.stringify(scope(row.spec));
  let start = row.updated_at ?? 0;
  for (const audit of row.audit ?? []) {
    if (JSON.stringify(scope(audit.after_data?.spec)) !== expected) break;
    start = audit.at;
    if (JSON.stringify(scope(audit.before_data?.spec)) !== expected) break;
  }
  return start;
}
