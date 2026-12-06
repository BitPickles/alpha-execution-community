import ccxt from "ccxt";
import {createInterface} from "node:readline";
import {pathToFileURL} from "node:url";

import {publicRequest, readPublic} from "./public-http.mjs";

const {Precise} = ccxt;
const scopes = {
  binance: {SPOT: ["spot"], PERP: ["linear"]},
  bitget: {SPOT: ["SPOT"], PERP: ["USDT-FUTURES", "USDC-FUTURES"]},
  gate: {SPOT: ["spot"], PERP: ["usdt"]},
  hyperliquid: {SPOT: ["spot"], PERP: ["swap"]},
  aster: {SPOT: ["spot"], PERP: ["swap"]},
};

function expect(check, code = "invalid_public_depth") {
  if (!check) throw new Error(code);
}

function dec(value) {
  expect((typeof value === "string" || typeof value === "number")
    && /^\d{1,30}(?:\.\d{1,30})?(?:e[+-]?\d{1,2})?$/i.test(String(value))
    && Number.isFinite(Number(value)) && Number(value) < 1e30);
  return new Precise(String(value)).toString();
}

function pos(value) {
  const result = dec(value);
  expect(Precise.stringGt(result, "0"));
  return result;
}

function nonzero(value) {
  if (value === null || value === undefined) return null;
  const result = dec(value);
  return result === "0" ? null : result;
}

function power(decimals) {
  expect((typeof decimals === "number" || typeof decimals === "string") && /^\d{1,2}$/.test(String(decimals)));
  const n = Number(decimals);
  expect(n <= 18);
  return n === 0 ? "1" : "0." + "0".repeat(n - 1) + "1";
}

function requiredText(value, pattern) {
  expect(typeof value === "string" && pattern.test(value));
  return value;
}

function selection(input) {
  const fields = ["venue", "product", "scope", "symbol"];
  expect(input && Object.keys(input).length === fields.length && fields.every(k => Object.hasOwn(input, k))
    && Object.hasOwn(scopes, input.venue) && Object.hasOwn(scopes[input.venue], input.product)
    && scopes[input.venue][input.product].includes(input.scope), "unsupported_market_scope");
  const pattern = input.venue === "gate" ? /^[A-Z0-9]{1,20}_[A-Z0-9]{1,12}$/
    : input.venue === "hyperliquid" && input.product === "SPOT" ? /^(?:@[0-9]{1,9}|PURR\/USDC)$/
    : /^[A-Z0-9]{2,36}$/;
  requiredText(input.symbol, pattern);
  return {...input};
}

function onlyMatching(rows, symbol, key = "symbol") {
  expect(Array.isArray(rows) && rows.length <= 10000);
  const matches = rows.filter(row => row?.[key] === symbol);
  expect(matches.length === 1, "market_not_listed");
  return matches[0];
}

function filterSpec(raw, perp, venue) {
  expect(raw?.status === "TRADING" && !raw.symbol.startsWith("TEST") && !raw.isPreMarket, "market_not_tradable");
  if (perp) expect(raw.contractType === "PERPETUAL" && raw.underlyingType === "COIN"
    && raw.marginAsset === raw.quoteAsset, "unsupported_instrument");
  else expect(!raw.contractType && raw.isSpotTradingAllowed !== false, "unsupported_instrument");
  if (perp && venue === "aster" && (raw.contractSize !== undefined || raw.unit !== undefined)) {
    // V3 documents quantity in base assets; an unverified non-unit multiplier changes the entitlement.
    expect(pos(raw.contractSize ?? raw.unit) === "1", "unsupported_instrument");
  }

  expect(Array.isArray(raw.filters));
  const filters = new Map(raw.filters.map(filter => [filter.filterType, filter]));
  expect(filters.size === raw.filters.length);
  const lot = filters.get("LOT_SIZE");
  const price = filters.get("PRICE_FILTER");
  const minimums = [filters.get("MIN_NOTIONAL")?.notional, filters.get("MIN_NOTIONAL")?.minNotional,
    filters.get("NOTIONAL")?.minNotional].filter(value => value !== undefined).map(dec);
  const maximums = [filters.get("NOTIONAL")?.maxNotional, filters.get("MAX_NOTIONAL")?.maxNotional]
    .map(nonzero).filter(Boolean);
  expect(lot && price && minimums.length > 0);
  const minimum = minimums.reduce((left, right) => Precise.stringGt(left, right) ? left : right);
  const maximum = maximums.length
    ? maximums.reduce((left, right) => Precise.stringGt(left, right) ? right : left) : null;
  return {
    base: raw.baseAsset, quote: raw.quoteAsset, settle: perp ? raw.marginAsset : null,
    native_step: pos(lot.stepSize), tick: pos(price.tickSize), min_qty: dec(lot.minQty),
    max_qty: nonzero(lot.maxQty), min_notional: minimum, max_notional: maximum,
    min_price: nonzero(price.minPrice), max_price: nonzero(price.maxPrice),
    base_per_unit: "1",
  };
}

