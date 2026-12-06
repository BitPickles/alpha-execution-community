import {badge, empty, esc, fmt, heading, link, panel, time, urlId} from "./ui.mjs";
import {knownNumber,signedValue as signed} from "./trade-display.mjs";
import {fundingPeriodLabel, historyStepMs, marketHistoryChart, priceLabel, sampledFunding, sampledPrice} from "./market-history.mjs";
import {monitorConditionReading,monitorHistoryStart,monitorObservation} from "./monitor-observation.mjs";

const venue = {binance:"Binance", bitget:"Bitget", gate:"Gate", hyperliquid:"Hyperliquid", aster:"Aster"};
export const venueName = key => venue[key] ?? key;
const known = value => value !== undefined && value !== null;
const label = value => ({
  FRESH:"源时间可核对", RECEIPT_ONLY:"仅有采集时间", MISSING:"数据待核对", STALE:"数据过期", CLOCK_SKEW:"时钟偏差",
  FX_MISSING:"缺少可验证换算", BASIS_MISMATCH:"两腿价格口径不同", NO_COMMON_FRESH_PRICE:"缺少同口径现价", PRICE_MISSING:"报价待核对",
  UNMAPPED_OR_UNSUPPORTED:"资产或规格不可比", UNMAPPED:"资产映射待核实", VERIFIED_MAPPING:"规格已匹配",
  UNSUPPORTED_CONTRACT:"合约不可比", SETTLEMENT_MISMATCH:"结算资产不可比", MISSING_SIZE_RULES:"缺少规格",
  ACTIVE:"运行中", PAUSED:"已暂停", ARCHIVED:"已归档", RECOVERED:"已恢复", OPEN:"未解决",
  INDICATIVE:"当前指示", FORECAST:"预测", SETTLED:"已结算", VALID:"有有效观测", UNREACHABLE:"失联",
  ACCEPTED:"渠道已接收请求", SIMULATED:"本机模拟", UNAVAILABLE:"不可用", UNKNOWN:"未知",
  DEGRADED:"降级", UNSUPPORTED:"该子产品无支持样本", OK:"采集成功", INSUFFICIENT:"样本不足",
  RETRY:"等待重试", FAILED:"发送失败", CANCELED:"已取消", PENDING:"等待发送",
  PRICE:"单市场价格", SPOT_SPREAD:"跨所现货盘口", PERP_SPREAD:"跨所永续盘口", SPOT_PERP_SPREAD:"现货–永续盘口",
  FUNDING:"资金费或费率差", COMPOSITE:"组合观察", PRICE_LONG:"第一腿价格", PRICE_SHORT:"第二腿价格",
  SPREAD_BP:"方向性盘口价差（BP）", BOOK_MISSING:"等待两腿盘口", FUNDING_LONG_BP:"第一腿单期资金费（BP）",
  FUNDING_SHORT_BP:"第二腿单期资金费（BP）", FUNDING_WINDOW_BP:"窗口净资金费（BP）",
  EXPOSURE:"全平台未配平", ORDER_UNKNOWN:"订单结果未知", CORE_UNAVAILABLE:"核心服务失联",
  PROTECTION:"核心保护异常", DATA_DEGRADED:"关键数据降级", CONTROLLED:"受控异常",
  telegram:"Telegram", bark:"Bark", ON_TIME:"准点生成", LATE:"补报",
}[value] ?? value ?? "未知");
const option = (value, text, active) => `<option value="${esc(value)}"${value === active ? " selected" : ""}>${esc(text)}</option>`;
const options = (values, active) => values.map(([value,text]) => option(value,text,active)).join("");
export const details = (name, id, tab, listQuery) =>
  "#" + name + (id ? "/" + urlId(id) : "") + (tab ? "/" + urlId(tab) : "") + (listQuery ? "/" + urlId(listQuery) : "");
export const sourceLabel = mode => mode === "FIXTURE" ? "离线模拟" : mode === "PUBLIC" ? "公开行情快照" : "来源待核对";
export const facts = items => `<dl class="ops-facts">${items.map(([name,value]) => `<div><dt>${esc(name)}</dt><dd>${esc(value ?? "未知")}</dd></div>`).join("")}</dl>`;
const go = (title, path) => link(title, path, "button");
const clock = value => known(value) ? time(value) : "未知";
const stateTag = value => badge(value === "P0" ? "CRITICAL" : value === "P1" ? "WARNING"
  : value === "FRESH" || value === "OK" || value === "RECOVERED" ? "HEALTHY" : value, label(value));
const button = (text, name, value = "") => `<button type="button" class="button" data-${name}="${esc(value)}">${esc(text)}</button>`;
function columnHeading(column) {
  if (typeof column === "string") return `<th scope="col">${esc(column)}</th>`;
  const {title, metric, sort} = column;
  const active = sort.startsWith(metric + "_");
  const descending = sort === metric + "_desc";
  const next = metric + (descending ? "_asc" : "_desc");
  return `<th scope="col"${active ? ` aria-sort="${descending ? "descending" : "ascending"}"` : ""}>
    <button class="market-sort" id="perpetual-sort-${metric}" type="submit" form="perpetual-filters" name="sort"
      value="${next}" title="按${title}${descending ? "升序" : "降序"}排列">${title}</button></th>`;
}
const table = (headers, rows, caption, {compact = ""} = {}) => rows.length
  ? `<div class="market-scroll" tabindex="0" aria-label="${esc(caption)}"><table class="market-table ${compact}"><thead><tr>${headers.map(columnHeading).join("")}</tr></thead>
    <tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`
  : empty("暂无记录");

export function navigation(route, session) {
  const active = route === "perpetual-detail" ? "perpetuals"
    : ["opportunities","opportunity-detail"].includes(route) ? "opportunities"
    : route.startsWith("watch") ? "watches" : route;
  return `<div class="market-navigation"><nav aria-label="市场监控视图">
    ${[["perpetuals","永续市场"],["opportunities","机会发现"],["watches","我的监控"]]
    .map(([id,title]) => `<a href="#${id}"${active === id ? ' aria-current="page"' : ''}>${title}</a>`).join("")}
    </nav>${session.role === "mobile" ? '<span class="market-muted">手机查看与知悉</span>' : ""}</div>`;
}

function coverage(meta, help, kind = null) {
  const spotOnly = kind === "SPOT";
  const items = (meta.coverage ?? []).filter(row => !kind || row.kind === kind);
  const affected = items.filter(row => ["DEGRADED","UNAVAILABLE"].includes(row.status)).length;
  return `<details class="market-coverage" data-market-disclosure="sources">
    <summary>数据说明${affected ? ` <span class="market-warning">${affected} 类采集异常</span>` : ""}</summary>
    <div class="market-disclosure-body">
    <p>${esc(help)}</p>${kind === "PERP" ? `<p>${esc(annualBasis)} 正费率多付空，负费率空付多。</p>` : ""}
    <p>上次完整扫描 ${clock(meta.last_full)}（北京时间）</p>
    ${table(["交易所", "产品", "状态", spotOnly ? "目录 / 已映射" : "目录 / 已映射 / 资金费 / 可用 OI", "来源与缺口"], items.map(row => [
      esc(venueName(row.venue)), esc(row.kind), stateTag(row.status),
      esc([row.count, row.mapped, ...(spotOnly ? [] : [row.funding_available, row.open_interest_available])].map(n => n ?? "未知").join(" / ")),
      `<span>${esc(row.note ?? "—")}</span><small>最后成功 ${clock(row.last_ok)}</small>`,
    ]), "交易所公开市场覆盖")}</div></details>`;
}

