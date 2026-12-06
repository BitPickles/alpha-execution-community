import {badge, empty, esc, link, time} from './ui.mjs';
import {scenarios} from './model.mjs';
import {icon} from './visuals.mjs';
import {pageVersionLabel} from './dashboard-version.mjs';
import {active as monitoringActive} from './market-monitor.mjs';
import {dashboardAccess} from './dashboard-auth.mjs';

function facts(items) {
  return `<dl class="ops-facts">${items.map(([label,value]) =>
    `<div><dt>${esc(label)}</dt><dd>${esc(value ?? '待核对')}</dd></div>`).join('')}</dl>`;
}

function disclosure(open, id, symbol, title, body, aside = '') {
  return `<details id="system-${id}" class="system-disclosure" data-system-detail="${id}"${open.has(id) ? ' open' : ''}>
    <summary><span class="system-detail-icon">${icon(symbol)}</span><strong>${title}</strong>${aside ? `<small>${aside}</small>` : ''}${icon('chevron')}</summary>
    <div class="system-detail-body">${body}</div></details>`;
}

function localActions() {
  const access = dashboardAccess();
  const links = [
    monitoringActive() && link('监控总览', '#monitor-overview', 'button'),
    access.agentAccess && link('Agent 接入', '#agent-access', 'button'),
    access.workspaceStartup && link('工作台启动', '#workspace-startup', 'button'),
  ].filter(Boolean);
  return links.length ? '<div class="actions">' + links.join('') + '</div>' : '';
}

export function localSettings(native = false) {
  const access = dashboardAccess();
  const setting = (title, description, route, symbol) => `<a class="local-setting" href="${route}">
    <span class="local-setting-icon">${icon(symbol)}</span><span><strong>${esc(title)}</strong><small>${esc(description)}</small></span>${icon('chevron')}</a>`;
  return `<div class="system-page local-settings"><header class="ops-heading"><h1>系统设置</h1></header>
    <div class="local-settings-items">
    ${access.workspaceStartup ? setting('工作台启动','设置登录后自动运行，或添加手动打开入口。','#workspace-startup','activity') : ''}
    ${access.agentAccess ? setting('Agent 接入','管理能访问工作台的 Agent 及其权限。','#agent-access','lock') : ''}
    </div>
    <details class="system-disclosure"><summary><span class="system-detail-icon">${icon('orders')}</span><strong>服务与版本</strong>${icon('chevron')}</summary>
      <div class="system-detail-body"><p>工作台版本 ${esc(pageVersionLabel(document.querySelector('meta[name="alpha-dashboard-ui-revision"]')?.content))}</p>
      ${monitoringActive() ? link('监控总览','#monitor-overview','text-link') : ''}
      ${native ? link('实盘服务状态','#system/runtime','text-link') : ''}</div></details>
    <details class="system-disclosure" id="system-demo"><summary><span class="system-detail-icon">${icon('filters')}</span><strong>演示工具</strong>${icon('chevron')}</summary>
    <div class="system-detail-body">${native ? '<a class="button" href="/demo#legacy-overview" target="_blank" rel="noopener noreferrer">打开演示总览</a>'
      : link('打开演示总览','#legacy-overview','button')}</div></details></div>`;
}

