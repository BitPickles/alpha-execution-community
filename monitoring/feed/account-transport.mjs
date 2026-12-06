// Final account-reader transport. CCXT signs the fixed operations before this check.
const address = /^0x[0-9a-fA-F]{40}$/;
const timestamp = /^\d{13}$/;
const nonce = /^\d{16}$/;
const seconds = /^\d{10}$/;
const sha256 = /^[a-f0-9]{64}$/i;
const sha512 = /^[a-f0-9]{128}$/i;
const signature = /^0x[a-f0-9]{130}$/i;
const base64 = /^[A-Za-z0-9+/]{43}=$/;
const noParams = {};
const binanceSigned = {timestamp, recvWindow: /^5000$/, signature: sha256};
const asterSigned = {nonce, user: address, signer: address, signature};
const bitgetProducts = {productType: /^(USDT|USDC|COIN)-FUTURES$/};
const gatePositions = {holding: /^true$/, limit: /^100$/, offset: /^(0|100|200)$/};

const routes = new Map();
function allow(venue, host, path, query = noParams, method = "GET", form = noParams) {
  routes.set(method + " https://" + host + path, {venue, query, form});
}

// Only fixed read requests. Market samples verify the ability to read, never to place an order.
const one = {limit: /^1$/};
const btc = {symbol: /^BTCUSDT$/};
for (const [venue, host, prefix, signed, history] of [
  ["binance", "api.binance.com", "/api/v3", binanceSigned, "myTrades"],
  ["binance", "fapi.binance.com", "/fapi/v1", binanceSigned, "userTrades"],
  ["aster", "sapi.asterdex.com", "/api/v3", asterSigned, "userTrades"],
  ["aster", "fapi.asterdex.com", "/fapi/v3", asterSigned, "userTrades"],
]) {
  allow(venue, host, prefix + "/openOrders", {...signed, ...btc});
  allow(venue, host, prefix + "/" + history, {...signed, ...btc, ...one});
}
for (const path of ["/sapi/v1/margin/account","/sapi/v1/margin/isolated/account"]) allow("binance","api.binance.com",path,binanceSigned);
allow("bitget","api.bitget.com","/api/v2/earn/loan/ongoing-orders");
allow("bitget","api.bitget.com","/api/v3/loan/borrow-ongoing");
for (const path of ["unfilled-orders","fills"]) {
  allow("bitget","api.bitget.com","/api/v2/spot/trade/" + path,{...btc, ...one});
  allow("bitget","api.bitget.com","/api/v3/trade/" + path,{category:/^(SPOT|USDT-FUTURES)$/, ...one});
}
for (const path of ["orders-pending","fills"]) allow("bitget","api.bitget.com","/api/v2/mix/order/" + path,{productType:/^USDT-FUTURES$/, ...one});
allow("gate","api.gateio.ws","/api/v4/spot/open_orders",one);
allow("gate","api.gateio.ws","/api/v4/spot/my_trades",{currency_pair:/^BTC_USDT$/, ...one});
allow("gate","api.gateio.ws","/api/v4/futures/usdt/orders",{status:/^open$/, ...one});
allow("gate","api.gateio.ws","/api/v4/futures/usdt/my_trades",one);
allow("gate","api.gateio.ws","/api/v4/loan/multi_collateral/orders",{order_type:/^(current|fixed)$/, page:/^[1-9]\d{0,5}$/, limit:/^100$/});
allow("gate","api.gateio.ws","/api/v4/loan/multi_collateral/ltv");
for (const path of ["/order/realtime","/execution/list"]) allow("bybit","api.bybit.com","/v5" + path,{category:/^(spot|linear)$/, ...btc, ...one});
for (const path of ["/orders-pending","/fills"]) allow("okx","openapi.okx.com","/api/v5/trade" + path,{instType:/^(SPOT|SWAP)$/, ...one});

