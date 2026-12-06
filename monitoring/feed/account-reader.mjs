import ccxt from "ccxt";
import {BlockList, isIPv4} from "node:net";
import {pathToFileURL} from "node:url";

import {AccountReadError, guardedAccountFetch} from "./account-transport.mjs";
import {readHistory, readLoans} from "./account-observations.mjs";
import {readBybit, readOkx} from "./account-bybit-okx.mjs";

const {Precise} = ccxt;
const profiles = {
  binance: {standard: ["apiKey", "secret"]},
  bitget: {
    standard: ["apiKey", "secret", "passphrase"], unified: ["apiKey", "secret", "passphrase"],
  },
  gate: {standard: ["apiKey", "secret"], unified: ["apiKey", "secret"]},
  bybit: {unified: ["apiKey", "secret"]},
  okx: {standard: ["apiKey", "secret", "passphrase"]},
  hyperliquid: {address: ["walletAddress"]},
  aster: {standard: ["walletAddress", "privateKey"]},
};
const addressPattern = /^0x[0-9a-fA-F]{40}$/;
const amountPattern = /^-?\d+(?:\.\d{1,30})?$/;
const coinPattern = /^[A-Za-z0-9@.$_-]{1,48}$/;
const symbolPattern = /^[A-Za-z0-9@.$:_/-]{1,80}$/;
const uidPattern = /^[0-9]{1,40}$/;
const products = ["USDT-FUTURES", "USDC-FUTURES", "COIN-FUTURES"];
const settlements = [["usdt", "USDT"], ["btc", "BTC"], ["usd1", "USD1"]];
const nonPublicV4 = new BlockList();
for (const [prefix, length] of [
  ["0.0.0.0", 8], ["10.0.0.0", 8], ["100.64.0.0", 10], ["127.0.0.0", 8], ["169.254.0.0", 16],
  ["172.16.0.0", 12], ["192.0.0.0", 24], ["192.0.2.0", 24], ["192.168.0.0", 16], ["198.18.0.0", 15],
  ["198.51.100.0", 24], ["203.0.113.0", 24], ["224.0.0.0", 4], ["240.0.0.0", 4],
]) nonPublicV4.addSubnet(prefix, length);

function publicV4(address) {
  return typeof address === "string" && isIPv4(address)
    && (address === "192.0.0.9" || address === "192.0.0.10" || !nonPublicV4.check(address));
}

function fail(code = "INVALID_RESPONSE") {
  throw new AccountReadError(code);
}

function record(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) fail();
  return value;
}

function rows(value) {
  if (!Array.isArray(value) || value.length > 2000) fail();
  value.forEach(record);
  return value;
}

function text(value, pattern) {
  return typeof value === "string" && pattern.test(value) ? value : null;
}

function exact(value, pattern) {
  return text(Number.isSafeInteger(value) ? String(value) : value, pattern);
}

function amount(value) {
  const result = exact(value, amountPattern);
  if (result === null || result.length > 48) return null;
  const whole = result.split(".", 1)[0].replace(/^-?0*/, "");
  return whole.length <= 25 ? result : null;
}

function positiveAmount(value) {
  const result = amount(value);
  return result?.startsWith("-") ? null : result;
}

function add(...values) {
  const numbers = values.map(amount);
  return numbers.every(value => value !== null) ? numbers.reduce(Precise.stringAdd) : null;
}

function subtract(left, right) {
  return amount(left) !== null && amount(right) !== null ? Precise.stringSub(amount(left), amount(right)) : null;
}

function asset(name, values) {
  const symbol = text(name, coinPattern);
  if (!symbol) fail();
  return {
    asset: symbol,
    total: amount(values.total),
    available: amount(values.available),
    locked: positiveAmount(values.locked),
    debt: positiveAmount(values.debt), interest: positiveAmount(values.interest),
    unrealized_pnl: amount(values.unrealized_pnl),
    equity: amount(values.equity),
    margin: positiveAmount(values.margin),
  };
}

function position(symbol, nativeQty, nativeSide, units, fields) {
  const quantity = amount(nativeQty);
  if (quantity === null || !text(symbol, symbolPattern)) fail();
  if (Precise.stringEq(quantity, "0")) return null;
  const sides = {long: "long", short: "short", LONG: "long", SHORT: "short", dual_long: "long", dual_short: "short"};
  const side = Object.hasOwn(sides, nativeSide) ? sides[nativeSide] : quantity.startsWith("-") ? "short" : "long";
  const notional = amount(fields.notional);
  return {
    symbol, side, quantity: quantity.replace(/^-/, ""), quantity_unit: units,
    notional: notional?.replace(/^-/, "") ?? null,
    notional_currency: text(fields.notional_currency, coinPattern),
    margin: positiveAmount(fields.margin),
    mark_price: positiveAmount(fields.mark_price), liquidation_price: positiveAmount(fields.liquidation_price),
    maintenance_margin: positiveAmount(fields.maintenance_margin),
    unrealized_pnl: amount(fields.unrealized_pnl), currency: text(fields.currency, coinPattern),
    source: fields.source,
  };
}

function wallet(kind, source, assets, {count = "BALANCES", equity = null, state = "ok", sourceAt, available, maintenance, loan} = {}) {
  if (new Set(assets.map(row => row.asset)).size !== assets.length) fail();
  if (state === "ok" && count === "BALANCES"
      && assets.some(row => row.equity === null && (row.total === null || row.debt === null))) state = "partial";
  if (state === "ok" && count === "EQUITY" && equity === null) state = "partial";
  const result = {kind, state, source, assets, equity, count_mode: count};
  if (sourceAt !== undefined) result.source_at = sourceAt;
  if (available) result.available = available;
  if (maintenance) result.maintenance_margin = maintenance;
  if (loan) result.loan = loan;
  return result;
}

function uncounted(kind, source, state = "unsupported") {
  return wallet(kind, source, [], {count: "EXCLUDED", state});
}

