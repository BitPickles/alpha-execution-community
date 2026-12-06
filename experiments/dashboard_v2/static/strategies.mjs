import { badge, esc, severityRank, time } from './ui.mjs';
import { strategyRules } from './strategy-rules.mjs';
import { fillTimeline } from './fill-timeline.mjs';
import { dailyPnlDayLabel } from './monitor-data.mjs';
import { balanceBars, fillRail, icon, signedValue } from './visuals.mjs';

const KINDS = {
  directional: '主动型 · 目标仓位',
  paired: '双腿型 · 中性与相对价值',
  inventory: '持续运营 · 库存价差',
  custom: '标准策略 · 扩展监控',
};
const RUN = {
  UNVALIDATED: '待校验', VALIDATING: '启动核验中', DISABLED: '未启用', RUNNING: '运行中',
  PAUSED: '已暂停', STOPPED: '已停止', ARCHIVED: '已归档',
  NOT_DEPLOYED: '无运行实例', UNKNOWN: '运行未核实',
};
const RISK = {
  CLEAR: '无敞口', EXPOSED: '仍有敞口', MATCHED: '已配平', UNPAIRED: '未配平',
  ORDER_UNKNOWN: '订单状态未知', INVENTORY_SHORT: '库存不足', OVER_LIMIT: '超出限制',
  UNKNOWN: '风险待核对',
};
const DATA = {
  FRESH: '最新可信', STALE: '数据延迟', PARTIAL: '部分数据缺失',
  RECONCILING: '数据待核对', UNAVAILABLE: '数据不可用',
};
const TABS = {
  overview: '概览', rules: '规则与限制', positions: '资金与仓位', execution: '订单与成交', risk: '风险与事件',
};
const RISK_ORDER = {
  ORDER_UNKNOWN: 0, OVER_LIMIT: 0, UNPAIRED: 1, INVENTORY_SHORT: 2,
  UNKNOWN: 3, EXPOSED: 4, MATCHED: 5, CLEAR: 6,
};
const RUN_ORDER = { RUNNING: 0, PAUSED: 1, STOPPED: 2, DISABLED: 3, ARCHIVED: 4, UNVALIDATED: 5 };
const PROTECTED_METRICS = new Set([
  'budget', 'budgetusdt', 'reserved', 'reservedusdt', 'available', 'availableusdt', 'exposure',
  'exposureusdt', 'orders', 'risk', 'riskstatus', 'runstatus', 'datastatus', 'audit', 'position',
  'account', 'balance', 'actualqty', 'targetqty', 'legs', 'fills', 'realizednetusdt', 'unrealizednetusdt',
  'actualfeesusdt', 'predictedfeesusdt', 'actualfundingusdt', 'predictedfundingusdt',
]);
const SAFE_METRIC_ID = /^[a-z][a-z0-9_]{0,39}$/;
const DECIMAL = /^-?(?:\d+(?:\.\d+)?|\.\d+)$/;
const PACKAGE_LIMIT = 65_536;
function timestamp(value) {
  const display = time(value);
  return display === '时间待核对' ? display : `${display} 北京时间`;
}

const part = value => encodeURIComponent(String(value));
const arr = value => Array.isArray(value) ? value : [];
const present = value => value !== undefined && value !== null && value !== '';
const label = (map, value, fallback) => map[value] ?? fallback;
const statusText = {
  WORKING: '进行中', OPEN: '未结', PARTIALLY_FILLED: '部分成交', FILLED: '已成交', COMPLETE: '已完成',
  COMPLETED: '已完成', CANCELED: '已撤销', CANCEL_PENDING: '撤单待核对', UNKNOWN: '待核对', TERMINAL: '已终结',
  OPENED: '已开始', MATCHED: '已配平', RECONCILING: '恢复对账中', PENDING: '待处理', CLOSED: '已关闭',
};

function number(value, unit = '') {
  const raw = String(value ?? '');
  return raw.length <= 48 && DECIMAL.test(raw) ? `${raw}${unit ? ` ${unit}` : ''}` : '待核对';
}

function latestMetric(strategy, value, unit = '') {
  return ['STALE', 'RECONCILING', 'UNAVAILABLE'].includes(strategy.dataStatus) ? '待核对' : number(value, unit);
}

function positionMetric(strategy, value, unit = '') {
  const observed = number(value, unit);
  return strategy.dataStatus === 'RECONCILING' && observed !== '待核对' ?
    `${observed}（最近确认）` : latestMetric(strategy, value, unit);
}

function tag(text, tone = 'neutral') {
  return `<span class="strategy-tag strategy-tag--${tone}">${esc(text)}</span>`;
}

function statusTags(item) {
  return `<span class="strategy-tags">${badge(item.runStatus, runLabel(item))}
    ${badge(item.riskStatus, label(RISK, item.riskStatus, '风险待核对'))}
    ${item.catalogueOnly ? badge('UNKNOWN', '仅规则资料') : badge(item.dataStatus, label(DATA, item.dataStatus, '数据待核对'))}</span>`;
}

function runLabel(item) {
  return item.runLabel ?? (item.runStatus === 'RUNNING' && item.readOnly ? '运行中 · 只读' : label(RUN, item.runStatus, '运行未核实'));
}

function ref(title, href, className = 'strategy-link', extra = '') {
  return `<a class="${className}" href="${esc(href)}" ${extra}>${esc(title)}</a>`;
}

function recordPairs(entries) {
  return `<dl class="strategy-facts">${entries.map(([key, value]) => `<div><dt>${esc(key)}</dt><dd>${esc(present(value) ? value : '待核对')}</dd></div>`).join('')}</dl>`;
}

function section(title, body, caption = '') {
  return `<section class="strategy-card"><div class="strategy-card__head"><h2>${esc(title)}</h2>
    ${caption ? `<p>${esc(caption)}</p>` : ''}</div>${body}</section>`;
}

function disclose(title, body, symbol) {
  return `<details class="visual-disclosure" data-runtime-detail="${esc(title)}"><summary>${icon(symbol)}${esc(title)}${icon('chevron')}</summary><div>${body}</div></details>`;
}

function blank(title, description) {
  return `<div class="strategy-empty"><strong>${esc(title)}</strong><p>${esc(description)}</p></div>`;
}

function heading(title, description, tools = '') {
  return `<header class="strategy-heading"><div><h1>${esc(title)}</h1><p>${esc(description)}</p></div>
    ${tools ? `<div class="strategy-actions">${tools}</div>` : ''}</header>`;
}

function sourceLine(item, snapshot) {
  const stamp = item.catalogueOnly ? item.asOf : item.asOf ?? snapshot.asOf;
  return stamp ? `<p class="strategy-source">更新于 ${esc(timestamp(stamp))}</p>` : '';
}

function routePart(route, index) {
  if (Array.isArray(route)) return route[index + 1] ?? '';
  if (Array.isArray(route?.parts)) return route.parts[index] ?? '';
  return index === 0 ? route?.id ?? '' : route?.tab ?? '';
}

