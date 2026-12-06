import { dashboardFetch } from './dashboard-auth.mjs';
import { esc } from './ui.mjs';
import {refreshLiveCards} from './live-strategy-cards.mjs';
import {nextRunExpiry,nextRunRead,runReadError} from './strategy-run-status.mjs';
import { balanceBars } from './visuals.mjs';

const prefix = '/api/operations/v1/';
const kinds = { directional: '目标仓位', inventory: '库存价差', paired: '双腿', custom: '自定义' };
const states = { DISABLED: '未启动', RUNNING: '模拟运行中', PAUSED: '已暂停', STOPPED: '已停止' };
const labels = { START: '启动模拟', PAUSE: '暂停新增风险', STOP: '停止模拟策略', RECONCILE: '核对原单',
  END_OPEN: '结束本轮开仓', CLOSE: '模拟平仓', TARGET: '设置目标仓位' };
const reasons = { target_reached:'已达到目标仓位。', bounded_ioc:'正在按限价匹配模拟盘口。',
  reverse_permission_required:'这个实例的参数尚未允许反向持仓。', target_exceeds_budget:'目标仓位超出实例预算。',
  target_below_quantity_increment:'目标数量低于市场数量步长。', exit_signal_can_only_reduce:'退出信号只能减少已有仓位。',
  limit_not_marketable:'等待盘口进入设定限价。', reduce_to_flat_before_reversal:'先归零原持仓，再核对反向建仓条件。',
  below_order_minimum_or_batch_capacity:'剩余数量暂时不满足市场最小单量或单笔额度。', '等待原生执行回报':'正在等待这笔模拟委托的回报。' };
const hash = (route, ...parts) => '#' + [route, ...parts.map(encodeURIComponent)].join('/');
const path = (...parts) => parts.map(encodeURIComponent).join('/');
const versionLink = row => hash('library', row.id, row.version);
const instanceLink = id => hash('strategy', 'workspace:' + id, 'overview');
const anchor = (label, href, cls = 'strategy-link') => `<a class="${cls}" href="${esc(href)}">${esc(label)}</a>`;
const pill = value => `<span class="strategy-tag">${esc(value)}</span>`;
const head = (title, action = '') => `<header class="strategy-heading"><h1>${esc(title)}</h1><div class="strategy-actions">${action}</div></header>`;
const facts = pairs => `<dl class="strategy-facts">${pairs.map(([label, value]) =>
  `<div><dt>${esc(label)}</dt><dd>${esc(value ?? '待核对')}</dd></div>`).join('')}</dl>`;
const tabs = (active, native) => `<nav class="strategy-tabbar" aria-label="策略管理">${[
  ['strategies','我的策略'], ['live-strategies','实盘策略'], ['strategies/instances','模拟实例'],
  ['library','策略库'], ['strategies/research','研究策略目录'], ...(native ? [['strategies/runtime','实盘运行']] : []),
].map(([route,label]) => `<a class="strategy-tab${active === route ? ' is-active' : ''}" ${active === route ? 'aria-current="page"' : ''} href="#${route}">${label}</a>`).join('')}</nav>`;

let page = null;
const requests = new Map();

export function handles({ name, id }) {
  return name === 'library' || name === 'create' || name === 'import' || name === 'strategies' && (!id || id === 'instances')
    || name === 'strategy' && id?.startsWith('workspace:');
}

export function detach() {
  if (!page) return;
  page.controller.abort();
  clearTimeout(page.timer);
  clearTimeout(page.cardExpiry);
  page = null;
}

async function json(s, route, raw) {
  const timeout = AbortSignal.timeout(9500);
  const response = await dashboardFetch(route, { signal:raw === undefined ? AbortSignal.any([s.controller.signal,timeout]) : timeout,
    ...(raw === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:raw}) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(data.error || '策略工作区暂不可用。'),{httpStatus:response.status});
  return data;
}