const basisName = name => ({last:"成交价 last", mark:"标记价 mark", index:"指数价 index", mid:"中间价 mid"})[name] ?? name;
const priceBasis = (row, basis) => basis && row.prices[basis] ? basis : ["last","mark","index","mid"].find(b => row.prices[b]);
const funding = (row, at = Date.now()) => {
  if (row.kind === "SPOT") return "现货无资金费";
  const fee = row.funding;
  if (!known(fee?.value)) return "费率未知";
  const value = Number(fee.value);
  const direction = value > 0 ? "多付空" : value < 0 ? "空付多" : "零费率";
  const annual = known(fee.annualized_rate) ? Number(fee.annualized_rate) * 100 : null;
  const next = fee.next_at > at ? clock(fee.next_at) : fee.next_at ? "待更新" : "未知";
  return `<strong>${fmt(value * 100, "%", 6)}</strong><small>${label(fee.kind)} · ${direction} · ${label(fee.quality)}</small>
    <small>下次 ${next} · 周期 ${fee.interval_ms ? fee.interval_ms / 3600000 + " 小时" : "未知"}</small>
    <small>简单年化 <strong>${annual > 0 ? "+" : ""}${fmt(annual, "%", 4)}</strong></small>`;
};

const annualBasis = "简单年化 = 单期资金费率 ×（365 天 ÷ 单期时长），假设当前费率和周期保持不变。";
const readable = quality => quality === "FRESH" || quality === "RECEIPT_ONLY";
const note = message => `<small class="market-warning">${esc(message)}</small>`;
const shortTime = at => clock(at).replace(/:\d{2}$/,"");

function compactPrice(row, basis) {
  const choice = priceBasis(row,basis);
  const point = row.prices[choice];
  if (!point) return note("报价待核对");
  return `${fmt(point.value,row.quote)} <span class="market-muted">${esc(priceLabel(choice))}</span>
    ${readable(point.quality) ? "" : note(label(point.quality))}`;
}

function compactFunding(row) {
  if (row.kind === "SPOT") return '<span class="market-muted">—</span>';
  const fee = row.funding;
  if (!known(fee?.value)) return note("费率待核对");
  const period = fee.interval_ms ? fee.interval_ms / 3600000 + "h" : "";
  const kind = fee.kind === "INDICATIVE" ? "" : label(fee.kind);
  return `${signed(Number(fee.value) * 100,"%",6)}
    <span class="market-muted">${esc([period,kind].filter(Boolean).join(" · "))}</span>
    ${readable(fee.quality) ? "" : note(label(fee.quality))}`;
}

const annualized = row => known(row.funding?.annualized_rate)
  ? signed(Number(row.funding.annualized_rate) * 100,"%",4) : '<span class="market-muted">—</span>';
const listHeader = (title, data, count) => `<header class="market-list-head">
  <h1>${title}</h1><span class="market-muted">${esc(count)}</span>
  <div class="market-list-time"><span>${data.meta.last_scan ? "扫描于 " + esc(shortTime(data.meta.last_scan)) + "（北京时间）" : "等待首轮采集"}</span>
    ${button("刷新","market-refresh")}</div>
  ${data.meta.degraded ? `<p class="market-warning">采集降级 · ${esc(data.meta.degraded)} · 上次完整扫描 ${shortTime(data.meta.last_full)}</p>` : ""}
</header>`;

const pagination = data => data.rows.length ? `<div class="market-strip market-pagination" aria-label="分页">
  ${data.offset > 0 ? button("上一页","market-page",Math.max(0,data.offset-data.limit)) : ""}
  ${data.rows.length ? "第 " + (data.offset + 1) + "–" + Math.min(data.offset + data.limit,data.total) + " 项" : ""}
  ${data.offset + data.limit < data.total ? button("下一页","market-page",data.offset + data.limit) : ""}</div>` : "";

const interestUnit = row => ({base:row.native_base ?? row.base, contracts:"张", "exchange-native":"交易所原值"})[row.open_interest_unit];
const interestRaw = row => known(row.open_interest) ? row.open_interest + " " + (interestUnit(row) ?? "") : null;
const compactNumber = new Intl.NumberFormat("zh-CN",{notation:"compact",maximumFractionDigits:2});

function compactInterest(row) {
  const interest = row.open_interest_point;
  if (!interest) return '<span class="market-muted">待采集</span>';
  const notional = row.open_interest_usdt ?? interest.notional;
  const unit = known(row.open_interest_usdt) ? "USDT" : interest.notional_unit;
  if (known(notional))
    return `<span title="按合约面值或标记价折算">≈${esc(compactNumber.format(Number(notional)))} <span class="unit">${esc(unit)}</span></span>`;
  return fmt(interest.value,interestUnit(row),4) + (readable(interest.quality) ? "" : note(label(interest.quality)));
}

export function perpetualDetail(row, at, role, back) {
  const returnLink = link("返回永续市场",back,"market-quiet-link");
  if (!row) return heading("永续合约详情","当前清单未找到此合约。",returnLink);
  const fee = row.funding;
  const interest = row.open_interest_point;
  const market = [venueName(row.venue), row.symbol, "永续"].join(" · ");
  return `${heading(row.native_base ?? row.base,market,returnLink)}
    <div class="market-columns">
      ${panel("资金费详情", `<div class="market-leg"><div>${funding(row,at)}</div>
        ${facts([["资金费来源",fee?.source],
          ["费率源时间 / 采集",fee ? clock(fee.source_at) + " / " + clock(fee.observed_at) : null]])}</div>`)}
      ${panel("未平仓量（OI）", `<div class="market-leg"><div>${compactInterest(row)}</div>
        ${facts([["OI 原值",interestRaw(row)],["OI 来源",interest?.source],
          ["OI 源时间 / 采集",interest ? clock(interest.source_at) + " / " + clock(interest.observed_at) : null],
          ...(row.open_interest_fx ? [["OI 换算来源",row.open_interest_fx.source + " · " + clock(row.open_interest_fx.source_at)]] : [])])}</div>`)}
    </div>
    <div class="market-strip">${go("查看同标的机会",sameAssetOpportunities(row.base))}
      ${role === "owner" ? go("加入监控",details("watch-new",row.id)) : ""}</div>`;
}

const searchField = value => `<label>资产 / 合约<input name="q" value="${esc(value)}" placeholder="BTC"></label>`;
const venueField = value => `<label>交易所<select name="venue">${options([["","全部"],...Object.entries(venue)],value)}</select></label>`;
const applyFilters = '<button class="button" type="submit">应用筛选</button>';

const perpetualMetrics = [
  {metric:"period", title:"单期资金费", suffix:"period_pct", unit:"%"},
  {metric:"annual", title:"折合年化", suffix:"annual_pct", unit:"%"},
  {metric:"oi", title:"未平仓量（OI）", suffix:"oi_usdt", unit:"USDT"},
];

