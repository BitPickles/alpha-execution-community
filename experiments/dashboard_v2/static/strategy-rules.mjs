import { esc, time } from './ui.mjs';
import { icon } from './visuals.mjs';

const categories = {
  logic: ['交易逻辑', 'directional'], capital: ['资金与仓位限制', 'wallet'], risk: ['风险控制', 'shield'],
  execution: ['执行规则', 'orders'], data: ['行情与数据质量', 'activity'],
};

function show(value, unit) {
  if (value == null) return '—';
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (Array.isArray(value)) return value.join('、') || '—';
  return unit ? value + ' ' + unit : String(value);
}

function comparable(value) {
  if (typeof value === 'string' && /^-?\d+(\.\d+)?$/.test(value)) {
    const [integer, fraction = ''] = value.split('.');
    return integer.replace(/^-0$/, fraction && /[1-9]/.test(fraction) ? '-0' : '0') +
      (fraction.replace(/0+$/, '') ? '.' + fraction.replace(/0+$/, '') : '');
  }
  return JSON.stringify(value);
}

export function strategyRules(item, profile, production) {
  const runtime = production ? productionRules(production, item.asOf) : null;
  const rows = [...(runtime?.rows ?? []), ...(profile?.rules ?? [])];
  if (!rows.length) return '<div class="strategy-empty"><strong>暂无匹配版本的规则清单</strong><p>等待可核对的策略包及运行证据。</p></div>';
  const persisted = runtime?.values ?? (item.environment === '本机离线回放' ? item.effectiveRules ?? {} : {});
  const config = item.environment === '本机离线回放' ? item.config ?? {} : {};
  const instanceNote = production ? '当前策略的运行回执提供以下规则及额度。缺少的额度显示为 —。'
    : item.environment === '本机离线回放'
    ? '生效值取自本次模拟记录。空白项仍待核实。'
    : '这里列出策略配置。实际生效值为 — 时，尚未收到运行确认。';
  return '<p class="strategy-rule-hint">' + icon('shield') + '<span>' + esc(instanceNote) + '</span></p>' +
    Object.entries(categories).map(([key, [title, symbol]]) => {
      const fields = rows.filter(row => row.category === key);
      const scopes = [...new Set(fields.map(row => row.scope))];
      return '<details class="strategy-rule-section visual-disclosure" id="strategy-rules-' + key + '"><summary>' +
        '<span class="viz-tile">' + icon(symbol) + '</span><strong>' + title + '</strong><small>' + fields.length + ' 项</small>' +
        icon('chevron') + '</summary><div>' + (fields.length ? scopes.map(scope =>
          '<div class="strategy-rule-group"><h3>' + esc(scope) + '</h3><div class="strategy-rule-columns" aria-hidden="true">' +
          '<span>规则</span><span>配置值</span><span>实际生效值</span></div>' +
          fields.filter(row => row.scope === scope).map(row => ruleRow(row, persisted, config)).join('') + '</div>').join('')
        : '<p class="strategy-rule-empty">暂无该类别的已核对规则。</p>') + '</div></details>';
    }).join('');
}

