import {badge, empty, esc, fmt, link, meta, panel, statusLabel, time} from './ui.mjs';
import {icon} from './visuals.mjs';
import {fillTimeline} from './fill-timeline.mjs';
import {incidentGroup} from './incidents.mjs';
import {m4PendingPairNote} from './m4-source.mjs';
import {lastM4GroupRequest} from './m4-launch.mjs';

const path = (kind, id) => `#${kind}/${encodeURIComponent(id)}`;
const records = (snapshot, key) => snapshot[key] ?? [];
const find = (snapshot, key, id) => records(snapshot, key).find(row => row.id === id);
const label = (snapshot, id) => find(snapshot, 'strategies', id)?.name ?? id ?? '平台';
const newest = rows => rows.slice().sort((a,b) => String(b.at ?? '').localeCompare(String(a.at ?? '')));
const eventNames = {
  SIGNAL:'策略信号', INTENT:'执行意图', SUBMIT:'订单提交', ORDER_SUBMITTED:'订单提交', ORDER_SENT:'订单已发出', PARTIAL_FILL:'部分成交',
  FILLED:'已成交', CANCEL_REQUESTED:'撤单请求', CANCEL_UNKNOWN:'撤单结果未知', CANCELLED:'撤单回报',
  ORDER_UNKNOWN:'订单状态未知', DUPLICATE_IGNORED:'重复回报已去重', DUPLICATE_REPORT:'收到重复回报',
  RESTART:'模拟进程重启', PROCESS_RESTARTED:'进程重启', RISK_PAUSED:'暂停新增风险',
  RECONCILE:'对账', RECOVERY_RECONCILED:'恢复核对', RISK_CLEARED:'风险解除',
  INVENTORY_EXHAUSTED:'库存不足', STOPPED:'停止新增风险', RESERVATION:'资金预留',
};

function facts(items) {
  return `<dl class="ops-facts">${items.map(([key,value]) => `<div><dt>${esc(key)}</dt><dd>${esc(value ?? '待核对')}</dd></div>`).join('')}</dl>`;
}

function chronology(events) {
  const keys = new Set();
  const unique = events.filter(row => {
    if (!Object.hasOwn(eventNames,row.type)) return false;
    const key = row.dedupeKey || row.id;
    if (keys.has(key)) return false;
    keys.add(key);
    return true;
  });
  if (!unique.length) return empty('暂无订单进展');
  const chronological = unique.slice().sort((a,b) => String(a.at ?? '').localeCompare(String(b.at ?? '')));
  return `<ol class="ops-timeline" data-testid="execution-timeline">${chronological.map(row => `
    <li><div><strong>${esc(eventNames[row.type])}</strong>
      <span>${esc(time(row.at))}</span></div></li>`).join('')}</ol>`;
}

function heading(title, note, back, extra = '') {
  return `<header class="ops-heading"><div>${back ?? ''}<h1>${esc(title)}</h1>${note ? `<p>${esc(note)}</p>` : ''}</div>${extra}</header>`;
}

function groupList(snapshot, groups) {
  if (!groups.length) return snapshot.production
    ? snapshot.production.nativeOrders == null && snapshot.production.acceptanceOrders == null
      ? empty('执行组明细暂不可用', '等待受保护原生账本。') : empty('暂无匹配的执行组')
    : empty('暂无匹配的执行组', '调整筛选，或等待平台提供可关联的模拟事实。');
  return `<ul class="ops-list">${newest(groups).map(row => `<li>
    <div class="execution-group-name"><span class="viz-tile">${icon('orders')}</span>
      <span><strong>${link(row.summary ?? row.id, path('group', row.id))}</strong>
      <small>${esc(label(snapshot,row.instanceId))}</small></span></div>
    <div>${badge(row.status)}<small>${esc(time(row.at))}</small></div>
  </li>`).join('')}</ul>`;
}