async function requestKey(s, kind, body) {
  // A lost receipt can be retried after reloading. Store only a content fingerprint and request ID.
  const bytes = new TextEncoder().encode(JSON.stringify([s.ctx.state.route.id, kind, body]));
  const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)),
    byte => byte.toString(16).padStart(2, '0')).join('');
  const name = 'alpha-strategy-request-' + digest;
  let id = requests.get(name);
  try { id ||= sessionStorage.getItem(name); } catch {}
  id ||= crypto.randomUUID();
  requests.set(name, id);
  try { sessionStorage.setItem(name,id); } catch {}
  return { id, done() { requests.delete(name); try { sessionStorage.removeItem(name); } catch {} } };
}

function fail(s, error, form) {
  if (page !== s) return;
  const box = (form ?? s.root).querySelector('[data-workspace-message]');
  if (box) { box.hidden = false; box.textContent = error.message || '暂时无法完成，请重试。'; }
}

function listing(data, view, writable, native) {
  const items = view === 'library' ? data.definitions : data.instances;
  const title = view === 'library' ? '策略库' : '模拟实例';
  const primary = writable ? view === 'library' ? anchor('导入策略包', '#import', 'strategy-button strategy-button--primary')
    : anchor('新建实盘策略','#live-strategies/new','strategy-button strategy-button--primary') + anchor('创建模拟实例','#create','strategy-button') : '';
  const rows = items.map(item => {
    const def = view === 'library';
    const link = def ? versionLink(item) : instanceLink(item.id);
    const status = def ? item.source : states[item.status] || item.status;
    return `<li><a class="workspace-row" href="${esc(link)}"><span><strong>${esc(item.name)}</strong>
      <small>${esc(kinds[item.kind] ?? kinds.custom)} · v${esc(item.version)}</small></span>${pill(status)}<span aria-hidden="true">›</span></a></li>`;
  }).join('');
  return head(title, primary) + tabs(view === 'strategies' ? 'strategies/instances' : view, native) + (rows ? `<ul class="workspace-rows" aria-label="${esc(title)}">${rows}</ul>` :
    `<div class="strategy-empty"><strong>${view === 'library' ? '策略库为空' : '还没有策略实例'}</strong>
      <p>${view === 'library' ? '可导入已定义规则的 JSON 策略包。' : '从策略库选定版本，填写参数与模拟预算后即可创建。'}</p></div>`);
}

function paintStrategyCards(s) {
  const target=s.root.querySelector('[data-live-cards]');
  if (!target) return;
  clearTimeout(s.cardExpiry);
  if (!s.catalog) {
    if (s.catalogUnavailable) target.textContent='暂时无法读取策略，正在重新连接。';
    return;
  }
  const online=navigator.onLine!==false;
  refreshLiveCards(target,s.catalog,{online,readError:s.catalogUnavailable,pressed:s.cardPressed});
  if (online) s.cardExpiry=nextRunExpiry(s.catalog.strategies,()=>{if (page===s) paintStrategyCards(s);});
}

async function strategyHome(s) {
  if (page!==s || s.readingCards || document.hidden) return;
  s.readingCards=true;
  clearTimeout(s.timer);
  const actions = s.ctx.workspaceWritable ? anchor('新建双腿策略','#live-strategies/new/custom','strategy-button strategy-button--primary')+
    anchor('库存策略模板','#live-strategies/new','strategy-button') : '';
  if (!s.root.querySelector('[data-live-cards]')) s.root.innerHTML=head('我的策略',actions)+
    '<div data-live-cards aria-label="实盘策略"><p>正在读取策略…</p></div>'+
    '<details class="strategy-details"><summary>策略资料</summary><nav class="strategy-tabbar" aria-label="策略资料">'+
    anchor('策略库','#library')+anchor('研究策略目录','#strategies/research')+'</nav></details>';
  try {
    s.catalog=await json(s,prefix+'live-strategies');
    s.catalogUnavailable=false;
  } catch (error) {
    s.catalogUnavailable=runReadError(error);
  } finally {
    s.readingCards=false;
    if (page===s) {paintStrategyCards(s);s.timer=setTimeout(()=>void strategyHome(s),nextRunRead(s.catalog?.strategies));}
  }
}