for (const path of ["/sapi/v1/account/apiRestrictions", "/api/v3/account"]) {
  allow("binance", "api.binance.com", path, binanceSigned);
}
allow("binance", "api.binance.com", "/sapi/v1/asset/get-funding-asset", noParams, "POST", binanceSigned);
for (const [host, prefix] of [["fapi.binance.com", "/fapi/v3"], ["dapi.binance.com", "/dapi/v1"]]) {
  allow("binance", host, prefix + "/account", binanceSigned);
}

for (const path of [
  "/api/v2/spot/account/info", "/api/v2/spot/account/assets", "/api/v2/account/funding-assets",
  "/api/v3/account/info", "/api/v3/account/assets", "/api/v3/account/funding-assets",
]) allow("bitget", "api.bitget.com", path);
allow("bitget", "api.bitget.com", "/api/v3/position/current-position", {category: bitgetProducts.productType});
for (const path of ["/api/v2/mix/account/accounts", "/api/v2/mix/position/all-position"]) {
  allow("bitget", "api.bitget.com", path, bitgetProducts);
}

for (const path of [
  "/account/detail", "/account/main_keys", "/spot/accounts", "/unified/accounts", "/unified/unified_mode",
]) allow("gate", "api.gateio.ws", "/api/v4" + path);
for (const settle of ["usdt", "btc", "usd1"]) {
  const prefix = "/api/v4/futures/" + settle;
  allow("gate", "api.gateio.ws", prefix + "/accounts");
  allow("gate", "api.gateio.ws", prefix + "/positions", gatePositions);
}

allow("bybit", "api.bybit.com", "/v5/user/query-api");
allow("bybit", "api.bybit.com", "/v5/account/wallet-balance", {accountType: /^UNIFIED$/});
allow("bybit", "api.bybit.com", "/v5/asset/transfer/query-account-coins-balance", {accountType: /^FUND$/});
allow("bybit", "api.bybit.com", "/v5/position/list", {category: /^(linear|inverse|option)$/, limit: /^200$/});
for (const path of ["/account/config", "/account/balance", "/asset/balances"]) allow("okx", "openapi.okx.com", "/api/v5" + path);
allow("okx", "openapi.okx.com", "/api/v5/account/positions");
allow("okx", "openapi.okx.com", "/api/v5/public/instruments", {instType: /^SWAP$/});

allow("hyperliquid", "api.hyperliquid.xyz", "/info", noParams, "POST");
allow("aster", "sapi.asterdex.com", "/api/v3/account", asterSigned);
for (const path of ["/agent", "/account", "/positionRisk"]) {
  allow("aster", "fapi.asterdex.com", "/fapi/v3" + path, asterSigned);
}

export class AccountReadError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

function refuse() {
  throw new AccountReadError("UNSUPPORTED");
}

function checkParams(parameters, rules) {
  const entries = Array.from(parameters);
  if (entries.length !== Object.keys(rules).length || new Set(entries.map(([key]) => key)).size !== entries.length
      || entries.some(([key, value]) => !Object.hasOwn(rules, key) || !rules[key].test(value))) refuse();
}