function listState(ctx) {
  return ctx.state.strategyList ??= { search: '', run: 'all', kind: 'all', sort: 'risk', pinned: [] };
}

function profileFor(ctx, item) {
  if (item.catalogueOnly) return item;
  const def = definitions(ctx).find(row => row.id === item.definitionId && row.version === item.version);
  return arr(ctx.snapshot.strategyCatalogue).find(row => row.definitionId === item.definitionId &&
    row.version === item.version && row.packageDigest && row.packageDigest === def?.digest);
}

function items(ctx) {
  const researchOnly = ctx.workspaceEnabled && ctx.snapshot.mode === 'FIXTURE';
  const running = researchOnly ? [] : arr(ctx.snapshot.strategies);
  const definitionsWithInstance = new Set(running.map(row => `${row.definitionId}@${row.version}`));
  const catalogue = arr(ctx.snapshot.strategyCatalogue);
  const registered = new Set(catalogue.map(row => `${row.definitionId}@${row.version}`));
  return [...running, ...catalogue.filter(row => !definitionsWithInstance.has(`${row.definitionId}@${row.version}`))
    .map(row => ({ ...row, id: `catalogue:${row.id}` })),
    ...(researchOnly ? [] : arr(ctx.snapshot.definitions)).filter(row => !registered.has(`${row.id}@${row.version}`) &&
      !definitionsWithInstance.has(`${row.id}@${row.version}`)).map(row => ({
        ...row, id: `definition:${row.id}@${row.version}`, definitionId: row.id, catalogueOnly: true,
        runStatus: 'NOT_DEPLOYED', riskStatus: 'UNKNOWN', dataStatus: 'UNAVAILABLE', environment: '登记定义 · 无运行实例',
      }))];
}

const environment = item => item.environment ?? '离线演示';
const strategyPath = item => `#strategy/${part(item.id)}/overview`;

function eventTimes(ctx) {
  return new Map(arr(ctx.snapshot.events).map(event => [event.id, event.at]));
}

function incidentRanks(ctx) {
  const ranks = new Map();
  for (const incident of arr(ctx.snapshot.incidents)) {
    if (incident.status !== 'OPEN' || incident.severity === 'INFO') continue;
    ranks.set(incident.instanceId, Math.min(ranks.get(incident.instanceId) ?? 9, severityRank[incident.severity] ?? 9));
  }
  return ranks;
}

function instancesByRisk(values, settings, activityTimes, incidentPriority) {
  const search = settings.search.trim().toLocaleLowerCase('zh-CN');
  return values.filter(item => (
    (settings.run === 'all' || item.runStatus === settings.run) &&
    (settings.kind === 'all' || item.kind === settings.kind) &&
    (!search || [item.name, item.id, item.definitionId, item.version, KINDS[item.kind]].some(
      value => String(value ?? '').toLocaleLowerCase('zh-CN').includes(search)))
  )).sort((a, b) => {
    const ranking = (RISK_ORDER[a.riskStatus] ?? 9) - (RISK_ORDER[b.riskStatus] ?? 9);
    const incident = (incidentPriority.get(a.id) ?? 9) - (incidentPriority.get(b.id) ?? 9);
    const pinned = Number(settings.pinned.includes(b.id)) - Number(settings.pinned.includes(a.id));
    const status = (RUN_ORDER[a.runStatus] ?? 9) - (RUN_ORDER[b.runStatus] ?? 9);
    const activity = String(activityTimes.get(b.lastEventId) ?? b.asOf ?? '').localeCompare(
      String(activityTimes.get(a.lastEventId) ?? a.asOf ?? ''));
    const name = String(a.name).localeCompare(String(b.name), 'zh-CN');
    if (settings.sort === 'name') return pinned || name;
    if (settings.sort === 'recent') return pinned || activity || name;
    return incident || Number(Boolean(a.catalogueOnly)) - Number(Boolean(b.catalogueOnly)) ||
      ranking || pinned || status || activity || name;
  });
}

export function keyMetric(item) {
  const metrics = item.metrics ?? {};
  if (item.kind === 'directional') return ['实际仓位', positionMetric(item, metrics.actualQty, metrics.unit)];
  if (item.kind === 'paired') return ['未配平数量', positionMetric(item, metrics.unpairedQty, metrics.unit)];
  if (item.kind === 'inventory') return ['资金占用', latestMetric(item, item.reservedUsdt, 'USDT')];
  return ['风险敞口', latestMetric(item, item.exposureUsdt, 'USDT')];
}

function rowStatus(item) {
  if (item.catalogueOnly) return '';
  if (item.riskStatus === 'OVER_LIMIT') return badge('CRITICAL', RISK.OVER_LIMIT);
  const routineExposure = item.riskStatus === 'EXPOSED' && item.runStatus === 'RUNNING' && !item.readOnly;
  if (!routineExposure && (RISK_ORDER[item.riskStatus] ?? 3) < RISK_ORDER.MATCHED) {
    return badge(item.riskStatus, label(RISK, item.riskStatus, '风险待核对'));
  }
  if (!item.runLabel && item.dataStatus !== 'FRESH') return badge(item.dataStatus, label(DATA, item.dataStatus, '数据待核对'));
  return badge(item.runStatus, runLabel(item));
}

function rows(values, settings, title) {
  const hasProfit = values.some(item => latestMetric(item, item.metrics?.dailyNetUsdt) !== '待核对');
  return `<ul class="strategy-results${hasProfit ? ' has-profit' : ''}" aria-label="${title}">${values.map(item => {
    const pnl = latestMetric(item, item.metrics?.dailyNetUsdt);
    const pinned = settings.pinned.includes(item.id);
    return `<li class="strategy-row" data-strategy-kind="${esc(item.kind)}" data-instance-id="${esc(item.id)}">
      <a class="strategy-row__open" href="${esc(strategyPath(item))}" data-strategy-link>
        <span class="strategy-row__name"><span class="viz-tile" title="${esc(KINDS[item.kind] ?? KINDS.custom)}">${icon(item.kind)}</span><strong>${esc(item.name)}</strong></span>
        ${hasProfit ? `<span class="strategy-row__pnl" title="今日净盈亏">${pnl === '待核对' ? '' : signedValue(pnl)}</span>` : ''}
        <span class="strategy-row__status">${rowStatus(item)}</span>
        <span class="strategy-row__chevron">${icon('chevron')}</span>
      </a>
      <span class="strategy-row__actions">${item.catalogueOnly ? '' : `<button type="button" class="strategy-pin" data-open-strategy="${esc(item.id)}"
        aria-label="${esc('快速查看 ' + item.name)}" title="快速查看">${icon('more')}</button>`}
      <button type="button" class="strategy-pin" data-pin-strategy="${esc(item.id)}" aria-pressed="${pinned}" aria-label="${esc(`${pinned ? '取消置顶' : '置顶'} ${item.name}`)}" title="${pinned ? '取消置顶' : '置顶'}">
        ${icon('pin')}
      </button></span>
    </li>`;
  }).join('')}</ul>`;
}

