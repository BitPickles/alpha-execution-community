// CCXT still handles venue request construction, throttling and normalization.
// This final transport accepts only public market-data calls and never follows redirects.
const paths = {
  "api.binance.com": /^\/api\/v3\/(exchangeInfo|ticker\/24hr)$/,
  "fapi.binance.com": /^\/fapi\/v1\/(exchangeInfo|ticker\/24hr|premiumIndex|fundingInfo)$/,
  "dapi.binance.com": /^\/dapi\/v1\/(exchangeInfo|ticker\/24hr|premiumIndex|fundingInfo)$/,
  "api.bitget.com": /^\/api\/(v2\/(spot\/(public\/symbols|market\/tickers)|margin\/currencies|mix\/market\/(contracts|tickers))|v3\/market\/(current-fund-rate|tickers))$/,
  "api.gateio.ws": /^\/api\/v4\/(spot\/(currency_pairs|tickers)|margin\/currency_pairs|futures\/(usdt|btc|usd1)\/(contracts|tickers))$/,
  "fapi.asterdex.com": /^\/fapi\/v3\/(exchangeInfo|ticker\/24hr|premiumIndex|fundingInfo)$/,
  "sapi.asterdex.com": /^\/api\/v3\/(exchangeInfo|ticker\/24hr)$/,
};
const interestPaths = {
  "fapi.binance.com": "/fapi/v1/openInterest",
  "dapi.binance.com": "/dapi/v1/openInterest",
  "fapi.asterdex.com": "/fapi/v3/openInterest",
};
const infoTypes = new Set(["metaAndAssetCtxs", "spotMetaAndAssetCtxs", "spotMeta", "predictedFundings", "perpDexs"]);
const queryKeys = new Set(["productType", "category", "limit", "offset", "type", "timezone", "showPermissionSets"]);

const symbolPattern = /^[A-Z0-9]{2,36}$/;
const gateSymbolPattern = /^[A-Z0-9]{1,20}_[A-Z0-9]{1,12}$/;
const bitgetDepthCategories = new Set(["SPOT", "USDT-FUTURES", "USDC-FUTURES"]);
const plainDepthPaths = {
  "api.binance.com": "/api/v3/depth",
  "fapi.binance.com": "/fapi/v1/depth",
  "sapi.asterdex.com": "/api/v3/depth",
  "fapi.asterdex.com": "/fapi/v3/depth",
};

function exactQuery(url, keys) {
  return [...url.searchParams].length === keys.length && keys.every(key => url.searchParams.has(key));
}

function depthRequest(url) {
  const path = url.pathname;
  const host = url.hostname;
  const q = url.searchParams;
  if (path === plainDepthPaths[host] && exactQuery(url, ["symbol", "limit"])) {
    return symbolPattern.test(q.get("symbol")) && q.get("limit") === "20";
  }
  if (host === "api.binance.com" && path === "/api/v3/exchangeInfo"
      && exactQuery(url, ["symbol", "showPermissionSets"])) {
    return symbolPattern.test(q.get("symbol")) && q.get("showPermissionSets") === "false";
  }
  if (host === "api.bitget.com" && path === "/api/v3/market/instruments"
      && exactQuery(url, ["category", "symbol"])) {
    return bitgetDepthCategories.has(q.get("category")) && symbolPattern.test(q.get("symbol"));
  }
  if (host === "api.bitget.com" && path === "/api/v3/market/orderbook"
      && exactQuery(url, ["category", "symbol", "limit"])) {
    return bitgetDepthCategories.has(q.get("category")) && symbolPattern.test(q.get("symbol"))
      && q.get("limit") === "20";
  }
  if (host !== "api.gateio.ws") return false;
  const match = path.match(/^\/api\/v4\/(?:spot\/currency_pairs|futures\/usdt\/contracts)\/([^/]+)$/);
  if (match) return !url.search && gateSymbolPattern.test(match[1]);
  const instrument = path === "/api/v4/spot/order_book" ? "currency_pair"
    : path === "/api/v4/futures/usdt/order_book" ? "contract" : null;
  return instrument && exactQuery(url, [instrument, "limit", "interval", "with_id"])
    && gateSymbolPattern.test(q.get(instrument)) && q.get("limit") === "20"
    && q.get("interval") === "0" && q.get("with_id") === "true";
}

export function publicRequest(input, method = "GET", body) {
  const url = new URL(input);
  if (url.protocol !== "https:" || url.username || url.password || url.port || url.hash)
    throw new Error("public_transport_denied");
  if (url.hostname === "api.hyperliquid.xyz" && url.pathname === "/info" && method === "POST" && !url.search) {
    const args = JSON.parse(body);
    if (args && Object.keys(args).length === 2 && args.type === "l2Book" && typeof args.coin === "string"
        && /^(?:[A-Z0-9]{1,20}|@[0-9]{1,9}|PURR\/USDC)$/.test(args.coin))
      return {url, method, body: JSON.stringify({type: args.type, coin: args.coin})};
    if (args && Object.keys(args).length === 1 && args.type === "meta")
      return {url, method, body: JSON.stringify({type: "meta"})};
    if (args && Object.keys(args).every(k => ["type", "dex"].includes(k)) && infoTypes.has(args.type)
        && (args.dex === undefined || args.dex === "" ||
            (args.type === "metaAndAssetCtxs" && typeof args.dex === "string" && /^[A-Za-z0-9_-]{1,32}$/.test(args.dex))))
      return {url, method, body: JSON.stringify(args)};
  }
  if (method === "GET" && !body && depthRequest(url)) return {url, method, body: undefined};
  if (method === "GET" && !body && Object.hasOwn(interestPaths, url.hostname) && url.pathname === interestPaths[url.hostname]
      && [...url.searchParams].length === 1 && /^[A-Za-z0-9_.-]{1,36}$/.test(url.searchParams.get("symbol") ?? ""))
    return {url, method, body: undefined};
  if (method === "GET" && !body && Object.hasOwn(paths, url.hostname) && paths[url.hostname].test(url.pathname)
      && [...url.searchParams].every(([k,v]) => queryKeys.has(k) && /^[A-Za-z0-9_-]{1,30}$/.test(v)))
    return {url, method, body: undefined};
  throw new Error("public_transport_denied");
}

export async function readPublic(input, method, _headers, body) {
  const req = publicRequest(input, method, body);
  const response = await fetch(req.url, {
    method: req.method, body: req.body, redirect: "error", signal: AbortSignal.timeout(7000),
    headers: req.body ? {accept: "application/json", "content-type": "application/json"} : {accept: "application/json"},
  });
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error("http_" + response.status);
  }
  const chunks = [];
  let bytes = 0;
  for await (const chunk of response.body) {
    bytes += chunk.length;
    if (bytes > 16 * 1024 * 1024) throw new Error("response_limit");
    chunks.push(chunk);
  }
  // Preserve decimal literals from venues that encode depth quantities as JSON numbers.
  const exactDepth = ["/api/v3/market/orderbook", "/api/v4/futures/usdt/order_book"].includes(req.url.pathname);
  const reviver = exactDepth
    ? (_key, value, context) => typeof value === "number" ? context.source : value
    : undefined;
  const data = JSON.parse(Buffer.concat(chunks, bytes).toString("utf8"), reviver);
  if (data?.code !== undefined && !["00000", "0", 0, 200, "200"].includes(data.code))
    throw new Error("venue_response_error");
  return data;
}