export function perpetuals(data, filters) {
  const f = key => filters.get(key) ?? "";
  const listQuery = filters.toString();
  const selected = new Set(filters.has("venues") ? f("venues").split(",").filter(Boolean)
    : f("venue") ? [f("venue")] : Object.keys(venue));
  const sort = f("sort") || "period_desc";
  const activeRanges = perpetualMetrics.filter(m => f("min_" + m.suffix) || f("max_" + m.suffix)).length;
  const columns = ["合约 / 交易所",...perpetualMetrics.map(m => ({...m,sort}))];
  return `${listHeader("永续市场",data,data.total.toLocaleString("zh-CN") + " 份合约")}
    <form id="perpetual-filters" class="market-list-filters" data-perpetual-filters>
      <fieldset class="market-venue-filter"><legend>交易所</legend><div>
        ${Object.entries(venue).map(([id,name]) => `<label><input type="checkbox" id="perpetual-venue-${id}"
          data-perpetual-venue value="${id}"${selected.has(id) ? " checked" : ""}>${esc(name)}</label>`).join("")}
      </div></fieldset>
      <div class="market-filter market-perpetual-searchbar">
        <div class="market-pair-search">
          <label>交易对搜索<input id="perpetual-q" name="q" value="${esc(f("q"))}" placeholder="输入代币或交易对"
            autocomplete="off" spellcheck="false" maxlength="120" role="combobox" aria-autocomplete="list"
            aria-controls="perpetual-suggestions" aria-expanded="false" data-perpetual-search></label>
          <ul id="perpetual-suggestions" role="listbox" aria-label="交易对联想" hidden></ul>
          <input type="hidden" name="match" value="${f("match") === "exact" ? "exact" : ""}">
        </div>
        ${applyFilters}
      </div>
      <div class="market-list-disclosures">
        <details data-market-disclosure="perpetual-ranges"><summary>数值筛选${activeRanges ? ` <span class="market-active-count">${activeRanges} 项</span>` : ""}</summary>
          <div class="market-disclosure-body">
            <div class="market-metric-ranges">${perpetualMetrics.map(({title,suffix,unit}) => `<fieldset data-market-range>
              <legend>${title}（${unit}）</legend>
              ${[["min","最低"],["max","最高"]].map(([bound,name]) => `<label>${name}
                <input type="number" step="any" ${unit === "USDT" ? 'min="0" ' : ""}name="${bound}_${suffix}"
                  value="${esc(f(bound + "_" + suffix))}" placeholder="不限"></label>`).join("")}
            </fieldset>`).join("")}</div>
            <p class="market-muted">OI 范围按可核对的 USDT 名义金额筛选。</p>
          </div>
        </details>
        ${coverage(data.meta,"点表头可切换升降序。OI 按可核对的 USDT 名义金额排序，无法换算的行排在末尾。","PERP")}
      </div>
    </form>
    ${data.rows.length ? table(columns, data.rows.map(row => [
      `<a class="market-reveal" data-perpetual-detail id="perpetual-contract-${urlId(row.id)}"
        href="${esc(details("perpetual-detail",row.id,listQuery))}" title="查看 ${esc(row.symbol)} 合约详情">
        <strong>${esc(row.native_base ?? row.base)}</strong>
        <small>${esc([venueName(row.venue),row.quote,row.scope === "hip3" ? "HIP-3" : null].filter(Boolean).join(" · "))}</small>
      </a>`,
      compactFunding(row),
      annualized(row),
      compactInterest(row),
    ]),"永续合约清单",{compact:"market-compact market-perpetual-table"}) : empty(!selected.size ? "请勾选要查看的交易所" : data.meta.last_scan ? "未找到符合筛选条件的合约" : "等待首轮采集")}
    ${pagination(data)}`;
}

const opportunityKinds = {"SPOT–SPOT":"跨所现货","SPOT–PERP":"现货与永续","PERP–PERP":"跨所永续"};
const direction = (leg, side) => leg.kind === "SPOT" ? (side === 1 ? "卖出" : "买入") : (side === 1 ? "做空" : "做多");

const opportunitySorts = [["settlement","下次结算最近"],["price","参考价差最高"],["funding","8 小时单期费率差最高"]];
const opportunityDeadline = value => Number.isSafeInteger(value) ? value : Infinity;
const opportunityExpiry = (at, replacement) => Number.isSafeInteger(at)
  ? ` data-opportunity-valid-until="${at}" data-opportunity-expired-label="${esc(replacement)}"` : "";
const settlementDeadline = point => point?.settlement_state === "KNOWN" && Number.isSafeInteger(point.next_at)
  ? Math.min(point.next_at,opportunityDeadline(point.valid_until)) : 0;

function opportunityRate(point, at) {
  const deadline = point?.kind === "FORECAST" ? settlementDeadline(point) : opportunityDeadline(point?.valid_until);
  if (!["INDICATIVE","FORECAST"].includes(point?.kind) || !readable(point.rate_quality) || !knownNumber(point.rate) || deadline <= at) {
    const status = ["STALE","CLOCK_SKEW"].includes(point?.rate_quality) ? label(point.rate_quality) : "费率待核对";
    return `<span data-opportunity-rate>${note(status)}</span>`;
  }
  const kind = point.kind === "INDICATIVE" ? "指示费率" : "预测费率";
  return `<span data-opportunity-rate${opportunityExpiry(deadline,"费率待核对")}>
    ${signed(Number(point.rate) * 100,"%",8)} <span class="market-opportunity-rate-kind">${kind}</span></span>`;
}

function opportunitySettlement(point, at, compact = false) {
  const deadline = settlementDeadline(point);
  const waiting = "结算待核对";
  const date = new Date(point?.next_at);
  if (!deadline || deadline <= at || !Number.isFinite(date.getTime())) {
    return `<span data-opportunity-settlement>${note(waiting)}</span>`;
  }
  const value = compact && date.getUTCSeconds() === 0 ? shortTime(point.next_at) : clock(point.next_at);
  return `<span data-opportunity-settlement${opportunityExpiry(deadline,waiting)}>
    ${compact ? "下次 " : ""}<time datetime="${date.toISOString()}" title="${esc(clock(point.next_at))} 北京时间">${esc(value)}</time></span>`;
}

function opportunityLeg(leg, index, point, at, spotPrices) {
  return `<div class="market-opportunity-leg">
    <span class="market-muted">${direction(leg,index)}</span> <strong>${esc(venueName(leg.venue))}</strong>
    <small class="market-opportunity-symbol">${esc(leg.symbol)} · ${leg.kind === "SPOT" ? "现货" : "永续"}</small>
    ${leg.kind === "PERP" ? `<div>${opportunityRate(point,at)} <span class="market-muted">${fundingPeriodLabel(point?.interval_ms)}</span></div>
      <small>${opportunitySettlement(point,at,true)}</small>` : spotPrices ? `<div>${compactPrice(leg,"last")}</div>` : '<small>现货无资金费</small>'}</div>`;
}

function opportunityEightHour(pair, at, detail = false) {
  const single = pair.single_period;
  const points = single?.legs ?? [];
  const deadline = points.length === 2 ? Math.min(...points.map(settlementDeadline)) : 0;
  if (!pair.mapped || !knownNumber(single?.funding_bp) || deadline <= at)
    return detail ? "" : '<span class="market-muted">—</span>';
  const value = signed(single.funding_bp,"BP",6);
  return detail
    ? `<p class="market-muted" data-opportunity-eight-hour${opportunityExpiry(deadline,"")}>8 小时单期费率差（空腿 − 多腿） ${value}</p>`
    : `<span data-opportunity-list-eight-hour${opportunityExpiry(deadline,"—")}>${value}</span>`;
}

export function opportunitySpread(pair, at, detail = false) {
  const deadline = opportunityDeadline(pair.single_period?.price_valid_until);
  const name = "参考价差";
  const valid = pair.mapped && pair.basis && readable(pair.price_state) && knownNumber(pair.spread_bp) && deadline > at;
  const state = pair.mapped === false ? "UNMAPPED_OR_UNSUPPORTED" : pair.price_state ?? "PRICE_MISSING";
  const value = valid
    ? `<span data-opportunity-spread${opportunityExpiry(deadline,detail ? "待核对" : "价差待核对")}>${signed(pair.spread_bp,"BP",3)}
      <small>${esc(priceLabel(pair.basis))}</small>${pair.outlier ? note("大幅偏离") : ""}</span>`
    : note(deadline <= at ? "报价过期" : label(state));
  return detail ? `<p class="market-muted market-opportunity-spread">${name} ${value}</p>` : value;
}

