import {badge, empty, esc, fmt, link, meta, panel, time} from './ui.mjs';
import {fillRail, icon, moneyTone, reading, signedValue} from './visuals.mjs';

const totalMetrics = [
  ['策略获批预算', 'approvedBudgetUsdt', '授权上限，不代表已占用'],
  ['实际预留资金', 'reservedUsdt', '按已确认的订单和预算账本'],
  ['账户可用余额', 'availableUsdt', '同币种且已核对的账户报价资金'],
  ['实际风险敞口', 'exposureUsdt', '按仓位事实折算，独立于预算'],
];
const pnlMetrics = [
  ['已实现净收益', 'realizedNetUsdt', '确认费用和资金费后的净口径'],
  ['已确认价差毛利', 'grossPnlUsdt', '费用与资金费另列'],
  ['已确认手续费', 'actualFeesUsdt', '已收到的费用回报'],
  ['已确认资金费', 'actualFundingUsdt', '已结算的收支'],
];
const estimates = [
  ['预测手续费', 'predictedFeesUsdt', '估算，不纳入已实现结果'],
  ['预测资金费', 'predictedFundingUsdt', '估算，不纳入已实现结果'],
];

function metricList(summary, metrics) {
  return `<dl class="ops-metrics">${metrics.map(([label,key,note]) => `
    <div><dt title="${esc(note)}">${esc(label)}</dt><dd>${metricValue(summary[key], key)}</dd></div>`).join('')}</dl>`;
}

function metricValue(value, key) {
  if (key === 'capital' && value === '') return '不设总上限';
  if (['realizedNetUsdt', 'grossPnlUsdt', 'actualFundingUsdt', 'predictedFundingUsdt'].includes(key) && reading(value) !== null) {
    return signedValue(value, 'USDT', 4);
  }
  const feeTone = key.endsWith('FeesUsdt') ? moneyTone(-reading(value)) : 'flat';
  return `<span class="viz-${feeTone}">${fmt(value, 'USDT', 4)}</span>`;
}

function budgetUsage(summary) {
  const budget = reading(summary.approvedBudgetUsdt), reserved = reading(summary.reservedUsdt);
  if (budget === null || reserved === null || budget <= 0 || reserved < 0) return '';
  const percent = reserved / budget * 100;
  if (!Number.isFinite(percent)) return '';
  const tone = reserved > budget ? 'loss' : 'gain';
  return `<div class="capital-usage">
    <div><span>${icon('wallet')}预算预留比例</span><strong class="viz-${tone}">${fmt(percent, '%', 1)}</strong></div>
    ${fillRail(reserved, budget, '已预留额度占策略获批预算比例', tone)}
  </div>`;
}

function accountDisclosure(account) {
  const missing = account.missingFields ?? [];
  const optional = (value, unit = '') => value == null ? '—' : fmt(value, unit);
  const quality = account.dataStatus ?? 'MISSING';
  const old = ['STALE','DELAYED','EXPIRED'].includes(quality);
  const read = (value, unit = '') => optional(old ? null : value, unit);
  return `<details class="ops-disclosure visual-disclosure account-disclosure" data-runtime-detail="account-${esc(account.id)}">
    <summary><span class="account-title"><span class="viz-tile">${icon('wallet')}</span><span>
      <strong>${esc(account.venue ?? '未知市场')}</strong>
      <small>${esc(account.instrument ?? '标的待核对')}</small></span></span>
      <span class="account-state">${badge(quality)}${icon('chevron')}</span></summary>
    <div class="ops-disclosure-body">
      ${meta(account.source, account.asOf, quality)}
      <dl class="ops-facts">
        <div><dt>账户</dt><dd>${esc(account.account ?? account.id)}</dd></div>
        ${account.openOrderCheck ? `<div><dt>账户挂单核对</dt><dd>${esc(account.openOrderCheck)}</dd></div>` : ''}
        <div><dt>账户可用报价资金</dt><dd>${read(account.availableUsdt, 'USDT')}</dd></div>
        <div><dt>预留资金</dt><dd>${read(account.reservedUsdt, 'USDT')}</dd></div>
        <div><dt>账户锁定</dt><dd>${read(account.lockedUsdt, 'USDT')}</dd></div>
        <div><dt>已确认仓位数量</dt><dd>${read(account.positionQty)}</dd></div>
        <div><dt>独立库存</dt><dd>${read(account.inventoryQty)}</dd></div>
        <div><dt>风险敞口</dt><dd>${read(account.exposureUsdt, 'USDT')}</dd></div>
      </dl>
      ${account.assets?.length ? `<div class="ops-table-wrap"><table class="ops-table">
        <caption>资产余额</caption><thead><tr><th>资产</th><th>总额</th><th>可用</th><th>冻结</th></tr></thead>
        <tbody>${account.assets.map(row => `<tr><th>${esc(row.asset)}</th>
          ${[row.total, row.available, row.locked].map(value => `<td>${esc(old ? '—' : value ?? '—')}</td>`).join('')}</tr>`).join('')}</tbody>
      </table></div>` : ''}
      ${missing.length || old ? `<p class="ops-note">${old ? '此快照已经过期。数字已停用。' : ''}${missing.length ? `缺少字段 ${esc(missing.join('、'))}。` : ''}</p>` : ''}
    </div></details>`;
}

