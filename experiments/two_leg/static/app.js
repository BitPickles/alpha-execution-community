'use strict';

const app = document.getElementById('app');
const feedback = document.getElementById('feedback');
const dialogElement = document.getElementById('action-dialog');
if (!app || !feedback || !(dialogElement instanceof HTMLDialogElement)) {
  throw new Error('离线工作台的页面结构不完整。');
}
const dialog = dialogElement;
const venueNames = {binance: 'Binance', bitget: 'Bitget', gate: 'Gate', hyperliquid: 'Hyperliquid', aster: 'Aster'};
const kindNames = {FUNDING: '资金费率套利', SPREAD: '价差套利'};
const productNames = {SPOT: '现货', PERP: '永续', PERPETUAL: '永续', LINEAR: '线性永续'};
const statusNames = {
  DRAFT: '草稿', WAIT_OPEN: '等待开仓机会', WAITING_OPEN: '等待开仓机会', WAITING: '等待机会',
  OPENING: '开仓执行', WAIT_HEDGE: '配平等待', HEDGE_WAIT: '配平等待', HOLDING: '持仓',
  WAIT_CLOSE: '等待平仓机会', WAITING_CLOSE: '等待平仓机会', CLOSING: '平仓执行',
  RECONCILE_REQUIRED: '等待对账', RECOVERY_REQUIRED: '等待对账', RECOVERING: '对账中',
  PAUSED: '已暂停', BLOCKED: '待人工处理', FAULT: '待人工处理', DONE: '已完成', COMPLETE: '已完成',
};
const actions = {
  CONFIRM: ['确认模拟开仓', '确认后进入等待机会。仅当行情和风险校验通过时，模拟程序才创建首腿。'],
  PAUSE: ['暂停开仓', '暂停新增开仓，已有订单和待配平风险仍由本地程序跟踪。'],
  RESUME: ['恢复开仓', '恢复前仍须通过订单和仓位核对。'],
  END_OPEN: ['结束开仓', '停止新增开仓，先收尾并核对已发生的交易，再进入持仓。'],
  CLOSE: ['开始平仓', '先确认未完成开仓订单和实际仓位。反向价差达到本次独立门槛后才允许新的平仓首腿。'],
  RECONCILE: ['重新对账', '读取本地回放提供的订单、余额和仓位核对证据。状态仍不明时继续保护。'],
  BUDGET: ['修改阶段补救预算', '新额度只适用于当前阶段，且不得低于已用和预留金额。开仓与平仓预算单独授权。'],
};
const scenarios = {
  advance: '推进一轮回放', adverse: '模拟盘口变差', restore: '恢复模拟盘口',
  funding: '回放资金费结算', disconnect: '模拟断线',
};
const faultScenarios = {
  first_partial: '首腿部分成交', hedge_partial: '配平部分成交', late_cancel: '撤单迟到成交',
  unknown_submit: '提交结果未知', duplicate: '重复成交回报', stale: '过旧行情', thin: '盘口深度不足',
};

let state = null;
let unavailable = false;
let busy = false;

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (char) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'})[char]);
}

function numeric(value) {
  if ((typeof value !== 'string' && typeof value !== 'number') || String(value).trim() === '') return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function formatted(value, digits = 4) {
  const number = numeric(value);
  return number === null ? '数据缺失' : new Intl.NumberFormat('zh-CN', {maximumFractionDigits: digits}).format(number === 0 ? 0 : number);
}

function money(value, currency = 'USDT') {
  return numeric(value) === null ? '数据缺失' : `${formatted(value)} ${currency === 'USD' ? 'USD' : 'USDT'}`;
}

function signed(value, digits = 4) {
  return numeric(value) === null ? '数据缺失' : `${numeric(value) > 0 ? '+' : ''}${formatted(value, digits)}`;
}

function bp(value) {
  const number = numeric(value);
  return number === null ? '数据缺失' : `${signed(value)} BP · ${signed(number / 100, 6)}%`;
}

function date(value) {
  if (value === null || value === undefined || value === '') return '数据缺失';
  const number = numeric(value);
  const timestamp = number === null ? Date.parse(value) : number * (number < 1e12 ? 1000 : 1);
  return Number.isFinite(timestamp) ? new Intl.DateTimeFormat('zh-CN', {
    dateStyle: 'short', timeStyle: 'medium', timeZone: 'Asia/Shanghai',
  }).format(timestamp) : '数据缺失';
}

function inputDate(value) {
  if (!value) return '';
  const number = numeric(value);
  const timestamp = number === null ? Date.parse(value) : number * (number < 1e12 ? 1000 : 1);
  return Number.isFinite(timestamp) ? new Date(timestamp + 8 * 3600 * 1000).toISOString().slice(0, 16) : '';
}

function notify(message, success = false, target = feedback) {
  target.textContent = message;
  target.hidden = !message;
  target.classList.toggle('success', success);
}

/** @param {string} path @param {object} [payload] */
async function request(path, payload) {
  /** @type {RequestInit} */
  const options = payload === undefined ? {cache: 'no-store'} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload), cache: 'no-store',
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(data?.error?.message || data?.error || `请求失败（${response.status}）`);
  if (data?.mode !== 'OFFLINE_REPLAY') {
    state = null;
    unavailable = true;
    if (dialog.open) dialog.close();
    render();
    throw new Error('无法确认当前是离线模拟环境。');
  }
  state = data;
  unavailable = false;
}