function equity(amountValue, currency) {
  const value = amount(amountValue);
  return value === null ? null : {amount: value, currency};
}

function scope(source = null, fields = {}) {
  return {read: "unknown", trade: "unknown", transfer: "unknown", withdraw: "unknown", source, ...fields};
}

function booleanScope(value) {
  return value === true ? "allowed" : value === false ? "denied" : "unknown";
}

function anyScope(values) {
  if (values.includes(true)) return "allowed";
  return values.every(value => value === false) ? "denied" : "unknown";
}

function identity(uid = null, parent_uid = null, kind = "unknown") {
  return {uid, parent_uid, kind};
}

function result(permissions, who) {
  return {identity: who, permissions, wallets: [], positions: [], warnings: []};
}

function eligible(output, operation) {
  if (operation === "fetch" && output.permissions.read === "denied") fail("PERMISSION_DENIED");
}

function observedRead(output) {
  if (output.permissions.read === "unknown") output.permissions.read = "allowed";
}

function codeOf(error) {
  return error instanceof AccountReadError ? error.code : "UNAVAILABLE";
}

function collect(output, checks) {
  const failures = [];
  async function optional(code, read, fallback, evidence, kind) {
    try {
      const value = await read();
      if (evidence) evidence[kind] = "OK";
      return value;
    } catch (error) {
      const failure = codeOf(error);
      if (evidence) evidence[kind] = failure;
      if (["RATE_LIMIT", "AUTH_INVALID", "PASSPHRASE_INVALID", "IP_RESTRICTED", "CLOCK_SKEW",
        "ENVIRONMENT_MISMATCH", "IDENTITY_MISMATCH", "KEY_EXPIRED"].includes(failure)) throw error;
      failures.push(failure);
      output.warnings.push(code + "_" + failure);
      return fallback;
    }
  }
  return {
    optional,
    async wallet(kind, source, read) {
      const parsed = await optional(kind.toUpperCase(), read, uncounted(kind, source, "error"), checks?.balances, kind);
      if (checks && parsed.state === "partial") checks.balances[kind] = "PARTIAL";
      output.wallets.push(parsed);
      return parsed;
    },
    hasWallet() {
      return output.wallets.some(row => row.state === "ok" || row.state === "partial");
    },
    async positions(kind, read) {
      const parsed = await optional("POSITIONS", read, [], checks?.positions, kind);
      output.positions.push(...parsed.filter(Boolean));
    },
    finish(metadataAuthenticated = false) {
      if (checks) {
        const observed = this.hasWallet() || Object.values(checks.positions).some(value => ["OK", "PARTIAL"].includes(value));
        if (!metadataAuthenticated && !observed) {
          const outcomes = [checks.permissions, ...failures];
          const reason = ["SIGNER_NOT_LISTED","ACCOUNT_PREREQUISITE","ACCESS_BLOCKED","AUTH_SCOPE_UNCONFIRMED",
            "UNAVAILABLE","INVALID_RESPONSE","PERMISSION_DENIED","UNSUPPORTED"]
            .find(code => outcomes.includes(code));
          fail(reason ?? "UNAVAILABLE");
        }
        if (!checks.address_verified) checks.authenticated = true;
        if (observed) observedRead(output);
        if (output.permissions.read === "unknown") output.warnings.push("ASSET_READ_SCOPE_UNVERIFIED");
        // Credential testing keeps only outcomes. Asset amounts are collected by an explicit refresh.
        output.wallets = [];
        output.positions = [];
      } else {
        if (!this.hasWallet()) fail(failures[0] ?? "UNAVAILABLE");
        observedRead(output);
      }
      output.warnings = [...new Set(output.warnings)];
      return output;
    },
  };
}

async function scopeRead(read, checks) {
  try {
    const value = await read();
    if (checks) checks.permissions = "OK";
    return value;
  } catch (error) {
    const failure = codeOf(error);
    if (checks) checks.permissions = failure;
    if (["PERMISSION_DENIED", "UNSUPPORTED", "ACCESS_BLOCKED"].includes(failure)
        || (checks && ["AUTH_SCOPE_UNCONFIRMED", "UNAVAILABLE", "INVALID_RESPONSE"].includes(failure))) return null;
    throw error;
  }
}

function cashWallet(kind, source, value) {
  return wallet(kind, source, rows(value).map(row => asset(row.asset, {
    total: add(row.free, row.locked), available: row.free, locked: row.locked, debt: "0",
  })));
}

function futuresWallet(kind, source, value) {
  const raw = record(value);
  return wallet(kind, source, rows(raw.assets).map(row => asset(row.asset, {
    total: row.walletBalance, available: row.availableBalance, locked: row.openOrderInitialMargin,
    equity: row.marginBalance, margin: row.positionInitialMargin,
    unrealized_pnl: row.unrealizedProfit ?? row.unRealizedProfit,
  })), {available: kind === "perpetual" ? equity(raw.availableBalance,"USDT") : null,
    maintenance: kind === "perpetual" ? equity(raw.totalMaintMargin,"USDT") : null});
}

function quoteAsset(symbol) {
  return /(?:USDT|USDC|BUSD|USD1)(?=_|$)/.exec(symbol)?.[0] ?? null;
}

function futuresPositions(value, source, inverse = false) {
  return rows(value).map(row => position(row.symbol, row.positionAmt, row.positionSide, inverse ? "contracts" : "base", {
    notional: inverse ? row.notionalValue : row.notional,
    notional_currency: inverse ? row.marginAsset : quoteAsset(row.symbol),
    currency: inverse ? row.marginAsset : quoteAsset(row.symbol),
    mark_price: row.markPrice, liquidation_price: row.liquidationPrice, maintenance_margin: row.maintMargin,
    margin: row.positionInitialMargin ?? row.initialMargin ?? row.isolatedMargin,
    unrealized_pnl: row.unrealizedProfit ?? row.unRealizedProfit,
    source,
  }));
}

