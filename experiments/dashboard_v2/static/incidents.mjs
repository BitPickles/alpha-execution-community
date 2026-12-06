import {badge, empty, esc, link, meta, panel, time} from './ui.mjs';
import {isResolved, pendingIncidents} from './model.mjs';
import {icon} from './visuals.mjs';

const path = (kind,id) => `#${kind}/${encodeURIComponent(id)}`;
const severity = {CRITICAL:'紧急', WARNING:'需关注', INFO:'普通信息'};
const rank = {P0:0, P1:1, P2:2, CRITICAL:0, WARNING:1, INFO:2};
const severityLabel = row => ({P0:'紧急', P1:'需关注', P2:'一般'})[row.priority] ?? severity[row.severity] ?? '事件';

function evidenceSource(value,mode) {
  if (typeof value === 'string' && /[\u3400-\u9fff]/u.test(value)) return value;
  return {PRODUCTION:'本机实盘记录', FIXTURE:'离线演示', REPLAY:'只读回放'}[mode] ?? '工作台记录';
}
const eventLabel = row => row.summary || ({RISK_CLEARED:'已核对风险解除', ORDER_SUBMITTED:'订单已提交',
  FILL:'已记录成交', INCIDENT_OPENED:'已发现异常'})[row.type] || '记录已更新';

export function incidentGroup(snapshot, incident) {
  const belongs = row => !incident.instanceId || row.instanceId === incident.instanceId;
  const real = snapshot.mode === 'PRODUCTION';
  const order = incident.orderId && snapshot.orders?.find(row => row.id === incident.orderId &&
    belongs(row) && (!real || row.dataset === 'production'));
  if (incident.groupId && order?.groupId && incident.groupId !== order.groupId) return null;
  const id = incident.groupId ?? order?.groupId;
  if (!id) return null;
  if (snapshot.groups?.some(row => row.id === id && belongs(row) && (!real || row.dataset === 'production'))) return id;
  const recovery = snapshot.production?.recovery;
  return real && recovery?.group === id && belongs(recovery) ? id : null;
}

export function incidentDestination(snapshot, incident) {
  const group = snapshot.mode === 'PRODUCTION' && incidentGroup(snapshot, incident);
  return group ? path('group', group) : path('incident', incident.id);
}

function notificationLink(snapshot, row) {
  const target = incidentDestination(snapshot, row);
  const evidence = path('incident', row.id);
  return link(row.title, target) + (target !== evidence ? ' ' + link('事件证据', evidence, 'text-link') : '');
}

function matchingEvidence(incident, snapshot) {
  const events = snapshot.events ?? [];
  return isResolved(incident,events) ? events.find(event => event.id === incident.resolutionEventId) : null;
}

function riskLabel(incident, snapshot) {
  if (matchingEvidence(incident,snapshot)) return '已解除';
  if (incident.severity === 'INFO' && !incident.requiresAck) return '信息记录';
  return incident.status === 'RESOLVED' ? '恢复证据待核对' : '风险仍存';
}

function latest(incidents, snapshot) {
  return incidents.slice().sort((a,b) =>
    Number(!!matchingEvidence(a,snapshot)) - Number(!!matchingEvidence(b,snapshot)) ||
    (rank[a.priority] ?? rank[a.severity] ?? 3) - (rank[b.priority] ?? rank[b.severity] ?? 3) ||
    String(b.lastAt ?? '').localeCompare(String(a.lastAt ?? '')));
}

function acknowledged(ctx, incident) {
  return ctx.isAcknowledged(incident.id) || incident.acknowledged === true;
}

export function criticalAlerts(snapshot) {
  return latest(pendingIncidents(snapshot).filter(row => row.severity === 'CRITICAL'), snapshot);
}

const warningWording = new Map([
  ['双腿尚未配平', '两边成交量有差额'],
  ['撤单结果未知', '撤单尚未确认'],
]);

export function criticalMessage(rows) {
  const phrases = rows.slice(0, 3).map(({ title }) => {
    const text = typeof title === 'string' ? title.trim().replace(/[。！？；，、]+$/u, '') : '';
    return (warningWording.get(text) ?? text) || '有紧急事项待核对';
  });
  if (rows.length > 3) phrases.push(`另有 ${rows.length - 3} 项待查看`);
  return phrases.join('，') + '。';
}

export function p1Marker(rows) {
  return `<span class="inbox-warning">${icon('alert')}<b>需关注 ${rows.length} 项</b>
    <span class="inbox-headline">${rows.slice(0,2).map(row => esc(row.title)).join(' · ')}</span></span>`;
}