function execution(ctx) {
  const s = ctx.snapshot;
  const filters = ctx.state.executionFilters ?? {};
  const groups = records(s,'groups').filter(row =>
    (!filters.strategy || row.instanceId === filters.strategy) &&
    (!filters.query || `${row.id} ${row.summary ?? ''} ${row.version ?? ''}`.toLowerCase().includes(filters.query.toLowerCase())));
  const groupIds = new Set(groups.map(row => row.id));
  const orders = records(s,'orders').filter(row => (!filters.strategy || row.instanceId === filters.strategy) &&
    (!filters.query || groupIds.has(row.groupId) ||
      [row.id, row.venueOrderId, row.instrument, row.source].some(value => value?.toLowerCase().includes(filters.query.toLowerCase()))));
  const fillGroupIds = filters.query || filters.strategy ? new Set([...groupIds, ...orders.map(row => row.groupId)]) : null;
  return `${heading('交易记录','')}
    <form class="ops-filters" data-execution-filter>
      <label>策略实例<select name="strategy"><option value="">全部策略</option>${records(s,'strategies').map(row =>
        `<option value="${esc(row.id)}"${filters.strategy === row.id ? ' selected' : ''}>${esc(row.name)}</option>`).join('')}</select></label>
      <label>搜索交易记录<input name="query" type="search" value="${esc(filters.query ?? '')}" placeholder="交易品种、订单号或执行组"></label>
      <button type="submit" class="button">筛选</button>
    </form>
    ${s.production ? panel('OpenAI 账本概况', facts([
      ['未完成订单', s.production.ordersCount], ['生产账本成交笔数', s.production.fillsCount],
      ['持续生产订单记录', s.production.nativeOrders],
      ...(s.production.showAcceptanceLedger ? [['一次性真实验收订单记录', s.production.acceptanceOrders]] : []),
      ['未完成双腿状态', s.production.pending?.state], ['已确认首腿成交数量', s.production.pending?.confirmedFirstFill],
      ['未对冲数量', s.production.exposureQty],
      ...s.production.fees.map(row => [`${row.name} 累计原币手续费`, row.value]),
    ]) + link('查看 OpenAI 生产详情', '/openai')) : ''}
    ${s.production ? fillTimeline(null, s, fillGroupIds) : ''}
    ${panel('执行组', groupList(s,groups), {className:'execution-groups'})}
    ${s.production ? panel('逐笔订单', orderList(newest(orders))) : ''}`;
}

function firstLegDetails(selection) {
  const venue = { gate: "Gate", bitget: "Bitget" };
  const reason = { GATE_TIE: "两边覆盖倍数相差不超过 10%，Gate 优先", THINNER_DEPTH: "限价内的深度覆盖倍数更低" };
  if (!selection) return '<p class="ops-note">该订单组暂无首腿选择记录。</p>';
  return facts([
    ['Gate 深度覆盖倍数', `${fmt(selection.coverage.gate)} 倍`],
    ['Bitget 深度覆盖倍数', `${fmt(selection.coverage.bitget)} 倍`],
    ['首腿交易所', venue[selection.venue]], ['选择原因', reason[selection.reason]],
  ]);
}

function hedgeTimingDetails(timing) {
  const interval = value => Number.isSafeInteger(value) && value >= 0 ? `${value} 毫秒` : null;
  const confirmation = { SUBMIT_RESPONSE: '交易所下单回执', ORDER_QUERY: '事后查询原单', PENDING: '待核对' };
  return facts([
    ['首腿最后一笔成交 → 补腿提交', interval(timing.firstFillToSubmitMs)],
    ['补腿提交 → 交易所回执', interval(timing.submitToAckMs)],
    ['首腿成交 → 交易所回执', interval(timing.firstFillToAckMs)],
    ['挂单确认来源', confirmation[timing.confirmation]],
  ]) + '<p class="ops-note">成交采用交易所时间，补腿提交采用本机发送前审计时间。</p>';
}

function groupState(snapshot, row, recovery) {
  const pending = recovery ? snapshot.production.pending : null;
  const observed = snapshot.production?.originalObservation;
  const history = observed?.group === row.id ? observed : null;
  if (!pending && history) return panel('上次原组观测', facts([
    ['首腿与原单', history.note], ['观测时间', time(history.observedAtMs) + ' 北京时间'],
    ...(history.failure ? [[history.failure.scope === 'GROUP' ? '本组原单查询' : '后台查询 · 归属待核对', `${history.failure.venue === 'gate' ? 'Gate' : 'Bitget'} · HTTP ${history.failure.httpStatus} · ${time(history.failure.atMs)} 北京时间`]] : []),
    ['当前挂单与敞口', '等待新的交易所核对结果。'],
  ]));
  const staleGroup = row.status === 'RECOVERY_REQUIRED' && !pending;
  const owner = {SYSTEM:'交易后台', USER:'人工接管', WAITING:'等待处理'}[recovery?.controlledBy];
  let next = '查看本组订单与核对记录。';
  if (recovery?.controlledBy === 'USER') next = '核对原单和实际敞口。完成处理后可将本组交回后台。';
  else if (recovery?.controlledBy === 'SYSTEM') next = '跟踪原单回执与配平进度。';
  else if (pending && recovery?.legacyControls) next = '打开原单核对，查看交易所回执及本机可用的处置。';
  else if (pending) next = '核对原单与成交，按本组可用操作继续处理。';
  else if (staleGroup) next = '核对最新后台状态与原单回执。';
  const exposure = pending && pending.state !== 'ORIGINAL_ORDER_UNKNOWN' && snapshot.production.exposureQty != null
    ? `${snapshot.production.exposureQty} OPENAI` : null;
  return panel('当前事实与下一步', facts([
    ['状态', pending ? m4PendingPairNote(pending) : staleGroup ? '账本记录待恢复。当前进度待核对。' : statusLabel(row.status)],
    ['处理方', owner ?? (pending || staleGroup ? '待核对' : row.dataset === 'production' ? '生产原生账本' : null)],
    ...(pending ? [['已核实净敞口', exposure]] : []),
    ...(history ? [['首腿观测时间', time(history.observedAtMs) + ' 北京时间']] : []),
    ...(history?.failure ? [[history.failure.scope === 'GROUP' ? '本组原单查询' : '后台查询 · 归属待核对',
      `${history.failure.venue === 'gate' ? 'Gate' : 'Bitget'} · HTTP ${history.failure.httpStatus} · ${time(history.failure.atMs)} 北京时间`]] : []),
    ['下一步', next],
  ]));
}

