import ccxt from "ccxt";
import { createInterface } from "node:readline";
import { setTimeout as delay } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { readPublic } from "./public-http.mjs";
import { readTopOfBook } from "./market-depth.mjs";

const HOUR = 3600000;
const MINUTE = 60000;
const INTEREST_BATCH = 8;
const INTEREST_REFRESH = 5 * MINUTE;
const stableQuotes = new Set(["USDT", "USDC", "USD"]);
const venueIds = ["binance", "bitget", "gate", "hyperliquid", "aster"];
const scopes = {
  binance: {SPOT: ["spot"], PERP: ["linear", "inverse"]},
  bitget: {SPOT: ["SPOT"], PERP: ["USDT-FUTURES", "USDC-FUTURES", "COIN-FUTURES"]},
  gate: {SPOT: ["spot"], PERP: ["usdt", "btc", "usd1"]},
  hyperliquid: {SPOT: ["spot"], PERP: ["swap", "hip3"]},
  aster: {SPOT: ["spot"], PERP: ["swap"]},
};
const num = x => ["string", "number"].includes(typeof x) && /^[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[-+]?\d+)?$/i.test(String(x))
  && Number.isFinite(Number(x)) ? String(x) : null;
const positive = x => Number(num(x)) > 0 ? num(x) : null;
const stamp = x => {
  const n = Number(x);
  return Number.isSafeInteger(n) && n > 1e9 ? (n < 1e11 ? n * 1000 : n) : null;
};
const hours = x => Number(x) > 0 && Number(x) <= 168 ? Number(x) * HOUR : null;
const status = error => /^(http_\d+|public_transport_denied|response_limit|venue_response_error|empty_catalog|empty_tickers)$/.test(error?.message)
  ? error.message : error?.name === "TimeoutError" ? "timeout" : "upstream_error";

function point(value, observedAt, sourceAt, source) {
  return value === null ? null : {value, observed_at: observedAt, source_at: sourceAt, source};
}

function catalogRow(venue, kind, m) {
  const raw = m.info ?? {};
  // Do not accept exchange aliases of wrapped, multiplier, equity or index markets as underlying coins.
  const native = venue === "hyperliquid" ? (m.baseName ?? raw.name) : m.baseId;
  const tags = [raw.underlyingType, raw.contract_type, raw.instrumentType, raw.symbolType];
  const variant = Boolean(raw.hip3 || raw.dex || raw.isDelisted || raw.isPreMarket ||
    tags.some(v => typeof v === "string" && v.trim() && !/^(coin|crypto|perpetual|cryptocurrency)$/i.test(v)));
  const hip3 = venue === "hyperliquid" && raw.hip3 === true;
  const quanto = venue === "hyperliquid" && kind === "PERP" && !hip3 && !["HYPE", "PURR"].includes(m.base);
  const missingCollateral = hip3 && !raw.collateralTokenName;
  return {
    venue, kind, symbol: String(m.id), unified_symbol: missingCollateral ? null : m.symbol,
    base: m.base, native_base: native ?? null,
    quote: missingCollateral ? null : quanto ? "USDT" : m.quote,
    settle: kind === "PERP" && !missingCollateral ? m.settle ?? null : null,
    linear: m.linear === true, inverse: m.inverse === true, quanto, variant,
    contract_size: kind === "PERP" ? positive(venue === "gate" ? raw.quanto_multiplier : m.contractSize) : null,
    min_amount: positive(m.limits?.amount?.min), min_cost: positive(m.limits?.cost?.min),
    amount_step: venue === "hyperliquid" && Number.isInteger(raw.szDecimals)
      ? num(10 ** -raw.szDecimals) : venue === "gate" && kind === "PERP" && raw.enable_decimal
        ? positive(raw.order_size_round) : positive(m.precision?.amount),
  };
}