function version(data, writable) {
  const { definition, package: p } = data;
  const markets = p.manifest.markets.map(m => `${m.venue} · ${m.instrument} · ${m.product}`);
  return anchor('‹ 策略库', '#library') + head(definition.name, writable
    ? anchor('创建实例', hash('create', definition.id, definition.version), 'strategy-button strategy-button--primary') : '') +
    `<article class="strategy-card"><p>${esc(p.documentation.summary)}</p>${facts([['固定版本', definition.version],
      ['执行模型', kinds[definition.kind] ?? kinds.custom], ['市场', markets.join(' / ')], ['来源', definition.source]])}
      ${p.signal_logic.mode === 'managed_inventory' ? ruleVersion(p, writable) : ''}
      <details class="strategy-details"><summary>额度和停止条件</summary>${facts([['单笔上限（USDT）', p.risk.max_order_usdt],
        ['预算上限（USDT）', p.risk.max_budget_usdt], ['停止后的处理', p.documentation.stop_behavior]])}</details></article>`;
}

const message = '<p data-workspace-message class="strategy-inline-alert" role="alert" hidden></p>';

function ruleSchedule(logic) {
  return `每 ${esc(logic.interval_seconds)} 秒检查，最多成交 ${esc(logic.max_rounds)} 轮`;
}

function ruleVersion(p, writable) {
  const logic = p.signal_logic;
  return `<p>本机模拟 · ${ruleSchedule(logic)}</p>` + (writable ? `<details class="strategy-details"><summary>调整间隔和轮数</summary>
    <form class="strategy-form" data-workspace-rule-version>
      <label>新版本号<input name="version" placeholder="如 1.0.1" required></label>
      <label>检查间隔（秒）<input name="interval_seconds" type="number" min="1" max="86400" value="${esc(logic.interval_seconds)}" required></label>
      <label>最大成交轮数<input name="max_rounds" type="number" min="1" max="1000" value="${esc(logic.max_rounds)}" required></label>
      <button class="strategy-button">保存新版本</button>${message}</form></details>` : '');
}

function importer() {
  return anchor('‹ 策略库','#library') + head('导入策略包') + `<form class="strategy-card strategy-form" data-workspace-import>
    <label>选择 JSON 文件<input type="file" accept=".json,application/json" data-workspace-file></label>
    <details class="strategy-details" data-package-source><summary>粘贴策略内容或载入样例</summary>
    <label>策略内容（JSON）<textarea name="package" rows="10"></textarea></label>
    <label>可载入的样例<select data-workspace-template><option value="paired">双腿价差</option><option value="directional">目标仓位</option>
      <option value="inventory">库存价差</option><option value="managed_inventory">定时检查库存净价差</option></select></label>
    <button class="strategy-button" type="button" data-workspace-sample>载入样例</button></details>
    <div class="strategy-actions"><button class="strategy-button strategy-button--primary" type="submit">校验并保存</button></div>${message}</form>`;
}

function parameter(name, spec, required, index) {
  const attr = `name="param-${index}"${required ? ' required' : ''}`;
  let control;
  if (spec.type === 'boolean' || spec.enum) {
    const choices = spec.type === 'boolean' ? [['true','是'], ['false','否']] : spec.enum.map(value => [value,value]);
    control = `<select ${attr}><option value="">${required ? '请选择' : '未设置'}</option>${choices.map(([value, label]) =>
      `<option value="${esc(value)}"${Object.hasOwn(spec,'default') && String(spec.default) === value ? ' selected' : ''}>${esc(label)}</option>`).join('')}</select>`;
  } else {
    const input = spec.type === 'integer' ? 'type="number" step="1"' : spec.type === 'decimal' ? 'inputmode="decimal"' : '';
    control = `<input ${attr} ${input} value="${esc(spec.default ?? '')}">`;
  }
  return `<label>${esc(spec.description || name)} ${control}</label>`;
}