async function binance(exchange, {operation, checks}) {
  const permissionSource = "Binance /sapi/v1/account/apiRestrictions";
  const raw = await scopeRead(async () => record(await exchange.sapiGetAccountApiRestrictions()), checks);
  const hasRestrictions = raw && ["enableReading", "enableSpotAndMarginTrading", "enableMargin", "enableFutures",
    "enableVanillaOptions", "enablePortfolioMarginTrading", "enableFixApiTrade", "enableWithdrawals",
    "enableInternalTransfer", "permitsUniversalTransfer"].some(name => typeof raw[name] === "boolean");
  const permissions = !hasRestrictions ? scope() : scope(permissionSource, {
    read: booleanScope(raw.enableReading),
    trade: anyScope([raw.enableSpotAndMarginTrading, raw.enableFutures, raw.enableMargin, raw.enableVanillaOptions,
      raw.enablePortfolioMarginTrading, raw.enableFixApiTrade]),
    transfer: anyScope([raw.enableInternalTransfer, raw.permitsUniversalTransfer]),
    withdraw: booleanScope(raw.enableWithdrawals),
  });
  if (checks && hasRestrictions) checks.trade = {
    spot: booleanScope(raw.enableSpotAndMarginTrading),
    perpetual: raw.enablePortfolioMarginTrading === true && raw.enableFutures !== true ? "unknown" : booleanScope(raw.enableFutures),
  };
  if (checks && typeof raw?.ipRestrict === "boolean") checks.ip_bound = raw.ipRestrict;
  const output = result(permissions, identity());
  eligible(output, operation);
  const coverage = collect(output, checks);
  const spotSource = "Binance /api/v3/account";
  await coverage.wallet("spot", spotSource, async () => {
    const spot = record(await exchange.privateGetAccount());
    if (checks && typeof spot.canTrade === "boolean") checks.account_trade = {spot: booleanScope(spot.canTrade)};
    output.identity = identity(exact(spot.uid, uidPattern));
    return cashWallet("spot", spotSource, spot.balances);
  });
  const fundingSource = "Binance /sapi/v1/asset/get-funding-asset";
  await coverage.wallet("funding", fundingSource, async () => wallet("funding", fundingSource,
    rows(await exchange.sapiPostAssetGetFundingAsset()).map(row => asset(row.asset, {
      total: add(row.free, row.locked, row.freeze, row.withdrawing), available: row.free,
      locked: add(row.locked, row.freeze, row.withdrawing), debt: "0",
    }))));
  for (const [kind, endpoint, source, inverse] of [
    ["perpetual", "fapiPrivateV3GetAccount", "Binance /fapi/v3/account", false],
    ["perpetual_coin", "dapiPrivateGetAccount", "Binance /dapi/v1/account", true],
  ]) {
    let data;
    await coverage.wallet(kind, source, async () => {
      data = record(await exchange[endpoint]());
      return futuresWallet(kind, source, data);
    });
    if (data) await coverage.positions(kind, () => futuresPositions(data.positions, source, inverse));
    else if (checks) checks.positions[kind] = checks.balances[kind];
  }
  return coverage.finish(Boolean(hasRestrictions));
}

function bitgetData(response) {
  if (response?.data === undefined || response.data === null) fail();
  return response.data;
}

function bitgetIdentity(info) {
  if (!info) return identity();
  const user = exact(info.userId ?? info.uid, uidPattern);
  const parent = exact(info.parentId, uidPattern);
  const kind = parent && parent !== "0" && parent !== user ? "sub"
    : (info.parentId === "" || info.parentId === "0" || info.parentId === 0) && user ? "main" : "unknown";
  return identity(user, kind === "sub" ? parent : null, kind);
}

const bitgetClassicRead = new Set(["coor", "cpor", "stor", "smor", "ttor", "wtor", "taxr", "chor", "p2pr", "pllr"]);
const bitgetClassicTrade = new Set(["coow", "stow", "smow"]);
const bitgetClassicPositionOrCopy = new Set(["cpow", "ttow"]);
const bitgetClassicOtherWrites = new Set(["chow", "p2p", "pllw", "taxw"]);

function bitgetClassicScope(info, source) {
  const values = info?.authorities;
  if (!Array.isArray(values) || !values.length || values.some(value => typeof value !== "string")) {
    return {permissions: scope(), ambiguous: false};
  }
  const extraWrites = values.some(value => bitgetClassicOtherWrites.has(value));
  const unknown = extraWrites || values.some(value => !bitgetClassicRead.has(value) && !bitgetClassicTrade.has(value)
    && !bitgetClassicPositionOrCopy.has(value) && !["wtow", "wwow"].includes(value));
  const deniedIfKnown = unknown ? "unknown" : "denied";
  const readScopes = ["cpor", "stor", "wtor", "cpow", "stow", "wtow"];
  const market = name => values.includes(name) ? "allowed" : deniedIfKnown;
  return {trade: {spot: market("stow"), perpetual: market("coow")},
    liveScope: {coverage: "BITGET_CLASSIC", restricted: !unknown && !values.includes("wtow") && !values.includes("wwow")},
    permissions: scope(source, {
    read: values.some(value => readScopes.includes(value)) ? "allowed" : "unknown",
    trade: values.some(value => bitgetClassicTrade.has(value)) ? "allowed" : deniedIfKnown,
    transfer: values.includes("wtow") ? "allowed" : deniedIfKnown,
    withdraw: values.includes("wwow") ? "allowed" : deniedIfKnown,
  }), ambiguous: extraWrites || values.some(value => bitgetClassicPositionOrCopy.has(value))};
}

