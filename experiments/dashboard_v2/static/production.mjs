const get = id => document.getElementById(id);
const text = (tag,value) => Object.assign(document.createElement(tag),{textContent:value});
const fmt = value => value == null ? '不可用' : typeof value==='object'
  ? Object.entries(value).map(([venue,entry])=>venue+': '+entry).join(' · ') || '暂无记录' : String(value);
const localTime = value => value ? new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}) : '不可用';
const displayBp = value => value==null ? '不可用' : `${Number(value).toFixed(2)} BP`;
const receivedToken = new URLSearchParams(location.hash.slice(1)).get('access');
if (receivedToken && /^[a-f0-9]{64}$/.test(receivedToken)) {
  sessionStorage.setItem('m4-dashboard-access',receivedToken);
  history.replaceState(null,'',location.pathname+location.search);
}
const panels = ['markets','opportunities','ledger','accounts','rules','recent-fills'];
function clearObservation(message) {
  get('service').textContent=message;
  get('source').textContent='尚未取得运行状态';
  document.querySelector('.lock').textContent='状态待更新';
  get('timestamp').textContent='—';
  for (const id of panels) get(id).replaceChildren();
}

function metric(root,label,value) {
  const row=text('div','');
  row.append(text('dt',label),text('dd',fmt(value)));
  root.append(row);
}
function tile(root,label,lines) {
  const row=text('article','');
  row.append(text('h3',label),...lines.map(line=>text('p',line)));
  root.append(row);
}
function render(data) {
  const age = Date.now() - data.lastSampleAtMs;
  const stale = !Number.isSafeInteger(data.lastSampleAtMs) || age < 0 || age > 15000;
  const channel = stale ? '状态待更新' :
    data.writeEnabled === true && data.liveEnabled === true ? '实盘下单已开启' :
    data.writeEnabled === false || data.liveEnabled === false ? '实盘下单已关闭' : '状态待更新';
  document.querySelector('.lock').textContent = channel;
  get('source').textContent = data.mode==='AUTHENTICATED_READ_ONLY' ? '账户只读观测'
    : data.mode==='PROTECTED_EXECUTION' ? '本机执行服务'
    : data.mode==='PROTECTED_READ_ONLY' ? '实盘开启前核验' : '公开行情';
  get('service').textContent = stale ? '运行状态已过期，等待行情更新'
    : ({STARTING:'启动中',WAITING:'持续监控中 · 等待符合条件的行情',MARKET_FROZEN:'行情失效 · 已冻结',STOPPED:'服务已停止'}[data.state] ?? '状态不可用');
  get('timestamp').textContent = `最近更新 ${localTime(data.lastSampleAtMs)}（北京时间）`;
  for (const id of panels) get(id).replaceChildren();
  for (const venue of ['bitget','gate']) {
    const quote=data.markets?.[venue];
    const value = !stale && data.state !== 'MARKET_FROZEN' && quote?.state === 'FRESH' ? quote : null;
    tile(get('markets'),venue==='gate'?'Gate OPENAI_USDT':'Bitget PREOPAIUSDT',[
      `买一 ${fmt(value?.bid)} · 卖一 ${fmt(value?.ask)}`,
      value?.sourceAtMs ? `报价时间 ${localTime(value.sourceAtMs)}` : '暂无有效报价时间',
    ]);
  }
  if (!stale && data.state !== 'MARKET_FROZEN' && ['bitget','gate'].every(venue=>data.markets?.[venue]?.state === 'FRESH')) for (const row of data.opportunities) {
    const lines = row.estimateSource==='RECONCILED_ACCOUNT_PROJECTION'
      ? row.inventoryThresholdBp==null ? ['当前无符合精度、深度和库存的拟成交量，动态门槛不可用'] : [
          `拟成交量 ${row.canonicalQuantity} · 动态门槛 ${displayBp(row.inventoryThresholdBp)}`,
          `保守净价差 ${displayBp(row.netEdgeBp)} · ${row.passesDynamicBp?'通过':'未通过'}盈利检查`,
          row.fundingBasis==='APPROVED_POOL'?'按获批资金池估算':'按账户可用余额只读测算 · 生产资金未授权',
        ]
      : [`公开盘口净价差 ${displayBp(row.top_net_bps)}`, '当前库存 BP 不可用 · 公开历史费率估算'];
    tile(get('opportunities'),`买 ${row.buy_venue} / 卖 ${row.sell_venue}`,lines);
  }
  if (!get('opportunities').children.length) get('opportunities').append(text('p','当前无可信双边机会数据。'));
  for (const [key,label] of Object.entries({orders:'未完成订单',fills:'已记账成交笔数',
      exposureUsdt:'当前风险敞口',realizedPnlUsdt:'已实现收益',todayPnlUsdt:'今日盈亏',fees:'实际手续费'}))
    metric(get('ledger'),label,stale?null:data[key]);
  for (const [key,label] of [['accounts','两地账户'],['inventory','两地库存']]) metric(get('accounts'),label,stale?null:data[key]);
  if (data.mode!=='OBSERVE_ONLY') metric(get('ledger'),'当前敞口数量',stale?null:data.exposureQuantity);
  if (!stale && data.balances) for (const [venue,assets] of Object.entries(data.balances)) {
    for (const [asset,balance] of Object.entries(assets))
      metric(get('accounts'),`${venue} ${asset}`,`总量 ${balance.total} · 可用 ${balance.available} · 冻结 ${balance.locked}`);
  }
  if (data.mode!=='OBSERVE_ONLY') {
    const pair = stale ? null : data.unfinishedPair;
    metric(get('ledger'),'未完成双腿',pair ? `${pair.sell} → ${pair.buy} · ${pair.state} · 首腿 ${fmt(pair.confirmedFirstFill)}`
      : stale || data.orders==null ? null : '无');
  }
  for (const fill of stale ? [] : data.recentFills ?? []) {
    get('recent-fills').append(text('li',`${localTime(fill.atMs)} · ${fill.venue} · ${fill.side} ${fill.quantity} @ ${fill.price}`));
  }
  if (!get('recent-fills').children.length) get('recent-fills').append(text('li','暂无可显示的生产成交。'));
  const r=data.rules;
  for (const [label,value] of [
    ['策略每腿额度',`${r.minLegUsdt}–${r.maxLegUsdt} USDT`],['单轮数量上限',r.maxCanonicalQuantity],
    ['盈利门槛','严格大于本笔动态库存 BP'],
    ['动态库存 BP',`${r.dynamicInventoryBp.min_bp}–${r.dynamicInventoryBp.max_bp} BP · 目标 50:50 · 软保护 ${Number(r.dynamicInventoryBp.reserve_ratio)*100}% · 指数 ${r.dynamicInventoryBp.curve_power}`],
    ['补腿净收益底线',stale || r.hedgeFloorBp == null ? null : `${r.hedgeFloorBp} BP`],
    [r.gateWakeMinIntervalMs == null ? '轮询 / 冷却' : '兜底检查 / 冷却',`${r.pollSeconds} / ${r.cooldownSeconds} 秒`],
    ['盘口门禁',`${r.maxMarketAgeMs} 毫秒`],
    ['订单模式',r.orderType],['生产资金上限',data.approvedCapitalUsdt === '' ? '不设总上限' : data.approvedCapitalUsdt],['生产总敞口',data.approvedExposureUsdt],
    ['生产日损',data.approvedDailyLossUsdt],['执行通道',channel],
    ['各地生产资金池',data.approvedQuoteByVenue],['生产单轮损失上限',data.approvedRoundLossUsdt],
  ]) metric(get('rules'),label,value);
}
async function poll() {
  try {
    const accessToken = sessionStorage.getItem('m4-dashboard-access');
    const headers = accessToken ? {Authorization:`Bearer ${accessToken}`} : {};
    const response=await fetch('/api/runtime',{cache:'no-store',headers,signal:AbortSignal.timeout(3000)});
    if (response.status===401 || response.status===403) {
      clearObservation('请从本机工作台的所有者入口打开');
      return;
    }
    if (!response.ok) throw Error('runtime');
    const data=await response.json();
    if (data.schema!==1 || !['M4_PUBLIC_EXCHANGE_OBSERVATION','M4_SIGNED_SPOT_RUNTIME'].includes(data.source)
        || (data.mode!=='PROTECTED_EXECUTION' && data.liveEnabled!==false)) throw Error('scope');
    render(data);
  } catch {
    clearObservation('交易后台暂时无法读取，行情及账户状态待更新');
  } finally {setTimeout(poll,2000);}
}
poll();