function creator(data) {
  const d = data.definition;
  const schema = d.configSchema;
  const fields = Object.entries(schema.properties).map(([name,spec], index) =>
    parameter(name, spec, schema.required.includes(name) && !Object.hasOwn(spec, 'default'), index)).join('');
  const hasUnfilledRequired = schema.required.some(name => !Object.hasOwn(schema.properties[name], 'default'));
  return anchor('‹ ' + d.name, versionLink(d)) + head('创建策略实例') + `<form class="strategy-card strategy-form" data-workspace-create>
    <p>${esc(d.name)} · v${esc(d.version)} · 本机模拟</p>
    ${data.package.signal_logic.mode === 'managed_inventory' ? `<p>${ruleSchedule(data.package.signal_logic)}。</p>` : ''}
    <label>实例名称<input name="name" maxlength="60" required value="${esc(d.name)}"></label>
    <label>模拟预算（USDT）<input name="budget" inputmode="decimal" autocomplete="off" required placeholder="最高 ${esc(d.risk.max_budget_usdt)}"></label>
    ${fields ? `<details class="strategy-details"${hasUnfilledRequired ? ' open' : ''}><summary>策略参数 · ${Object.keys(schema.properties).length} 项</summary>${fields}</details>` : ''}
    <div class="strategy-actions"><button class="strategy-button strategy-button--primary">创建实例</button></div>${message}</form>`;
}

function parseInstance(form, definition) {
  const values = new FormData(form);
  const params = Object.create(null);
  for (const [index, [name, spec]] of Object.entries(definition.configSchema.properties).entries()) {
    const value = values.get('param-' + index);
    if (value === null || value === '') continue;
    params[name] = spec.type === 'boolean' ? value === 'true' : spec.type === 'integer' ? Number(value) : value;
  }
  return {strategy_id:definition.id, version:definition.version, name:values.get('name'), budget_usdt:values.get('budget'), params};
}

function actionControls(row) {
  const controls = row.simulation.actions.map(action => {
    if (action === 'TARGET' || action === 'CLOSE' && row.simulation.signalInput.intentKind === 'PAIRED') {
      const fields = action === 'TARGET' ? '<label>目标数量（标的币）<input name="quantity" inputmode="decimal" required></label>' :
        '<label>目标边际（bp）<input name="edge_bp" inputmode="decimal" required></label><label>边际底线（bp）<input name="floor_bp" inputmode="decimal" required></label>';
      return `<details class="strategy-details"><summary>${labels[action]}</summary><form class="strategy-form" data-workspace-sim="${action}">
        ${fields}<button class="strategy-button">提交${action === 'TARGET' ? '目标' : '模拟平仓'}</button></form></details>`;
    }
    const label = action === 'CLOSE' && row.simulation.signalInput.intentKind === 'INVENTORY' ? '恢复原库存分布' : labels[action];
    return `<button type="button" class="strategy-button${action === 'START' ? ' strategy-button--primary' : ''}" data-workspace-action="${esc(action)}">${esc(label)}</button>`;
  });
  const primary = [], less = [];
  row.simulation.actions.forEach((action, i) => (['PAUSE','STOP'].includes(action) ? less : primary).push(controls[i]));
  if (less.length) primary.push(`<details class="strategy-details"><summary>运行控制</summary><div class="strategy-actions">${less.join('')}</div></details>`);
  const budget = row.simulation.rescueBudget;
  if (budget?.canSet) {
    const phase = budget.phase === 'OPEN' ? '开仓' : '平仓';
    primary.push(`<details class="strategy-details"><summary>调整${phase}补救额度</summary><form class="strategy-form" data-workspace-rescue>
      <p>本阶段已用 ${esc(budget.used)}，在途预留 ${esc(budget.reserved)}，授权上限 ${esc(budget.limit)} USDT。</p>
      <input type="hidden" name="phase" value="${esc(budget.phase)}">
      <label>本阶段生效额度（USDT）<input name="rescue_usdt" inputmode="decimal" value="${esc(budget.cap)}" required></label>
      <button class="strategy-button">确认${phase}补救额度</button></form></details>`);
  }
  return primary.join('');
}