function group(ctx, route) {
  const s = ctx.snapshot;
  const candidate = s.mode === 'PRODUCTION' ? s.production?.recovery : null;
  const recovery = candidate?.group === route.id ? candidate : null;
  const observed = s.mode === 'PRODUCTION' && s.production?.originalObservation?.group === route.id ? s.production.originalObservation : null;
  const row = recovery || observed ? records(s,'groups').find(item => item.id === route.id && item.dataset === 'production') ?? {
    id: route.id, instanceId: recovery?.instanceId ?? 'm4-openai-spot', status: recovery ? 'RECOVERY_REQUIRED' : 'UNKNOWN',
    source: s.source, at: s.asOf ?? observed?.observedAtMs, dataset: 'production',
  } : find(s,'groups',route.id);
  const back = link('返回交易记录','#records');
  const recent = s.mode === 'PRODUCTION' && ctx.liveControlSupported === true &&
    lastM4GroupRequest(route.id,s.production?.recentGroupRequests);
  const receiptButton = recent ? `<button class="button" type="button" data-open-live data-live-group="${esc(route.id)}">查看本次操作回执</button>` : '';
  if (!row && recent) return heading('执行组操作回执', '执行组详情等待账本更新。可按本次操作的请求号核对回执。', back) + receiptButton;
  if (!row) return heading('执行组未收录','当前快照缺少此执行组。',back) + empty('没有可核对的记录');
  const orders = records(s,'orders').filter(item => (!row.dataset || item.dataset === row.dataset) &&
    (item.groupId === row.id || (row.orderIds ?? []).includes(item.id)));
  const events = records(s,'events').filter(item => item.groupId === row.id || (row.eventIds ?? []).includes(item.id));
  const intent = find(s,'intents',row.intentId);
  const alerts = records(s, 'incidents').filter(alert => incidentGroup(s, alert) === row.id);
  const canOpenRecovery = ctx.liveControlSupported === true && (observed || recovery &&
    (recovery.canCheckOriginal || recovery.canTakeOver || recovery.canResumeHedge || recovery.controlledBy === 'USER'));
  return `${heading('执行组详情', `${label(s,row.instanceId)} · ${row.summary ?? row.id}`,back,
    row.instanceId ? link('策略工作台',path('strategy',row.instanceId)) : '')}
    <div class="ops-inline">${badge(row.status)}${meta(row.source,row.at,row.dataStatus)}
      ${canOpenRecovery ? `<button class="button" type="button" data-open-live data-live-group="${esc(row.id)}">${!recovery || recovery.legacyControls ? '查看原单核对' : '查看本组处理'}</button>` : receiptButton}</div>
    ${groupState(s, row, recovery)}
    ${alerts.length ? panel('关联事件', `<ul class="ops-list">${alerts.map(alert =>
      `<li>${link(alert.title,path('incident',alert.id))}${badge(alert.status)}</li>`).join('')}</ul>`) : ''}
    ${intent ? link('查看执行意图',path('intent',intent.id)) : ''}
    ${row.firstLegSelection ? `<details class="ops-disclosure"><summary>首腿选择</summary>${firstLegDetails(row.firstLegSelection)}</details>` : ''}
    ${row.hedgeTiming ? `<details class="ops-disclosure"><summary>实际下单耗时</summary>${hedgeTimingDetails(row.hedgeTiming)}</details>` : ''}
    ${panel('组内订单', orderList(orders) + (row.realizedPnlUsdt != null ? facts([['已实现净收益 USDT',row.realizedPnlUsdt]]) : ''))}
    ${panel('组内时间线', chronology(events))}`;
}