function productionRules(production, asOf) {
  const r = production.rules ?? {}, bp = r.dynamicInventoryBp ?? {}, l = production.limits ?? {};
  const specs = [
    ['logic', 'markets', '交易市场', '', r.markets && Object.values(r.markets)],
    ['logic', 'profitThreshold', '盈利门槛', '', r.profitThreshold === 'DYNAMIC_INVENTORY_BP' ? '净 BP 严格大于动态库存 BP' : r.profitThreshold],
    ['logic', 'dynamicInventoryBp.min_bp', '动态 BP 下限', 'BP', bp.min_bp],
    ['logic', 'dynamicInventoryBp.max_bp', '动态 BP 上限', 'BP', bp.max_bp],
    ['logic', 'dynamicInventoryBp.curve_power', '门槛曲线指数', '', bp.curve_power],
    ['capital', 'dynamicInventoryBp.reserve_ratio', '软保护库存比例', '', bp.reserve_ratio],
    ['capital', 'minLegUsdt', '每腿最小金额', 'USDT', r.minLegUsdt],
    ['capital', 'maxLegUsdt', '每腿最大金额', 'USDT', r.maxLegUsdt],
    ['capital', 'maxCanonicalQuantity', '每轮最大配平数量', '', r.maxCanonicalQuantity],
    ['capital', 'approvedQuoteByVenue.bitget', 'Bitget 额度', l.bitgetQuote === '' ? '' : 'USDT', l.bitgetQuote === '' ? '不限' : l.bitgetQuote],
    ['capital', 'approvedQuoteByVenue.gate', 'Gate 额度', l.gateQuote === '' ? '' : 'USDT', l.gateQuote === '' ? '不限' : l.gateQuote],
    ['capital', 'approvedCapitalUsdt', '总资金上限', l.capital === '' ? '' : 'USDT', l.capital === '' ? '不设总上限' : l.capital],
    ['risk', 'approvedExposureUsdt', '未对冲敞口上限', 'USDT', l.exposure],
    ['risk', 'approvedRoundLossUsdt', '单轮亏损上限', 'USDT', l.roundLoss],
    ['risk', 'approvedDailyLossUsdt', '单日亏损上限', 'USDT', l.dailyLoss],
    ['risk', 'bpWaiver', 'BP 豁免', '', r.bpWaiver],
    ['execution', 'orderType', '订单类型', '', r.orderType],
    ['execution', 'hedgeFloorBp', '补腿净收益底线', 'BP', r.hedgeFloorBp],
    ['execution', 'cooldownSeconds', '轮次冷却', '秒', r.cooldownSeconds],
    ['data', 'maxMarketAgeMs', '行情有效性上限', '毫秒', r.maxMarketAgeMs],
    ['data', 'pollSeconds', r.gateWakeMinIntervalMs == null ? '策略观测周期' : '无推送时兜底检查', '秒', r.pollSeconds],
  ];
  const source = '交易后台运行回执', revision = production.revision;
  return {
    rows: specs.map(([category, id, label, unit]) => ({
      category, id, label, unit, source, revision, sourceAt: asOf, scope: '当前生产运行回执',
    })),
    values: Object.fromEntries(specs.filter(([, , , , value]) => value != null)
      .map(([, id, , , value]) => [id, {value, source, asOf, revision}])),
  };
}

function ruleRow(row, persisted, config) {
  const actual = Object.hasOwn(persisted, row.id) ? persisted[row.id] : null;
  const hasInstanceConfig = Object.hasOwn(config, row.id);
  const runtime = actual ? esc(show(actual.value, row.unit)) : '<span title="运行时未核实">—</span>';
  const override = actual && row.configured != null
    ? (comparable(actual.value) === comparable(row.configured) ? '已核对，配置与生效值一致' : '配置与生效值不同')
    : hasInstanceConfig ? '已记录配置，生效值待核实' : null;
  return '<details class="strategy-rule-row" data-rule-id="' + esc(row.id) + '"><summary><span><strong>' +
    esc(row.label) + '</strong></span><span><small>配置值</small>' +
    esc(row.configured == null && row.detail ? '见规则说明' : show(row.configured, row.unit)) +
    '</span><span class="' + (actual ? 'strategy-rule-effective' : 'strategy-rule-unverified') + '"><small>实际生效值</small>' +
    runtime + '</span></summary><div class="strategy-rule-proof">' +
    (row.detail ? '<p>' + esc(row.detail) + '</p>' : '') +
    (row.formula ? '<pre class="strategy-rule-formula">' + esc(row.formula) + '</pre>' : '') +
    '<dl>' + (override ? '<div><dt>配置核对</dt><dd>' + esc(override) + '</dd></div>' : '') +
    (hasInstanceConfig ? '<div><dt>离线实例配置</dt><dd>' + esc(show(config[row.id], row.unit)) + '</dd></div>' : '') +
    (actual ? '<div><dt>生效值核对时间</dt><dd>' + esc(time(actual.asOf)) + '</dd></div>' : '') +
    '</dl></div></details>';
}