function pairProgress(sim) {
  const m = sim.metrics;
  if (!m?.plan_status) return '';
  const stage = m.plan_status === 'COMPLETE' ? 3 : m.closing || m.phase === 'CLOSE' ? 2 : m.plan_status === 'HOLDING' ? 1 : 0;
  const steps = ['建仓','持仓','平仓','已结清'].map((label, i) =>
    `<li data-phase="${i < stage ? 'done' : i === stage ? 'current' : 'pending'}"${i === stage ? ' aria-current="step"' : ''}>${label}</li>`);
  const positions = m.position_base ?? {};
  const bars = balanceBars(['A','B'].map((leg,i) => ({label:leg+' 腿 · '+(sim.markets[i]?.venue ?? ''), value:positions[leg],signed:true})),
    sim.markets[0]?.instrument.split('/')[0] ?? '', '两腿模拟持仓数量', {zeroCentered:true});
  return `<ol class="workspace-phases" aria-label="双腿模拟进度">${steps.join('')}</ol>${bars}`;
}

function inventoryRemainder(hedge) {
  if (hedge.state === 'CHECK_ORIGINAL') {
    return '<section aria-label="本组配平进度" data-inventory-hedge="CHECK_ORIGINAL"><h3>本组等待原单回执</h3><p>' +
      esc(hedge.nextStep) + '</p></section>';
  }
  const title = '本组还有未配平数量';
  const labels = [['首腿已记录',hedge.firstFilled],['已配平',hedge.paired],['剩余',hedge.remaining]];
  const bars = balanceBars(labels.map(([label, value])=>({label,value})),
    hedge.instrument.split('/')[0], '本组已记录成交与剩余量');
  const market = {bitget:'Bitget',gate:'Gate'}[hedge.venue];
  const terms = hedge.bestAsk != null ? `<details data-hedge-terms><summary>查看${esc(market)} 补腿条件</summary>${facts([
    ['当前卖一（USDT）',hedge.bestAsk],['余量按卖一估算（USDT）',hedge.remainingAtAskUsdt],
    ['市场最小单额（USDT）',hedge.minimumOrderUsdt],['整笔余量达最小额所需价格',hedge.minimumPriceForRemainder],
    ['原成交允许的最高买价',hedge.maxBuyPrice],
  ])}</details>` : '';
  return `<section aria-label="本组配平进度" data-inventory-hedge="${esc(hedge.state)}"><h3>${title}</h3>${bars}
    <p>${esc(hedge.nextStep)}</p>${terms}</section>`;
}