function bitgetSpec(raw, scope, perp) {
  expect(raw.category === scope && raw.status === "online", "market_not_tradable");
  expect(raw.instrumentType === "crypto" && raw.isReality !== "yes" && raw.isRwa !== "YES", "unsupported_instrument");
  if (perp) expect(raw.type === "perpetual" && raw.quoteCoin === scope.split("-")[0], "unsupported_instrument");
  const step = perp ? pos(raw.quantityMultiplier) : power(raw.quantityPrecision);
  return {
    base: raw.baseCoin, quote: raw.quoteCoin, settle: perp ? raw.quoteCoin : null,
    native_step: step, tick: perp ? pos(raw.priceMultiplier) : power(raw.pricePrecision),
    min_qty: nonzero(raw.minOrderQty) ?? step, max_qty: nonzero(raw.maxOrderQty),
    min_notional: pos(raw.minOrderAmount), min_notional_currency: "USDT", base_per_unit: "1",
  };
}

function gateSpec(raw, symbol, perp) {
  if (!perp) {
    expect(raw.id === symbol && raw.trade_status === "tradable" && raw.type === "normal", "market_not_tradable");
    return {
      base: raw.base, quote: raw.quote, settle: null, native_step: power(raw.amount_precision),
      tick: power(raw.precision), min_qty: pos(raw.min_base_amount), max_qty: nonzero(raw.max_base_amount),
      min_notional: pos(raw.min_quote_amount), max_notional: nonzero(raw.max_quote_amount), base_per_unit: "1",
    };
  }
  expect(raw.name === symbol && raw.type === "direct" && raw.in_delisting === false
    && raw.status === "trading" && symbol.endsWith("_USDT"), "unsupported_instrument");
  expect(typeof raw.enable_decimal === "boolean", "unknown_contract_size_precision");
  const step = raw.enable_decimal ? pos(raw.order_size_round) : "1";
  return {
    base: symbol.split("_")[0], quote: "USDT", settle: "USDT", native_step: step,
    tick: pos(raw.order_price_round), min_qty: pos(raw.order_size_min), max_qty: nonzero(raw.order_size_max),
    min_notional: null, base_per_unit: pos(raw.quanto_multiplier),
  };
}

function hyperliquidSpec(meta, symbol, perp) {
  const raw = onlyMatching(meta.universe, symbol, "name");
  const index = perp ? meta.universe.indexOf(raw) : raw.index;
  expect(Number.isSafeInteger(index) && index >= 0 && index < 10000, "invalid_asset_index");
  const unit = perp ? raw : meta.tokens?.find(token => token.index === raw.tokens?.[0]);
  const szDecimals = unit?.szDecimals;
  expect(Number.isInteger(szDecimals) && szDecimals >= 0 && szDecimals <= (perp ? 6 : 8));
  if (perp) expect(raw.isDelisted !== true && raw.onlyIsolated !== true
    && !["strictIsolated", "noCross"].includes(raw.marginMode), "unsupported_margin_mode");
  const base = perp ? raw.name : unit.name;
  const quote = perp ? (["PURR", "HYPE"].includes(base) ? "USDC" : "USDT")
    : meta.tokens?.find(token => token.index === raw.tokens?.[1])?.name;
  const step = power(szDecimals);
  return {
    base, quote, settle: perp ? "USDC" : null, native_step: step, min_qty: step,
    tick: power((perp ? 6 : 8) - szDecimals), min_notional: "10",
    min_notional_currency: perp ? "USD" : quote, base_per_unit: "1",
    asset_index: perp ? index : 10000 + index, price_rule: "hyperliquid-significant-figures",
  };
}