function funds(ctx) {
  const {snapshot: s} = ctx;
  const accounts = s.accounts ?? [];
  const impaired = accounts.filter(account => (account.missingFields ?? []).length ||
    ['STALE','DELAYED','EXPIRED','MISSING','PARTIAL','RECONCILING','UNAVAILABLE','UNKNOWN'].includes(account.dataStatus));
  const unknown = [...totalMetrics, ...pnlMetrics, ...estimates].filter(([,key]) => s.summary?.[key] == null);
  const health = s.health ?? {};
  const blocked = !!health.blockedReason;
  const status = impaired.length || blocked || !health.reconciledAt
    ? '账户或风险仍待核对' : '账户核对快照可用';
  const summary = s.summary ?? {};
  const limits = s.production?.limits;
  const fees = s.production?.fees ?? [];
  return `<header class="ops-heading"><div><h1>资金与风险</h1></div>
    ${s.production ? '<span class="data-meta">已接入范围 · OpenAI</span>' : ""}${link('查看数据来源', '#system')}</header>
    <div class="console-columns"><div>
    ${panel('资金与敞口', budgetUsage(summary) + metricList(summary, totalMetrics) +
      (limits ? `<details class="visual-disclosure" data-runtime-detail="capital-limits">
        <summary>${icon('shield')}OpenAI 生产资金与风险上限${icon('chevron')}</summary><div>
        ${metricList(limits, [['Bitget 报价资金池', 'bitgetQuote'], ['Gate 报价资金池', 'gateQuote'],
          ['总资金上限', 'capital'], ['未对冲敞口上限', 'exposure'],
          ['单轮亏损上限', 'roundLoss'], ['单日亏损上限', 'dailyLoss']])}
        <p class="ops-note">额度以当前运行回执为准。账户可用余额和交易所冻结额单独列示。</p></div></details>` : ''), {className:'capital-totals'})}
    ${panel('收益、手续费与资金费', metricList(summary, pnlMetrics) +
      (s.production ? `<details class="visual-disclosure" data-runtime-detail="capital-native-fees">
        <summary>${icon('orders')}累计原币手续费${icon('chevron')}</summary><div>
        ${fees.length ? `<dl class="ops-facts">${fees.map(row => `<div><dt>${esc(row.name)}</dt><dd>${esc(row.value)}</dd></div>`).join('')}</dl>`
          : empty('暂无可核对的原币手续费明细')}
        <p class="ops-note">按交易所和实际扣费币种列示。折算后的手续费总额待数据源提供。</p></div></details>` : '') +
      `<details class="visual-disclosure" data-runtime-detail="capital-estimates"><summary>${icon('chart')}预测手续费与资金费${icon('chevron')}</summary>
      <div>${metricList(summary, estimates)}<p class="ops-note">估算独列，不纳入已实现结果。</p></div></details>`, {className:'capital-pnl'})}
    </div><div>
    ${panel(status, `${meta(s.source,s.asOf,health.status)}
      <p>${esc(health.blockedReason || (impaired.length ? `${impaired.length} 个账户存在缺失或延迟。` : '汇总只使用已确认数据。'))}
      最近对账 ${esc(time(health.reconciledAt))}。</p>
      ${(impaired.length || unknown.length) ? `<details class="ops-disclosure" data-testid="capital-quality" data-runtime-detail="capital-quality">
        <summary>展开缺失字段与影响范围</summary><div class="ops-disclosure-body">
        ${unknown.length ? `<p>未聚合 ${esc(unknown.map(([label]) => label).join('、'))}。</p>` : ''}
        ${impaired.length ? `<ul>${impaired.map(account => `<li>${esc(account.venue)} / ${esc(account.account)} · ${esc(time(account.asOf))}
          · ${esc((account.missingFields ?? []).join('、') || '来源待核对')}</li>`).join('')}</ul>` : ''}
        <p>未提供、来源不完整或过期的数字不会计为零。</p></div></details>` : ''}`, {className:'capital-health'})}
    ${panel('账户事实', `${accounts.length ? accounts.map(accountDisclosure).join('') : empty('暂无账户快照','账户回报到达后会显示来源和时间。')}
      <details class="visual-disclosure" data-runtime-detail="capital-basis"><summary>库存和账户口径${icon('chevron')}</summary><div><p class="ops-note">Bitget 与 Gate 的 OpenAI 盘前库存分别记录，无法互转。${s.production ? '账户冻结金额按交易所回报显示。策略预留资金待底座提供归属。' : '真实价格规格、产品条款和交易规则待验证。'}</p></div></details>`,
      {className:'capital-accounts'})}
    </div></div>
    <details class="visual-disclosure" data-runtime-detail="capital-attribution"><summary>${icon('wallet')}策略资金归属${icon('chevron')}</summary><div>
    ${(s.strategies ?? []).length ? `<div class="ops-table-wrap"><table class="ops-table">
      <thead><tr><th>策略实例</th><th>获批预算</th><th>实际预留</th><th>风险敞口</th><th>数据状态</th></tr></thead>
      <tbody>${s.strategies.map(row => `<tr><td>${link(row.name, `#strategy/${encodeURIComponent(row.id)}`)}</td>
        <td>${fmt(row.budgetUsdt, 'USDT', 4)}</td><td>${fmt(row.reservedUsdt, 'USDT', 4)}</td>
        <td>${fmt(row.exposureUsdt, 'USDT', 4)}</td><td>${badge(row.dataStatus)}</td></tr>`).join('')}</tbody>
    </table></div>` : empty('暂无策略资金归属','可用余额由账户快照独立展示。')}</div></details>`;
}

export const views = {funds};