function interestPoint(raw, unit, observedAt, sourceAt, source) {
  const value = num(raw);
  return value !== null && Number(value) >= 0 ? {...point(value, observedAt, sourceAt, source), unit} : null;
}

export function normalizeMarket(venue, kind, m, ticker, rate, config, schedule, received, fundingAt = received, interest = null) {
  const row = catalogRow(venue, kind, m);
  const trade = ticker?.info ?? {};
  const raw = rate?.info ?? {};
  const limits = config?.info ?? {};
  const fromTicker = stamp(ticker?.timestamp ?? trade.closeTime ?? trade.ts);
  const fromRate = stamp(raw.time ?? raw.ts ?? rate?.timestamp);
  const source = "ccxt:" + venue;
  const last = venue === "hyperliquid" ? trade.price : trade.lastPrice ?? trade.lastPr ?? trade.last ?? trade.last_price ?? ticker?.last;
  const mark = raw.markPrice ?? raw.mark_price ?? raw.markPx ?? trade.markPrice ?? trade.mark_price ?? trade.markPx;
  const index = raw.indexPrice ?? raw.index_price ?? raw.oraclePx ?? trade.indexPrice ?? trade.index_price ?? trade.oraclePx;
  const prices = {
    last: point(positive(last), received, fromTicker, source + ":ticker"),
    mark: point(positive(mark), raw.markPrice || raw.mark_price || raw.markPx ? fundingAt : received,
      raw.markPrice || raw.mark_price || raw.markPx ? fromRate : fromTicker, source + ":mark"),
    index: point(positive(index), raw.indexPrice || raw.index_price || raw.oraclePx ? fundingAt : received,
      raw.indexPrice || raw.index_price || raw.oraclePx ? fromRate : fromTicker, source + ":index"),
  };
  if (venue === "hyperliquid")
    prices.mid = point(positive(trade.midPx), received, fromTicker, source + ":mid");
  row.prices = Object.fromEntries(Object.entries(prices).filter(([,p]) => p));
  row.volume_quote = num(trade.quoteVolume ?? trade.quote_volume ?? trade.dayNtlVlm ?? ticker?.quoteVolume);
  row.open_interest = null;
  row.open_interest_unit = null;
  row.funding = null;
  if (kind === "SPOT") return row;

  if (venue === "bitget") {
    interest = interestPoint(trade.holdingAmount, "base", received, fromTicker, source + ":tickers");
  } else if (venue === "gate") {
    interest = interestPoint(trade.total_size, "contracts", received, fromTicker, source + ":tickers")
      ?? interestPoint(raw.position_size, "contracts", fundingAt, null, source + ":contracts");
  } else if (venue === "hyperliquid") {
    interest = interestPoint(trade.openInterest, "base", received, fromTicker, source + ":metaAndAssetCtxs");
  }
  row.open_interest_point = interest;
  row.open_interest = interest?.value ?? null;
  row.open_interest_unit = interest?.unit ?? null;

  let value, nextAt, interval, scheduleSource, cap, floor, lastSettled, nextIndication, rateKind = "INDICATIVE";
  if (venue === "binance" || venue === "aster") {
    value = num(raw.lastFundingRate ?? rate?.fundingRate);
    nextAt = stamp(raw.nextFundingTime);
    interval = hours(limits.fundingIntervalHours);
    scheduleSource = nextAt ? "native" : null;
    if (!interval && venue === "binance" && config !== undefined && nextAt && nextAt % (8 * HOUR) === 0) {
      interval = 8 * HOUR;
      scheduleSource = "native_next_and_default_interval";
    }
    cap = num(limits.adjustedFundingRateCap ?? limits.fundingFeeCap);
    floor = num(limits.adjustedFundingRateFloor ?? limits.fundingFeeFloor);
  } else if (venue === "bitget") {
    value = num(raw.fundingRate ?? trade.fundingRate);
    nextAt = stamp(trade.nextFundingTime ?? raw.nextUpdate);
    interval = hours(raw.fundingRateInterval ?? m.info?.fundInterval);
    scheduleSource = nextAt ? trade.nextFundingTime ? "native_ticker_next_funding" : "native_funding_next_update" : null;
    cap = num(raw.maxFundingRate ?? m.info?.maxFundingRate);
    floor = num(raw.minFundingRate ?? m.info?.minFundingRate);
    lastSettled = num(raw.lastFundingRate);
    nextIndication = num(raw.nextFundingRate);
  } else if (venue === "gate") {
    value = num(raw.funding_rate ?? trade.funding_rate);
    nextAt = stamp(raw.funding_next_apply);
    interval = hours(Number(raw.funding_interval) / 3600);
    scheduleSource = nextAt ? "native" : null;
    cap = num(raw.funding_rate_limit);
    floor = cap === null ? null : num(-Number(cap));
    nextIndication = num(raw.funding_rate_indicative);
  } else if (venue === "hyperliquid") {
    nextAt = stamp(schedule?.nextFundingTime);
    const forecast = nextAt && nextAt > fundingAt ? num(schedule?.fundingRate) : null;
    value = forecast ?? num(trade.funding);
    interval = HOUR;
    scheduleSource = nextAt ? "native_predictedFundings_hourly" : "official_hourly_interval";
    rateKind = forecast === null ? "INDICATIVE" : "FORECAST";
  }
  row.funding = value !== null && value !== undefined ? {
    ...point(value, rate || rateKind === "FORECAST" ? fundingAt : received,
      fromRate ?? (rate || rateKind === "FORECAST" ? null : fromTicker), source + ":funding"),
    kind: rateKind, next_at: nextAt ?? null, interval_ms: interval ?? null,
    schedule_source: scheduleSource ?? null, cap: cap ?? null, floor: floor ?? null,
    last_settled_rate: lastSettled ?? null, next_indication: nextIndication ?? null,
    sign_convention: "positive_long_pays_short",
  } : null;
  return row;
}

