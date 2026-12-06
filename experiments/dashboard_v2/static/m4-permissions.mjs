import {esc, link, time} from './ui.mjs';

export const capitalLimit = value => value === '' ? '不设总上限' : value == null ? '待核对' : `${value} USDT`;
export const venueLimit = value => value === '' ? '不限' : value == null ? '待核对' : `${value} USDT`;

export const M4_STATUS_MAX_AGE_MS = 6000;
export const M4_HEARTBEAT_MAX_AGE_MS = 15000;
export function ownerEvidenceCurrent(data, now, window = M4_HEARTBEAT_MAX_AGE_MS) {
  const at = data?.lastSampleAtMs;
  return Boolean(data && !['STOPPED','STARTING'].includes(data.state) && Number.isSafeInteger(at)
    && at > 0 && at <= now && now - at <= window);
}

const venueTitles = {bitget:'Bitget', gate:'Gate'};
export function readOnlyVenue(runtime, now) {
  const checks = runtime.keyScopeChecks;
  if (checks?.source !== "M4_SIGNED_READ") return null;
  const row = Object.entries(checks.venues ?? {}).find(([,check]) => check?.state === "READ_ONLY"
    && Number.isSafeInteger(check.checkedAtMs) && now >= check.checkedAtMs && now-check.checkedAtMs <= 30000);
  return row ? venueTitles[row[0]] || "交易所" : null;
}
const authorized = {ACTIVE:'已授权', REVIEW:'待本人确认', UNKNOWN:'待核验'};
const channel = {REPORTED_OPEN:'后台报告已开启', DISABLED:'已关闭', UNKNOWN:'待核验'};
const preference = {RUN:'持续运行', PAUSED:'已暂停', UNKNOWN:'待核验'};
const lastPreference = {RUN:'上次偏好为持续运行', PAUSED:'上次偏好为暂停'};
const configuration = {SAVED:'已保存到当前策略的绑定账户', NOT_SAVED:'待本人配置', SCOPE_UNVERIFIED:'账户或范围待重新确认', UNKNOWN:'当前版本未报告可核验配置'};

export function ownerConfigBound(operator) {
  const saved = operator?.strategySettings;
  return operator?.strategySettingsValid === true && /^[a-f0-9]{32}$/.test(saved?.version ?? '') &&
    /^[a-f0-9]{64}$/.test(saved?.scope ?? '') && saved.scope === operator.strategyScope;
}

export function ownerStrategyDisplay(runtime, execution, now) {
  if (!runtime) return {summary:'正在等待执行服务回报。',rows:[]};
  const op = runtime.operator, cfg = op?.strategySettings;
  const saved = ownerConfigBound(op);
  const active = ownerEvidenceCurrent(runtime,now,M4_STATUS_MAX_AGE_MS);
  const summary = [`本人运行授权${active ? authorized[runtime.authorization?.state] ?? authorized.UNKNOWN : authorized.UNKNOWN}`,
    active ? preference[op?.preference] ?? preference.UNKNOWN : '运行偏好待核验', execution.label].join(' · ');
  const rows = [[ownerEvidenceCurrent(runtime,now) ? '策略配置' : '上次 策略配置',saved ? '配置版本 ' + cfg.version.slice(0,8) : cfg ? configuration.SCOPE_UNVERIFIED :
    Object.hasOwn(op ?? {},'strategySettings') ? configuration.NOT_SAVED : configuration.UNKNOWN]];
  if (saved && cfg.settings) rows.push(['本策略总资金 / 入场每腿上限',`${capitalLimit(cfg.settings.totalCapitalUsdt)} / ${cfg.settings.maxLegUsdt} USDT`]);
  return {summary,rows};
}

export function strategyEvidenceSummary(data) {
  if (!data) return '';
  const last = data.lastRunPreference;
  const state = data.runPreference === 'UNKNOWN' && lastPreference[last?.value]
    ? lastPreference[last.value] : preference[data.runPreference] ?? preference.UNKNOWN;
  return `运行授权${authorized[data.ownerAuthorization] ?? authorized.UNKNOWN} · ${state} · 新组下单通道${channel[data.openingChannel] ?? channel.UNKNOWN}`;
}

export function strategyEvidenceDetails(data, {ownerPage = false} = {}) {
  if (!data) return '';
  const cfg = data.configuration ?? {};
  const fact = (label,value) => `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`;
  const rows = [fact(data.current ? '策略配置' : '上次策略配置', configuration[cfg.state] ?? configuration.UNKNOWN)];
  const last = data.lastRunPreference;
  if (lastPreference[last?.value]) rows.push(fact('上次运行偏好',`${preference[last.value]} · ${time(last.observedAtMs)}（北京时间）`));
  if (cfg.state === 'SAVED') {
    rows.push(fact('配置版本',cfg.version),fact('买入方向',cfg.buyOn.map(v=>venueTitles[v]).join('、')),
      fact('策略额度',`${capitalLimit(cfg.totalCapitalUsdt)}，入场每腿最多 ${cfg.maxLegUsdt} USDT`),
      fact('交易所额度',`Bitget ${venueLimit(cfg.quoteByVenue.bitget)} · Gate ${venueLimit(cfg.quoteByVenue.gate)}`));
  }
  for (const [v,title] of Object.entries(venueTitles)) {
    const row = data.venues[v];
    rows.push(fact(`${title} · ${row.symbol} 现货`,row.balanceRead === 'VERIFIED' ? '余额读取已核对' : '余额读取待核对'));
  }
  const settingsLink = data.ownerSettings === '#strategy/m4-openai-spot/rules' ? link('查看策略配置与启停',data.ownerSettings,'text-link') : '';
  return `<details class="local-more-tasks" data-m4-strategy-evidence${ownerPage ? ' open' : ''}><summary>策略配置与运行状态</summary>
    <dl class="local-source-status">${rows.join('')}</dl>
    ${ownerPage ? '' : settingsLink}</details>`;
}