function paintInstance(s, data) {
  const row = data.instance, sim = row.simulation;
  const input = sim.signalInput;
  const rule = sim.managedRule;
  const remainder = sim.metrics?.inventoryHedge;
  const signalSource = rule ? '本机后台定时检查' : input.source === 'BUILTIN_REPLAY' ? '内置模拟盘口自动回放'
    : input.runMode === 'scheduled' ? '外部定时信号' : '外部策略信号';
  if (!s.root.querySelector('[data-workspace-instance]')) {
    s.root.innerHTML = anchor('‹ 我的实例','#strategies/instances') + head(row.name) + `<section class="strategy-card" data-workspace-instance>
      <div data-workspace-state aria-live="polite"></div><div class="strategy-actions" data-workspace-actions></div>${message}
      <details class="strategy-details"><summary>实例配置</summary>${facts([['版本',row.version],['模拟预算（USDT）',row.budget_usdt],['信号来源',signalSource],
        ...Object.entries(row.params).map(([key,v]) => [row.parameterLabels?.[key] || key, v === true ? '是' : v === false ? '否' : v])])}
        ${anchor('查看固定策略版本', hash('library',row.strategy_id,row.version))}</details>
      <details class="strategy-details"><summary>最近模拟委托与成交</summary><div data-workspace-orders></div></details></section>`;
  }
  const reason = input.waiting ? (input.intentKind === 'TARGET' ? '等待目标仓位或外部策略信号。' :
    `等待${signalSource}。策略提供方可通过已获模拟权限的 Agent 提交本轮信号。`)
    : reasons[sim.reason] || sim.reason || (rule ? (rule.status === 'READY' ? '启动后，后台会按固定间隔核对本机模拟盘口。' : rule.reason) : row.status === 'DISABLED'
      ? `实例已保存。启动后${input.source === 'BUILTIN_REPLAY' ? '由模拟盘口自动回放' : '等待' + signalSource}。` : '');
  const rulePhases = {READY:'未启动', SCHEDULED:'等待下次检查', WAITING_MARKET:'等待执行条件', SETTLING:'正在核对本轮两腿',
    PAUSED:'已暂停', STOPPED:'已停止', COMPLETE:'已达轮数上限'};
  const state = `<div class="workspace-state">${pill(sim.exitOnly ? '仅处理原有执行组' : rule ? rulePhases[rule.status] : states[row.status] ?? row.status)}<span>本机模拟</span></div>
    ${remainder ? inventoryRemainder(remainder) : reason ? `<p>${esc(reason)}</p>` : ''}${rule ? `<div class="workspace-rule-progress"><label>已成交 ${esc(rule.completedRounds)} / ${esc(rule.maxRounds)} 轮
      <progress value="${esc(rule.completedRounds)}" max="${esc(rule.maxRounds)}"></progress></label>
      ${rule.nextCheckAt === null ? '' : `<small>下次检查 ${esc(new Date(rule.nextCheckAt*1000).toLocaleString('zh-CN',{hour12:false}))}</small>`}</div>` : ''}
    ${pairProgress(sim)}${facts([['模拟委托',sim.orderCount], ['模拟成交',sim.fillCount],
      ...(!remainder && sim.metrics?.unpaired_qty !== undefined ? [['未配平数量',sim.metrics.unpaired_qty]] : [])])}`;
  if (state !== s.lastState) {
    const panel = s.root.querySelector('[data-workspace-state]');
    const wasOpen = panel.querySelector('[data-hedge-terms]')?.open;
    const focusedDisclosure = panel.querySelector('[data-hedge-terms] > summary') === document.activeElement;
    panel.innerHTML = state;
    const terms = panel.querySelector('[data-hedge-terms]');
    if (terms && wasOpen) terms.open = true;
    if (terms && focusedDisclosure) terms.querySelector('summary').focus({preventScroll:true});
    s.lastState = state;
  }
  const controls = s.ctx.workspaceWritable ? actionControls(row) : '';
  if (controls !== s.lastControls) { s.root.querySelector('[data-workspace-actions]').innerHTML = controls; s.lastControls = controls; }
  const orders = [...sim.orders].reverse().map(o => `<li>${esc(o.side)} · ${esc(o.qty ?? o.quantity ?? '待核对')} · ${esc(o.status)}</li>`);
  const fills = [...sim.fills].reverse().map(f => `<li>${esc(f.qty ?? f.quantity ?? '待核对')} @ ${esc(f.price ?? '待核对')}</li>`);
  s.root.querySelector('[data-workspace-orders]').innerHTML = `<h3>委托</h3>${orders.length ? '<ul>'+orders.join('')+'</ul>' : '<p>暂无模拟委托。</p>'}
    <h3>成交</h3>${fills.length ? '<ul>'+fills.join('')+'</ul>' : '<p>暂无模拟成交。</p>'}`;
  s.row = row;
}