function bitgetUnifiedScope(info, source) {
  const mode = typeof info?.permType === "string" ? info.permType.replaceAll("_", "-") : null;
  const readOnly = ["read-only", "readonly"].includes(mode);
  const canWrite = ["read-and-write", "read-write"].includes(mode);
  const names = Array.isArray(info?.permissions) ? info.permissions : [];
  const transfer = names.some(name => ["transfer", "wallet_transfer"].includes(name));
  const withdraw = names.includes("withdraw");
  // A listed funds grant with a missing or read-only mode cannot confirm a funds write or a safe read-only key.
  const fundsUnconfirmed = !canWrite && (transfer || withdraw);
  if (!readOnly && !canWrite) return {permissions: scope(), fundsUnconfirmed};
  const complete = Array.isArray(info?.permissions) && names.length > 0
    && names.every(name => typeof name === "string") && names.length === new Set(names).size;
  const known = complete && names.every(name => ["uta_mgt", "uta_trade", "withdraw",
    "copy_futures_position", "copy_futures_order"].includes(name));
  const trading = readOnly ? "denied" : canWrite && complete && names.includes("uta_trade") ? "allowed"
    : canWrite && known ? "denied" : "unknown";
  const fundsGrant = (listed, absent) => {
    if (!complete) return "unknown";
    if (listed) return canWrite ? "allowed" : "unknown";
    return absent ? "denied" : "unknown";
  };
  return {trade: {spot: trading, perpetual: trading},
    internalTransfer: canWrite && names.includes("uta_mgt") ? "allowed" : readOnly && !fundsUnconfirmed ? "denied" : "unknown",
    liveScope: {coverage: "UTA_TRADING", restricted: canWrite && complete && names.length === 2
      && names.includes("uta_mgt") && names.includes("uta_trade")},
    permissions: scope(readOnly || complete ? source : null, {
      read: complete && names.includes("uta_mgt") ? "allowed" : "unknown",
      trade: trading,
      // The UTA management grant also covers internal transfers. It cannot establish that all transfers are disabled.
      transfer: fundsGrant(transfer, readOnly && known),
      withdraw: fundsGrant(withdraw, known),
    }), ambiguous: canWrite, fundsUnconfirmed};
}

function bitgetSpot(data, source) {
  return wallet("spot", source, rows(data).map(row => asset(row.coin, {
    total: add(row.available, row.frozen, row.locked), available: row.available,
    locked: add(row.frozen, row.locked), debt: "0",
  })));
}

function bitgetUnified(data, source) {
  const account = record(data);
  return wallet("unified", source, rows(account.assets).map(row => asset(row.coin, {
    total: row.balanceOriginal ?? row.balance, available: row.available, locked: row.locked,
    debt: row.debt, equity: row.equity,
  })), {count: "EQUITY", equity: equity(account.accountEquity, "USD"), maintenance: equity(account.mmr, "USD")});
}

function bitgetPositions(data, productType, source, unified) {
  return rows(unified ? record(data).list : data).map(row => {
    const nativeQty = amount(row.total);
    const mark = positiveAmount(row.markPrice);
    const inverse = productType === "COIN-FUTURES";
    return position(row.symbol, nativeQty, row.posSide ?? row.holdSide, inverse ? null : "base", {
      notional: !inverse && nativeQty !== null && mark !== null ? Precise.stringMul(nativeQty, mark) : null,
      notional_currency: inverse ? null : productType === "USDC-FUTURES" ? "USDC" : "USDT",
      mark_price: row.markPrice, liquidation_price: row.liquidationPrice,
      margin: row.positionBalance ?? row.marginSize, unrealized_pnl: row.unrealisedPnl ?? row.unrealizedPL,
      currency: row.marginCoin, source,
    });
  });
}

function bitgetPerp(data, kind, source) {
  const accounts = rows(data);
  // A multi-asset account's equity must be counted once, at the native portfolio level.
  if (accounts.some(row => row.assetMode === "union")) {
    const union = accounts.filter(row => row.assetMode === "union");
    const primary = union.find(row => row.marginCoin === "USDT") ?? union[0];
    const agreedEquity = amount(primary.usdtEquity);
    const equityConfirmed = union.length === accounts.length && agreedEquity !== null && union.every(row =>
      amount(row.usdtEquity) !== null && Precise.stringEq(row.usdtEquity, agreedEquity));
    const assets = Array.isArray(primary.assetList) ? rows(primary.assetList).map(row => asset(row.coin, {
      total: row.balance, available: row.available,
    })) : [];
    return wallet(kind, source, assets, {
      count: "EQUITY", equity: equityConfirmed ? equity(agreedEquity, "USDT") : null,
      state: equityConfirmed ? "ok" : "partial",
    });
  }
  return wallet(kind, source, accounts.map(row => asset(row.marginCoin, {
    available: row.available, locked: row.locked, equity: row.accountEquity,
    unrealized_pnl: row.unrealizedPL, margin: add(row.isolatedMargin, row.crossedMargin),
  })));
}