async function mutate(path, payload, success, after, errorTarget = feedback) {
  if (busy || !state) return;
  busy = true;
  notify('', false, errorTarget);
  const buttons = [...document.querySelectorAll('button')].filter((button) => !button.disabled);
  for (const button of buttons) button.disabled = true;
  try {
    await request(path, payload);
    if (after) after();
    notify(success, true);
    render();
  } catch (error) {
    notify(error instanceof Error ? error.message : '请求失败，请重试。', false, errorTarget);
  } finally {
    busy = false;
    for (const button of buttons) button.disabled = false;
  }
}

function route() {
  const value = location.hash.slice(1);
  return ['overview', 'create', 'detail'].includes(value) ? value : 'overview';
}

function setRoute(page) {
  if (location.hash !== `#${page}`) location.hash = page;
  else render();
}

function isDone(plan) {
  return ['DONE', 'COMPLETE', 'COMPLETED'].includes(plan?.status);
}

function isClosing(plan) {
  return plan?.phase === 'CLOSE' || Boolean(plan?.closing);
}

function planStatusLabel(plan) {
  return statusNames[plan?.status] ?? plan?.status ?? '未创建';
}

function statePill(plan) {
  const warn = plan?.paused || ['WAIT_HEDGE', 'HEDGE_WAIT', 'RECONCILE_REQUIRED', 'RECOVERY_REQUIRED', 'BLOCKED', 'FAULT'].includes(plan?.status);
  return `<span class="pill${warn ? ' pill-warn' : ''}">${esc(planStatusLabel(plan))}${plan?.paused && plan.status !== 'PAUSED' ? ' · 已暂停' : ''}</span>`;
}

function side(value) {
  return String(value).toUpperCase() === 'BUY' ? '买入' : String(value).toUpperCase() === 'SELL' ? '卖出' : '方向缺失';
}

function reverse(value) {
  return String(value).toUpperCase() === 'BUY' ? 'SELL' : String(value).toUpperCase() === 'SELL' ? 'BUY' : null;
}

function direction(plan, closing = false) {
  if (!plan?.legs?.A || !plan?.legs?.B) return '方向缺失';
  return ['A', 'B'].map((key) => `${key} ${side(closing ? reverse(plan.legs[key].side) : plan.legs[key].side)}`).join(' / ');
}

function marketName(leg) {
  return `${venueNames[leg.venue] ?? leg.venue ?? '交易所缺失'} · ${productNames[leg.product] ?? leg.product ?? '产品缺失'} · ${leg.symbol ?? '标的缺失'}`;
}

function legs(plan) {
  return `<ul class="leg-list">${['A', 'B'].map((key) => {
    const leg = plan.legs?.[key];
    return `<li class="leg-row"><span class="leg-code">${key}</span><strong>${esc(leg ? marketName(leg) : '市场数据缺失')}</strong>${leg ? `<span class="leg-meta">${esc(side(leg.side))} · ${esc(leg.account ?? '账户缺失')}</span>` : ''}</li>`;
  }).join('')}</ul>`;
}

function heading(section, title, copy, action = '') {
  return `<header class="page-heading"><div><p class="eyebrow">${esc(section)}</p><h1>${esc(title)}</h1><p class="description">${esc(copy)}</p></div>${action}</header>`;
}

function facts(rows) {
  return `<dl class="facts">${rows.map(([label, value]) => `<div><dt>${esc(label)}</dt><dd class="num">${esc(value)}</dd></div>`).join('')}</dl>`;
}

function summary(label, value, copy) {
  return `<section class="summary-card"><p class="label">${esc(label)}</p><strong>${esc(value)}</strong>${copy ? `<small>${esc(copy)}</small>` : ''}</section>`;
}

function progress(plan) {
  const current = numeric(plan.matched_open_usdt);
  const target = numeric(plan.target_usdt);
  const percent = current !== null && target > 0 ? Math.min(100, Math.max(0, current / target * 100)) : null;
  return `<div class="progress-block"><div class="progress-label"><span class="quiet">单边开仓配平</span><strong class="num">${money(plan.matched_open_usdt)} / ${money(plan.target_usdt)}</strong></div><progress aria-label="单边开仓配平进度" max="100"${percent === null ? '' : ` value="${percent}"`}></progress></div>`;
}