export function inbox(ctx, open = false) {
  const snapshot = ctx.snapshot;
  const rows = snapshot ? latest(pendingIncidents(snapshot), snapshot) : [];
  const urgent = rows.filter(row => row.severity === 'CRITICAL');
  const urgentLabel = `紧急 ${urgent.length}`;
  const high = rows.filter(row => row.priority === 'P1');
  const titles = urgent.slice(0, 2).map(row => esc(row.title)).join(' · ');
  const unavailable = ctx.state.error || snapshot?.health.status === 'UNAVAILABLE';
  const status = unavailable ? '告警状态待核实' : snapshot ? `${rows.length} 项待处理` : '等待读取';
  const details = rows.length ? `<ul class="inbox-rows">${rows.slice(0, 5).map(row => `<li>
    <a href="${esc(incidentDestination(snapshot, row))}">
      <span class="inbox-signal ${row.severity === 'CRITICAL' ? 'critical' : 'watch'}" aria-hidden="true">${icon('alert')}</span>
      <span><strong>${esc(row.title)}</strong><small>${esc(severityLabel(row))}${acknowledged(ctx, row) ? ' · 已阅 · 风险仍存' : ''}</small></span>
      ${icon('chevron')}</a></li>`).join('')}</ul>`
    : `<p class="inbox-empty">${icon(snapshot && !unavailable ? 'check' : 'activity')}
      ${snapshot && !unavailable ? '当前无待处理事项' : status}</p>`;
  return `<details class="event-inbox${urgent.length ? ' is-critical' : ''}"${open ? ' open' : ''}>
    <summary class="inbox-trigger" aria-controls="dashboard-inbox" aria-label="事件收件箱，${status}${urgent.length ? `，${urgentLabel} 项` : ''}${high.length ? `，需关注 ${high.length} 项` : ''}" title="事件收件箱">
      <span class="inbox-bell">${icon('bell')}${rows.length ? '<i aria-hidden="true"></i>' : ''}</span>
      ${urgent.length ? `<span class="inbox-urgent" role="alert"><b>${urgentLabel}</b><span class="inbox-headline">${titles}</span></span>` : ''}
      ${high.length ? p1Marker(high) : ''}
    </summary>
    <section class="inbox-panel" id="dashboard-inbox" aria-label="待处理事件">
      <header><h2>事件收件箱</h2><span>${status}</span></header>
      ${details}
      <a class="inbox-all" href="${ctx.notificationCenter ?? '#incidents'}">全部事件 ${icon('chevron')}</a>
    </section>
  </details>`;
}

export function tradingAlerts(ctx) {
  const snapshot = ctx.snapshot;
  const rows = snapshot ? latest(pendingIncidents(snapshot), snapshot) : [];
  const unavailable = !snapshot || snapshot.health.status === 'UNAVAILABLE';
  return panel('交易告警', rows.length ? `<ul class="ops-list">${rows.map(row => `<li>
    <div><strong>${notificationLink(snapshot, row)}</strong>
      <small>${esc(severityLabel(row))} · ${esc(time(row.lastAt ?? row.firstAt))}</small></div>
    <div>${statusBadges(ctx,row)}</div></li>`).join('')}</ul>` :
    empty(unavailable ? '告警状态待核实' : '当前无待处理交易告警'),
    {action:link('交易事件历史','#incidents','button')});
}

function statusBadges(ctx, incident) {
  const resolved = !!matchingEvidence(incident,ctx.snapshot);
  const ack = acknowledged(ctx,incident);
  return `${badge(resolved ? 'RESOLVED' : incident.severity,riskLabel(incident,ctx.snapshot))}
    ${incident.requiresAck && (ack || !resolved) ? badge('INFO',ack ? '已确认知悉' : '需人工确认') : ''}`;
}

function factBody(value) {
  if (Array.isArray(value)) return `<ul>${value.map(item => `<li>${esc(item)}</li>`).join('')}</ul>`;
  return `<p>${esc(value || '证据未提供，原因待核对。')}</p>`;
}

function list(ctx) {
  const s = ctx.snapshot;
  const active = ctx.state.incidentFilter ?? 'active';
  const all = latest(s.incidents ?? [],s);
  const incidents = all.filter(item => active === 'all' ||
    (active === 'resolved' ? matchingEvidence(item,s) :
      !matchingEvidence(item,s) && (item.priority === 'P2' || item.severity !== 'INFO' || item.requiresAck)));
  return `<header class="ops-heading"><div><h1>待处理与事件</h1>
    <p>在本机查看异常、相关回报和人工确认。风险解除以底层核对证据为准。</p></div>${link('返回总览','#overview')}</header>
    <div class="ops-filters" aria-label="事件状态筛选">
      ${[['active','待处理'],['resolved','已解除'],['all','全部事件']].map(([id,label]) =>
        `<button type="button" class="button" data-incident-filter="${id}" aria-pressed="${active === id}">${label}</button>`).join('')}
    </div>
    ${panel('内部事件', incidents.length ? `<ul class="ops-list incident-ledger" data-testid="incident-list">${incidents.map(row => `<li data-tone="${matchingEvidence(row,s) ? 'resolved' : row.severity === 'CRITICAL' ? 'danger' : 'warning'}">
      <div><strong>${notificationLink(s, row)}</strong>
        <small>${esc(severityLabel(row))} · ${esc(time(row.lastAt ?? row.firstAt))} · ${esc(row.source ?? '来源待核对')}</small></div>
      <div>${statusBadges(ctx,row)}</div></li>`).join('')}</ul>` :
      empty(active === 'active' ? '当前无待处理事项' : '当前范围无事件','已知历史保留在事件详情和执行记录中。'))}`;
}