async function bitget(exchange, {operation, profile, checks}) {
  const unified = profile === "unified";
  const infoSource = unified ? "Bitget /api/v3/account/info" : "Bitget /api/v2/spot/account/info";
  const info = await scopeRead(async () => {
    const response = await (unified ? exchange.privateUtaGetV3AccountInfo() : exchange.privateSpotGetV2SpotAccountInfo());
    if (checks && response?.requestTime !== undefined) {
      const stamp = response.requestTime;
      if (Number.isSafeInteger(stamp) && stamp > 0) checks.scope_at = stamp;
      else checks.scope_time_invalid = true;
    }
    return record(bitgetData(response));
  }, checks);
  const access = unified ? bitgetUnifiedScope(info, infoSource) : bitgetClassicScope(info, infoSource);
  if (checks && access.trade) {
    checks.trade = access.trade;
    checks.live_scope = access.liveScope;
    if (access.internalTransfer) checks.internal_transfer = access.internalTransfer;
  }
  const output = result(access.permissions, bitgetIdentity(info));
  if (access.fundsUnconfirmed) {
    output.warnings.push("FUND_SCOPE_UNCONFIRMED");
  }
  eligible(output, operation, access.ambiguous);
  const coverage = collect(output, checks);
  const source = unified ? "Bitget /api/v3/account/assets" : "Bitget /api/v2/spot/account/assets";
  await coverage.wallet(unified ? "unified" : "spot", source, async () => unified
    ? bitgetUnified(bitgetData(await exchange.privateUtaGetV3AccountAssets()), source)
    : bitgetSpot(bitgetData(await exchange.privateSpotGetV2SpotAccountAssets()), source));
  const fundingSource = unified ? "Bitget /api/v3/account/funding-assets" : "Bitget /api/v2/account/funding-assets";
  if (!unified && output.identity.kind === "sub") output.wallets.push(uncounted("funding", fundingSource));
  else await coverage.wallet("funding", fundingSource, async () => wallet("funding", fundingSource,
    rows(bitgetData(await (unified ? exchange.privateUtaGetV3AccountFundingAssets()
      : exchange.privateSpotGetV2AccountFundingAssets()))).map(row => asset(row.coin, {
      total: row.balance ?? add(row.available, row.frozen), available: row.available,
      locked: row.frozen, debt: "0",
    }))));
  for (const productType of products) {
    const kind = { "USDT-FUTURES": "perpetual", "USDC-FUTURES": "perpetual_usdc", "COIN-FUTURES": "perpetual_coin" }[productType];
    if (!unified) {
      const accountSource = "Bitget /api/v2/mix/account/accounts (" + productType + ")";
      await coverage.wallet(kind, accountSource, async () =>
        bitgetPerp(bitgetData(await exchange.privateMixGetV2MixAccountAccounts({productType})), kind, accountSource));
    }
    const positionSource = unified ? "Bitget /api/v3/position/current-position" : "Bitget /api/v2/mix/position/all-position";
    await coverage.positions(kind, async () => bitgetPositions(bitgetData(await (unified
      ? exchange.privateUtaGetV3PositionCurrentPosition({category: productType})
      : exchange.privateMixGetV2MixPositionAllPosition({productType}))), productType, positionSource, unified));
  }
  return coverage.finish(output.identity.uid !== null || Boolean(output.permissions.source));
}

function gateKeyMatches(candidate, key) {
  if (typeof candidate !== "string") return false;
  if (candidate === key) return true;
  return /^[A-Za-z0-9_-]{6,64}\*{1,64}$/.test(candidate) && key.startsWith(candidate.split("*", 1)[0]);
}

function gatePermissions(raw, user, key) {
  const unavailable = {permissions: scope(), user, confirmed: false, ambiguous: false};
  if (!raw || typeof raw !== "object" || Array.isArray(raw) && raw.length > 100) return unavailable;
  // Even an inactive or differently owned second match makes a masked prefix ambiguous.
  const matching = (Array.isArray(raw) ? raw : [raw]).filter(row => row && gateKeyMatches(row.key, key));
  if (matching.length !== 1) return unavailable;
  const [entry] = matching;
  const owner = exact(entry.user_id, uidPattern);
  if (owner === null || entry.state !== 1 || (user ? owner !== user : entry.key !== key)
      || !Array.isArray(entry.perms)) {
    return unavailable;
  }
  const rules = entry.perms;
  if (!rules.length || rules.length > 2000
      || rules.some(rule => !rule || typeof rule.read_only !== "boolean" || typeof rule.name !== "string")
      || new Set(rules.map(rule => rule.name)).size !== rules.length) {
    return unavailable;
  }
  const writable = new Set(rules.filter(rule => rule.read_only === false).map(rule => rule.name));
  const tradeScopes = ["spot", "futures", "delivery", "margin", "options"];
  const transferScopes = ["wallet"];
  const withdrawScopes = ["withdrawal", "withdrawals", "withdraw"];
  const known = new Set([...tradeScopes, ...transferScopes, ...withdrawScopes]);
  const ambiguous = [...writable].some(name => !known.has(name));
  const capability = names => names.some(name => writable.has(name)) ? "allowed" : ambiguous ? "unknown" : "denied";
  const market = name => {
    const grant = rules.find(rule => rule.name === name);
    return grant ? booleanScope(!grant.read_only) : capability([name]);
  };
  return {
    permissions: scope("Gate /api/v4/account/main_keys", {
      read: rules.some(rule => ["spot", "futures", "unified"].includes(rule.name)) ? "allowed" : "unknown",
      trade: capability(tradeScopes), transfer: capability(transferScopes), withdraw: capability(withdrawScopes),
    }),
    user: owner, confirmed: true,
    trade: {spot: market("spot"), perpetual: market("futures")},
    liveScope: {coverage: "SPOT_PAIR_ALLOWLIST",
      restricted: Array.isArray(raw) && rules.every(rule => ["spot", "account", "unified"].includes(rule.name)
        && (rule.name === "spot" || rule.read_only)),
      ip_bound: Array.isArray(entry.ip_whitelist) && entry.ip_whitelist.length > 0 && entry.ip_whitelist.length <= 20
        && entry.ip_whitelist.every(publicV4),
      pairs: Array.isArray(entry.currency_pairs) && entry.currency_pairs.length <= 30
        && entry.currency_pairs.every(pair => typeof pair === "string" && /^[A-Z0-9]{1,30}_[A-Z0-9]{1,30}$/.test(pair))
        ? entry.currency_pairs : null},
    ambiguous,
  };
}

function gateSpot(data, source, countable) {
  return wallet("spot", source, rows(data).map(row => asset(row.currency, {
    total: add(row.available, row.locked), available: row.available, locked: row.locked, debt: "0",
  })), countable ? {} : {count: "EXCLUDED", state: "partial"});
}

function gateClassic(data, kind, source, currency, countable) {
  const row = record(data);
  if (row.currency !== currency) fail();
  const net = add(row.total, row.unrealised_pnl);
  return wallet(kind, source, [asset(currency, {
    total: row.total, equity: net, available: row.available, locked: row.order_margin,
    margin: row.position_margin, unrealized_pnl: row.unrealised_pnl,
  })], countable ? {} : {count: "EXCLUDED", state: "partial"});
}