export function opportunities(data, filters) {
  const f = key => filters.get(key) ?? "";
  const spot = data.view === "spot";
  const at = data.at ?? Date.now();
  const listQuery = filters.toString();
  const mapping = f("mapped") || "yes";
  const modes = [["funding","资金费机会"],["spot","现货价差"]];
  const common = new URLSearchParams([...filters].filter(([key]) => ["q","venue","limit"].includes(key)));
  const advanced = ["min_bp","min_volume","quality",...(spot ? [] : ["min_period_bp","settles_hours","mapped"])];
  const activeAdvanced = advanced.filter(key => f(key) && (key !== "mapped" || mapping !== "yes")).length;
  const sort = data.sort ?? (opportunitySorts.some(([value]) => value === f("sort")) ? f("sort") : "settlement");
  let noRows = empty(data.total ? "当前页暂无组合" : !data.meta.market_count
    ? data.meta.coverage?.some(s => s.status === "UNAVAILABLE") ? "交易所接口不可用"
      : data.meta.last_scan ? "当前采集样本不足" : "等待首轮采集"
    : spot ? "暂无符合条件的跨所现货价差" : "暂无符合条件的候选组合");
  if (!spot && mapping === "yes" && f("q").trim() && !data.total && data.meta.market_count) {
    const all = new URLSearchParams(filters);
    all.set("mapped","any");
    all.delete("offset");
    noRows = `<div class="empty"><strong>当前筛选下没有规格已匹配的组合</strong>
      <p>${link("查看全部观察",details("opportunities",all.toString()),"market-quiet-link")}</p></div>`;
  }
  const columns = spot ? ["标的","买入市场","卖出市场","参考价差"]
    : ["标的","第一腿","第二腿","参考价差","8 小时单期费率差"];
  const mappingLabel = spot ? "" : {yes:" · 规格已匹配",any:" · 全部",no:" · 待核实或不可比"}[mapping] ?? "";
  return `${listHeader("机会发现",data,data.total.toLocaleString("zh-CN") + " 组观察" + mappingLabel)}
    <nav class="market-modes" aria-label="机会类型">
      ${modes.map(([view,title]) => {
        const params = new URLSearchParams(common);
        if (view === "spot") params.set("view","spot");
        return `<a href="${esc(details("opportunities",params.toString()))}"${(view === "spot") === spot ? ' aria-current="page"' : ""}>${title}</a>`;
      }).join("")}
    </nav>
    <form class="market-list-filters" data-opportunity-filters>
      ${spot ? '<input type="hidden" name="view" value="spot">' : ""}
      <div class="market-filter market-filter-primary${spot ? " market-filter-short" : ""}">
        ${searchField(f("q"))}
        ${venueField(f("venue"))}
        ${spot ? "" : `<label>组合<select name="combo">${options([["","全部"],["PERP–PERP","跨所永续"],["SPOT–PERP","现货–永续"]],f("combo"))}</select></label>
          <label>排序<select name="sort">${options(opportunitySorts,sort)}</select></label>`}
        ${applyFilters}
      </div>
      <div class="market-list-disclosures">
        <details class="market-advanced" data-market-disclosure="advanced">
          <summary>高级筛选${activeAdvanced ? ` <span class="market-active-count">${activeAdvanced} 项</span>` : ""}</summary>
          <div class="market-disclosure-body market-filter">
            <label>${spot ? "价差" : "参考价差"}至少（BP）<input name="min_bp" inputmode="decimal" value="${esc(f("min_bp"))}"></label>
            ${spot ? "" : `<label>8 小时单期费率差至少（BP）<input name="min_period_bp" inputmode="decimal" value="${esc(f("min_period_bp"))}"></label>
              <label>几小时内结算<input type="number" min="1" max="168" name="settles_hours" value="${esc(f("settles_hours"))}"></label>
              <label>合约规格<select name="mapped">${options([["yes","规格已匹配"],["any","全部观察"],["no","待核实或不可比"]],mapping)}</select></label>`}
            <label>两腿最低日成交额<input name="min_volume" inputmode="decimal" value="${esc(f("min_volume"))}"></label>
            <label>数据状态<select name="quality">${options([["","全部"],...["FRESH","RECEIPT_ONLY","STALE"].map(s => [s,label(s)])],f("quality"))}</select></label>
            ${data.total > 12 || filters.has("limit") ? `<label>每页显示<select name="limit">${options(
              [...new Set([12,25,50,data.limit])].sort((a,b)=>a-b).map(n=>[String(n),n+" 组"]),String(data.limit))}</select></label>` : ""}
            ${button("复制已应用筛选","copy-market-filters")}
          </div>
        </details>
        ${coverage(data.meta,spot ? "现货成交价换算到同一报价币后比较，从低价一侧到高价一侧。"
          : "默认按最近可核对的结算时间排列。规格匹配且两腿同为 8 小时才比较单期费率。参考价差取同口径报价，模拟盘口按实际观察到的深度另行测算。",spot ? "SPOT" : null)}
      </div>
    </form>
    ${data.rows.length ? table(columns,data.rows.map(row => [
      `<a class="market-reveal" data-opportunity-detail href="${esc(details("opportunity-detail",row.long,row.short,listQuery))}"
        aria-label="${esc([row.base ?? row.asset_id,...row.legs.map((leg,i)=>direction(leg,i)+" "+venueName(leg.venue)),"查看详情"].join("，"))}">
        <strong>${esc(row.base ?? row.asset_id)}</strong><small>${esc(opportunityKinds[row.combo] ?? "市场组合")}</small></a>`,
      ...row.legs.map((leg,i) => opportunityLeg(leg,i,row.single_period?.legs?.[i],at,spot)),
      `<span class="market-opportunity-caption" aria-hidden="true">参考价差</span>${opportunitySpread(row,at)}`,
      ...(spot ? [] : [`<span class="market-opportunity-caption" aria-hidden="true">8 小时单期费率差</span>${opportunityEightHour(row,at)}`]),
    ]),"候选组合与数据证据",{compact:"market-compact market-opportunities-table" + (spot ? " market-spot-table" : "")}) : noRows}
    ${data.rows.length ? pagination(data)
      : data.total && data.offset > 0 ? button("回到第一页","market-page",0) : ""}`;
}

const fold = (key, title, content) => `<details class="market-fold" data-market-disclosure="${key}">
  <summary>${esc(title)}</summary><div class="market-disclosure-body">${content}</div></details>`;

function sameAssetOpportunities(base) {
  const params = new URLSearchParams(base ? {q:base} : {});
  return details("opportunities",params.toString());
}

function marketLegTable(legs, pair, fundingRows, bookTime = null) {
  const fundingRow = (title, values) => `<tr><th scope="row">${title}</th>${values.map((value,i) =>
    `<td>${legs[i].kind === "SPOT" ? "不适用" : value}</td>`).join("")}</tr>`;
  const quotes = legs.map(leg => {
    const basis = priceBasis(leg,pair.basis);
    const point = leg.prices[basis];
    const price = sampledPrice(point);
    if (price === null) return note(label(point?.quality ?? "PRICE_MISSING"));
    const observed = point.source_at ?? point.observed_at;
    const when = known(observed) ? " · " + clock(observed) : "";
    return `${fmt(point.value,leg.quote)}<small>${esc(priceLabel(basis) + when)}</small>`;
  });
  const quoteRows = bookTime === null ? [["行情价格", quotes]] : [["买一", "bid"], ["卖一", "ask"]].map(([title,side]) =>
    [title, legs.map((leg,i) => {
      const point = leg.book?.[side];
      if (!point || !readable(point.quality) || bookTime - (point.source_at ?? point.observed_at) > 180000)
        return note(point ? "盘口已过期" : "等待盘口");
      const value = fmt(point.value,leg.quote);
      return (i === 0 && side === "ask" || i === 1 && side === "bid") ? `<strong>${value}</strong>` : value;
    })]);
  return `<div class="market-scroll" aria-label="两腿行情">
    <table class="market-table"><thead><tr><th scope="col">项目</th>${legs.map((leg,i) =>
      `<th scope="col">${legs.length === 2 ? esc(direction(leg,i)) + " · " : ""}${esc(venueName(leg.venue))}<small>${esc(leg.symbol)} · ${leg.kind === "SPOT" ? "现货" : "永续"}</small></th>`).join("")}</tr></thead>
    <tbody>${quoteRows.map(([title,values]) => `<tr><th scope="row">${title}</th>${values.map(value => `<td>${value}</td>`).join("")}</tr>`).join("")}
    ${legs.some(leg => leg.kind === "PERP") ? fundingRows.map(([name,values]) => fundingRow(name,values)).join("") : ""}
    </tbody></table></div>`;
}