function intent(ctx, route) {
  const s = ctx.snapshot;
  const row = find(s,'intents',route.id);
  if (!row) return heading('执行意图未收录','当前快照缺少此意图的原文。',link('返回交易记录','#records'));
  const orders = records(s,'orders').filter(item => item.groupId === row.groupId);
  const back = row.groupId ? link('返回执行组',path('group',row.groupId)) : link('返回交易记录','#records');
  return `${heading('执行意图', row.title ?? row.id,back)}
    <div class="ops-inline">${badge(row.status)}${meta(row.source,row.at,row.dataStatus)}</div>
    ${panel('为什么执行', `<p>${esc(row.reason ?? '原因尚未提供')}</p>${facts([['策略版本',row.version]])}`)}
    ${panel('关联订单', orderList(orders))}`;
}

function orderList(orders) {
  if (!orders.length) return empty('暂无关联订单','执行事实尚未提供或当前范围没有原生订单。');
  return `<ul class="ops-list">${orders.map(row => `<li><div>
    <strong>${link([row.venue,row.instrument].filter(Boolean).join(' · ') || '查看订单',path('order',row.id))}</strong>
    <small>${row.leg ? '腿 ' + esc(row.leg) + ' · ' : ''}${esc(row.dataset ? row.source : row.account ?? '账户待核对')} · ${esc(row.side ?? '方向待核对')} · 已成交 ${fmt(row.filledQty)}</small>
    </div><div>${badge(row.status)}<small>${esc(time(row.at))}</small></div></li>`).join('')}</ul>`;
}

function order(ctx, route) {
  const s = ctx.snapshot;
  const row = find(s,'orders',route.id);
  if (!row) return heading('订单未收录','当前快照缺少可核对的订单事实。',link('返回交易记录','#records'));
  const events = records(s,'events').filter(item => item.orderId === row.id || (row.eventIds ?? []).includes(item.id));
  const keys = new Set();
  const fills = records(s,'fills').filter(item => {
    if (item.orderId !== row.id || keys.has(item.tradeId || item.id)) return false;
    keys.add(item.tradeId || item.id);
    return true;
  });
  return `${heading('订单与成交', `${row.venue ?? '市场待核对'} · ${row.instrument ?? '标的待核对'} · ${label(s,row.instanceId)}`,
    link('返回执行组',row.groupId ? path('group',row.groupId) : '#records'))}
    <div class="ops-inline">${badge(row.status)}${meta(row.source,row.at,row.dataStatus)}</div>
    ${panel('订单事实', `${facts([['方向',({BUY:'买入',SELL:'卖出'})[row.side] ?? row.side],
      ['账户',row.account],['执行腿',row.leg],['类型',[row.orderType, row.policy].filter(Boolean).join(' ') || null],
      ['委托数量',fmt(row.quantity)],['确认成交数量',fmt(row.filledQty)],
      ['限价',fmt(row.limitPrice)]])}<details class="ops-disclosure"><summary>查看订单编号</summary>${facts([
        [row.dataset ? '订单别名' : '客户端订单号',row.id],[row.dataset ? '交易所订单别名' : '模拟市场订单号',row.venueOrderId],
        ['策略版本',row.version]])}</details>`)}
    ${panel('成交回报', fills.length ? `<div class="ops-table-wrap"><table class="ops-table" data-testid="order-fills">
      <thead><tr><th>成交号</th><th>数量</th><th>价格</th><th>手续费</th><th>时间</th></tr></thead>
      <tbody>${fills.map(fill => `<tr><td>${esc(fill.tradeId ?? fill.id)}</td><td>${fmt(fill.qty)}</td>
        <td>${fmt(fill.price)}</td><td>${fill.fees?.length ? fill.fees.map(fee =>
          `${esc(fee.amount)} ${esc(fee.currency)}${fee.valueUsdt == null || fee.currency === 'USDT' ? '' :
            `（折合 ${fmt(fee.valueUsdt, 'USDT', 8)}）`}`).join(' / ') :
          fill.feeCurrency ? fmt(fill.fee, fill.feeCurrency) : '待核对'}</td>
        <td>${esc(time(fill.at))}</td></tr>`).join('')}</tbody></table></div>` : empty('暂无已确认成交'))}
    ${panel('订单进展', chronology(events))}`;
}

export const views = {records: execution, group, intent, order};
const boundForms = new WeakSet();

export function bind(ctx, root) {
  const filter = root.querySelector('[data-execution-filter]');
  if (!filter || boundForms.has(filter)) return;
  boundForms.add(filter);
  filter.addEventListener('submit', event => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    ctx.state.executionFilters = {strategy: String(form.get('strategy') ?? ''),
      query: String(form.get('query') ?? '').trim().slice(0,120)};
    ctx.render();
  });
}