function coverageText(value) {
  const number = numeric(value);
  if (number === null || number < 0 || number > 1) return '盘口覆盖数据缺失';
  if (number === 0) return '当前盘口无法按限制退出 · 覆盖 0%';
  return number < 1 ? `部分可按当前盘口退出 · 覆盖 ${formatted(number * 100, 2)}%` : '当前盘口估算覆盖 100%';
}

function alert(plan) {
  return plan?.reason ? `<div class="alert">${esc(plan.reason)}</div>` : '';
}

function overview() {
  const plan = state.plan;
  const exit = state.accounting?.exit;
  const history = Array.isArray(state.history) ? state.history : [];
  const create = !plan || isDone(plan) || plan.status === 'DRAFT';
  const action = create ? `<a class="button primary" href="#create">${plan?.status === 'DRAFT' ? '编辑草案' : '创建计划'}</a>` : '<a class="button primary" href="#detail">查看计划</a>';
  return `${heading('01 / 计划总览', '双腿交易计划', '跟踪开仓、配平、持仓与人工平仓。所有操作仅进入本地模拟。', action)}
    <div class="overview-grid grid section">
      ${plan ? `<section class="panel"><div class="panel-heading"><h2>${esc(plan.name)}</h2>${statePill(plan)}</div>
      <p class="note">${esc(kindNames[plan.kind] ?? plan.kind ?? '策略类型缺失')}</p><div class="divider">${legs(plan)}</div>
      <div class="divider">${progress(plan)}</div>${plan.reason ? `<div class="divider">${alert(plan)}</div>` : ''}
      <div class="buttons card-action"><a class="button" href="#detail">查看详情</a><button class="button" type="button" data-refresh>刷新状态</button></div></section>` :
      `<section class="panel empty"><h2>暂无交易计划</h2><p class="description">从草案开始。确认后才会进入本地模拟队列。</p><a class="button primary" href="#create">建立第一份草案</a></section>`}
      <aside class="panel"><div class="panel-heading"><h2>执行边界</h2><span class="pill">本机回放</span></div>
      ${facts([['未结束计划', '最多 1 个'], ['分组上限', '200 USDT'], ['杠杆上限', '1 倍'], ['自动退出', '关闭'], ['交易所连接', '离线']])}</aside>
    </div>
    ${plan ? `<div class="grid grid-three section">${summary('未配平数量', plan.group ? formatted(plan.group.unpaired_qty, 10) : '无执行组', plan.group ? `首腿 ${plan.group.first ?? '待核对'} · 组 ${plan.group.id ?? '待核对'}` : '')}${summary('阶段补救预算', money(plan.budgets?.[plan.phase]?.used), '已使用额度，含已成交让利')}${summary('现在退出预计净收益', money(exit?.net, state.accounting?.currency ?? state.accounting?.display_currency ?? plan.display_currency), coverageText(exit?.coverage))}</div>` : ''}
    ${history.length ? `<section class="panel section"><div class="panel-heading"><h2>已结束计划</h2></div><div class="table-scroll"><table><thead><tr><th>计划</th><th>策略</th><th>状态</th></tr></thead><tbody>${history.slice(-10).reverse().map((row) => `<tr><td>${esc(row.name ?? row.id ?? '计划信息缺失')}</td><td>${esc(kindNames[row.kind] ?? row.kind ?? '数据缺失')}</td><td>${esc(planStatusLabel(row))}</td></tr>`).join('')}</tbody></table></div></section>` : ''}`;
}

function optionList(values, selected) {
  return Object.entries(values).map(([value, name]) => `<option value="${esc(value)}"${value === selected ? ' selected' : ''}>${esc(name)}</option>`).join('');
}

function input(label, name, value, hint = '', attrs = '') {
  return `<label class="field" for="${name}"><span>${esc(label)}</span><input id="${name}" name="${name}" value="${esc(value)}" ${attrs}>${hint ? `<small>${esc(hint)}</small>` : ''}</label>`;
}

function select(label, name, values, value) {
  return `<label class="field" for="${name}"><span>${esc(label)}</span><select id="${name}" name="${name}">${optionList(values, value)}</select></label>`;
}

function legFields(key, leg) {
  return `<fieldset class="panel"><legend>腿 ${key}</legend><div class="field-grid">
    ${select('交易所标签', `${key}-venue`, venueNames, leg?.venue ?? (key === 'A' ? 'binance' : 'bitget'))}
    ${select('产品', `${key}-product`, {SPOT: '现货', PERP: '永续'}, leg?.product ?? (key === 'A' ? 'SPOT' : 'PERP'))}
    ${input('模拟账户标识', `${key}-account`, leg?.account ?? `sim-${key.toLowerCase()}`, '请使用本地回放账户标识。', 'required maxlength="40"')}
    ${input('交易对 / 计价单位', `${key}-symbol`, leg?.symbol ?? 'BTC/USDT', '例如 BTC/USDT。', 'required maxlength="40"')}
    ${select('开仓方向', `${key}-side`, {BUY: '买入', SELL: '卖出'}, String(leg?.side ?? (key === 'A' ? 'BUY' : 'SELL')).toUpperCase())}
    </div></fieldset>`;
}