function headersFor(venue, method, source, materials, path) {
  const supplied = {};
  for (const [key, value] of Object.entries(source ?? {})) {
    // CCXT's Bitget signer includes an undefined broker entry after broker is disabled.
    if (value === undefined) continue;
    const name = key.toLowerCase();
    if (Object.hasOwn(supplied, name) || typeof value !== "string" || /[^\x20-\x7e]/.test(value)) refuse();
    Object.defineProperty(supplied, name, {value, enumerable: true});
  }
  const keyMatches = (key) => typeof materials.apiKey === "string" && key === materials.apiKey;
  const passphraseMatches = (value) => typeof materials.passphrase === "string" && value === materials.passphrase;
  const isJson = /^application\/json$/i;
  const checks = {
    binance: {"x-mbx-apikey": keyMatches},
    bitget: {
      "access-key": keyMatches,
      "access-sign": base64,
      "access-timestamp": timestamp,
      "access-passphrase": passphraseMatches,
    },
    gate: path === "/api/v4/loan/multi_collateral/ltv" ? {} : {key: keyMatches, timestamp: seconds, sign: sha512, "content-type": isJson},
    bybit: {"content-type": isJson, "x-bapi-api-key": keyMatches, "x-bapi-timestamp": timestamp,
      "x-bapi-recv-window": /^5000$/, "x-bapi-sign": sha256},
    okx: path === "/api/v5/public/instruments" ? {} : {"ok-access-key": keyMatches, "ok-access-passphrase": passphraseMatches,
      "ok-access-timestamp": /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/, "ok-access-sign": base64},
    hyperliquid: {"content-type": isJson},
    aster: {},
  }[venue];
  if (venue === "binance" && method === "POST") checks["content-type"] = /^application\/x-www-form-urlencoded$/i;
  if (Object.keys(supplied).length !== Object.keys(checks).length) refuse();
  for (const [name, validate] of Object.entries(checks)) {
    const value = supplied[name];
    if (typeof value !== "string" || !(typeof validate === "function" ? validate(value) : validate.test(value))) refuse();
  }
  return {accept: "application/json", ...supplied};
}

const infoTypes = new Set(["userRole", "userAbstraction", "spotClearinghouseState", "clearinghouseState", "openOrders", "userFills"]);
function validateInfo(body, user) {
  let value;
  try {
    value = JSON.parse(body);
  } catch {
    refuse();
  }
  if (!value || !infoTypes.has(value.type) || value.user !== user || !address.test(value.user)
      || Object.keys(value).length !== 2 || body !== JSON.stringify({type: value.type, user: value.user})) refuse();
}