function opportunityLegTable(legs, pair, at) {
  const points = legs.map((_,i) => pair.single_period?.legs?.[i]);
  return marketLegTable(legs,pair,[
    ["单期资金费率",points.map(point => opportunityRate(point,at))],
    ["实际结算周期",points.map(point => fundingPeriodLabel(point?.interval_ms))],
    ["下次结算（北京时间）",points.map(point => opportunitySettlement(point,at))],
  ]) + opportunitySpread(pair,at,true) + opportunityEightHour(pair,at,true);
}

function watchLegTable(legs, pair, at) {
  const points = legs.map(leg => leg.funding);
  const rates = points.map(point => sampledFunding(point,at));
  const compare = pair.mapped && legs.length === 2 && legs.every((leg,i) =>
    leg.kind === "PERP" && Number(points[i]?.interval_ms) === 8 * 3600000 && rates[i] !== null);
  return marketLegTable(legs,pair,[
    ["单期资金费率",rates.map((rate,i) => rate === null
      ? note(label(points[i]?.quality === "STALE" ? "STALE" : "MISSING")) : signed(rate,"%",8))],
    ["实际结算周期",points.map(point => fundingPeriodLabel(point?.interval_ms))],
    ["下次结算（北京时间）",points.map(point => point?.next_at > at
      ? esc(clock(point.next_at)) + (readable(point.quality) ? "" : note("待核对"))
      : note(point?.next_at ? "待更新" : "待核对"))],
  ], legs.length === 2 ? at : null) + (compare ? `<p class="market-muted" data-opportunity-eight-hour>8 小时单期费率差（空腿 − 多腿） ${signed((rates[1] - rates[0]) * 100,"BP",6)}</p>` : "");
}

export function opportunityHistory(legs, pair, history, historyStep, seriesLabel = (leg,i) => direction(leg,i) + " · " + venueName(leg.venue), spreadLabel = "空腿 ÷ 多腿", showSpreadRange = false) {
  const step = historyStepMs(historyStep);
  const title = "行情历史";
  const rows = [...history].sort((a,b) => a.at - b.at);
  const prices = legs.map((leg,i) => {
    const basis = priceBasis(leg,pair.basis);
    return {label:seriesLabel(leg,i),quote:leg.quote,basis,
      points:rows.map(row => ({at:row.at,value:sampledPrice(row.markets[leg.id]?.prices?.[basis])}))};
  });
  const sharedPrice = prices[0].quote === prices[1].quote && prices[0].basis === prices[1].basis;
  const priceChart = sharedPrice
    ? marketHistoryChart({title:"价格历史 · " + priceLabel(prices[0].basis),unit:prices[0].quote,series:prices,step})
    : prices.map(series => marketHistoryChart({
      title:series.label + " · " + priceLabel(series.basis),unit:series.quote,series:[series],step,
    })).join("");
  const spreadChart = sharedPrice && pair.mapped ? marketHistoryChart({
    title:"参考价差历史",unit:"BP",step,zero:true,rangeLabel:showSpreadRange ? "参考价差" : "",series:[{label:spreadLabel,
      points:rows.map((row,i) => {
        const buy = prices[0].points[i].value, sell = prices[1].points[i].value;
        return {at:row.at,value:buy > 0 && sell > 0 ? (sell / buy - 1) * 10000 : null};
      })}],
  }) : "";
  const funds = legs.flatMap((leg,i) => leg.kind === "PERP" ? [{label:seriesLabel(leg,i),
    points:rows.map(row => {
      const point = row.markets[leg.id]?.funding;
      const period = point?.interval_ms;
      const indicative = point?.kind === "INDICATIVE" && readable(point.quality) && knownNumber(point.value);
      const value = indicative ? Number(point.value) * 100 : sampledFunding(point,row.at);
      const cycle = knownNumber(period) ? "周期 " + Number(period) / 60000 + " 分钟" : "周期待核对";
      return {at:row.at,value,period,note:cycle + (indicative ? " · 指示费率" : "")};
    })}] : []);
  const fundingChart = funds.length ? marketHistoryChart({
    title:"单期资金费率历史",unit:"%",series:funds,step,zero:true,
  }) : "";
  return `<section class="opportunity-history" aria-label="${title}">
    <div class="opportunity-history-header"><h2>${title}</h2><div class="market-strip" aria-label="历史采样频率">
      ${[["fast","近 2 小时"],["hour","近 24 小时"],["week","近 7 天"]].map(([id,label]) =>
        `<button type="button" class="button${id === historyStep ? " button-primary" : ""}" data-market-history="${id}"
          aria-pressed="${id === historyStep}">${label}</button>`).join("")}</div></div>
    <div class="market-history-charts">${priceChart}${fundingChart}${spreadChart}</div>
  </section>`;
}

const unverifiedPair = "两腿的资产映射或合约规格待核实，组合价差暂不可用。";

function opportunityMonitorActions(pair, legs, role) {
  if (role !== "owner") return "";
  if (pair.mapped) return `<div><button type="button" class="button button-primary" data-watch-pair
    data-long="${esc(pair.long)}" data-short="${esc(pair.short)}">加入监控</button>
    <output aria-live="polite"></output></div>`;
  return `<div class="actions">${legs.filter(leg => leg.kind === "PERP").map(leg =>
    go("监控 " + venueName(leg.venue) + " 单期资金费",details("watch-new",leg.id))).join("")}</div>`;
}

export function opportunity(data, role, listQuery = "", historyStep = "fast", mode = null) {
  const {pair, legs, history = []} = data;
  const spot = pair.combo === "SPOT–SPOT";
  const target = details("opportunities",listQuery || (spot ? "view=spot" : ""));
  const at = data.at ?? pair.funding_from ?? Date.now();
  const add = opportunityMonitorActions(pair,legs,role);
  return `<div class="opportunity-detail">
    ${link("返回机会发现",target,"market-quiet-link")}
    <div class="opportunity-header"><h1>${esc(pair.base ?? pair.asset_id)}</h1>${add}</div>
    ${pair.mapped ? '<p class="market-muted">参考价差按两边的行情价格计算。</p>'
      : `<p class="market-muted">${unverifiedPair}</p>`}
    <section class="opportunity-panel" aria-labelledby="opportunity-legs-title">
      <h2 id="opportunity-legs-title">${spot ? "两腿行情" : "两腿行情与资金费"}</h2>
      ${opportunityLegTable(legs,pair,at)}
      <p class="market-muted">${esc(sourceLabel(mode))} · ${esc(clock(at))} 北京时间${spot ? "" : " · 正费率多付空，负费率空付多"}</p>
    </section>
    ${opportunityHistory(legs,pair,history,historyStep)}
  </div>`;
}


function marketName(id) {
  const [exchange,kind,...symbol] = id.split("/");
  return symbol.length ? venueName(exchange) + " · " + symbol.join("/") + (kind === "SPOT" ? " 现货" : " 永续") : id;
}

export function watches(data, role) {
  return `${heading("我的监控","",role === "owner" ? go("新建监控","#watch-new") : "")}
    <div data-watch-list>${watchListTable(data)}</div>`;
}