function ruleFields(prefix, rules = {}, market) {
  const open = prefix === 'open';
  const stage = open ? '开仓' : '平仓';
  const budgetEnabled = numeric(rules.rescue_usdt) > 0;
  const floorEnabled = rules.floor_enabled !== false;
  const edge = rules.edge_bp ?? (!open ? market?.close_bp ?? '' : '');
  const quoteHint = numeric(market?.suggested_close_floor_bp) === null ? '' : `当前反向盘口参考 ${bp(market.suggested_close_floor_bp)}。`;
  return `<fieldset><legend>${stage}阈值与预算</legend><div class="field-grid">
    ${input(`${stage}价差门槛 E_${prefix}（BP）`, `${prefix}-edge`, edge, '允许正、零、负值。按此阶段的买卖方向解释。', 'required inputmode="decimal" maxlength="20" data-bp')}
    ${input(`${stage}最低配平线 F_${prefix}（BP）`, `${prefix}-floor`, rules.floor_bp ?? '', `请填写独立的配平底线。关闭硬线后仍作为预算参考。${quoteHint}`, 'required inputmode="decimal" maxlength="20" data-bp')}
    </div><p class="note" data-threshold-preview="${prefix}"></p>
    <div class="checks"><label class="check"><input type="checkbox" name="${prefix}-floor-enabled"${floorEnabled ? ' checked' : ''}>启用最低配平线</label><label class="check"><input type="checkbox" name="${prefix}-rescue-enabled"${budgetEnabled ? ' checked' : ''} data-budget-toggle="${prefix}">授权本阶段补救预算</label></div>
    <div class="field-grid">${input(`${stage}累计补救预算（USDT）`, `${prefix}-rescue`, budgetEnabled ? rules.rescue_usdt : '', '仅用于首腿成交后的配平，同时受单次 1% 限制。', `inputmode="decimal" maxlength="20"${budgetEnabled ? ' required' : ' disabled'}`)}</div></fieldset>`;
}

function createPage() {
  const current = state.plan;
  if (current && current.status !== 'DRAFT' && !isDone(current)) {
    return `${heading('02 / 创建计划', '已有未结束计划', '持仓、等待与执行均占用唯一的计划名额。')}<section class="panel empty"><h2>${esc(current.name)}</h2>${statePill(current)}<a class="button primary" href="#detail">返回当前计划</a></section>`;
  }
  const plan = current?.status === 'DRAFT' ? current : null;
  return `${heading('02 / 创建计划', plan ? '编辑计划草案' : '创建计划草案', '选择两腿市场、方向和开仓授权。保存草案后可单独确认模拟开仓。')}
    <form id="plan-form">
      <section class="panel section"><div class="panel-heading"><h2>计划设置</h2><span class="pill">草稿</span></div><div class="field-grid">
        ${input('计划名称', 'plan-name', plan?.name ?? '', '', 'required maxlength="60"')}
        ${select('套利类型', 'plan-kind', kindNames, plan?.kind ?? 'FUNDING')}
        ${input('单边目标成交额（USDT）', 'target-usdt', plan?.target_usdt ?? '', '实际配平的一条腿金额。', 'required inputmode="decimal" maxlength="20"')}
        ${input('单组最大成交额（USDT）', 'tranche-usdt', plan?.tranche_usdt ?? '200', '上限 200，允许小于上限的有效订单。', 'required inputmode="decimal" maxlength="20"')}
        ${select('收益展示币种', 'display-currency', {USDT: 'USDT', USD: 'USD'}, plan?.display_currency ?? 'USDT')}
        ${input('有效期（北京时间，可选）', 'expires-at', inputDate(plan?.expires_at), '留空时无时间截止。', 'type="datetime-local"')}
      </div></section>
      <div class="grid grid-two section">${legFields('A', plan?.legs?.A)}${legFields('B', plan?.legs?.B)}</div>
      <section class="panel section">${ruleFields('open', plan?.opening)}<p class="note divider">自动退出关闭。价格门槛按可成交价差计算，手续费计入收益。</p></section>
      <div class="buttons section"><button class="button primary" type="submit">保存草案</button><a class="button" href="#overview">返回总览</a></div>
    </form>`;
}

function budgetTable(plan) {
  return `<div class="table-scroll"><table><thead><tr><th>阶段</th><th>授权</th><th>已用</th><th>预留</th><th>可用</th></tr></thead><tbody>${['OPEN', 'CLOSE'].map((phase) => {
    const budget = plan.budgets?.[phase];
    const cap = numeric(budget?.cap);
    const used = numeric(budget?.used);
    const reserved = numeric(budget?.reserved);
    const available = cap !== null && used !== null && reserved !== null ? cap - used - reserved : null;
    return `<tr><th scope="row">${phase === 'OPEN' ? '开仓' : '平仓'}</th><td>${money(cap)}</td><td>${money(used)}</td><td>${money(reserved)}</td><td>${money(available)}</td></tr>`;
  }).join('')}</tbody></table></div>`;
}