function gateUnified(data, source, expectedUid) {
  const account = record(data);
  if (account.mode === "classic") fail("UNSUPPORTED");
  if (expectedUid && exact(account.user_id, uidPattern) !== expectedUid) fail();
  return wallet("unified", source, Object.entries(record(account.balances)).map(([coin, row]) => asset(coin, {
    total: add(row.available, row.freeze), available: row.available,
    locked: row.freeze ?? row.total_freeze, equity: row.equity, debt: row.total_liab, margin: row.im,
    unrealized_pnl: row.unrealised_pnl,
  })), {
    count: "EQUITY", equity: equity(account.unified_account_total_equity, "USD"),
    available: ["multi_currency","portfolio"].includes(account.mode) ? equity(account.total_available_margin, "USD") : null,
    maintenance: ["multi_currency","portfolio"].includes(account.mode) ? equity(account.total_maintenance_margin,"USD") : null,
    loan: ["multi_currency","portfolio"].includes(account.mode) ? {scope:"cross",source,status:"observed",debt:equity(account.unified_account_total_liab,"USD")} : null,
    state: account.mode === "portfolio" ? "partial" : "ok",
  });
}

async function gatePositions(exchange, settle, currency, kind, source, output, coverage, checks) {
  for (const offset of [0, 100, 200]) {
    const page = await coverage.optional("POSITIONS", async () => {
      const list = rows(await exchange.privateFuturesGetSettlePositions({settle, holding: true, limit: 100, offset}));
      if (list.length > 100) fail();
      return list.map(row => position(row.contract, row.size, row.mode, "contracts", {
        notional: row.value, notional_currency: currency, currency,
        mark_price: row.mark_price, liquidation_price: row.liq_price, maintenance_margin: row.maintenance_margin,
        margin: row.initial_margin ?? row.margin, unrealized_pnl: row.unrealised_pnl, source,
      }));
    }, null, checks?.positions, kind);
    if (page === null) {
      if (offset > 0 && checks) checks.positions[kind] = "PARTIAL";
      return;
    }
    output.positions.push(...page.filter(Boolean));
    if (page.length < 100) return;
  }
  output.warnings.push("POSITIONS_PAGINATION_LIMIT");
  if (checks) checks.positions[kind] = "PARTIAL";
}

async function gate(exchange, {materials, operation, profile, checks}) {
  const output = result(scope(), identity());
  const coverage = collect(output, checks);
  const readUser = async () => exact(record(await exchange.privateAccountGetDetail()).user_id, uidPattern);
  const user = checks ? await coverage.optional("ACCOUNT_IDENTITY", readUser, null) : await scopeRead(readUser);
  const readKeys = () => exchange.privateAccountGetMainKeys();
  let keyInfo = user ? await (checks ? coverage.optional("KEY_METADATA", readKeys, null) : scopeRead(readKeys)) : null;
  if (!checks) {
    const access = gatePermissions(keyInfo, user, materials.apiKey);
    output.permissions = access.permissions;
    output.identity = identity(user, null, access.confirmed ? "main" : "unknown");
    eligible(output, operation, access.ambiguous);
  } else {
    output.identity = identity(user);
  }
  const mode = await coverage.optional("ACCOUNT_MODE", async () => {
    const value = record(await exchange.privateUnifiedGetUnifiedMode()).mode;
    if (!["classic", "single_currency", "multi_currency", "portfolio"].includes(value)) fail();
    return value;
  }, null);
  if (mode !== null) output.account_profile = mode === "classic" ? "standard" : "unified";
  if (checks && user === null) keyInfo = await coverage.optional("KEY_METADATA", readKeys, null);
  const accountProfile = output.account_profile ?? profile;
  if (accountProfile === "unified") {
    const source = "Gate /api/v4/unified/accounts";
    await coverage.wallet("unified", source, async () => {
      const data = record(await exchange.privateUnifiedGetAccounts());
      if (checks && user && exact(data.user_id, uidPattern) && exact(data.user_id, uidPattern) !== user) {
        checks.identity_conflict = true;
      }
      const parsed = gateUnified(data, source, user);
      if (!user) output.identity = identity(exact(data.user_id, uidPattern));
      return parsed;
    });
  } else {
    const source = "Gate /api/v4/spot/accounts";
    await coverage.wallet("spot", source, async () => gateSpot(await exchange.privateSpotGetAccounts(), source, mode === "classic"));
  }
  output.wallets.push(uncounted("funding", "Gate"));
  for (const [settle, currency] of settlements) {
    const kind = settle === "usdt" ? "perpetual" : settle === "btc" ? "perpetual_coin" : "perpetual_usd1";
    if (accountProfile === "standard") {
      const accountSource = "Gate /api/v4/futures/" + settle + "/accounts";
      await coverage.wallet(kind, accountSource, async () =>
        gateClassic(await exchange.privateFuturesGetSettleAccounts({settle}), kind, accountSource, currency, mode === "classic"));
    }
    const source = "Gate /api/v4/futures/" + settle + "/positions";
    await gatePositions(exchange, settle, currency, kind, source, output, coverage, checks);
  }
  if (checks) {
    const access = gatePermissions(keyInfo, output.identity.uid, materials.apiKey);
    output.permissions = access.permissions;
    if (access.confirmed) output.identity = identity(access.user, null, "main");
    if (access.trade) {
      checks.trade = access.trade;
      checks.live_scope = access.liveScope;
    }
    eligible(output, operation, access.ambiguous);
  }
  return coverage.finish(output.identity.uid !== null || mode !== null);
}