export function watchListTable(data, now = Date.now()) {
  return table(["名称 / 类型","市场","条件 / 观测","状态","观测时间 / 订阅"],data.rows.map(row => {
    const {spec} = row;
    const observed = monitorObservation(row,now);
    const sample = observed.sample ?? observed.lastSample;
    const values = spec.conditions.map((rule,index) => {
      const reading = monitorConditionReading(sample,rule,index);
      const value = reading ? " · " + (observed.sample ? "当前 " : "上次有效 ") + fmt(reading.value) : "";
      return `<small>${esc(watchMetric(spec,rule) + " " + rule.op + " " + rule.threshold)}${value}</small>`;
    }).join("");
    return [
      link(spec.name,details("watch-detail",row.id),"text-link") + `<small>${esc(label(spec.type))}</small>`,
      `${esc(marketName(spec.long))}${spec.short ? `<small>${esc(marketName(spec.short))}</small>` : ""}`,
      values || (spec.short ? (observed.sample?.spread_basis === "book" && knownNumber(observed.sample.book_spread_bp)
        ? signed(observed.sample.book_spread_bp,"BP",2) : note("等待盘口")) : ""),
      watchStatus(observed) + (spec.recording ? "" : "<small>记录已停</small>"),
      `${watchObservationTime(observed)}<small>${esc(spec.subscriptions.map(label).join("、") || "外发关闭")}</small>`,
    ];
  }),"个人监控",{compact:"market-compact"});
}

export function conditionEditor(metric, op, threshold) {
  return `<fieldset class="market-condition"><legend>规则条件</legend>
    <label>指标<select name="metric">${options(["PRICE_LONG","PRICE_SHORT","SPREAD_BP","FUNDING_LONG_BP","FUNDING_SHORT_BP","FUNDING_WINDOW_BP"].map(m => [m,label(m)]),metric)}</select></label>
    <label>比较<select name="op">${options([[">",">"],["<","<"],[">=","≥"],["<=","≤"]],op)}</select></label>
    <label>阈值<input name="threshold" value="${esc(threshold)}" inputmode="decimal" required></label>
    ${button("移除此条件","remove-condition")}</fieldset>`;
}

function dateValue(value) {
  return value ? new Date(value + 8 * 3600000).toISOString().slice(0,16) : "";
}

function watchThreshold(value) {
  if (!knownNumber(value)) return "";
  const number = Number(value);
  const magnitude = Math.abs(number);
  if (magnitude && (magnitude < 1e-30 || magnitude >= 1e25)) return "";
  return typeof value === "string" && value.length <= 48 ? value : String(number);
}

function opportunityWatch(prefill) {
  const {pair, legs} = prefill;
  const threshold = pair.mapped && readable(pair.price_state) ? watchThreshold(pair.spread_bp) : "";
  const type = pair.combo === "SPOT–SPOT" ? "SPOT_SPREAD" : pair.combo === "SPOT–PERP" ? "SPOT_PERP_SPREAD" : "PERP_SPREAD";
  const basis = threshold && pair.basis ? pair.basis : "auto";
  const name = (pair.asset_id ?? pair.base) + " 方向价差";
  const source = basis === "auto" ? "共同报价口径" : priceLabel(basis);
  const choices = threshold ? [] : legs.flatMap((leg,i) => {
    const point = pair.single_period?.legs?.[i];
    if (leg.kind !== "PERP" || !point?.next_at || !knownNumber(point.rate)) return [];
    const value = watchThreshold(Number((Number(point.rate) * 10000).toPrecision(15)));
    if (!value) return [];
    const validUntil = Math.min(point.next_at,point.valid_until ?? point.next_at);
    return [`<button type="button" class="button" data-watch-use-funding="${esc(leg.id)}"
      data-threshold="${esc(value)}" data-name="${esc(leg.base + " " + venueName(leg.venue) + " 单期资金费")}"
      data-valid-until="${validUntil}" data-label="${esc(marketName(leg.id))}">${esc("监控 " + venueName(leg.venue) + " 单腿费率")}</button>`];
  });
  const summary = threshold ? `已预填方向性价差 · ${esc(source)} · ${signed(threshold,"BP",2)}`
    : "当前参考价差待核对。请填写方向性价差阈值" + (choices.length ? "，或选择可用的单腿资金费条件。" : "。");
  return {type,basis,threshold,name,
    hint:`<div data-watch-prefill><p class="market-muted" data-watch-prefill-note>${summary}</p>
      ${choices.length ? `<div class="actions">${choices.join("")}</div>` : ""}</div>`};
}

export function watchForm(data, catalogue, route, prefill) {
  const unverified = prefill?.pair && !prefill.pair.mapped;
  const draft = prefill?.pair?.mapped ? opportunityWatch(prefill) : null;
  const long = (unverified ? prefill.legs.find(leg => leg.kind === "PERP")?.id : null) ?? route.id ?? "";
  const funds = long.split("/")[1] === "PERP";
  const short = unverified ? "" : route.tab ?? "";
  const spec = data?.spec ?? {name:draft?.name ?? "",
    type:draft?.type ?? (funds ? "FUNDING" : "PRICE"), long, short, basis:draft?.basis ?? "auto",
    conditions:[{metric:draft ? "SPREAD_BP" : funds ? "FUNDING_LONG_BP" : "PRICE_LONG", op:">=",threshold:draft?.threshold ?? ""}],
    logic:"ALL", consecutive:1,cooldown_minutes:30,funding_hours:24,recording:true,subscriptions:[]};
  const usesWindow = spec.conditions.some(rule => rule.metric === "FUNDING_WINDOW_BP");
  const market = (name, text, value, list) => `<label>${text}
    <input name="${name}" value="${esc(value)}" list="${list}" placeholder="输入 BTC 等标的后选择市场" autocomplete="off" data-market-autocomplete>
    <datalist id="${list}">${catalogue.rows.map(r => option(r.id,venueName(r.venue) + " · " + r.kind + " · " + r.symbol,null)).join("")}</datalist></label>`;
  return `${heading(data ? "编辑监控" : "新建监控","",
    link("返回",data ? details("watch-detail",data.id) : "#watches","market-quiet-link"))}
    <form class="market-form" data-watch-form data-id="${esc(data?.id)}" data-version="${esc(data?.version)}"
      data-state="${esc(spec.state ?? "ACTIVE")}">
      ${unverified ? `<p class="market-muted">${unverifiedPair} 已预填单腿市场。</p>` : draft?.hint ?? ""}
      <div class="market-filter">
      <label>名称<input name="name" value="${esc(spec.name)}" maxlength="100" required></label>
      <label>类型<select name="type">${options(["PRICE","SPOT_SPREAD","PERP_SPREAD","SPOT_PERP_SPREAD","FUNDING","COMPOSITE"].map(k => [k,label(k)]),spec.type)}</select></label>
      ${market("long","第一腿 / 单市场",spec.long,"market-long")}
      ${market("short","第二腿（组合规则）",spec.short,"market-short")}
      <label>价格口径<select name="basis">${options([["auto","自动选共同口径"],...["last","mark","index","mid"].map(k => [k,basisName(k)])],spec.basis)}</select></label>
      <label>条件关系<select name="logic">${options([["ALL","全部满足"],["ANY","任一满足（各项有数据）"]],spec.logic)}</select></label>
      </div><div data-conditions>${(spec.conditions.length ? spec.conditions : [{metric:"SPREAD_BP",op:">=",threshold:""}])
        .map(c => conditionEditor(c.metric,c.op,c.threshold)).join("")}</div>
      <p class="market-muted" data-watch-window-note${usesWindow ? "" : " hidden"}>当前按 ${esc(spec.funding_hours)} 小时净资金费窗口观察，各腿按窗口内结算点估算。</p>
      <div>${button("增加条件","add-condition")}</div>
      ${fold("settings","高级设置与订阅",`<div class="market-form">
        <div class="market-filter">
          <div data-watch-window-field${usesWindow ? "" : " hidden"}><label>资金费窗口（小时）<input name="funding_hours" type="number" min="1" max="48" value="${spec.funding_hours}" required></label></div>
          <label>连续命中次数<input name="consecutive" type="number" min="1" max="30" value="${spec.consecutive}" required></label>
          <label>冷却（分钟）<input name="cooldown_minutes" type="number" min="1" max="1440" value="${spec.cooldown_minutes}" required></label>
          <label>有效开始（北京时间）<input name="active_from" type="datetime-local" value="${dateValue(spec.active_from)}"></label>
          <label>有效结束（北京时间）<input name="active_to" type="datetime-local" value="${dateValue(spec.active_to)}"></label>
        </div>
        <label>备注<textarea name="note" maxlength="600" rows="3">${esc(spec.note)}</textarea></label>
        <fieldset><legend>记录与机会订阅</legend>
          ${[["recording","保存采样与命中历史",spec.recording],["telegram","Telegram 静默",spec.subscriptions.includes("telegram")],
            ["bark","Bark 静默",spec.subscriptions.includes("bark")]].map(([id,name,on]) =>
            `<label class="market-check"><input type="checkbox" name="${id}"${on ? " checked" : ""}>${name}</label>`).join("")}
        </fieldset></div>`)}
      <div class="market-form-actions"><button type="submit" class="button button-primary">保存监控</button><output aria-live="polite"></output></div>
    </form>`;
}