function stamp(value) {
  if (typeof value !== "number" && typeof value !== "string") return null;
  const n = Number(value);
  if (!Number.isFinite(n) || n < 1e9 || n > 1e14) return null;
  return Math.round(n < 1e11 ? n * 1000 : n);
}

function normalizedLevels(levels, named, priceRule) {
  expect(Array.isArray(levels) && levels.length > 0 && levels.length <= 20);
  return levels.map(level => {
    const price = pos(named ? level?.[named[0]] : level?.[0]);
    const qty = pos(named ? level?.[named[1]] : level?.[1]);
    if (priceRule && price.includes(".")) {
      expect(price.replace(".", "").replace(/^0+/, "").length <= 5, "invalid_significant_figures");
    }
    return [price, qty];
  });
}

function calls(input) {
  const {venue, product, scope, symbol} = input;
  const perp = product === "PERP";
  const params = encodeURIComponent(symbol);
  if (venue === "binance" || venue === "aster") {
    const base = venue === "binance" ? (perp ? "https://fapi.binance.com/fapi/v1" : "https://api.binance.com/api/v3")
      : (perp ? "https://fapi.asterdex.com/fapi/v3" : "https://sapi.asterdex.com/api/v3");
    return {
      spec: [base + "/exchangeInfo" + (venue === "binance" && !perp ? "?symbol=" + params + "&showPermissionSets=false" : "")],
      depth: [base + "/depth?symbol=" + params + "&limit=20"],
      instrument: meta => filterSpec(onlyMatching(meta.symbols, symbol), perp, venue),
      levels: book => {
        expect(book.symbol === undefined || book.symbol === symbol, "book_symbol_mismatch");
        return [book.bids, book.asks, stamp(book.T ?? book.E), null];
      },
    };
  }
  if (venue === "bitget") {
    const base = "https://api.bitget.com/api/v3/market/";
    const query = "?category=" + scope + "&symbol=" + params;
    return {
      spec: [base + "instruments" + query], depth: [base + "orderbook" + query + "&limit=20"],
      instrument: meta => bitgetSpec(onlyMatching(meta.data, symbol), scope, perp),
      levels: book => [book.data?.b, book.data?.a, stamp(book.data?.ts), null],
    };
  }
  if (venue === "gate") {
    const base = "https://api.gateio.ws/api/v4/" + (perp ? "futures/usdt" : "spot");
    return {
      spec: [base + (perp ? "/contracts/" : "/currency_pairs/") + params],
      depth: [base + "/order_book?" + (perp ? "contract" : "currency_pair") + "=" + params + "&limit=20&interval=0&with_id=true"],
      instrument: meta => gateSpec(meta, symbol, perp),
      levels: book => [book.bids, book.asks, stamp(book.update ?? book.current), perp ? ["p", "s"] : null],
    };
  }
  const info = "https://api.hyperliquid.xyz/info";
  return {
    spec: [info, "POST", JSON.stringify({type: perp ? "meta" : "spotMeta"})],
    depth: [info, "POST", JSON.stringify({type: "l2Book", coin: symbol})],
    instrument: meta => hyperliquidSpec(meta, symbol, perp),
    levels: book => {
      expect(book.coin === symbol && Array.isArray(book.levels) && book.levels.length === 2, "book_symbol_mismatch");
      return [...book.levels, stamp(book.time), ["px", "sz"]];
    },
  };
}