// A venue ticker may include its actual best quotes. Last, mark and midpoint never supply a book side.
export function tickerBook(venue, ticker, received) {
  const info = ticker?.info ?? {};
  const bid = positive(info.bestBid ?? info.bidPrice ?? info.bidPr ?? info.highest_bid ?? ticker?.bid);
  const ask = positive(info.bestAsk ?? info.askPrice ?? info.askPr ?? info.lowest_ask ?? ticker?.ask);
  if (!bid || !ask || ccxt.Precise.stringGt(bid, ask)) return null;
  const at = stamp(ticker.timestamp ?? info.ts ?? info.closeTime);
  const source = venue + ":ticker:best_bid_ask";
  return {bid: point(bid, received, at, source), ask: point(ask, received, at, source)};
}

class Scope {
  constructor(venue, kind, sub, exchange, clock) {
    Object.assign(this, {venue, kind, sub, exchange, clock});
    this.marketsUntil = 0;
    this.resumeAt = 0;
    this.failures = 0;
    this.optional = new Map();
    this.interests = new Map();
    this.interestResumeAt = 0;
  }

  async catalogue() {
    const {venue, kind, sub, exchange: ex} = this;
    if (venue === "aster") {
      // CCXT's generic Aster catalogue also calls signIn; invoke only the public branches.
      const response = await (kind === "SPOT" ? ex.sapiPublicGetV3ExchangeInfo() : ex.fapiPublicGetV3ExchangeInfo());
      return ex.parseMarkets(response.symbols).filter(m => kind === "SPOT" || m.info.contractType === "PERPETUAL");
    }
    if (venue === "gate" && kind === "PERP") {
      const rows = await ex.publicFuturesGetSettleContracts({settle: sub});
      return rows.map(raw => ex.parseContractMarket(raw, sub));
    }
    return ex.fetchMarkets(venue === "binance" && kind === "SPOT" ? {showPermissionSets: false} : {});
  }