function system(ctx) {
  const s = ctx.snapshot;
  const h = s.health ?? {};
  const accounts = s.accounts ?? [];
  const issues = accounts.filter(row => row.dataStatus !== 'FRESH' || row.missingFields?.length);
  const fixture = s.mode === 'FIXTURE';
  const production = s.mode === 'PRODUCTION';
  const runtime = s.production;
  const impaired = issues.length > 0 || production && h.status !== 'HEALTHY';
  const writes = h.orderChannel;
  const connectors = h.connectors ?? [];
  const open = ctx.state.systemDetails ??= new Set();
  const stages = [
    ['data', 'activity', '数据快照', impaired ? '部分数据待核对' : production ? '本机实盘' : fixture ? '离线演示' : '只读回放', impaired ? 'watch' : 'ready'],
    ['recovery', 'check', '订单与仓位对账', h.status === 'BLOCKED' ? '有风险待处理' : h.reconciledAt ? '有对账记录' : '暂无记录', h.status === 'BLOCKED' ? 'watch' : h.reconciledAt ? 'ready' : 'quiet'],
    ['permissions', 'lock', '实盘交易权限', production ? h.executionStatus.label : '实盘禁用',
      production && h.executionStatus.tone === 'good' ? 'ready' : 'locked'],
  ];
  return `<div class="system-page"><header class="ops-heading"><div>${production && ctx.workbench ? link('返回系统设置','#system','text-link') : ''}
    <h1>${production ? '实盘服务状态' : '系统'}</h1></div>
    <button class="button" type="button" data-system-refresh aria-label="刷新系统状态" title="刷新">${icon('refresh')}</button></header>
    ${localActions()}
    ${monitoringActive() ? link('事件与通知', '#monitor-events', 'text-link') : ''}
    <ol class="system-flow" aria-label="系统状态">${stages.map(([id, symbol, name, status, tone]) => `<li>
      <button type="button" class="system-node tone-${tone}" data-system-open="${id}" aria-controls="system-${id}" aria-expanded="${open.has(id)}">
        <span class="system-node-icon">${icon(symbol)}</span><strong>${name}</strong><small>${status}</small>
      </button></li>`).join('')}</ol>
    <div class="system-details">
    ${disclosure(open, 'data', 'activity', '数据来源与连接',
      facts([['数据来源', production ? '本机实盘' : fixture ? '离线演示' : '只读回放'],
        ['最新数据时间', time(h.dataAt ?? s.asOf)],
        ...(production ? [['策略', 'OpenAI 双交易所库存套利'],
          ['运行模式', {PROTECTED_READ_ONLY:'受保护只读', PROTECTED_EXECUTION:'受保护执行'}[runtime.mode]],
          ['服务启动', time(runtime.startedAt)]]
          : [['交易所测试环境', '未连接']])]) +
      (connectors.length ? `<ul class="ops-list system-connectors">${connectors.map(row => `<li>
        <div><strong>${esc(row.name ?? row.venue)}</strong><small>${esc(row.symbol ?? row.detail ?? '验收证据待接入')}</small>
          ${production ? `<small>最近更新 ${esc(time(row.observedAt))}</small>` : ''}</div>
        <div>${badge(row.status ?? 'NOT_VERIFIED', production && row.status === 'FRESH' ? '盘口有效' :
          !row.status || row.status === 'NOT_VERIFIED' ? '未验收' : null)}</div></li>`).join('')}</ul>`
        : empty(production ? '交易所行情状态暂不可用' : '无交易所连接')) +
      (production ? link('查看盘口深度', '/openai#system') + ' · ' : '') + link('查看账户资金', '#funds'))}
    ${disclosure(open, 'recovery', 'check', '对账与运行状态', facts([
      ['最近对账', time(h.reconciledAt)], ['当前占用原因', h.slotReason],
      ['阻塞原因', h.blockedReason ?? '当前快照未报告阻塞'], ['需核对账户', production && !accounts.length ? null : issues.length],
      ...(production ? [['账户起始记录', {SEEDED_FROM_SIGNED_GET:'已核对交易所账户',RESTORED_NATIVE_LEDGER:'已从本机账本恢复'}[runtime.nativeStartup]],
        ['双腿进度', runtime.pending ? '仍有未完成的委托组' : '未报告未完成的委托组'], ['下次自动核对', runtime.nextReadRetryAt && time(runtime.nextReadRetryAt)]] : []),
    ]) + link('查看事件', '#incidents'))}
    ${disclosure(open, 'permissions', 'lock', '权限与验证', facts([
      ['订单写入', production ? writes : '禁用'], [production ? '双腿执行组并发上限' : '执行名额', h.activeLimit ?? '待核对'],
      ...(production ? [['实盘状态', h.executionStatus.label], ['状态原因', h.executionStatus.reason]] : [['交易所接入核验', '待核验']]),
    ]) + (production ? link('查看实盘策略', ctx.workbench ? '#strategies/runtime' : '/openai') : link('验证策略包', '#import')))}
    ${production ? '' : disclosure(open, 'demo', 'filters', '演示工具', `<div class="ops-filters" aria-label="数据模式">
        <button class="button" type="button" data-v2-mode="FIXTURE" aria-pressed="${fixture}">离线演示</button>
        <button class="button" type="button" data-v2-mode="REPLAY" aria-pressed="${!fixture}">只读回放</button>
      </div>
      ${fixture ? `<div class="ops-filters" aria-label="离线场景">${Object.entries(scenarios).map(([id,label]) =>
        `<button class="button" type="button" data-v2-scenario="${id}" aria-pressed="${s.scenario === id}">${label}</button>`).join('')}</div>` :
        '<p class="ops-note">回放取自固定的本机接口。</p>'}${ctx.workbench ? link('打开演示总览', '#legacy-overview', 'button') + ' ' : ''}${link('打开首页动效演示', '?scenario=normal&demo=motion#overview')}`, '仅本机')}
    </div></div>`;
}

export const views = {system};
export function bind(ctx, root) {
  root.querySelector('[data-system-refresh]')?.addEventListener('click', () => ctx.refresh());
  root.querySelectorAll('[data-v2-mode]').forEach(button => button.addEventListener('click', () => ctx.selectMode(button.dataset.v2Mode)));
  root.querySelectorAll('[data-v2-scenario]').forEach(button => button.addEventListener('click', () => ctx.selectScenario(button.dataset.v2Scenario)));
  for (const detail of root.querySelectorAll('[data-system-detail]')) {
    const id = detail.dataset.systemDetail;
    const node = root.querySelector(`[data-system-open="${id}"]`);
    node?.addEventListener('click', () => { detail.open = !detail.open; });
    detail.addEventListener('toggle', () => node?.setAttribute('aria-expanded', String(detail.open)));
  }
}