function incident(ctx, route) {
  const s = ctx.snapshot;
  const row = (s.incidents ?? []).find(item => item.id === route.id);
  const back = link('返回事件列表','#incidents');
  if (!row) return `<header class="ops-heading"><div>${back}<h1>事件未收录</h1></div></header>
    ${empty('没有可核对的事件','当前快照未提供此事件。')}`;
  const proof = matchingEvidence(row,s);
  const informational = !proof && row.severity === 'INFO' && !row.requiresAck;
  const acknowledgment = ctx.acknowledgment?.(row.id);
  const ack = acknowledged(ctx,row);
  const related = (s.events ?? []).filter(event => (row.eventIds ?? []).includes(event.id));
  const groupId = incidentGroup(s, row);
  const account = row.accountId && s.accounts?.find(candidate => candidate.id === row.accountId);
  const evidenceLinks = [
    ['查看策略工作台','strategy',row.instanceId,s.strategies],
    ['查看订单证据','order',row.orderId,s.orders],
  ].filter(([, , id, rows]) => id && (rows ?? []).some(item => item.id === id));
  return `<header class="ops-heading"><div>${back}<h1>${esc(row.title)}</h1>
    <p>${esc(severityLabel(row))} · 首次 ${esc(time(row.firstAt))} · 最近 ${esc(time(row.lastAt))}</p></div></header>
    <div class="ops-inline" data-testid="incident-risk-state">${statusBadges(ctx,row)}${meta(evidenceSource(row.source,s.mode),row.lastAt,row.dataStatus)}
      ${groupId ? link('查看执行组',path('group',groupId),'button') : ''}
      ${account ? `<span>影响账户 ${esc(account.name ?? account.account ?? account.venue)}</span>` : ''}</div>
    ${panel(proof ? '恢复结果' : informational ? '事件内容' : '当前影响与处理', `<ol class="ops-questions">
      <li><strong>发生了什么</strong>${factBody(row.facts)}</li>
      ${!informational && !proof ? `<li><strong>当前影响</strong>${factBody(row.residualRisk)}</li>` : ''}
      ${!informational && !proof ? `<li><strong>下一步</strong>${factBody(row.nextStep)}</li>` : ''}</ol>
      ${row.requiresAck && !ack && !proof ? `<button type="button" class="button" data-incident-ack="${esc(row.id)}">确认已知悉</button>` : ''}
      ${ack ? `<p role="status" data-testid="incident-acknowledged">已记录知悉${acknowledgment?.at ? ` · ${esc(time(acknowledgment.at))}` : ''}。</p>` : ''}
      ${proof ? `<p data-testid="incident-resolution-proof" data-event-id="${esc(proof.id)}">${esc(eventLabel(proof))} · ${esc(time(proof.at))} · ${esc(evidenceSource(proof.source,s.mode))}</p>` :
        informational ? '' : '<p class="ops-note">系统会在收到订单、持仓或对账的恢复证据后更新风险状态。</p>'}
      <div class="ops-inline" data-testid="incident-evidence-links">${evidenceLinks.map(([title,kind,id]) => link(title,path(kind,id))).join('')}</div>
      <details class="ops-disclosure" data-runtime-detail="incident-audit"><summary>查看原因与处理经过</summary><div class="ops-disclosure-body">
        <dl class="local-incident-history"><dt>发生原因</dt><dd>${factBody(row.reason)}</dd><dt>系统已采取的措施</dt><dd>${factBody(row.systemAction)}</dd></dl>
        ${related.length ? `<ol class="ops-timeline">${related.map(event => `<li>
          <strong>${esc(eventLabel(event))}</strong><p>${esc(time(event.at))} · ${esc(evidenceSource(event.source,s.mode))}</p></li>`).join('')}</ol>` :
          '<p>尚无更多处理记录。</p>'}
      </div></details>`)}`;
}

export const views = {incidents:list, incident};
export function bind(ctx, root) {
  root.querySelectorAll('[data-incident-filter]').forEach(button => button.addEventListener('click', () => {
    ctx.state.incidentFilter = button.dataset.incidentFilter;
    ctx.render();
  }));
  root.querySelector('[data-incident-ack]')?.addEventListener('click', event => ctx.acknowledge(event.currentTarget.dataset.incidentAck));
}