async function hyperliquid(exchange, {materials, checks}) {
  const user = materials.walletAddress;
  const info = type => exchange.publicPostInfo({type, user});
  const role = record(await info("userRole"));
  if (role.role === "agent") fail("ADDRESS_IS_AGENT");
  if (role.role === "missing") fail("ADDRESS_NOT_FOUND");
  if (!["user", "subAccount", "vault"].includes(role.role)) fail("UNSUPPORTED");
  const parent = role.role === "subAccount" ? text(role.data?.master, addressPattern)?.toLowerCase() ?? null : null;
  const output = result(scope(null, {read: "allowed"}),
    identity(user, parent, role.role === "subAccount" ? "sub" : role.role === "user" ? "main" : "unknown"));
  if (checks) {
    checks.address_verified = true;
    checks.permissions = "NOT_APPLICABLE";
  }
  const coverage = collect(output, checks);
  const accountMode = await coverage.optional("ACCOUNT_MODE", () => info("userAbstraction"), null);
  const standard = ["default", "disabled"].includes(accountMode);
  const isUnified = ["unifiedAccount", "portfolioMargin"].includes(accountMode);
  const spotSource = "Hyperliquid /info spotClearinghouseState";
  await coverage.wallet(isUnified ? "unified" : "spot", spotSource, async () => {
    const data = record(await info("spotClearinghouseState"));
    return wallet(isUnified ? "unified" : "spot", spotSource, rows(data.balances).map(row => asset(row.coin, {
      total: row.total, locked: row.hold, available: subtract(row.total, row.hold),
      debt: standard || accountMode === "unifiedAccount" ? "0" : null,
    })), {state: standard ? "ok" : "partial", count: standard || isUnified ? "BALANCES" : "EXCLUDED"});
  });
  const perpSource = "Hyperliquid /info clearinghouseState";
  let data;
  await coverage.wallet("perpetual", perpSource, async () => {
    data = record(await info("clearinghouseState"));
    const summary = record(data.marginSummary);
    const net = equity(summary.accountValue, "USDC");
    const at = Number.isSafeInteger(data.time) && data.time > 1000000000000 ? data.time : undefined;
    return wallet("perpetual", perpSource, [asset("USDC", {
      equity: summary.accountValue, margin: summary.totalMarginUsed, available: data.withdrawable,
    })], {count: standard ? "EQUITY" : "EXCLUDED", equity: net, sourceAt: at,
      maintenance: equity(data.crossMaintenanceMarginUsed,"USDC"),
      state: standard || isUnified ? "ok" : "partial"});
  });
  if (data) {
    await coverage.positions("perpetual", () => rows(data.assetPositions).map(row => {
      const raw = record(row.position);
      return position(raw.coin, raw.szi, null, "base", {
        liquidation_price: raw.liquidationPx,
        notional: raw.positionValue, notional_currency: "USDC", margin: raw.marginUsed,
        unrealized_pnl: raw.unrealizedPnl, currency: "USDC", source: perpSource,
      });
    }));
  } else if (checks) checks.positions.perpetual = checks.balances.perpetual;
  output.wallets.push(uncounted("perpetual_hip3", "Hyperliquid HIP-3"));
  output.wallets.push(uncounted("funding", "Hyperliquid"));
  return coverage.finish(true);
}

async function aster(exchange, {materials, operation, checks}) {
  const source = "Aster /fapi/v3/agent";
  const list = await scopeRead(async () => rows(await exchange.fapiPrivateGetV3Agent()), checks);
  let permissions = scope();
  let who = identity();
  if (list !== null) {
    const matches = list.filter(row => text(row.agentAddress, addressPattern)?.toLowerCase() === materials.signer);
    const row = matches.length === 1 ? matches[0] : null;
    const expires = Number.isSafeInteger(row?.expired) && row.expired > 0 ? row.expired : null;
    if (checks && expires !== null) checks.signer_expires_at = expires;
    if (expires !== null && expires <= Date.now()) fail("SIGNER_EXPIRED");
    if (expires !== null) {
      const hasGrants = [row.canRead, row.canSpotTrade, row.canPerpTrade, row.canWithdraw].some(value => typeof value === "boolean");
      permissions = scope(hasGrants ? source : null, {
        read: booleanScope(row.canRead), trade: anyScope([row.canSpotTrade, row.canPerpTrade]),
        withdraw: booleanScope(row.canWithdraw),
      });
      if (checks) {
        checks.trade = {spot: booleanScope(row.canSpotTrade), perpetual: booleanScope(row.canPerpTrade)};
      }
      who = identity(materials.walletAddress);
    } else {
      const reason = matches.length === 0 ? "SIGNER_NOT_LISTED" : "AUTH_SCOPE_UNCONFIRMED";
      if (!checks) fail(reason);
      checks.permissions = reason;
    }
  }
  const output = result(permissions, who);
  eligible(output, operation);
  const coverage = collect(output, checks);
  const spotSource = "Aster /api/v3/account";
  await coverage.wallet("spot", spotSource, async () =>
    cashWallet("spot", spotSource, record(await exchange.sapiPrivateGetV3Account()).balances));
  const perpSource = "Aster /fapi/v3/account";
  const perp = await coverage.wallet("perpetual", perpSource, async () =>
    futuresWallet("perpetual", perpSource, await exchange.fapiPrivateGetV3Account()));
  if (checks || perp.state !== "error") {
    const positionsSource = "Aster /fapi/v3/positionRisk";
    await coverage.positions("perpetual", async () => futuresPositions(await exchange.fapiPrivateGetV3PositionRisk(), positionsSource));
  }
  output.wallets.push(uncounted("funding", "Aster"));
  if (coverage.hasWallet()) output.identity = identity(materials.walletAddress);
  return coverage.finish(who.uid !== null);
}

const readers = {binance, bitget, gate, bybit: readBybit, okx: readOkx, hyperliquid, aster};
const helpers = {asset, amount, collect, eligible, equity, exact, fail, identity, positiveAmount, position,
  record, result, rows, scope, scopeRead, subtract, wallet};

function inputFor(input) {
  const {venue, profile, materials, operation} = record(input);
  if (Object.keys(input).length !== 4 || !Object.hasOwn(profiles, venue)
      || !Object.hasOwn(profiles[venue], profile) || !["verify", "fetch"].includes(operation)) fail("UNSUPPORTED");
  const expected = profiles[venue][profile];
  record(materials);
  if (Object.keys(materials).length !== expected.length) fail("AUTH_INVALID");
  for (const name of expected) {
    if (!Object.hasOwn(materials, name) || !text(materials[name], /^[\x21-\x7e]{1,512}$/)) fail("AUTH_INVALID");
  }
  if (materials.walletAddress && !text(materials.walletAddress, addressPattern)) fail("AUTH_INVALID");
  if (materials.privateKey && !text(materials.privateKey, /^(0x)?[0-9a-fA-F]{64}$/)) fail("AUTH_INVALID");
  return {venue, profile, operation, materials: {
    ...materials,
    ...(materials.walletAddress ? {walletAddress: materials.walletAddress.toLowerCase()} : {}),
  }};
}