export function accountRequest(venue, materials, input, method, headers, body) {
  // Check the original address as well as its parsed query, so URL normalization cannot hide path changes.
  if (typeof input !== "string" || input.length > 2048
      || !/^https:\/\/[a-z0-9.]+\/[A-Za-z0-9_/-]+(?:\?[^#\s]*)?$/.test(input)) refuse();
  const [originPath, rawQuery] = input.split("?", 2);
  const signedUrl = new URL(input);
  if (rawQuery !== undefined && (!rawQuery || signedUrl.searchParams.toString() !== rawQuery)) refuse();
  const route = routes.get(method + " " + signedUrl.origin + signedUrl.pathname);
  if (!route || route.venue !== venue || originPath !== signedUrl.origin + signedUrl.pathname) refuse();
  let query = route.query;
  if (venue === "bybit" && signedUrl.pathname === "/v5/position/list") {
    if (signedUrl.searchParams.get("category") === "linear") query = {...query,settleCoin:/^(USDT|USDC)$/};
    if (signedUrl.searchParams.has("cursor")) query = {...query,cursor:/^[A-Za-z0-9_.:+=,|/~\-]{1,512}$/};
  }
  checkParams(signedUrl.searchParams, query);
  if (venue === "aster" && (signedUrl.searchParams.get("user") !== materials.walletAddress
      || signedUrl.searchParams.get("signer") !== materials.signer)) refuse();
  if (venue === "hyperliquid") {
    if (typeof body !== "string" || body.length > 256) refuse();
    validateInfo(body, materials.walletAddress);
  } else if (method === "POST") {
    if (typeof body !== "string" || body.length > 256 || !/^[a-zA-Z0-9=&]+$/.test(body)) refuse();
    const form = new URLSearchParams(body);
    if (form.toString() !== body) refuse();
    checkParams(form, route.form);
  } else if (body !== undefined && body !== null) {
    refuse();
  }
  return {input, method, headers: headersFor(venue, method, headers, materials, signedUrl.pathname), body: body ?? undefined};
}

const codes = {
  binance: {
    "-1003": "RATE_LIMIT", "-1015": "RATE_LIMIT", "-1022": "AUTH_INVALID", "-2014": "AUTH_INVALID",
    "-1002": "PERMISSION_DENIED", "-1008": "RATE_LIMIT", "-1011": "IP_RESTRICTED", "-2015": "AUTH_SCOPE_UNCONFIRMED",
    "-1021": "CLOCK_SKEW",
  },
  bitget: {
    "40006": "AUTH_INVALID", "40009": "AUTH_INVALID", "40012": "AUTH_INVALID", "40037": "AUTH_INVALID",
    "40036": "PASSPHRASE_INVALID", "40018": "IP_RESTRICTED", "40038": "IP_RESTRICTED",
    "40014": "PERMISSION_DENIED", "40025": "PERMISSION_DENIED", "40048": "UNSUPPORTED",
    "25620": "PERMISSION_DENIED", "40008": "CLOCK_SKEW", "40041": "AUTH_INVALID",
    "429": "RATE_LIMIT",
  },
  gate: {
    INVALID_CREDENTIALS: "AUTH_INVALID", INVALID_KEY: "AUTH_INVALID", INVALID_SIGNATURE: "AUTH_INVALID",
    IP_FORBIDDEN: "IP_RESTRICTED", READ_ONLY: "PERMISSION_DENIED", FORBIDDEN: "PERMISSION_DENIED",
    ACCOUNT_LOCKED: "ACCESS_BLOCKED", TOO_MANY_REQUESTS: "RATE_LIMIT", NOT_FOUND: "UNSUPPORTED", REQUEST_EXPIRED: "CLOCK_SKEW",
  },
  aster: {
    "-1003": "RATE_LIMIT", "-1022": "AUTH_INVALID", "-2014": "AUTH_INVALID", "-2015": "AUTH_SCOPE_UNCONFIRMED",
    "-5050": "ACCOUNT_PREREQUISITE",
  },
  bybit: {
    "-2015": "KEY_EXPIRED", "33004": "KEY_EXPIRED",
    "10002": "CLOCK_SKEW", "10003": "AUTH_SCOPE_UNCONFIRMED", "10004": "AUTH_INVALID",
    "10005": "PERMISSION_DENIED", "10006": "RATE_LIMIT", "10007": "AUTH_INVALID", "10010": "IP_RESTRICTED",
    "10009": "ACCESS_BLOCKED", "10017": "UNSUPPORTED", "10028": "UNSUPPORTED",
  },
  okx: {
    "50011": "RATE_LIMIT", "50101": "ENVIRONMENT_MISMATCH", "50102": "CLOCK_SKEW",
    "50105": "PASSPHRASE_INVALID", "50110": "IP_RESTRICTED", "50111": "AUTH_INVALID", "50113": "AUTH_INVALID",
    "50100": "ACCESS_BLOCKED", "50112": "CLOCK_SKEW", "50119": "AUTH_INVALID", "50120": "PERMISSION_DENIED",
    "50121": "ACCESS_BLOCKED",
  },
  hyperliquid: {},
};

function checkResponse(venue, path, status, data) {
  if (venue === "gate" && [400,404].includes(status) && data?.label === "USER_NOT_FOUND"
      && /^\/api\/v4\/futures\/(usdt|btc|usd1)\/(accounts|positions)$/.test(path)) {
    throw new AccountReadError("SETTLEMENT_NOT_OPEN");
  }
  const code = venue === "gate" ? data?.label : venue === "bybit" ? data?.retCode : data?.code;
  if ((typeof code === "string" || typeof code === "number") && Object.hasOwn(codes[venue], code)) {
    throw new AccountReadError(codes[venue][code]);
  }
  if (status === 418 || status === 429) throw new AccountReadError("RATE_LIMIT");
  if (status === 401) throw new AccountReadError("AUTH_SCOPE_UNCONFIRMED");
  if (status === 403) throw new AccountReadError("ACCESS_BLOCKED");
  if (status === 404 || status === 405) throw new AccountReadError("UNSUPPORTED");
  if (status !== 200) throw new AccountReadError("UNAVAILABLE");
  if (venue === "bitget" && data?.code !== "00000") throw new AccountReadError("INVALID_RESPONSE");
  if ((venue === "bybit" && ![0,"0"].includes(code)) || (venue === "okx" && code !== "0")) throw new AccountReadError("INVALID_RESPONSE");
  if (venue !== "bitget" && code !== undefined && !["0", 0, "200", 200].includes(code)) {
    throw new AccountReadError("INVALID_RESPONSE");
  }
}

const MAX_RESPONSE_BYTES = 2 * 1024 * 1024;
const gateCheckSteps = new Map([
  ["/api/v4/account/detail", "identity"],
  ["/api/v4/unified/unified_mode", "account_mode"],
  ["/api/v4/account/main_keys", "key_permissions"],
]);
const gateCheckLabels = new Set([
  ...Object.keys(codes.gate), "USER_NOT_FOUND", "ACCOUNT_NOT_FOUND", "METHOD_NOT_ALLOWED",
  "INVALID_PARAM_VALUE", "INVALID_ARGUMENT", "INVALID_REQUEST", "INVALID_ACCOUNT",
  "MISSING_REQUIRED_HEADER", "SUB_ACCOUNT_FORBIDDEN", "ONLY_MAIN_ACCOUNT",
  "INTERNAL_ERROR", "SERVER_ERROR", "SERVICE_UNAVAILABLE", "REQUEST_TIMEOUT",
]);

async function responseJson(response) {
  if (!response.body) return null;
  const reader = response.body.getReader();
  const chunks = [];
  let bytes = 0;
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      bytes += value.length;
      if (bytes > MAX_RESPONSE_BYTES) {
        await reader.cancel();
        throw new AccountReadError("INVALID_RESPONSE");
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  try {
    return JSON.parse(Buffer.concat(chunks, bytes).toString("utf8"), (name, value, context) => {
      // Persist identifiers as exact decimal strings even when an exchange sends a 64-bit JSON number.
      if (["user_id", "userId", "uid", "parentId", "userID", "userIDInt64", "parentUid", "memberId", "mainUid", "order_id", "orderId"].includes(name) && typeof value === "number"
          && !Number.isSafeInteger(value) && /^[0-9]{1,32}$/.test(context?.source ?? "")) return context.source;
      return value;
    });
  } catch {
    return null;
  }
}

export function guardedAccountFetch(venue, materials, transport = fetch, gateChecks, deadline) {
  return async (url, method, headers, body) => {
    const path = URL.parse(url)?.pathname;
    const step = gateChecks && gateCheckSteps.get(path);
    let status = null;
    let label = null;
    let sent = false;
    if (deadline?.aborted) {
      if (step) gateChecks[step] = {status, label, outcome: "UNAVAILABLE"};
      throw new AccountReadError("UNAVAILABLE");
    }
    try {
      const request = accountRequest(venue, materials, url, method, headers, body);
      const timeout = AbortSignal.timeout(6500);
      sent = true;
      const response = await transport(request.input, {
        method: request.method, headers: request.headers, body: request.body, redirect: "error",
        signal: deadline ? AbortSignal.any([deadline, timeout]) : timeout,
      });
      status = response.status;
      if (response.redirected || (response.status >= 300 && response.status < 400)) {
        await response.body?.cancel();
        refuse();
      }
      const result = await responseJson(response);
      if (step && gateCheckLabels.has(result?.label)) label = result.label;
      checkResponse(venue, path, response.status, result);
      if (result === null) throw new AccountReadError("INVALID_RESPONSE");
      if (step) gateChecks[step] = {status, outcome: "OK", label};
      return result;
    } catch (error) {
      if (step) gateChecks[step] = {status, label, outcome: !sent ? "LOCAL_REQUEST_REJECTED"
        : error instanceof AccountReadError ? error.code : "UNAVAILABLE"};
      if (error instanceof AccountReadError) throw error;
      throw new AccountReadError("UNAVAILABLE");
    }
  };
}