  async optionalCall(name, task, ttl = 0) {
    const now = this.clock(), old = this.optional.get(name);
    if (old && old.until > now) return old.failed ? undefined : old.data;
    try {
      const data = await task();
      this.optional.set(name, {data, until: this.clock() + ttl, failed: false, count: 0});
      return data;
    } catch (error) {
      const count = (old?.count ?? 0) + 1;
      this.optional.set(name, {failed: true, count, until: this.clock() + Math.min(15 * 60000, 60000 * 2 ** Math.min(count - 1, 4)), note: status(error)});
      return undefined;
    }
  }

  startInterestRefresh() {
    const {venue, kind} = this;
    if (kind !== "PERP" || !["binance", "aster"].includes(venue) || this.interestTask
        || !this.interestEnabled || this.interestResumeAt > this.clock()) return;
    const now = this.clock();
    const listed = new Set(this.markets.map(m => m.id));
    for (const id of this.interests.keys()) if (!listed.has(id)) this.interests.delete(id);
    const due = this.markets.filter(m => (this.interests.get(m.id)?.due ?? 0) <= now);
    if (!due.length) return;
    this.interestTask = this.readInterestBatches(due).finally(() => { this.interestTask = null; });
  }

  async readInterestBatches(markets) {
    const {venue, exchange: ex} = this;
    for (let offset = 0; this.interestEnabled && offset < markets.length; offset += INTEREST_BATCH) {
      const start = Date.now();
      const results = await Promise.allSettled(markets.slice(offset, offset + INTEREST_BATCH).map(async m => {
        const raw = venue === "binance" ? (await ex.fetchOpenInterest(m.symbol)).info
          : await ex.fetch("https://fapi.asterdex.com/fapi/v3/openInterest?symbol=" + encodeURIComponent(m.id), "GET");
        const now = this.clock();
        const unit = venue === "aster" ? "exchange-native" : m.inverse ? "contracts" : "base";
        const interest = raw?.symbol === m.id
          ? interestPoint(raw.openInterest, unit, now, stamp(raw.time), "public:" + venue + ":openInterest") : null;
        if (!interest) throw new Error("open_interest_unavailable");
        this.interests.set(m.id, {point: interest, due: now + INTEREST_REFRESH});
      }));
      for (const [i, result] of results.entries()) {
        if (result.status === "fulfilled") continue;
        const id = markets[offset + i].id;
        this.interests.set(id, {...this.interests.get(id), due: this.clock() + 2 * MINUTE});
      }
      const limited = results.some(r => r.status === "rejected" && ["http_418", "http_429"].includes(status(r.reason)));
      if (limited || results.every(r => r.status === "rejected")) {
        this.interestResumeAt = this.clock() + (limited ? 5 : 1) * MINUTE;
        return;
      }
      if (offset + INTEREST_BATCH < markets.length)
        await delay(Math.max(0, 1000 - (Date.now() - start)));
    }
  }