function readEndpoint(transport, [url, method = "GET", body]) {
  const checked = publicRequest(url, method, body);
  return transport(checked.url.href, checked.method, {}, checked.body);
}

export async function readTopOfBook(raw, {transport = readPublic, clock = Date.now} = {}) {
  const request = calls(selection(raw));
  const [bids, asks, sourceAt, named] = request.levels(await readEndpoint(transport, request.depth));
  const observedAt = clock();
  const best = (levels, compare) => normalizedLevels(levels, named).map(([price]) => price)
    .reduce((bestPrice, price) => compare(price, bestPrice) ? price : bestPrice);
  const bid = best(bids, Precise.stringGt);
  const ask = best(asks, Precise.stringLt);
  expect(!Precise.stringGt(bid, ask), "crossed_book");
  const point = value => ({value, observed_at: observedAt, source_at: sourceAt, source: raw.venue + ":orderbook"});
  return {bid: point(bid), ask: point(ask)};
}

export async function readMarketDepth(raw, {transport = readPublic, clock = Date.now} = {}) {
  const input = selection(raw);
  const request = calls(input);
  const started = clock();
  const [meta, depth] = await Promise.all([readEndpoint(transport, request.spec), readEndpoint(transport, request.depth)]);
  const observed = clock();
  expect(Number.isSafeInteger(started) && Number.isSafeInteger(observed) && started <= observed && observed - started <= 5000,
    "slow_or_invalid_public_depth");
  const spec = request.instrument(meta);
  const [bids, asks, source, named] = request.levels(depth);
  const coin = /^[A-Z0-9]{1,20}$/;
  requiredText(spec.base, coin);
  requiredText(spec.quote, coin);
  if (spec.settle !== null) requiredText(spec.settle, coin);
  expect(spec.base !== spec.quote);
  return {
    ...input, source: "PUBLIC_DEPTH", live_enabled: false,
    observed_at_ms: observed, source_at_ms: source, request_ms: observed - started,
    spec: {...spec, min_notional_currency: spec.min_notional_currency ?? spec.quote},
    bids: normalizedLevels(bids, named, spec.price_rule), asks: normalizedLevels(asks, named, spec.price_rule),
  };
}

const probeMarkets = [
  ["binance", "SPOT", "spot", "BTCUSDT"], ["binance", "PERP", "linear", "BTCUSDT"],
  ["bitget", "SPOT", "SPOT", "BTCUSDT"], ["bitget", "PERP", "USDT-FUTURES", "BTCUSDT"],
  ["gate", "SPOT", "spot", "BTC_USDT"], ["gate", "PERP", "usdt", "BTC_USDT"],
  ["hyperliquid", "SPOT", "spot", "PURR/USDC"], ["hyperliquid", "PERP", "swap", "BTC"],
  ["aster", "SPOT", "spot", "BTCUSDT"], ["aster", "PERP", "swap", "BTCUSDT"],
];

function code(error) {
  if (error?.name === "TimeoutError") return "timeout";
  return /^[a-z0-9_]{1,64}$/.test(error?.message ?? "") ? error.message : "upstream_error";
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const run = async input => {
    try {
      return {status: "PASS", depth: await readMarketDepth(input)};
    } catch (error) {
      return {status: "FAIL", reason: code(error)};
    }
  };
  if (process.argv[2] === "--probe") {
    const rows = await Promise.all(probeMarkets.map(async ([venue, product, scope, symbol]) => {
      const input = {venue, product, scope, symbol};
      return {...input, ...await run(input)};
    }));
    process.stdout.write(JSON.stringify(rows) + "\n");
  } else {
    const lines = createInterface({input: process.stdin, crlfDelay: Infinity});
    for await (const line of lines) {
      let result = {status: "FAIL", reason: "invalid_selection"};
      if (line.length <= 512) {
        try { result = await run(JSON.parse(line)); }
        catch (error) { if (!(error instanceof SyntaxError)) throw error; }
      }
      process.stdout.write(JSON.stringify(result) + "\n");
      break;
    }
  }
}