function makeExchange(venue, materials, transport, gateChecks, signal) {
  const Client = ccxt[venue];
  const exchange = new Client({
    apiKey: materials.apiKey, secret: materials.secret, password: materials.passphrase,
    walletAddress: materials.walletAddress, privateKey: materials.privateKey,
    enableRateLimit: true, verbose: false, fetchHistoryCacheSize: 0,
    options: {maxRetriesOnFailure: 0, recvWindow: 5000, adjustForTimeDifference: false},
  });
  if (venue === "bitget") exchange.options.broker = undefined;
  // The pinned Gate client declares the public loan method but omits its documented production base URL.
  if (venue === "gate") exchange.urls.api.public.loan = "https://api.gateio.ws/api/v4";
  if (venue === "okx") exchange.hostname = "openapi.okx.com";
  if (venue === "bybit") {
    const sign = exchange.sign.bind(exchange);
    exchange.sign = (path, api, method, params = {}, headers, body) => {
      // Bybit signs the exact query bytes. CCXT's raw query needs the cursor encoded once.
      const parameters = params.cursor === undefined ? params : {
        ...params, cursor: new URLSearchParams({cursor: params.cursor}).toString().slice("cursor=".length),
      };
      const signed = sign(path, api, method, parameters, headers, body);
      if (method === "GET" && signed.url.endsWith("?")) signed.url = signed.url.slice(0, -1);
      return signed;
    };
  }
  if (venue === "aster") {
    // Reuse the Workbench override of CCXT's inferred user and its EIP-712 signer.
    let signer;
    try {
      signer = exchange.ethGetAddressFromPrivateKey(materials.privateKey).toLowerCase();
    } catch {
      fail("AUTH_INVALID");
    }
    if (!text(signer, addressPattern) || signer === materials.walletAddress) fail("AUTH_INVALID");
    materials.signer = signer;
    let lastNonce = 0;
    const sign = exchange.sign.bind(exchange);
    exchange.sign = (path, api, method, parameters, headers, body) => {
      lastNonce = Math.max(lastNonce + 1, Math.floor((performance.timeOrigin + performance.now()) * 1000));
      return sign(path, api, method, {...parameters, user: materials.walletAddress, signer, nonce: String(lastNonce)}, headers, body);
    };
  }
  exchange.fetch = guardedAccountFetch(venue, materials, transport, gateChecks, signal);
  return exchange;
}

export async function readAccount(request, transport) {
  let gateChecks, checks;
  try {
    const input = inputFor(request);
    if (input.operation === "verify") {
      checks = {balances: {}, positions: {}, trade: {}};
      if (input.venue === "gate") gateChecks = {};
    }
    // Leave the subprocess time to return confirmed scopes when one of the later reads stalls.
    const deadline = AbortSignal.timeout(36_000);
    const exchange = makeExchange(input.venue, input.materials, transport, gateChecks, deadline);
    let result;
    try {
      result = await readers[input.venue](exchange, {...input, checks, helpers});
    } catch (error) {
      if (checks && ["PERMISSION_DENIED","AUTH_SCOPE_UNCONFIRMED","UNAVAILABLE","INVALID_RESPONSE","ACCESS_BLOCKED"].includes(codeOf(error))) {
        await readHistory(exchange,input,checks);
      }
      throw error;
    }
    if (checks) await readHistory(exchange,input,checks);
    if (!checks) {
      result.loans = [...(result.walletLoans ?? []), ...await readLoans(exchange,input,helpers)];
      delete result.walletLoans;
      for (const wallet of result.wallets) {
        if (wallet.loan) { result.loans.push(wallet.loan); delete wallet.loan; }
      }
    }
    if (gateChecks) result.gate_checks = gateChecks;
    if (checks) {
      if (gateChecks?.key_permissions) checks.permissions = gateChecks.key_permissions.outcome;
      if (checks.permissions === "OK" && !result.permissions.source) checks.permissions = "UNCONFIRMED";
      result.verification_checks = checks;
    }
    // Preserve only the normalized schema even if a venue echoes the supplied authentication material.
    const rendered = JSON.stringify(result);
    for (const value of [input.materials.apiKey, input.materials.secret, input.materials.passphrase, input.materials.privateKey]) {
      if (value && (value.length < 6 ? rendered.includes(JSON.stringify(value))
        : rendered.includes(JSON.stringify(value).slice(1, -1)))) fail();
    }
    return {ok: true, result};
  } catch (error) {
    if (gateChecks?.key_permissions) checks.permissions = gateChecks.key_permissions.outcome;
    const reason = codeOf(error);
    if (checks && ["SIGNER_EXPIRED", "IDENTITY_MISMATCH"].includes(reason)) {
      checks.permissions = reason;
      checks.trade = {};
      if (reason === "IDENTITY_MISMATCH") checks.identity_conflict = true;
    }
    return {ok: false, error: reason, ...(gateChecks && {gate_checks: gateChecks}),
      ...(checks && {verification_checks: checks})};
  }
}

async function stdinRequest() {
  const chunks = [];
  let bytes = 0;
  for await (const chunk of process.stdin) {
    bytes += chunk.length;
    if (bytes > 8192) fail();
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks, bytes).toString("utf8"));
  } catch {
    fail();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  let answer;
  try {
    answer = await readAccount(await stdinRequest());
  } catch (error) {
    answer = {ok: false, error: codeOf(error)};
  }
  process.stdout.write(JSON.stringify(answer) + "\n");
}