  async read(symbols = null) {
    const {venue, kind, sub, exchange: ex} = this;
    if (this.resumeAt > this.clock()) return {status: "UNAVAILABLE", note: this.note + ":backoff", markets: []};
    try {
      if (venue === "hyperliquid" && sub === "hip3") {
        await this.optionalCall("collateral", () => ex.fetchCurrencies(), 30 * 60000);
        const rows = await ex.fetchHip3Markets();
        const received = this.clock();
        const markets = rows.filter(m => m?.active && m.swap && m.id && m.baseName && (!symbols || symbols.has(String(m.id))))
          .map(m => ({...normalizeMarket(venue, kind, m, {info: m.info}, null, null, null, received), scope: sub}));
        this.failures = 0;
        return {status: "OK", markets, note: this.optional.get("collateral").failed ? "collateral_unavailable" : null};
      }
      if (!this.markets || this.marketsUntil <= this.clock()) {
        const list = await this.catalogue();
        this.markets = list.filter(m => m?.active !== false && (kind === "SPOT" ? m.spot : m.swap && !m.expiry) &&
          m.base && m.quote && m.id && /^[A-Za-z0-9_@.:/-]{1,70}$/.test(String(m.id)) &&
          (venue !== "bitget" || kind === "SPOT" || (!String(m.baseId).startsWith("S") || m.baseId === m.base) &&
            (sub === "COIN-FUTURES" ? m.inverse : m.settle === sub.split("-")[0])));
        if (!this.markets.length) throw new Error("empty_catalog");
        ex.setMarkets(this.markets);
        this.marketsUntil = this.clock() + 30 * 60000;
      }
      const params = {
        type: kind === "SPOT" ? "spot" : venue === "binance" ? (sub === "inverse" ? "delivery" : "future") : "swap",
        ...(venue === "binance" && kind === "PERP" ? {subType: sub} : {}),
        ...(venue === "bitget" && kind === "PERP" ? {productType: sub, subType: sub === "COIN-FUTURES" ? "inverse" : "linear"} : {}),
        ...(venue === "gate" && kind === "PERP" ? {settle: sub} : {}),
      };
      let tickers;
      if (venue === "bitget" && kind === "PERP") {
        const raw = await ex.publicMixGetV2MixMarketTickers({productType: sub});
        const byId = Object.fromEntries(this.markets.map(m => [m.id, m]));
        tickers = Object.fromEntries(raw.data.filter(t => byId[t.symbol])
          .map(t => [byId[t.symbol].symbol, ex.parseTicker(t, byId[t.symbol])]));
      } else {
        tickers = await ex.fetchTickers(undefined, params);
      }
      const received = this.clock();
      if (!Object.keys(tickers).length) {
        if (venue === "bitget" && sub === "COIN-FUTURES"
            && (await ex.publicMixGetV2MixMarketContracts({productType: sub})).data.length === 0)
          return {status: "UNSUPPORTED", note: "native_catalog_and_tickers_empty", markets: []};
        throw new Error("empty_tickers");
      }
      let rates, settings, predicted;
      if (kind === "PERP") {
        if (venue === "binance" || venue === "aster") {
          [rates, settings] = await Promise.all([
            this.optionalCall("rates", () => ex.fetchFundingRates(undefined, params)),
            this.optionalCall("intervals", () => ex.fetchFundingIntervals(undefined, params), 5 * 60000),
          ]);
        } else if (venue === "bitget") {
          rates = await this.optionalCall("rates", async () => {
            const reply = await ex.publicUtaGetV3MarketCurrentFundRate({category: sub});
            return Object.fromEntries(reply.data.map(row => [row.symbol, {info: row, timestamp: reply.requestTime}]));
          });
        } else if (venue === "gate") {
          rates = await this.optionalCall("rates", async () => Object.fromEntries(
            (await ex.publicFuturesGetSettleContracts({settle: sub})).map(row => [row.name, {info: row}])));
        } else {
          predicted = await this.optionalCall("schedule", async () => Object.fromEntries(
            (await ex.publicPostInfo({type: "predictedFundings"})).map(([name, venues]) =>
              [name, venues.find(([v]) => v === "HlPerp")?.[1]])));
        }
      }
      const fundingAt = this.clock();
      const selected = symbols ? this.markets.filter(m => symbols.has(String(m.id))) : this.markets;
      const markets = selected.map(m => {
        const ticker = tickers[m.symbol];
        const market = normalizeMarket(venue, kind, m, ticker, rates?.[m.symbol] ?? rates?.[m.id],
          settings ? settings[m.symbol] ?? {} : undefined, predicted?.[m.baseName ?? m.info?.name],
          received, fundingAt, this.interests.get(m.id)?.point);
        if (symbols) market.book = tickerBook(venue, ticker, received);
        return {...market, scope: sub};
      });
      if (symbols) {
        // Some ticker endpoints (e.g. a perpetual mark-price feed) omit top of book.
        // Request only subscribed instruments, using the same public-only transport.
        for (const market of markets.filter(row => !row.book)) {
          try {
            market.book = await readTopOfBook({venue, product: kind, scope: sub, symbol: market.symbol},
              {transport: ex.fetch, clock: this.clock});
          } catch {
            market.book = null;
          }
        }
      }
      if (!symbols) this.startInterestRefresh();
      this.failures = 0;
      const missing = [...this.optional.entries()].filter(([, item]) => item.failed).map(([name, item]) => name + ":" + item.note);
      return {status: "OK", note: missing.length ? missing.join(",") : null, markets};
    } catch (error) {
      this.note = status(error);
      this.resumeAt = this.clock() + Math.min(15 * 60000, 60000 * 2 ** Math.min(this.failures++, 4));
      return {status: "UNAVAILABLE", note: this.note, markets: []};
    }
  }
}