function estimate(plan, account) {
  const exit = account.exit ?? {};
  const currency = (account.currency ?? account.display_currency ?? plan.display_currency) === 'USD' ? 'USD' : 'USDT';
  const value = (number) => money(number, currency);
  const forecast = account.predicted_funding;
  const forecastAmount = typeof forecast === 'object' ? forecast?.amount_usdt ?? forecast?.amount : forecast;
  const forecastBp = typeof forecast === 'object' ? forecast?.rate_bp : null;
  const forecastText = [value(forecastAmount), forecastBp === null || forecastBp === undefined ? '' : bp(forecastBp)].filter(Boolean).join(' / ');
  const realized = numeric(account.realized_pnl);
  const unrealized = numeric(account.unrealized_pnl);
  const totalPnl = realized !== null && unrealized !== null ? realized + unrealized : null;
  const partialExit = numeric(exit.coverage) !== null && numeric(exit.coverage) < 1;
  return `<div class="grid grid-two section"><section class="panel"><div class="panel-heading"><h2>已结算与价格盈亏</h2><span class="pill">${currency}</span></div>
    ${facts([['已收资金费', value(account.actual_funding_received)], ['已付资金费', value(account.actual_funding_paid)], ['已实现价格盈亏', value(account.realized_pnl)], ['未实现价格盈亏', value(account.unrealized_pnl)], ['两腿合计价格盈亏', value(totalPnl)], ['Maker 手续费', value(account.fee_maker)], ['Taker 手续费', value(account.fee_taker)], ['借贷成本', value(account.interest)], ['其他成本', value(account.other_cost)]])}
    <div class="divider"><h3>累计已结算资金费率</h3><p class="note">按到账方向分别累计，费率以幅度显示。</p>${facts(['A', 'B'].flatMap((key) => {
      const rates = account.actual_funding_rate_bp?.[key];
      return [[`${key} 腿已收费率`, bp(rates?.received)], [`${key} 腿已付费率`, bp(rates?.paid)]];
    }))}</div>
    <div class="divider"><h3>下一次资金费预测</h3><p class="description">${esc(forecastText)} · 独立于实际收益</p>${facts(['A', 'B'].map((key) => {
      const row = forecast?.per_leg?.[key];
      return [`${key} 腿预测费率 / 金额`, row ? `${bp(row.rate_bp)} / ${value(row.amount)}${row.next_at ? ` · ${date(row.next_at)}` : ''}` : '数据缺失'];
    }))}</div></section>
    <section class="panel"><div class="panel-heading"><h2>现在退出估算</h2><span class="pill">反向盘口</span></div><p class="note${partialExit ? ' warning-text' : ''}">${esc(coverageText(exit.coverage))}</p>
    <p class="note">按两腿当前反向深度的可配平数量估算，覆盖率以较大的腿仓位为基准。</p>
    ${facts([['可配平退出数量（标的单位）', formatted(exit.covered_quantity, 10)], [partialExit ? '覆盖部分毛收益' : '估算毛收益', value(exit.gross)], ['预计退出费用', value(exit.fees)], ['计划估算净收益', value(exit.net)],
      ...(partialExit ? [['覆盖部分扣退出费后', value(exit.covered_open_net_before_booked_costs)]] : [])])}
    <div class="divider"><h3>达到平仓目标时</h3><p class="note">情景预测</p>${facts([['预计毛收益', value(exit.scenario_gross)], ['预计净收益', value(exit.scenario_net)]])}</div></section></div>
    <section class="panel section"><div class="panel-heading"><h2>两腿核算</h2><p class="note">实际开仓价差 ${esc(bp(account.opening_spread_bp))}</p></div>
    <div class="table-scroll"><table><thead><tr><th>市场</th><th>实际开仓均价</th><th>价格盈亏</th><th>Maker 费</th><th>Taker 费</th></tr></thead><tbody>${['A', 'B'].map((key) => {
      const row = account.per_leg?.[key] ?? {};
      return `<tr><th scope="row">${key} · ${esc(plan.legs?.[key] ? marketName(plan.legs[key]) : '市场缺失')}</th><td>${value(row.open_average ?? row.open_price ?? row.open_vwap)}</td><td>${value(row.price_pnl ?? row.unrealized_pnl)}</td><td>${value(row.fee_maker)}</td><td>${value(row.fee_taker)}</td></tr>`;
    }).join('')}</tbody></table></div></section>`;
}

function actionButton(name, primary = false) {
  return `<button class="button${primary ? ' primary' : ''}" type="button" data-action="${name}">${actions[name][0]}</button>`;
}