function instanceRows(values, settings, researchOnly) {
  if (!values.length) return blank('没有匹配的策略', '可清空搜索或更换运行状态与策略类型。');
  if (researchOnly) return rows(values, settings, '研究策略资料');
  const instances = values.filter(item => !item.catalogueOnly);
  const catalogue = values.filter(item => item.catalogueOnly);
  return `${instances.length ? `<h2 class="directory-group">运行实例 <small>${instances.length}</small></h2>
    ${rows(instances, settings, '运行实例')}` : '<p class="directory-group">无运行实例</p>'}
    ${catalogue.length ? `<details class="catalogue-directory"${settings.catalogueOpen || settings.search.trim() ? ' open' : ''}>
      <summary>${icon('orders')}<strong>策略资料</strong><small>${catalogue.length}</small>${icon('chevron')}</summary>
      ${rows(catalogue, settings, '策略资料')}</details>` : ''}`;
}

function filterOptions(values, current) {
  return Object.entries(values).map(([value, text]) => `<option value="${esc(value)}"${value === current ? ' selected' : ''}>${esc(text)}</option>`).join('');
}

function list(ctx) {
  const settings = listState(ctx);
  const activityTimes = eventTimes(ctx);
  const research = ctx.workspaceEnabled && (!ctx.nativeWorkspace || ctx.state.route?.id === 'research');
  const available = ctx.nativeWorkspace ? items(ctx).filter(item => research ? item.catalogueOnly : !item.catalogueOnly) : items(ctx);
  const values = instancesByRisk(available, settings, activityTimes, incidentRanks(ctx));
  const filtered = settings.run !== 'all' || settings.kind !== 'all' || settings.sort !== 'risk';
  return `<div class="strategy-directory"><header class="strategy-heading"><h1>${research ? '研究策略目录' : ctx.nativeWorkspace ? '实盘运行' : '我的策略'}</h1>
    ${ctx.workspaceWritable ? ref('新建实盘策略','#live-strategies/new','strategy-button strategy-button--primary') : ''}</header>
    <nav class="strategy-tabbar" aria-label="策略管理">${ctx.workspaceEnabled ? ref('我的策略','#strategies','strategy-tab') : ''}${ctx.nativeWorkspace ? ref('实盘运行','#strategies/runtime', research ? 'strategy-tab' : 'strategy-tab is-active') : ''}
    ${ctx.workspaceWritable ? ref('实盘策略','#live-strategies','strategy-tab') : ''}
    ${ctx.workspaceEnabled ? ref('模拟实例', '#strategies/instances', 'strategy-tab') : ''}
    ${ref(ctx.workspaceEnabled ? '研究策略目录' : '策略目录', ctx.workspaceEnabled ? '#strategies/research' : '#strategies', research || !ctx.workspaceEnabled ? 'strategy-tab is-active' : 'strategy-tab')}${ref('策略库', '#library', 'strategy-tab')}</nav>
    ${ctx.snapshot.strategyCatalogue === null ? blank('策略目录暂不可用', '仓库规则来源读取失败，以下保留可核对的运行实例和已登记定义。') : ''}
    <div class="strategy-filter" role="search" aria-label="筛选策略">
      <label class="strategy-search"><span class="viz-sr">搜索策略</span>${icon('search')}<input type="search" placeholder="搜索策略" data-testid="strategy-search" data-strategy-filter="search" value="${esc(settings.search)}"></label>
      <details class="strategy-filters-extra visual-disclosure"${filtered ? ' open' : ''}><summary>${icon('filters')}筛选${icon('chevron')}</summary>
        <div class="strategy-filter-fields">
          <label>运行状态<select data-testid="strategy-run-filter" data-strategy-filter="run">${filterOptions({ all: '全部状态', ...RUN }, settings.run)}</select></label>
          <label>策略类型<select data-testid="strategy-kind-filter" data-strategy-filter="kind">${filterOptions({ all: '全部类型', ...KINDS }, settings.kind)}</select></label>
          <label>排序<select data-testid="strategy-sort" data-strategy-filter="sort">${filterOptions({ risk: '风险优先', recent: '最近数据', name: '按名称' }, settings.sort)}</select></label>
        </div>
      </details>
    </div>
    <span class="viz-sr" data-testid="strategy-result-count" aria-live="polite">显示 ${values.length} / ${available.length} 条策略</span>
    <div data-testid="strategy-list" id="v2-strategy-results">${instanceRows(values, settings, research)}</div></div>`;
}

function findItem(ctx, id) {
  return items(ctx).find(item => item.id === id);
}

function unresolvedIncidents(ctx, item) {
  return arr(ctx.snapshot.incidents).filter(event => event.instanceId === item.id && event.status !== 'RESOLVED')
    .sort((first, second) => (severityRank[first.severity] ?? 9) - (severityRank[second.severity] ?? 9));
}

function incidentLinks(incidents) {
  return incidents.map(event => ref(event.title ?? '查看风险处理', `#incident/${part(event.id)}`)).join('');
}