const watchOperator = op => ({">=":"≥","<=":"≤"})[op] ?? op;
const watchMetric = (spec, rule) => rule.metric === "FUNDING_WINDOW_BP" && knownNumber(spec.funding_hours)
  ? spec.funding_hours + " 小时净资金费" : label(rule.metric).replace(/（BP）$/,"");
const watchUnit = (rule, legs) => rule.metric.startsWith("PRICE_")
  ? legs[rule.metric === "PRICE_SHORT" ? 1 : 0]?.quote ?? "" : "BP";
const watchValue = (value, unit) => unit === "BP" ? signed(value,unit,4) : fmt(value,unit,8);
const watchHit = hit => hit === true ? badge("HEALTHY","已命中") : hit === false ? badge("INFO","未命中") : badge("UNKNOWN","待核对");

function watchStatus(observed) {
  const tone = observed.status === "CURRENT" ? "HEALTHY" : observed.status === "STALE" ? "WARNING" : "INFO";
  return `<span data-monitor-observation-status="${esc(observed.status)}">${badge(tone,observed.label)}</span>`;
}

function watchObservationTime(observed) {
  if (observed.sampleAt) return `<span>观测 ${esc(clock(observed.sampleAt))} 北京时间</span>`;
  return observed.lastValidAt
    ? `<span data-monitor-last-valid>上次有效 ${esc(clock(observed.lastValidAt))} 北京时间</span>` : "";
}

function watchSignals(row, legs, observed) {
  const {spec,current} = row;
  const sample = observed.sample ?? observed.lastSample;
  const readings = spec.conditions.map((rule,i) => {
    const fact = monitorConditionReading(sample,rule,i);
    return {title:watchMetric(spec,rule),unit:watchUnit(rule,legs),rule,
      value:fact?.value,hit:observed.sample ? fact?.hit : null};
  });
  if (!readings.length && spec.short) {
    const spread = observed.sample?.spread_basis === "book" ? observed.sample.book_spread_bp : null;
    return `<section class="watch-signal" data-watch-signal aria-label="盘口价差"><div class="watch-current-reading">
      <div><span>买入腿卖一 → 卖出腿买一</span><strong data-watch-current>${knownNumber(spread) ? signed(spread,"BP",2) : "等待盘口"}</strong></div>
      </div><div class="watch-observation">盘口价差 · 扣费前 ${watchObservationTime(observed)}</div></section>`;
  }
  const valid = observed.status === "CURRENT" && readings.every(reading => typeof reading.hit === "boolean");
  const matched = valid && typeof sample?.matched === "boolean" ? sample.matched : null;
  const hasPrior = !observed.sample && readings.some(reading => knownNumber(reading.value));
  const observationLabel = observed.sample ? "当前值" : hasPrior ? "上次有效" : "观测值";
  const reading = readings[0];
  const lastHit = current?.last_hit ?? row.hits?.[0]?.at;
  const single = reading && readings.length === 1 ? `<div class="watch-current-reading">
    <div><span>${esc(reading.title)}${hasPrior ? " · 上次有效" : ""}</span><strong data-watch-current>${watchValue(reading.value,reading.unit)}</strong></div>
    <div><span>门槛</span><strong>${esc(watchOperator(reading.rule.op))} ${watchValue(reading.rule.threshold,reading.unit)}</strong></div>
    <div data-watch-verdict>${watchHit(matched)}</div></div>` : "";
  const multi = readings.length > 1 ? `<div class="watch-current-rules">
    <div class="watch-logic"><strong>${spec.logic === "ANY" ? "任一条件" : "全部条件"}</strong>
      ${observed.sample ? `<span>${readings.filter(item => item.hit === true).length} / ${readings.length} 满足</span>` : ""}<span data-watch-verdict>${watchHit(matched)}</span></div>
    ${table(["监控条件",observationLabel,"门槛","状态"],readings.map(item => [
      esc(item.title),watchValue(item.value,item.unit),
      esc(watchOperator(item.rule.op)) + " " + watchValue(item.rule.threshold,item.unit),watchHit(item.hit),
    ]),"监控条件",{compact:"market-compact"})}</div>` : "";
  return `<section class="watch-signal" data-watch-signal aria-label="监控观测">${single}${multi}
    <div class="watch-observation">${watchObservationTime(observed)}
      ${lastHit ? `<span>最近触发 ${esc(shortTime(lastHit))}</span>` : ""}</div>
  </section>`;
}

function watchHistory(row, historyStep, legs, index) {
  const {spec} = row;
  const rule = spec.conditions[index] ?? spec.conditions[0];
  if (!rule) {
    const points = [...(row.history ?? [])].filter(s => s.data?.spread_basis === "book").reverse()
      .map(s => ({at:s.at,value:s.data.book_spread_bp}));
    return spec.short && points.length ? `<section class="watch-history"><h2>盘口价差历史</h2>
      <div>${marketHistoryChart({title:"盘口价差",unit:"BP",series:[{label:"盘口价差",points}],step:historyStepMs(historyStep),interactive:true})}</div></section>` : "";
  }
  const selected = spec.conditions.indexOf(rule);
  const range = historyStep === "hour" ? 7 : 1;
  const since = Math.max(monitorHistoryStart(row,selected),Date.now() - range * 86400000);
  const read = entry => entry.data?.conditions?.[selected];
  const points = entries => (entries ?? []).filter(entry => entry.at >= since && read(entry)?.metric === rule.metric
    && (rule.metric !== "SPREAD_BP" || entry.data?.spread_basis === "book"))
    .map(entry => {
      const condition = read(entry);
      return {at:entry.at,value:condition.value,threshold:condition.threshold,hit:condition.hit,
        note:"门槛 " + watchOperator(condition.op) + " " + condition.threshold};
    }).sort((a,b) => a.at - b.at);
  const samples = points(row.history);
  const observed = [...samples,...points(row.hits)];
  const thresholds = new Map(observed.map(({at,threshold}) => [at,{at,value:threshold}]));
  const hits = new Map(observed.filter(point => point.hit === true && knownNumber(point.value))
    .map(point => [point.at,point]));
  const historyModes = [["fast","近 24 小时"],["hour","近 7 天"]].map(([step,title]) =>
    `<button type="button" class="button${step === historyStep ? " button-primary" : ""}" data-market-history="${step}"
      aria-pressed="${step === historyStep}">${title}</button>`).join("");
  return `<section class="watch-history" aria-label="监控趋势">
    <div class="watch-section-head"><h2>监控趋势</h2><div class="market-strip" aria-label="采样范围">${historyModes}</div></div>
    ${spec.conditions.length > 1 ? `<label class="watch-history-select">指标<select id="watch-history-condition" data-watch-history-condition>
      ${options(spec.conditions.map((item,i) => [String(i),String(i+1) + " · " + watchMetric(spec,item)]),String(selected))}</select></label>` : ""}
    ${marketHistoryChart({title:watchMetric(spec,rule),unit:watchUnit(rule,legs),step:historyStepMs(historyStep),interactive:true,
      series:[
        {label:"观测值",points:samples},
        {label:"门槛",kind:"threshold",points:[...thresholds.values()].sort((a,b) => a.at - b.at)},
        {label:"条件命中",kind:"hit",points:[...hits.values()].sort((a,b) => a.at - b.at)},
      ]})}
  </section>`;
}