function poll(s) {
  clearTimeout(s.timer);
  s.timer = setTimeout(async () => {
    if (page !== s) return;
    if (!s.busy && !document.hidden) {
      const generation = s.generation;
      try {
        const detail = await json(s, prefix + 'instances/' + path(s.row.id));
        if (page === s && !s.busy && generation === s.generation) {
          paintInstance(s,detail);
          if (s.pollError) { s.root.querySelector('[data-workspace-message]').hidden = true; s.pollError = false; }
        }
      } catch (error) { s.pollError = true; fail(s,error); }
    }
    if (page === s) poll(s);
  }, s.row.simulation.active ? 1600 : 7000);
}

async function load(s) {
  const {name,id,tab} = s.route;
  if (name === 'strategies' && !id) return strategyHome(s);
  if (name === 'import' || name === 'create') {
    if (!s.ctx.workspaceWritable) {
      s.root.innerHTML = head('当前身份仅可查看策略') + anchor('返回策略库','#library');
      return;
    }
    if (name === 'import') { s.root.innerHTML = importer(); return; }
  }
  if (name === 'strategy') {
    const data = await json(s, prefix + 'instances/' + path(id.slice('workspace:'.length)));
    if (page === s) { paintInstance(s, data); poll(s); }
  } else if (id && tab) {
    const data = await json(s, prefix + 'strategies/' + path(id,tab));
    if (page !== s) return;
    s.definition = data.definition;
    s.package = data.package;
    s.root.innerHTML = name === 'create' ? creator(data) : version(data,s.ctx.workspaceWritable);
  } else {
    const data = await json(s, prefix + 'strategies');
    if (page !== s) return;
    if (name === 'create') {
      s.root.innerHTML = anchor('‹ 我的实例','#strategies/instances') + head('选择策略版本') +
        `<ul class="workspace-rows">${data.definitions.map(d => `<li><a class="workspace-row" href="${esc(hash('create',d.id,d.version))}">
          <span><strong>${esc(d.name)}</strong><small>v${esc(d.version)} · ${esc(d.source)}</small></span><span>›</span></a></li>`).join('')}</ul>`;
    } else s.root.innerHTML = listing(data, name, s.ctx.workspaceWritable, s.ctx.nativeWorkspace);
  }
}

async function save(s, kind, body, form) {
  if (s.busy) return;
  s.busy = true;
  s.generation++;
  const controls = [...(form ?? s.root).querySelectorAll('button, input, select, textarea')].filter(el => !el.disabled);
  controls.forEach(el => { el.disabled = true; });
  s.root.querySelector('[data-workspace-message]').hidden = true;
  try {
    if (kind === 'import') {
      const {definition} = await json(s, prefix + 'strategies', body);
      if (page === s) { s.ctx.toast('策略版本已保存'); s.ctx.navigate(versionLink(definition)); }
    } else {
      const key = await requestKey(s,kind,body);
      const route = kind === 'create' ? 'instances' : 'instances/' + path(s.row.id) +
        (kind === 'rescue-budget' ? '/rescue-budget' : '/simulation');
      const data = await json(s, prefix + route, JSON.stringify({...body,request_id:key.id}));
      key.done();
      if (page !== s) return;
      if (kind === 'create') { s.ctx.toast('实例已创建'); s.ctx.navigate(instanceLink(data.instance.id)); }
      else { paintInstance(s, data); poll(s); }
    }
  } catch (error) { fail(s,error); }
  finally { s.busy = false; controls.forEach(el => { el.disabled = false; }); }
}