export function renderDrawer(ctx, id) {
  const item = findItem(ctx, id);
  if (!item) return `<div class="strategy-drawer" data-testid="quick-drawer"><h2 id="strategy-drawer-title">策略快速查看</h2>
    <button type="button" class="strategy-button" data-close-drawer>关闭</button>${blank('策略不可用', '在当前快照内未找到此实例。')}</div>`;
  const latest = arr(ctx.snapshot.events).find(event => event.id === item.lastEventId);
  const [metric, value] = keyMetric(item);
  const incidents = unresolvedIncidents(ctx, item);
  const risks = incidentLinks(incidents);
  return `<article class="strategy-drawer" data-testid="quick-drawer">
    <header><div><p class="strategy-kicker">策略快速查看</p><h2 id="strategy-drawer-title">${esc(item.name)}</h2></div>
      <button type="button" class="strategy-button strategy-drawer__close" data-close-drawer aria-label="关闭策略快速查看">关闭</button>
    </header>
    <p>${esc(KINDS[item.kind] ?? KINDS.custom)} · v${esc(item.version ?? '待核对')}</p>
    ${statusTags(item)}
    ${recordPairs([[metric, value], ['风险敞口', positionMetric(item, item.exposureUsdt, 'USDT')],
      ['策略预算', number(item.budgetUsdt, 'USDT')], ['实际预留', number(item.reservedUsdt, 'USDT')],
      ['已实现净收益', number(item.realizedNetUsdt, 'USDT')],
      ['最近活动', latest?.summary ?? latest?.title ?? item.metrics?.signal ?? '暂无可核对事件']])}
    ${sourceLine(item, ctx.snapshot)}
    ${risks ? `<div class="strategy-inline-alert"><strong>相关风险</strong>
      ${incidents[0].nextStep ? `<p>${esc(incidents[0].nextStep)}</p>` : ''}<div>${risks}</div></div>` : ''}
    <footer>${ref('进入完整策略工作台', `#strategy/${part(item.id)}/overview`, 'strategy-button strategy-button--primary', 'data-full-strategy data-testid="open-full-strategy"')}
      ${item.executionSource === 'LOCAL_NATIVE' ? ref('查看 OpenAI 生产详情', '/openai') : ''}</footer>
  </article>`;
}

function metricGrid(entries) {
  return `<div class="strategy-metric-grid">${entries.map(([name, value, hint, { signed, rail } = {}]) => `<article class="strategy-metric">
    <span>${esc(name)}</span><strong>${signed ? signedValue(value) : esc(value)}</strong>
    ${rail ?? ''}${hint ? `<small>${esc(hint)}</small>` : ''}</article>`).join('')}</div>`;
}

function earnings(item) {
  const m = item.metrics ?? {};
  return disclose('收益与费用', recordPairs([
    ['已实现净收益', number(m.realizedNetUsdt ?? item.realizedNetUsdt, 'USDT')],
    ['未实现净收益', latestMetric(item, m.unrealizedNetUsdt, 'USDT')],
    ['价差 / 价格毛收益', number(m.grossPnlUsdt, 'USDT')],
    ['已确认手续费', number(m.actualFeesUsdt, 'USDT')],
    ...arr(m.fees).map(row => [`${row.name} 累计原币手续费`, row.value]),
    ['预测手续费', latestMetric(item, m.predictedFeesUsdt, 'USDT')],
    ['已确认资金费', number(m.actualFundingUsdt, 'USDT')],
    ['预测资金费', latestMetric(item, m.predictedFundingUsdt, 'USDT')],
  ]) + '<p class="strategy-disclosure-note">已确认和预测金额分别列示。</p>', 'chart');
}

function directional(item) {
  const m = item.metrics ?? {};
  const actual = latestMetric(item, m.actualQty);
  const chart = actual === '待核对' ? '' : balanceBars([
    { label: '实际仓位', value: actual },
    { label: '目标仓位', value: m.targetQty, tone: 'accent' },
  ], m.unit, '目标与实际仓位');
  return `${metricGrid([
    ...(chart ? [] : [['实际仓位', positionMetric(item, m.actualQty, m.unit)], ['目标仓位', number(m.targetQty, m.unit)]]),
    ['仓位偏离', latestMetric(item, m.deviationQty, m.unit), '目标减实际'],
  ])}
  ${chart ? section('实际与目标仓位', chart) : ''}
  ${section('最新策略信号', recordPairs([['信号', m.signal], ['信号时间', timestamp(m.signalAt)],
    ['允许的风险处置', '先核对实际仓位；受限减仓与反向开仓独立审批']]), '目标与实际分别来自策略提案与底座对账。')}`;
}

function paired(item) {
  const m = item.metrics ?? {};
  const coverage = latestMetric(item, m.exitCoveragePct);
  return `${metricGrid([
    ['腿 A 实际仓位', positionMetric(item, m.legAQty, m.unit), `已确认成交 ${number(m.legAFilledQty, m.unit)}`],
    ['腿 B 实际仓位', positionMetric(item, m.legBQty, m.unit), `已确认成交 ${number(m.legBFilledQty, m.unit)}`],
    ['未配平差额', positionMetric(item, m.unpairedQty, m.unit), `折算风险 ${positionMetric(item, m.unpairedUsdt, 'USDT')}`],
    ['实际价差', number(m.spreadBp, 'bp'), '按已确认成交或已标注的行情口径'],
    ['退出深度覆盖', latestMetric(item, m.exitCoveragePct, '%'), '', {
      rail: fillRail(coverage, 100, '退出深度覆盖比例', 'accent'),
    }],
  ])}
  ${disclose('双腿对账与阶段约束', recordPairs([
    ['最近完成对账', timestamp(m.reconciledAt)], ['当前数据状态', label(DATA, item.dataStatus, '待核对')],
    ['已确认资金费', number(m.actualFundingUsdt, 'USDT')], ['预测资金费', latestMetric(item, m.predictedFundingUsdt, 'USDT')],
  ]) + '<p class="strategy-disclosure-note">首腿部分成交后按实际成交量配平。未知撤单以恢复证据为准。</p>', 'shield')}`;
}

function inventory(item) {
  const m = item.metrics ?? {};
  const production = item.executionSource === 'LOCAL_NATIVE';
  return `<p class="strategy-inline-alert"><strong>两地库存独立，不可互转。</strong> ${production ? '取自本机实盘账户快照。' : '当前为模拟数据。'}</p>
  ${inventoryBalance(item)}
  ${metricGrid([
    ['可执行净价差', latestMetric(item, m.spreadBp, 'bp')],
    ['已完成轮次', number(m.rounds, '轮')],
    ['已实现净收益', number(m.realizedNetUsdt ?? item.realizedNetUsdt), '', { signed: true }],
  ])}
  ${production ? section('双向动态 BP', m.opportunities?.length ? m.opportunities.map(row =>
    `<div class="strategy-disclosure-note"><strong>${esc(row.buy)} 买入 / ${esc(row.sell)} 卖出</strong>
    ${recordPairs([
      ['预计净价差', row.netBp == null ? null : `${row.netBp} BP`],
      ['动态门槛', row.thresholdBp == null ? null : `${row.thresholdBp} BP`],
      ['拟配平数量', row.quantity],
      ['盈利门槛判断', row.passes === true ? '通过' : row.passes === false ? '未通过' : null],
      ['计算口径', row.fundingBasis === 'APPROVED_POOL' ? '获批资金池' : '已核对账户余额'],
    ])}</div>`).join('') : blank('暂不可用', '等待双方账户对账和有效盘口。'),
    '最近一次基于账户和盘口的估算。实际派单须通过签名前检查。') : ''}
  ${m.stopReason ? `<p class="strategy-stop-reason"><strong>停止原因</strong> ${esc(m.stopReason)}</p>` : ''}
  ${disclose('库存保护与恢复记录', recordPairs([
    ['库存下限', number(m.inventoryFloor, m.unit)],
    ['恢复记录', m.recoveryReason], ['库存处置', production ? '按原单恢复并核对两地账户' : '分别检查两地余额和限价；恢复需独立审批'],
  ]), 'shield')}`;
}

export function monitoringRows(snapshot, item) {
  const schema = arr(snapshot.monitoringSchemas).find(value => value.definitionId === item.definitionId && value.version === 1);
  const telemetry = item.metrics?.telemetry;
  if (!schema || !telemetry || typeof telemetry !== 'object' || Array.isArray(telemetry)) return [];
  const seen = new Set();
  return arr(schema.metrics).slice(0, 20).flatMap(metric => {
    if (!metric || typeof metric.id !== 'string' || !SAFE_METRIC_ID.test(metric.id) ||
      PROTECTED_METRICS.has(metric.id.replaceAll('_', '')) || seen.has(metric.id) ||
      typeof metric.label !== 'string' || !metric.label.trim() || metric.label.length > 60 ||
      typeof metric.source !== 'string' || !metric.source.trim() || metric.source.length > 80 ||
      typeof metric.unit !== 'string' || metric.unit.length > 20) return [];
    seen.add(metric.id);
    const raw = Object.hasOwn(telemetry, metric.id) ? telemetry[metric.id] : null;
    if ((metric.when === 'present' && !present(raw)) || (metric.when === 'running' && item.runStatus !== 'RUNNING')
      || (metric.when === 'position' && !(Math.abs(Number(item.exposureUsdt)) > 0))) return [];
    const missing = typeof metric.missing === 'string' && metric.missing.length <= 30 ? metric.missing : '待核对';
    const shown = !present(raw) || ['STALE', 'RECONCILING', 'UNAVAILABLE'].includes(item.dataStatus) ? missing :
      ['string', 'number', 'boolean'].includes(typeof raw) && String(raw).length <= 80 ?
        `${String(raw)}${metric.unit ? ` ${metric.unit}` : ''}` : missing;
    return [[metric.label, shown, metric.source]];
  });
}

function overviewTab(ctx, item) {
  const renderer = { directional, paired, inventory }[item.kind];
  const rows = monitoringRows(ctx.snapshot, item);
  const latest = arr(ctx.snapshot.events).find(event => event.id === item.lastEventId);
  const issue = unresolvedIncidents(ctx, item)[0];
  const metrics = item.metrics ?? {};
  const orderIds = new Set(arr(ctx.snapshot.orders).filter(row => row.instanceId === item.id).map(row => row.id));
  const observedFills = new Set(arr(ctx.snapshot.fills).filter(row => orderIds.has(row.orderId))
    .map(row => JSON.stringify([row.orderId, row.tradeId ?? row.id]))).size;
  const production = item.executionSource === 'LOCAL_NATIVE' ? ctx.snapshot.production : null;
  const performance = metricGrid([
    ['今日净盈亏', latestMetric(item, metrics.dailyNetUsdt), production ? dailyPnlDayLabel(production.dailyPnlTimezone) : '北京时间日界', { signed: true }],
    ['累计净盈亏', number(metrics.cumulativeNetUsdt), '完整净收益口径', { signed: true }],
    [production ? '策略权益估值最大回撤' : '最大回撤', number(metrics.drawdownPct, '%'),
      production ? '按两地库存买一价估值。库存价格变动会影响权益，即使双腿已配平。' : '策略归属权益的最大回落幅度'],
    ['可核对成交', production ? number(production.fillsCount, '笔') : observedFills ? `${observedFills} 笔` : '暂无记录',
      production ? '当前生产账本' : '当前快照范围'],
  ]);
  const version = disclose('版本与运行信息', recordPairs([
    ['策略版本', item.version],
    ['最近启动时间', timestamp(item.startedAt)], ['最近有效状态时间', timestamp(item.heartbeatAt ?? item.asOf)],
    ['登记状态', item.registration === 'ready_paper' ? '策略包声明可用于历史模拟' : item.implementation],
  ]), 'orders');
  return performance + section('当前运行说明', recordPairs([
    ['目前在做什么', item.runLabel ?? latest?.summary ?? latest?.title ?? item.metrics?.signal ?? label(RUN, item.runStatus, '待核对')],
    ...(item.runStatus === 'PAUSED' || item.runStatus === 'STOPPED' ?
      [['暂停或停止原因', item.pauseReason ?? item.metrics?.stopReason ?? issue?.reason ?? '未提供可核对的原因']] : []),
    ['最近执行时间', timestamp(latest?.at)],
  ])) + (!item.catalogueOnly && renderer ? renderer(item) : item.catalogueOnly ? '' : section('扩展策略监控', recordPairs([
    ['风险敞口', latestMetric(item, item.exposureUsdt, 'USDT')],
    ['运行状态', runLabel(item)],
  ]), '标准账户与订单事实仍由统一底座提供。')) +
  (rows.length ? section('策略监控指标', metricGrid(rows.map(([label, value]) => [label, value]))) : '') +
  version + earnings(item) + disclose('策略收益曲线', production
    ? ref('查看 OpenAI 策略收益曲线', '/openai#overview')
    : blank('暂无已核实序列', '等待可核对的策略结算记录。'), 'activity');
}

function inventoryBalance(item) {
  const {bitgetQty, gateQty, unit} = item.metrics ?? {};
  const production = item.executionSource === 'LOCAL_NATIVE';
  const labels = `<div><span>Bitget 独立库存 · ${esc(latestMetric(item, bitgetQty, production ? 'PREOPAI' : unit))}</span>
    <span>Gate 独立库存 · ${esc(latestMetric(item, gateQty, production ? 'OPENAI' : unit))}</span></div>`;
  if (![bitgetQty, gateQty].every(value => latestMetric(item, value) !== '待核对' && Number(value) >= 0)) {
    return `<div class="strategy-inventory">${labels}<small>库存比例待核实</small></div>`;
  }
  const total = Number(bitgetQty) + Number(gateQty);
  if (!(total > 0)) return `<div class="strategy-inventory">${labels}<small>暂无可比较库存</small></div>`;
  const share = Number(bitgetQty) / total * 100;
  return `<div class="strategy-inventory">${labels}
    <meter aria-label="Bitget 占两地独立库存" min="0" max="100" value="${share}"></meter>
    <div><strong>${share.toFixed(1)}%</strong><strong>${(100 - share).toFixed(1)}%</strong></div></div>`;
}

function positionsTab(ctx, item) {
  const accounts = arr(ctx.snapshot.accounts).filter(account => arr(item.accountIds).includes(account.id));
  const m = item.metrics ?? {};
  const positions = {
    directional: [['实际仓位', positionMetric(item, m.actualQty, m.unit)], ['目标仓位', number(m.targetQty, m.unit)],
      ['仓位偏离（目标减实际）', latestMetric(item, m.deviationQty, m.unit)]],
    paired: [['腿 A 实际仓位', positionMetric(item, m.legAQty, m.unit)], ['腿 B 实际仓位', positionMetric(item, m.legBQty, m.unit)],
      ['未配平差额', positionMetric(item, m.unpairedQty, m.unit)]],
    inventory: [['Bitget 独立库存', latestMetric(item, m.bitgetQty, item.executionSource === 'LOCAL_NATIVE' ? 'PREOPAI' : m.unit)],
      ['Gate 独立库存', latestMetric(item, m.gateQty, item.executionSource === 'LOCAL_NATIVE' ? 'OPENAI' : m.unit)],
      ['各市场库存下限', number(m.inventoryFloor, m.unit)]],
  }[item.kind];
  const cards = accounts.map(account => `<details class="strategy-account visual-disclosure" data-runtime-detail="strategy-account-${esc(account.id)}">
    <summary>${icon('wallet')}<strong>${esc(account.venue)} · ${esc(account.instrument)}</strong>
    ${badge(account.dataStatus, label(DATA, account.dataStatus, '数据待核对'))}
    ${icon('chevron')}</summary><div>${recordPairs([
      ['账户', account.account ?? account.id],
      ['账户可用余额', latestMetric(account, account.availableUsdt, 'USDT')],
      ['实际资金预留', number(account.reservedUsdt, 'USDT')],
      ['实际锁定', number(account.lockedUsdt, 'USDT')],
      ['账户仓位', positionMetric(account, account.positionQty)], ['持仓成本', number(account.positionCostUsdt, 'USDT')],
      ['账户未实现盈亏', latestMetric(account, account.unrealizedNetUsdt, 'USDT')],
      ['独立库存', latestMetric(account, account.inventoryQty)],
      ['风险敞口', positionMetric(account, account.exposureUsdt, 'USDT')],
      ...arr(account.assets).map(row => [`${row.asset} 总额 / 可用 / 冻结`, [row.total, row.available, row.locked].map(value => value ?? '—').join(' / ')]),
    ])}${sourceLine(account, ctx.snapshot)}
  </div></details>`).join('');
  return `${metricGrid([
    ['实例策略预算', number(item.budgetUsdt, 'USDT'), '额度上限'],
    ['实际预留资金', number(item.reservedUsdt, 'USDT'), '底座记录'],
    ['策略风险敞口', positionMetric(item, item.exposureUsdt, 'USDT'), '当前证据口径'],
  ])}
  ${item.kind === 'inventory' ? section('两地库存分布', inventoryBalance(item), item.executionSource === 'LOCAL_NATIVE' ?
    '按生产策略的 1:1 数量模型，用两地基础资产总量计算。可用和冻结数量在各账户下单列。' :
    '库存比例按当前只读快照展示。两个账户独立，余额不可互转。') : ''}
  ${positions ? section('策略归属仓位', recordPairs(positions), '归属仓位来自当前视图的策略快照。') : ''}
  ${section('账户、持仓与归属', cards || blank('暂无已关联账户', '账户数据缺失时不展示推算余额。'),
    item.executionSource === 'LOCAL_NATIVE' ? '余额按两家交易所分别显示。策略预留与归属仓位待底座提供。' :
      '每个市场和账户分别显示。实盘已核实余额未接入此页面。')}`;
}

function executionTab(ctx, item) {
  const production = item.executionSource === 'LOCAL_NATIVE' ? ctx.snapshot.production : null;
  const groups = arr(ctx.snapshot.groups).filter(group => group.instanceId === item.id);
  const orders = arr(ctx.snapshot.orders).filter(row => row.instanceId === item.id);
  const groupRows = groups.map(group => `<li>${ref(group.summary ?? group.id, `#group/${part(group.id)}`)}
    <span>${esc(label(statusText, group.status, group.status ?? '待核对'))}</span>
    <small>${esc(timestamp(group.at))} · ${esc(group.source ?? ctx.snapshot.source ?? '来源待核对')}</small></li>`).join('');
  const orderRows = orders.slice().sort((a, b) => String(b.at ?? '').localeCompare(String(a.at ?? ''))).map(row => {
    const fees = arr(row.fees).map(fee => row.dataset ? `${fee.amount} ${fee.currency}` : number(fee.amount, fee.currency)).join(' / ');
    return `<tr><td>${ref(row.id, `#order/${part(row.id)}`)}<small>${esc(timestamp(row.at))}</small></td>
      <td>${esc(row.venue ?? '待核对')}<small>${esc(row.instrument ?? '待核对')}</small></td>
      <td>${esc({BUY:'买入', SELL:'卖出'}[row.side] ?? row.side ?? '待核对')}
        <small>${esc([row.orderType, row.policy].filter(Boolean).join(' ') || '类型待核实')}</small></td>
      <td>${esc(number(row.quantity))}</td><td>${esc(number(row.filledQty))}</td>
      <td>${esc(number(row.averagePrice))}</td><td>${esc(fees || '待核对')}</td>
      <td>${badge(row.status, label(statusText, row.status, row.status ?? '待核对'))}</td>
      <td>${row.groupId ? ref(row.leg ? `腿 ${row.leg} · 执行组` : '查看执行组', `#group/${part(row.groupId)}`) : '待核对'}</td></tr>`;
  }).join('');
  return `${section('订单与成交', orderRows ? `<div class="ops-table-wrap"><table class="ops-table strategy-order-table">
    <thead><tr><th>订单 / 时间</th><th>交易所 / 标的</th><th>方向 / 类型</th><th>委托量</th><th>成交量</th><th>成交均价</th><th>手续费</th><th>状态</th><th>关联执行</th></tr></thead>
    <tbody>${orderRows}</tbody></table></div>` : production ? recordPairs([
      ['未完成订单', production.ordersCount], ['生产账本成交笔数', production.fillsCount],
      ...production.fees.map(row => [`${row.name} 累计原币手续费`, row.value]),
    ]) : blank('暂无关联订单', '当前快照没有此策略的订单与成交。'),
    '成交均价和手续费仅在逐笔记录与确认成交量完整匹配时汇总。')}
    ${production ? fillTimeline(null, ctx.snapshot) : ''}
    ${section('执行组与订单证据', groupRows ? `<ul class="strategy-trace">${groupRows}</ul>` :
      production ? production.nativeOrders == null && production.acceptanceOrders == null
        ? blank('执行组明细暂不可用', '等待受保护原生账本。') : blank('暂无匹配的执行组') :
        blank('暂无执行组', '已记录意图、订单和成交后可从这里逐级查看。'))}`;
}

function eventsTab(ctx, item) {
  const incidents = arr(ctx.snapshot.incidents).filter(row => row.instanceId === item.id);
  return section('当前风险与冻结', recordPairs([
    ['风控状态', label(RISK, item.riskStatus, '待核对')],
    ['暂停或冻结原因', item.pauseReason ?? item.metrics?.stopReason ?? unresolvedIncidents(ctx, item)[0]?.reason],
    ...(item.executionSource === 'LOCAL_NATIVE' ? [
      ['未完成双腿状态', ctx.snapshot.production.pending?.state],
      ['未对冲数量', ctx.snapshot.production.exposureQty],
      ['下次只读重试', ctx.snapshot.production.nextReadRetryAt ? timestamp(ctx.snapshot.production.nextReadRetryAt) : null],
    ] : []),
  ])) + section('风险告警', incidents.length ? `<ul class="strategy-trace">${incidents.map(row => `<li>
    ${badge(row.severity)} ${badge(row.status)} ${ref(row.title, `#incident/${part(row.id)}`)}
    <small>${esc(timestamp(row.lastAt ?? row.firstAt))}</small></li>`).join('')}</ul>` :
    blank('暂无可核对告警', '此来源没有提供该策略的告警记录。'));
}

function configTab(ctx, item) {
  const settings = item.id === 'm4-openai-spot' && ctx.liveControlSupported
    ? '<div class="actions"><button type="button" class="button" data-open-live data-live-settings>配置与启停</button></div>' : '';
  const control = item.id === 'm4-openai-spot' && ctx.snapshot.production?.strategyControl;
  const readiness = control ? `<section class="strategy-card" data-m4-owner-evidence><h3>配置与运行状态</h3>
    <p>${esc(control.summary)}</p>${control.rows.length ? `<details class="strategy-details"><summary>查看配置和品种权限</summary>
    ${recordPairs(control.rows)}</details>` : ''}</section>` : '';
  return settings + readiness + strategyRules(item, profileFor(ctx, item), item.executionSource === 'LOCAL_NATIVE' ? ctx.snapshot.production : null);
}

function detail(ctx, route) {
  const id = routePart(route, 0);
  const requestedTab = routePart(route, 1);
  const tab = requestedTab === 'config' ? 'rules' : Object.hasOwn(TABS, requestedTab) ? requestedTab : 'overview';
  const item = findItem(ctx, id);
  if (!item) return heading('策略工作台', '当前快照未找到指定实例。', ref('返回运行实例', '#strategies', 'strategy-button'));
  const risks = incidentLinks(unresolvedIncidents(ctx, item));
  const panel = { overview: overviewTab, rules: configTab, positions: positionsTab, execution: executionTab, risk: eventsTab }[tab];
  const description = profileFor(ctx, item)?.summary;
  return `<article data-testid="strategy-workbench">
    <button type="button" class="strategy-back" data-return-strategy-list>‹ 返回策略列表</button>
    ${heading(item.name, `${KINDS[item.kind] ?? KINDS.custom} · ${item.version ?? '版本待核实'}`,
      item.executionSource === 'LOCAL_NATIVE' ? ref('查看 OpenAI 生产详情', '/openai', 'strategy-button') : '')}
    ${description ? `<p class="strategy-description">${esc(description)}</p>` : ''}
    <div class="strategy-workbench__status">${statusTags(item)}${tag(environment(item))}${sourceLine(item, ctx.snapshot)}</div>
    ${risks ? `<aside class="strategy-inline-alert"><strong>需要关注</strong><div>${risks}</div></aside>` : ''}
    <nav class="strategy-tabbar" aria-label="策略工作台视图">${Object.entries(TABS).map(([key, name]) =>
      ref(name, `#strategy/${part(id)}/${key}`, `strategy-tab${key === tab ? ' is-active' : ''}`, key === tab ? 'aria-current="page"' : '')).join('')}</nav>
    <div class="strategy-view">${panel(ctx, item)}</div>
  </article>`;
}

function definitions(ctx) {
  const given = arr(ctx.snapshot.definitions);
  const checked = ctx.snapshot.mode === 'FIXTURE' ? arr(ctx.state.validatedDefinitions) : [];
  const existing = new Set(given.map(value => `${value.id}@${value.version}`));
  return [...given, ...checked.filter(value => !existing.has(`${value.id}@${value.version}`))];
}

function library(ctx) {
  const defs = definitions(ctx);
  const rows = defs.map(def => {
    const tests = arr(def.testResults);
    const checked = tests.filter(test => test.status === 'PASS').length;
    const status = ['VALIDATED_OFFLINE', 'VALIDATED'].includes(def.status) ? '离线校验通过' :
      def.status === 'REGISTERED_DISABLED' ? '已注册 · 执行未启用' : def.status ?? '状态待核对';
    return `<article class="strategy-version">
      <div class="strategy-version__main"><div><h3>${esc(def.name ?? def.id)}</h3>
      <p>v${esc(def.version)} · ${esc(KINDS[def.kind] ?? KINDS.custom)}</p></div>
      ${tag(status, 'neutral')}</div>
      ${sourceLine(def, ctx.snapshot)}
      <details class="strategy-details"><summary>使用条件</summary>
      ${recordPairs([['本机兼容性', def.compatible === true ? '已核对' : '待核对'],
        ['随包自检', tests.length ? `${checked} / ${tests.length} 项通过` : '无核验结果'],
        ['单笔上限（USDT）', def.risk?.max_order_usdt], ['预算上限（USDT）', def.risk?.max_budget_usdt]])}
      </details>
    </article>`;
  }).join('');
  return `${heading('策略库与版本', '查看外部 Agent 提供的固定版本和验证材料。',
    ref('导入策略包', '#import', 'strategy-button strategy-button--primary'))}
    <nav class="strategy-tabbar" aria-label="策略管理">${ref('策略目录', '#strategies', 'strategy-tab')}${ref('策略库 / 版本', '#library', 'strategy-tab is-active', 'aria-current="page"')}</nav>
    <div data-testid="strategy-library">${rows || blank('策略库为空', '可以导入标准 JSON 包进行离线校验。')}</div>`;
}

function importer(ctx) {
  const draft = ctx.state.packageDraft ?? '';
  const result = ctx.state.packageResult;
  const busy = ctx.state.packageBusy ? ' disabled' : '';
  return `${heading('导入策略包', '在本机检查已有策略包，查看能否使用这个版本。',
    ref('返回策略库', '#library', 'strategy-button'))}
    <form class="strategy-card strategy-form" data-testid="package-validator" data-validate-package>
      <label>选择本机 JSON 文件<input type="file" accept=".json,application/json" data-package-file${busy}></label>
      ${ctx.state.packageFilename ? `<p role="status">已选 ${esc(ctx.state.packageFilename)}</p>` : ''}
      <details class="strategy-details" data-package-source${ctx.state.packageAdvanced ? ' open' : ''}><summary>粘贴策略内容或载入样例</summary>
      <label>策略内容（JSON）<textarea name="package" rows="10"${busy}>${esc(draft)}</textarea></label>
      <button type="button" class="strategy-button" data-load-package-sample${busy}>载入主动策略样例</button></details>
      <div class="strategy-actions"><button type="submit" class="strategy-button strategy-button--primary"${busy}>${busy ? '正在离线校验…' : '运行离线校验'}</button></div>
      ${result ? `<div class="strategy-inline-alert" role="status" tabindex="-1" data-testid="package-validation-result">
        <strong>${esc(result.ok ? '离线校验通过' : '校验未通过')}</strong><p>${esc(result.message)}</p>
        ${result.definition ? recordPairs([['策略', result.definition.name ?? result.definition.id], ['版本', result.definition.version],
          ['已通过测试', `${arr(result.definition.testResults).filter(row => row.status === 'PASS').length} 项`]]) : ''}
        ${result.ok ? ref('回到策略库查看验证记录', '#library') : ''}
      </div>` : ''}
    </form>`;
}

function create() {
  return heading('策略创建已关闭', '可查看已登记策略及其规则。', ref('返回策略目录', '#strategies', 'strategy-button'));
}

function updateList(ctx, root) {
  const target = root.querySelector('#v2-strategy-results');
  if (!target) return;
  const settings = listState(ctx);
  const activityTimes = eventTimes(ctx);
  const values = instancesByRisk(items(ctx), settings, activityTimes, incidentRanks(ctx));
  target.innerHTML = instanceRows(values, settings, ctx.workspaceEnabled);
  const count = root.querySelector('[data-testid="strategy-result-count"]');
  if (count) count.textContent = `显示 ${values.length} / ${items(ctx).length} 条策略`;
}

function addValidatedDefinition(ctx, def) {
  if (ctx.snapshot?.mode !== 'FIXTURE') return;
  const current = definitions(ctx).find(value => value.id === def.id && value.version === def.version);
  if (current && current.digest !== def.digest) throw new Error('该版本已关联不同摘要，请提高版本号后重新校验。');
  if (current) return;
  (ctx.state.validatedDefinitions ??= []).push(def);
}

async function validate(ctx, root, raw) {
  if (ctx.state.packageBusy) return;
  const startMode = ctx.snapshot?.mode;
  ctx.state.packageDraft = raw;
  ctx.state.packageBusy = true;
  ctx.state.packageResult = null;
  ctx.render();
  try {
    if (new TextEncoder().encode(raw).length > PACKAGE_LIMIT) throw new Error('策略包超过 64 KiB，无法校验。');
    const result = await ctx.validatePackage(raw);
    if (result?.status !== 'PASS' || !result.definition) {
      throw new Error(result?.error ?? result?.message ?? '未收到通过的策略包结果。');
    }
    if (startMode === 'FIXTURE') addValidatedDefinition(ctx, result.definition);
    ctx.state.packageResult = { ok: true, definition: result.definition,
      message: '策略格式、权限声明和随包自检均已通过。该版本已完成离线预览。' };
  } catch (error) {
    ctx.state.packageResult = { ok: false, message: error?.message ?? '无法完成本机校验。' };
  } finally {
    ctx.state.packageBusy = false;
    if (root.querySelector('[data-validate-package]')) {
      ctx.render();
      root.querySelector('[data-testid="package-validation-result"]')?.focus({ preventScroll: true });
    }
  }
}

const bindings = new WeakMap();

export function bind(ctx, root) {
  const attached = bindings.has(root);
  bindings.set(root, ctx);
  if (attached) return;
  function filters(event) {
    const current = bindings.get(root);
    const key = event.target?.dataset?.strategyFilter;
    if (!['search', 'run', 'kind', 'sort'].includes(key)) return;
    if (event.type !== (key === 'search' ? 'input' : 'change')) return;
    listState(current)[key] = event.target.value;
    updateList(current, root);
  }
  root.addEventListener('input', filters);
  root.addEventListener('change', filters);
  root.addEventListener('toggle', event => {
    if (event.target.matches?.('[data-validate-package] [data-package-source]') && root.contains(event.target)) {
      bindings.get(root).state.packageAdvanced = event.target.open;
    }
    if (event.target.matches?.('.catalogue-directory') && root.contains(event.target)) {
      listState(bindings.get(root)).catalogueOpen = event.target.open;
    }
  }, true);
  root.addEventListener('input', event => {
    if (!event.target.matches?.('[data-validate-package] textarea[name="package"]')) return;
    const current = bindings.get(root);
    current.state.packageSourceTicket = (current.state.packageSourceTicket ?? 0) + 1;
    current.state.packageReading = false;
    current.state.packageAdvanced = true;
    current.state.packageFilename = '';
    event.target.form.querySelector('[data-package-file]').value = '';
    current.state.packageDraft = event.target.value;
    current.state.packageResult = null;
    root.querySelector('[data-testid="package-validation-result"]')?.remove();
  });
  root.addEventListener('change', async event => {
    const control = event.target;
    if (!control.hasAttribute?.('data-package-file') || !control.files?.[0]) return;
    const current = bindings.get(root);
    const file = control.files[0];
    const ticket = current.state.packageSourceTicket = (current.state.packageSourceTicket ?? 0) + 1;
    current.state.packageDraft = '';
    current.state.packageFilename = '';
    current.state.packageResult = null;
    control.form.elements.package.value = '';
    current.state.packageReading = false;
    if (file.size > PACKAGE_LIMIT) {
      current.render();
      current.toast('策略包超过 64 KiB，无法校验。', 'error');
      return;
    }
    try {
      current.state.packageReading = true;
      const bytes = await file.arrayBuffer();
      const content = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
      if (!root.contains(control) || current.state.packageBusy || current.state.packageSourceTicket !== ticket) return;
      current.state.packageDraft = content;
      current.state.packageFilename = file.name;
      current.render();
      root.querySelector('[data-validate-package] button[type="submit"]')?.focus({ preventScroll: true });
    } catch {
      if (current.state.packageSourceTicket === ticket) {
        current.render();
        current.toast('无法读取该文件。策略包需使用 UTF-8 JSON。', 'error');
      }
    } finally { if (current.state.packageSourceTicket === ticket) current.state.packageReading = false; }
  });
  root.addEventListener('click', async event => {
    const current = bindings.get(root);
    const control = event.target.closest?.('button');
    if (!control) return;
    const id = control.dataset.pinStrategy;
    if (id) {
      const state = listState(current);
      state.pinned = state.pinned.includes(id) ? state.pinned.filter(key => key !== id) : [...state.pinned, id];
      updateList(current, root);
      [...root.querySelectorAll('[data-pin-strategy]')].find(button => button.dataset.pinStrategy === id)?.focus({ preventScroll: true });
    }
    if (control.hasAttribute('data-return-strategy-list')) current.returnList();
    if (control.hasAttribute('data-load-package-sample')) {
      control.disabled = true;
      const ticket = current.state.packageSourceTicket = (current.state.packageSourceTicket ?? 0) + 1;
      current.state.packageReading = true;
      try {
        const sample = await current.loadSamplePackage('directional');
        if (!root.contains(control) || current.state.packageBusy || current.state.packageSourceTicket !== ticket) return;
        current.state.packageAdvanced = true;
        current.state.packageFilename = '';
        current.state.packageDraft = JSON.stringify(sample, null, 2);
        current.state.packageResult = null;
        current.render();
        root.querySelector('textarea[name="package"]')?.focus();
      } catch (error) {
        if (current.state.packageSourceTicket === ticket) current.toast(error?.message ?? '本机样例暂不可用。', 'error');
      } finally {
        control.disabled = false;
        if (current.state.packageSourceTicket === ticket) current.state.packageReading = false;
      }
    }
  });
  root.addEventListener('submit', event => {
    const current = bindings.get(root);
    const form = event.target;
    if (form.hasAttribute?.('data-validate-package')) {
      event.preventDefault();
      const raw = form.elements.package.value;
      if (current.state.packageReading || !raw.trim()) {
        current.toast(current.state.packageReading ? '正在读取策略内容。' : '请选择策略包文件，或展开选项粘贴内容。', 'info');
        return;
      }
      validate(current, root, raw);
    }
  });
}

export const views = { strategies: list, strategy: detail, library, import: importer, create };