function watchDialog(name, title, content) {
  return `<dialog class="watch-dialog" data-watch-dialog="${name}" aria-labelledby="watch-${name}-title">
    <header class="watch-section-head"><h2 id="watch-${name}-title">${esc(title)}</h2>
      <button type="button" data-watch-close>关闭</button></header>${content}</dialog>`;
}

const watchReceiptLabel = disposition => ({
  WATCHING:"正在观察",RECEIVED:"已接收",DECLINED:"已拒绝",REVIEW_REQUIRED:"待复核",
})[disposition] ?? "处理状态待核对";

function watchRecords(row) {
  const triggers = (row.hits ?? []).map(item => [
    esc(clock(item.at)),knownNumber(item.version) ? esc(item.version) : "待核对",
  ]);
  const triggerRecords = triggers.length ? `<details class="watch-record" data-watch-trigger-records>
    <summary><strong>整条监控触发记录</strong></summary>
    ${table(["时间（北京时间）","规则版本"],triggers,"整条监控触发记录",{compact:"market-compact"})}</details>` : "";
  const handoffs = (row.handoffs ?? []).map(item => `<details class="watch-record"><summary>
    <span>${esc(clock(item.at))}</span><strong>候选交接</strong><small>${esc(watchReceiptLabel(item.receipts?.[0]?.data?.disposition))}</small></summary>
    ${facts([["提交原因",item.snapshot?.reason]])}
    ${item.receipts?.length ? table(["时间（北京时间）","处理结果"],item.receipts.map(receipt => [
      esc(clock(receipt.at)),esc(watchReceiptLabel(receipt.data?.disposition)),
    ]),"历史候选回执",{compact:"market-compact"}) : ""}</details>`).join("");
  return watchDialog("records","触发与处理记录",`${triggerRecords}${handoffs ? `<h3>历史候选回执</h3>${handoffs}` : ""}
    ${triggerRecords || handoffs ? "" : empty("尚无触发或处理记录")}`);
}

function watchSources(legs, pair, mode) {
  return watchDialog("sources","数据来源",`<p class="market-muted">${esc(sourceLabel(mode))} · 时间均为北京时间</p>
    ${legs.map(leg => {
      const basis = priceBasis(leg,pair?.basis), point = leg.prices[basis], fee = leg.funding;
      return `<h3>${esc(marketName(leg.id))}</h3>${facts([
        ...(legs.length === 2 ? [["盘口来源",leg.book?.bid?.source],["盘口采样",clock(leg.book?.bid?.observed_at)]]
          : [["价格口径",basis ? priceLabel(basis) : null],["价格来源",point?.source],["行情采样",clock(point?.observed_at)]]),
        ...(leg.kind === "PERP" ? [["费率来源",fee?.source],["费率采样",clock(fee?.observed_at)],
          ["结算时间依据",fee?.schedule_source]] : []),
      ])}`;
    }).join("")}
    ${pair && !readable(pair.price_state) ? `<p class="market-warning">${esc(label(pair.price_state))}</p>` : ""}`);
}

export function watchPanels(row, reference, mode, now = Date.now()) {
  const {spec} = row;
  const observed = monitorObservation(row,now);
  const ids = [spec.long,spec.short].filter(Boolean);
  const matches = (legs,i) => legs?.[i]?.id === ids[i] ? legs[i] : null;
  const sample = observed.sample ?? observed.lastSample;
  const recorded = sample && ids.every((_,i) => matches(sample.legs,i)) ? sample : null;
  const shown = recorded ?? reference;
  const observedLegs = ids.map((_,i) => matches(shown?.legs,i));
  const candidates = [recorded?.pair];
  const pair = candidates.find(item => item?.long === spec.long && item?.short === spec.short);
  const legs = observedLegs.map((leg,i) => {
    if (leg) return leg;
    const [venue,kind,...symbol] = ids[i].split("/");
    return {id:ids[i],venue,kind,symbol:symbol.join("/"),prices:{}};
  });
  const at = recorded ? observed.sampleAt ?? observed.lastValidAt : reference?.pair?.funding_from ?? reference?.at;
  const context = recorded ? observed.sample ? "监控采样" : "上次有效" : "等待监控采样";
  return {pair,legs,observedLegs,state:watchStatus(observed),signals:watchSignals(row,legs,observed),
    market:watchLegTable(legs,pair ?? {},Math.max(at ?? 0,now)),
    source:`${esc(sourceLabel(mode))} · ${esc(context)}${at ? " " + esc(clock(at)) + " 北京时间" : ""}`};
}

export function watchDetail(row, role, historyStep = "fast", entry = false, reference = null, mode = null, chartIndex = 0) {
  const {spec} = row;
  const panels = watchPanels(row,reference,mode);
  const {legs,pair,observedLegs} = panels;
  const base = observedLegs[0]?.base;
  const owner = role === "owner";
  const editable = owner && spec.state !== "ARCHIVED";
  const handoff = Boolean(spec.short && editable && entry === true);
  const tradeable = [spec.long,spec.short].every((marketId,i) => row.orderChannels?.[i]?.marketId === marketId &&
    row.orderChannels[i].status === "NATIVE_ADAPTER");
  const open = handoff
    ? link(tradeable ? "实盘开仓" : "保存开仓草稿", "#live-strategies/new/watch/" + urlId(row.id) + "/" + row.version, "button button-primary")
    : !spec.short && base ? go("查看同标的机会",sameAssetOpportunities(base)) : "";
  return `<article class="watch-detail" data-watch-detail>
    ${link("返回我的监控","#watches","market-quiet-link")}
    <header class="watch-heading">
      <div><h1>${esc(spec.name)}</h1><div data-watch-state>${panels.state}</div></div>
      <div class="watch-actions">${open}
        ${editable ? go("编辑监控",details("watch-edit",row.id)) : ""}
        <details class="market-menu watch-more" data-watch-more><summary>更多</summary><div>
          ${button("刷新监控","market-refresh")}
          ${editable ? button(spec.state === "ACTIVE" ? "暂停监控" : "恢复监控","watch-operation",spec.state === "ACTIVE" ? "pause" : "resume") : ""}
          ${owner ? button("复制监控","watch-operation","copy") : ""}
          ${owner ? button("删除监控","watch-operation","delete") : ""}
          ${button("触发与处理记录","watch-open","records")}
        </div></details>
      </div>
    </header>
    ${handoff && !tradeable ? '<p class="market-muted">这组市场目前仅提供行情，可先保存两腿配置。</p>' : ""}
    <div data-watch-target="${esc(row.id)}" data-name="${esc(spec.name)}" data-version="${row.version}" role="status"></div>
    ${panels.signals}
    <section class="opportunity-panel watch-leg-panel" aria-labelledby="watch-market-title">
      <h2 id="watch-market-title">${legs.length === 2 ? "双腿盘口" : "市场行情"}</h2>
      <div data-watch-market-values>${panels.market}</div>
      <div class="watch-source">
        <span data-watch-market-source>${panels.source}</span>
        ${button("数据来源","watch-open","sources")}
      </div>
    </section>
    ${watchHistory(row,historyStep,legs,chartIndex)}
    ${watchRecords(row)}${watchSources(legs,pair,mode)}
  </article>`;
}