export function mount(ctx, root, route) {
  detach();
  const s = {ctx, root, route, controller:new AbortController(), generation:0, packageInput:0};
  page = s;
  root.innerHTML = '<p role="status">正在读取策略工作区…</p>';
  const options = {signal:s.controller.signal};
  if (route.name==='strategies' && !route.id) {
    root.addEventListener('pointerdown',()=>{s.cardPressed=true;},options);
    window.addEventListener('pointerup',()=>{s.cardPressed=false;},options);
    window.addEventListener('pointercancel',()=>{s.cardPressed=false;},options);
    window.addEventListener('offline',()=>{s.catalogUnavailable='offline';paintStrategyCards(s);},options);
    window.addEventListener('online',()=>void strategyHome(s),options);
    document.addEventListener('visibilitychange',()=>{if (!document.hidden) void strategyHome(s);},options);
  }
  root.addEventListener('submit', event => {
    const form = event.target;
    if (form.matches('[data-workspace-create]')) {
      event.preventDefault(); void save(s,'create',parseInstance(form,s.definition),form);
    } else if (form.matches('[data-workspace-rule-version]')) {
      event.preventDefault();
      const values = new FormData(form);
      const updated = structuredClone(s.package);
      updated.manifest.strategy_version = values.get('version');
      updated.signal_logic.interval_seconds = Number(values.get('interval_seconds'));
      updated.signal_logic.max_rounds = Number(values.get('max_rounds'));
      void save(s,'import',JSON.stringify(updated),form);
    } else if (form.matches('[data-workspace-import]')) {
      event.preventDefault();
      const raw = form.elements.package.value;
      if (s.readingPackage) { fail(s,new Error('正在读取策略内容。'),form); return; }
      if (!raw.trim()) {
        fail(s,new Error('请选择策略包文件，或展开下方选项粘贴内容。'),form);
        form.querySelector('[data-workspace-file]').focus();
        return;
      }
      void save(s,'import',raw,form);
    } else if (form.matches('[data-workspace-sim]')) {
      event.preventDefault(); const body = Object.fromEntries(new FormData(form));
      void save(s,'simulation',{action:form.dataset.workspaceSim,...body},form);
    } else if (form.matches('[data-workspace-rescue]')) {
      event.preventDefault(); void save(s,'rescue-budget',Object.fromEntries(new FormData(form)),form);
    }
  }, options);
  root.addEventListener('click', async event => {
    const action = event.target.closest('[data-workspace-action]');
    if (action) { await save(s,'simulation',{action:action.dataset.workspaceAction}); return; }
    if (event.target.closest('[data-workspace-retry]')) { mount(ctx,root,route); return; }
    if (!event.target.closest('[data-workspace-sample]') || s.busy) return;
    const form = event.target.closest('[data-workspace-import]');
    const ticket = ++s.packageInput;
    s.readingPackage = true;
    try {
      const kind = form.querySelector('[data-workspace-template]').value;
      const {package: sample} = await json(s, prefix + 'call', JSON.stringify({name:'get_strategy_template', arguments:{kind}}));
      if (page === s && ticket === s.packageInput && !s.busy) {
        form.querySelector('[data-workspace-file]').value = '';
        form.elements.package.value = JSON.stringify(sample, null, 2);
        form.elements.package.focus();
      }
    } catch (error) { if (ticket === s.packageInput) fail(s,error); }
    finally { if (ticket === s.packageInput) s.readingPackage = false; }
  }, options);
  root.addEventListener('input', event => {
    if (!event.target.matches('[data-workspace-import] textarea')) return;
    s.packageInput++;
    s.readingPackage = false;
    event.target.form.querySelector('[data-workspace-file]').value = '';
  }, options);
  root.addEventListener('change', async event => {
    if (!event.target.matches('[data-workspace-file]')) return;
    const form = event.target.form;
    const ticket = ++s.packageInput;
    const file = event.target.files[0];
    form.elements.package.value = '';
    s.readingPackage = Boolean(file);
    if (!file) return;
    try {
      if (file.size > 65536) throw new Error('策略包超过 64 KiB。');
      const content = new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
      if (page === s && ticket === s.packageInput && !s.busy) form.elements.package.value = content;
    } catch (error) {
      if (ticket === s.packageInput) fail(s,error);
    } finally {
      if (ticket === s.packageInput) s.readingPackage = false;
    }
  }, options);
  void load(s).catch(error => {
    if (page === s) root.innerHTML = head('策略工作区暂不可用') + `<p role="alert">${esc(error.message)}</p>
      <button class="strategy-button" data-workspace-retry>重新读取</button> ${anchor('返回策略库','#library')}`;
  });
}