function eventsTable() {
  const events = Array.isArray(state.events) ? state.events : [];
  return events.length ? `<div class="table-scroll"><table class="recent-events"><thead><tr><th>北京时间</th><th>类型</th><th>记录</th></tr></thead><tbody>${events.slice(-25).reverse().map((event) => `<tr><td>${esc(date(event.time))}</td><td>${esc(event.type ?? '事件')}</td><td>${esc(event.message ?? '内容缺失')}</td></tr>`).join('')}</tbody></table></div>` : '<p class="note">暂无审计事件。</p>';
}

function recordsTable(rows, headers, empty) {
  if (!rows.length) return `<p class="note">${esc(empty)}</p>`;
  return `<div class="table-scroll"><table><thead><tr>${headers.map((label) => `<th>${esc(label)}</th>`).join('')}</tr></thead>
    <tbody>${rows.map((values) => `<tr>${values.map((value) => `<td class="num">${esc(value)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}

function executionRecords(plan) {
  const phase = (value) => value === 'OPEN' ? '开仓' : value === 'CLOSE' ? '平仓' : '阶段缺失';
  const orders = Object.values(plan.orders ?? {}).slice(-20).reverse();
  const fills = (plan.fills ?? []).slice(-20).reverse();
  const cashflows = (plan.cashflows ?? []).slice(-20).reverse();
  return `<section class="panel section"><div class="panel-heading"><h2>订单与逐笔记账</h2><span class="pill">仅模拟记录</span></div>
    <details><summary>订单 · 最近 20 条</summary>${recordsTable(orders.map((order) => [phase(order.phase), order.leg, side(order.side),
      order.policy, formatted(order.quantity, 10), formatted(order.filled_qty, 10), formatted(order.limit_price, 8),
      ({PENDING: '已记意图，待回报', WORKING: '工作中', TERMINAL: '终态已核对', UNKNOWN: '状态未知'})[order.state] ?? order.state,
      order.id]), ['阶段', '腿', '方向', '方式', '委托量', '确认成交量', '原币限价', '订单状态', '订单标识'], '暂无订单。')}</details>
    <details class="divider"><summary>成交 · 最近 20 条</summary>${recordsTable(fills.map((fill) => [date(fill.time), phase(fill.phase),
      fill.leg, side(fill.side), formatted(fill.qty, 10), money(fill.price_usdt), fill.liquidity ?? '数据缺失',
      money(fill.fee_usdt), fill.trade_id]), ['北京时间', '阶段', '腿', '方向', '数量', '折算成交价', '流动性', '实际手续费', '成交标识'], '暂无确认成交。')}</details>
    <details class="divider"><summary>实际现金流 · 最近 20 条</summary>${recordsTable(cashflows.map((row) => [date(row.time), row.leg,
      ({FUNDING: '资金费', BORROW: '借贷成本', OTHER: '其他成本'})[row.kind] ?? row.kind,
      money(row.amount_usdt), row.id]), ['北京时间', '腿', '类型', '实际流入 / 流出', '流水标识'], '暂无实际现金流。')}</details></section>`;
}

function scenarioButtons(options) {
  return `<div class="buttons">${Object.entries(options).map(([value, label]) => `<button class="button" type="button" data-scenario="${value}">${label}</button>`).join('')}</div>`;
}

function thresholdLine(rules, label) {
  if (!rules) return [`${label}阶段阈值`, '待确认'];
  return [`${label} E / F`, `${bp(rules.edge_bp)} / ${bp(rules.floor_bp)}${rules.floor_enabled === false ? '（F 仅用于预算）' : ''}`];
}

function detail() {
  const plan = state.plan;
  if (!plan) return `${heading('03 / 计划详情', '暂无计划详情', '创建草案后可查看状态、模拟成交与收益记录。')}<section class="panel empty"><h2>还没有当前计划</h2><a class="button primary" href="#create">创建计划</a></section>`;
  const draft = plan.status === 'DRAFT';
  const done = isDone(plan);
  const closing = isClosing(plan);
  const holding = plan.status === 'HOLDING';
  const active = !draft && !done;
  const canOpen = active && !holding && !closing && !plan.end_open;
  const market = state.market ?? {};
  const account = state.accounting ?? {};
  return `${heading('03 / 计划详情', plan.name, `${kindNames[plan.kind] ?? plan.kind ?? '类型缺失'} · 本地模拟计划`, statePill(plan))}
    ${plan.reason ? `<section class="section">${alert(plan)}</section>` : ''}
    <div class="grid grid-two section">
      <section class="panel"><div class="panel-heading"><h2>计划与配平</h2></div>${legs(plan)}
        <div class="divider">${progress(plan)}${facts([['单边平仓进度', money(plan.matched_close_usdt)], ['腿 A 当前数量', formatted(plan.position_base?.A, 10)], ['腿 B 当前数量', formatted(plan.position_base?.B, 10)], ['当前组未配平', plan.group ? formatted(plan.group.unpaired_qty, 10) : '无执行组']])}</div></section>
      <section class="panel"><div class="panel-heading"><h2>盘口与阶段阈值</h2></div>
        ${facts([[`开仓可成交价差 · ${direction(plan)}`, bp(market.open_bp)], [`反向平仓可成交价差 · ${direction(plan, true)}`, bp(market.close_bp)], thresholdLine(plan.opening, '开仓'), thresholdLine(plan.closing, '平仓')])}
        <p class="note divider">价差参考最多 0.001 标的单位的模拟盘口深度。实际执行仍按订单大小、深度与交易限制检查。</p>
        ${numeric(plan.opening?.edge_bp) < 0 || numeric(plan.closing?.edge_bp) < 0 ? '<p class="note divider">负 E 为计划允许的价格成本，单独与补救预算核算。</p>' : ''}</section>
    </div>
    <section class="panel section"><div class="panel-heading"><h2>补救预算</h2><span class="pill">开平仓分别授权</span></div>${budgetTable(plan)}${active ? `<div class="buttons card-action">${actionButton('BUDGET')}</div>` : ''}</section>
    <section class="panel section"><div class="panel-heading"><h2>计划操作</h2><span class="pill">自动退出关闭</span></div><div class="buttons">
      ${draft ? `<a class="button" href="#create">编辑草案</a>${actionButton('CONFIRM', true)}` : ''}
      ${canOpen ? `${actionButton(plan.paused ? 'RESUME' : 'PAUSE')}${actionButton('END_OPEN')}` : ''}
      ${active && !closing ? actionButton('CLOSE', true) : ''}${active ? actionButton('RECONCILE') : ''}
      <button class="button" type="button" data-refresh>刷新状态</button></div></section>
    ${estimate(plan, account)}
    ${executionRecords(plan)}
    ${!done && !draft ? `<section class="panel section"><div class="panel-heading"><h2>模拟回放</h2><span class="pill">仅本机</span></div>${scenarioButtons(scenarios)}<details class="divider"><summary>故障场景</summary>${scenarioButtons(faultScenarios)}</details></section>` : ''}
    <section class="panel section"><div class="panel-heading"><h2>审计记录</h2><span class="note">最近 25 条</span></div>${eventsTable()}</section>`;
}

function render() {
  const page = route();
  for (const link of document.querySelectorAll('[data-page]')) {
    if (link.getAttribute('data-page') === page) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (!state) {
    app.innerHTML = unavailable ? '<section class="panel empty"><h1>本地模拟服务暂不可用</h1><p class="description">请确认本机离线工作台服务正在运行。</p><button class="button" type="button" data-refresh>重新连接</button></section>' : '<p class="loading">正在加载本地计划…</p>';
    return;
  }
  app.innerHTML = page === 'create' ? createPage() : page === 'detail' ? detail() : overview();
  const form = document.getElementById('plan-form');
  if (form instanceof HTMLFormElement) updateRules(form, 'open');
}

function exactDecimal(value, name, {min = null, max = null, positive = false} = {}) {
  const text = String(value ?? '').trim();
  const number = numeric(text);
  if (!/^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$/.test(text) || number === null) throw new Error(`${name}请输入有效数字。`);
  if ((min !== null && number < min) || (max !== null && number > max) || (positive && number <= 0)) throw new Error(`${name}超出允许范围。`);
  return text.replace(/^\+/, '');
}

function readRules(form, prefix) {
  const controls = form.elements;
  const budget = controls[`${prefix}-rescue-enabled`].checked;
  return {
    edge_bp: exactDecimal(controls[`${prefix}-edge`].value, 'E 门槛'),
    floor_bp: exactDecimal(controls[`${prefix}-floor`].value, 'F 配平线'),
    floor_enabled: controls[`${prefix}-floor-enabled`].checked,
    rescue_usdt: budget ? exactDecimal(controls[`${prefix}-rescue`].value, '累计补救预算', {positive: true}) : '0',
  };
}

function readPlan(form) {
  const controls = form.elements;
  const name = controls['plan-name'].value.trim();
  const legs = Object.fromEntries(['A', 'B'].map((key) => [key, Object.fromEntries(['venue', 'account', 'product', 'symbol', 'side'].map((field) => [field, controls[`${key}-${field}`].value.trim()]))]));
  if (!name || Object.values(legs).some((leg) => !leg.account || !leg.symbol)) throw new Error('请填写计划名称及两腿账户和交易对。');
  if (legs.A.side === legs.B.side) throw new Error('请选择相反的两腿开仓方向。');
  const plan = {name, kind: controls['plan-kind'].value, legs,
    display_currency: controls['display-currency'].value,
    target_usdt: exactDecimal(controls['target-usdt'].value, '单边目标', {positive: true}),
    tranche_usdt: exactDecimal(controls['tranche-usdt'].value, '单组上限', {max: 200, positive: true}),
    opening: readRules(form, 'open'),
  };
  if (state.plan?.status === 'DRAFT') plan.id = state.plan.id;
  if (controls['expires-at'].value) {
    const timestamp = Date.parse(`${controls['expires-at'].value}:00+08:00`);
    if (!Number.isFinite(timestamp)) throw new Error('请选择有效的截止时间。');
    plan.expires_at = Math.floor(timestamp / 1000);
  }
  return plan;
}

function updateRules(form, prefix) {
  const controls = form.elements;
  if (!controls[`${prefix}-edge`]) return;
  const budget = controls[`${prefix}-rescue-enabled`].checked;
  controls[`${prefix}-rescue`].disabled = !budget;
  controls[`${prefix}-rescue`].required = budget;
  const value = controls[`${prefix}-edge`].value;
  const floor = controls[`${prefix}-floor`].value;
  const preview = form.querySelector(`[data-threshold-preview="${prefix}"]`);
  preview.textContent = `E ${bp(value)}  /  F ${bp(floor)}${numeric(value) < 0 ? ' · 负 E 为计划允许的价格成本。' : ''}${!budget && !controls[`${prefix}-floor-enabled`].checked ? ' · F 和预算均关闭时，首腿保持锁定。' : ''}`;
}

function confirmAction(name) {
  const plan = state?.plan;
  if (!plan || !actions[name] || dialog.open) return;
  const [label, text] = actions[name];
  const budget = plan.budgets?.[plan.phase];
  dialog.innerHTML = `<form id="action-form" data-command="${name}">
    <h2 id="dialog-title">${label}</h2><p class="description">${text}</p>
    ${name === 'CLOSE' ? `<p class="note divider">反向方向 ${esc(direction(plan, true))} · 当前 ${esc(bp(state.market?.close_bp))}</p><div class="divider">${ruleFields('close', {}, state.market)}</div>` : ''}
    ${name === 'BUDGET' ? `<div class="divider"><p class="note">当前授权阶段为${plan.phase === 'CLOSE' ? '平仓' : '开仓'}。已用 ${money(budget?.used)}，预留 ${money(budget?.reserved)}。</p>${input('本阶段新额度（USDT）', 'budget-usdt', budget?.cap ?? '0', '输入 0 可关闭未被使用或预留的补救额度。', 'required inputmode="decimal" maxlength="20"')}</div>` : ''}
    <label class="check"><input type="checkbox" name="confirm" required>我确认在离线模拟中执行此操作</label>
    <div id="dialog-error" class="feedback dialog-error" role="alert" hidden></div>
    <div class="buttons divider"><button class="button" type="button" data-cancel-dialog>返回</button><button class="button primary" type="submit">${label}</button></div>
  </form>`;
  updateRules(dialog.querySelector('form'), 'close');
  dialog.showModal();
}

async function refresh() {
  if (busy) return;
  busy = true;
  try {
    await request('/api/state');
    notify('');
  } catch (error) {
    unavailable = true;
    state = null;
    notify(error instanceof Error ? error.message : '本地服务连接失败。');
  } finally {
    busy = false;
    render();
  }
}

document.addEventListener('click', (event) => {
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.closest('.skip-link')) {
    event.preventDefault();
    document.getElementById('content')?.focus();
    return;
  }
  const button = target.closest('button');
  if (!button || busy) return;
  if (button.hasAttribute('data-refresh')) refresh();
  if (button.hasAttribute('data-cancel-dialog')) dialog.close();
  if (button.dataset.action) confirmAction(button.dataset.action);
  if (button.dataset.scenario) mutate('/api/simulation', {scenario: button.dataset.scenario}, '已更新模拟回放。');
});

document.addEventListener('submit', (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  if (form.id === 'plan-form') {
    event.preventDefault();
    try {
      mutate('/api/plan', readPlan(form), '草案已保存。', () => setRoute('detail'));
    } catch (error) { notify(error.message); }
  }
  if (form.id === 'action-form') {
    event.preventDefault();
    const target = document.getElementById('dialog-error') ?? feedback;
    try {
      const confirm = form.elements.namedItem('confirm');
      if (!(confirm instanceof HTMLInputElement) || !confirm.checked) throw new Error('请明确确认本次离线模拟操作。');
      const action = form.dataset.command;
      const payload = {id: state.plan.id, action, confirm: true};
      if (action === 'CLOSE') payload.closing = readRules(form, 'close');
      if (action === 'BUDGET') payload.budget_usdt = exactDecimal(form.elements['budget-usdt'].value, '本阶段补救预算', {min: 0});
      mutate('/api/action', payload, `已提交${actions[action][0]}请求。`, () => dialog.close(), target);
    } catch (error) { notify(error.message, false, target); }
  }
});

document.addEventListener('input', (event) => {
  const target = event.target;
  if (!(target instanceof HTMLInputElement || target instanceof HTMLSelectElement)) return;
  const form = target.form;
  if (form?.id === 'plan-form') updateRules(form, 'open');
  if (form?.id === 'action-form') updateRules(form, 'close');
});

window.addEventListener('hashchange', render);
refresh();