export function createCollector({transport = readPublic, clock = Date.now} = {}) {
  const groups = venueIds.flatMap(venue => Object.entries(scopes[venue]).map(([kind, subs]) => ({
    venue, kind, scopes: subs.map(sub => {
      const marketType = venue === "binance" ? sub : kind === "SPOT" ? "spot" : "swap";
      const ex = new ccxt[venue]({enableRateLimit: true, timeout: 7500, options: {
        fetchCurrencies: false, fetchMargins: false,
        fetchMarkets: {types: [marketType], ...(sub === "hip3" ? {hip3: {limit: 100}} : {})},
        maxRetriesOnFailure: 0, adjustForTimeDifference: false,
      }});
      ex.has.fetchCurrencies = false;
      ex.fetch = transport;
      return new Scope(venue, kind, sub, ex, clock);
    }),
  })));
  return async ({openInterest = true, targets = null} = {}) => {
    if (!targets) {
      for (const group of groups) {
        for (const scope of group.scopes) scope.interestEnabled = openInterest;
      }
    }
    // Run venues concurrently, scopes within a venue serially to share request budget.
    return (await Promise.all(venueIds.map(async venue => {
      const parts = [];
      for (const group of groups.filter(row => row.venue === venue)) {
        const markets = [];
        const scopeStatus = [];
        for (const scope of group.scopes) {
          const symbols = targets?.[`${venue}/${group.kind}/${scope.sub}`];
          if (targets && !symbols) continue;
          const result = await scope.read(symbols ? new Set(symbols) : null);
          markets.push(...result.markets);
          scopeStatus.push({scope: scope.sub, status: result.status, note: result.note, count: result.markets.length});
        }
        if (!scopeStatus.length) continue;
        const note = scopeStatus.map(s => s.scope + "=" + s.status + (s.note ? ":" + s.note : "")).join(" ");
        parts.push({venue, kind: group.kind, markets, note, scopes: scopeStatus,
          status: scopeStatus.some(s => s.status === "OK") ? "OK" : scopeStatus.every(s => s.status === "UNSUPPORTED") ? "UNSUPPORTED" : "UNAVAILABLE"});
      }
      return parts;
    }))).flat();
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const scan = createCollector();
  if (process.argv.includes("--probe")) {
    const rows = await scan({openInterest: false});
    process.stdout.write(JSON.stringify(rows.map(({markets, ...row}) => ({...row, count: markets.length,
      priced: markets.filter(m => Object.keys(m.prices).length).length,
      funding: markets.filter(m => m.funding?.next_at && m.funding?.interval_ms).length}))) + "\n");
  } else {
    for await (const line of createInterface({input: process.stdin, crlfDelay: Infinity})) {
      const watch = line.startsWith("watch ");
      if (!watch && !["scan", "scan-quotes"].includes(line)) break;
      const targets = watch ? JSON.parse(line.slice(6)) : null;
      process.stdout.write(JSON.stringify(await scan({openInterest: line === "scan", targets})) + "\n");
    }
  }
}
