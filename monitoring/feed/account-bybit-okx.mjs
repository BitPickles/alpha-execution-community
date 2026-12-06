import ccxt from "ccxt";

const {Precise} = ccxt;
const uidPattern = /^[1-9]\d{0,39}$/;
const bybitPerpetual = /^([A-Z0-9.]{1,48})USDT(?:-\d{1,2}[A-Z]{3}\d{2})?$/;
const okxPerpetual = /^([A-Z0-9.]{1,48})-USDT-SWAP$/;
const nativeInstrument = /^[A-Z0-9._-]{1,80}$/;
const bybitCursor = /^[A-Za-z0-9_.:+=,|/~\-]{1,512}$/;
const maxBybitPositionPages = 10;
const bybitPermissionSource = "Bybit /v5/user/query-api";
const okxPermissionSource = "OKX /api/v5/account/config";
const bybitPositionSource = "Bybit /v5/position/list";
const okxPositionSource = "OKX /api/v5/account/positions";

function bybitData(response, {record, fail}) {
  const raw = record(response);
  if (![0, "0"].includes(raw.retCode)) fail();
  return record(raw.result);
}

function okxData(response, {record, rows, fail}) {
  const raw = record(response);
  if (raw.code !== "0") fail();
  return rows(raw.data);
}

function accountRow(data, {fail}) {
  if (data.length !== 1) fail();
  return data[0];
}

// A missing or unfamiliar member of a permission group cannot prove a restriction.
function flagScope(flags, grants, known) {
  if (!Array.isArray(flags)) return "unknown";
  if (flags.some(flag => grants.includes(flag))) return "allowed";
  return flags.every(flag => known.includes(flag)) ? "denied" : "unknown";
}

function bybitMetadata(info, {operation, materials, checks, helpers}) {
  const {exact, identity, scope, result, fail} = helpers;
  if (!info) return result(scope(), identity());
  if (info.apiKey && info.apiKey !== materials.apiKey) fail("IDENTITY_MISMATCH");
  if (checks && Array.isArray(info.ips)) checks.ip_bound = info.ips.length > 0 && !info.ips.includes("*");
  if (typeof info.expiredAt === "string" && /^\d{4}-\d\d-\d\dT.*Z$/.test(info.expiredAt)) {
    const expiry = Date.parse(info.expiredAt);
    if (Number.isSafeInteger(expiry)) {
      if (checks) checks.key_expires_at = expiry;
      if (expiry <= Date.now()) fail("KEY_EXPIRED");
    }
  }
  if (exact(info.uta, /^0$/)) {
    if (checks) checks.permissions = "UNSUPPORTED";
    fail("UNSUPPORTED");
  }
  const uid64 = exact(info.userIDInt64, uidPattern);
  const userID = exact(info.userID, uidPattern);
  if (uid64 && userID && uid64 !== userID) fail("IDENTITY_MISMATCH");
  const uid = userID ?? uid64;
  if (!uid && operation === "fetch") fail("IDENTITY_UNVERIFIED");
  const parent = exact(info.parentUid, uidPattern);
  if ((uid && parent === uid) || (info.isMaster === true && parent !== null)
      || (info.isMaster === false && exact(info.parentUid, /^0$/))) fail("IDENTITY_MISMATCH");
  const kind = parent || info.isMaster === false ? "sub"
    : info.isMaster === true || exact(info.parentUid, /^0$/) ? "main" : "unknown";
  const who = uid ? identity(uid, parent, kind) : identity();
  const mode = exact(info.readOnly, /^[01]$/);
  if (mode === null) return result(scope(), who);
  if (mode === "1") {
    if (checks) checks.trade = {spot: "denied", perpetual: "denied"};
    return result(scope(bybitPermissionSource, {
      trade: "denied", transfer: "denied", withdraw: "denied",
    }), who);
  }
  const flags = info.permissions ?? {};
  const transfers = ["AccountTransfer"];
  if (kind !== "sub") transfers.push("SubMemberTransfer");
  if (kind !== "main") transfers.push("SubMemberTransferList");
  const wallet = kind === "sub" ? transfers : [...transfers, "Withdraw"];
  const spot = flagScope(flags.Spot, ["SpotTrade"], ["SpotTrade"]);
  const orders = flagScope(flags.ContractTrade, ["Order"], ["Order", "Position"]);
  const derivatives = flagScope(flags.Derivatives, ["DerivativesTrade"], ["DerivativesTrade"]);
  const options = flagScope(flags.Options, ["OptionsTrade"], ["OptionsTrade"]);
  const perpetual = orders === "allowed" || derivatives === "denied" ? orders : "unknown";
  if (checks) checks.trade = {spot, perpetual};
  const trade = [spot, orders, derivatives, options].includes("allowed") ? "allowed" : "unknown";
  return result(scope(bybitPermissionSource, {
    // Bybit explicitly accepts a subaccount's SubMemberTransferList for transfers back to its parent.
    trade, transfer: flagScope(flags.Wallet, transfers, wallet),
    withdraw: flagScope(flags.Wallet, kind === "sub" ? [] : ["Withdraw"], wallet),
  }), who);
}

function okxMetadata(config, {operation, checks, helpers}) {
  const {identity, scope, result, exact, fail} = helpers;
  if (!config) return result(scope(), identity());
  const flags = typeof config.perm === "string" ? config.perm.split(",").map(flag => flag.trim()) : [];
  const uid = exact(config.uid, uidPattern);
  const parent = exact(config.mainUid, uidPattern);
  if ((!uid || !parent) && operation === "fetch") fail("IDENTITY_UNVERIFIED");
  const who = !uid ? identity() : parent === uid ? identity(uid, null, "main") : identity(uid, parent, parent ? "sub" : "unknown");
  const known = ["read_only", "trade", "withdraw"];
  if (!flags.some(flag => known.includes(flag))) return result(scope(), who);
  const trade = flagScope(flags, ["trade"], known);
  const level = exact(config.acctLv, /^[1-4]$/);
  if (checks) checks.trade = {spot: trade, perpetual: level === "1" || trade === "denied" ? "denied" : level ? trade : "unknown"};
  return result(scope(okxPermissionSource, {
    read: flagScope(flags, ["read_only"], known), trade, transfer: trade,
    withdraw: flagScope(flags, ["withdraw"], known),
  }), who);
}

function tradingWallet(source, assets, totalEquity, {wallet, equity}, available, maintenance) {
  const summary = equity(totalEquity, "USD");
  const hasDetails = assets.every(row => row.equity !== null);
  return wallet("unified", source, assets, {
    count: summary !== null || !hasDetails ? "EQUITY" : "BALANCES", equity: summary,
    available: equity(available, "USD"), maintenance: equity(maintenance, "USD"),
    state: !hasDetails || assets.some(row => row.total === null) ? "partial" : "ok",
  });
}

function bybitPositionPage(raw, {category,settleCoin}, {rows, fail, positiveAmount, exact, position}) {
  if (raw.category !== category) fail();
  const list = rows(raw.list);
  if (list.length > 200) fail();
  const positions = [];
  for (const row of list) {
    if (typeof row.symbol !== "string" || !nativeInstrument.test(row.symbol)) fail();
    const base = category === "linear" ? (settleCoin === "USDT" ? row.symbol.match(bybitPerpetual)?.[1] : row.symbol.match(/^([A-Z0-9.]+)(?:PERP|USDC)$/)?.[1])
      : category === "option" ? row.symbol.split("-")[0] : "contracts";
    if (category === "linear" && settleCoin === "USDT" && !base) continue;
    if (category === "linear" && settleCoin === "USDC" && row.symbol.endsWith("USDT")) continue;
    const qty = positiveAmount(row.size);
    if (qty === null) fail();
    if (Precise.stringEq(qty, "0")) continue;
    const index = exact(row.positionIdx, /^[012]$/);
    if (index === null || !["Buy", "Sell"].includes(row.side)
        || (index === "1" && row.side !== "Buy") || (index === "2" && row.side !== "Sell")) fail();
    const positionRow = position(row.symbol, qty, row.side === "Buy" ? "long" : "short", base ?? "base", {
      mark_price: row.markPrice, liquidation_price: row.liqPrice, maintenance_margin: row.positionMM,
      notional: row.positionValue, notional_currency: settleCoin ?? null, margin: row.positionIM,
      unrealized_pnl: row.unrealisedPnl, currency: settleCoin ?? null, source: bybitPositionSource,
    });
    positions.push([row.symbol + ":" + index, positionRow]);
  }
  return positions;
}

export function decodeBybitCursor(value) {
  if (typeof value !== "string" || value.length > 1536) return null;
  try {
    const cursor = decodeURIComponent(value);
    return bybitCursor.test(cursor) ? cursor : null;
  } catch {
    return null;
  }
}

async function bybitPositions(exchange, output, coverage, helpers, checks, kind, market) {
  const cursors = new Set();
  const seen = new Set();
  let cursor;
  for (let page = 0; page < maxBybitPositionPages; page += 1) {
    const payload = await coverage.optional("POSITIONS", async () => {
      const request = {...market, limit: 200};
      if (cursor !== undefined) request.cursor = cursor;
      const raw = bybitData(await exchange.privateGetV5PositionList(request), helpers);
      return {positions: bybitPositionPage(raw, market, helpers), next: raw.nextPageCursor};
    }, null, checks?.positions, kind);
    if (payload === null) {
      if (checks && page > 0) checks.positions[kind] = "PARTIAL";
      return;
    }
    for (const [key, row] of payload.positions) {
      if (seen.has(key)) output.warnings.push("POSITIONS_CHANGED_DURING_READ");
      else output.positions.push(row);
      seen.add(key);
    }
    if (payload.next === "") {
      if (checks && output.warnings.includes("POSITIONS_CHANGED_DURING_READ")) checks.positions[kind] = "PARTIAL";
      return;
    }
    cursor = decodeBybitCursor(payload.next);
    if (cursor === null || cursors.has(cursor)) break;
    cursors.add(cursor);
  }
  output.warnings.push("POSITIONS_PAGINATION_LIMIT");
  if (checks) checks.positions[kind] = "PARTIAL";
}

export async function readBybit(exchange, input) {
  const {operation, helpers, checks} = input;
  const {asset, collect, eligible, exact, fail, identity, rows, scopeRead, subtract, wallet} = helpers;
  const readInfo = async () => bybitData(await exchange.privateGetV5UserQueryApi(), helpers);
  const info = await scopeRead(readInfo, checks);
  const output = bybitMetadata(info, input);
  eligible(output, operation, exact(info?.readOnly, /^0$/) === "0");
  const coverage = collect(output, checks);
  const source = "Bybit /v5/account/wallet-balance";
  await coverage.wallet("unified", source, async () => {
    const data = bybitData(await exchange.privateGetV5AccountWalletBalance({accountType: "UNIFIED"}), helpers);
    const account = accountRow(rows(data.list), helpers);
    if (account.accountType !== "UNIFIED") fail();
    const assets = rows(account.coin).map(row => asset(row.coin, {
      // UTA does not expose a current per-coin available cash balance on this endpoint.
      total: row.walletBalance, locked: row.locked, debt: row.borrowAmount, interest: row.accruedInterest,
      unrealized_pnl: row.unrealisedPnl, equity: row.equity,
    }));
    if (!checks) {
      // UTA borrowAmount already includes accrued spot interest. accountLTV is deprecated.
      output.walletLoans = assets.filter(row => row.debt !== null && Precise.stringGt(row.debt, "0")).map(row =>
        ({scope:"cross",source,status:"observed",instrument:row.asset,debt:{amount:row.debt,currency:row.asset}}));
      if (!output.walletLoans.length && assets.length && assets.every(row => row.debt !== null && Precise.stringEq(row.debt,"0"))) {
        output.walletLoans.push({scope:"cross",source,status:"none"});
      }
    }
    return tradingWallet(source, assets, account.totalEquity, helpers, account.totalAvailableBalance, account.totalMaintenanceMargin);
  });
  const fundingSource = "Bybit /v5/asset/transfer/query-account-coins-balance";
  await coverage.wallet("funding", fundingSource, async () => {
    const data = bybitData(await exchange.privateGetV5AssetTransferQueryAccountCoinsBalance({accountType: "FUND"}), helpers);
    if (data.accountType !== "FUND") fail();
    const member = exact(data.memberId, uidPattern);
    if (!member) fail("IDENTITY_UNVERIFIED");
    if (output.identity.uid && member !== output.identity.uid) fail("IDENTITY_MISMATCH");
    if (!output.identity.uid) output.identity = identity(member);
    return wallet("funding", fundingSource, rows(data.balance).map(row => asset(row.coin, {
      total: row.walletBalance, available: row.transferBalance, debt: "0",
      locked: subtract(row.walletBalance, row.transferBalance),
    })));
  });
  for (const [kind, market] of [["perpetual",{category:"linear",settleCoin:"USDT"}],
    ["perpetual_usdc",{category:"linear",settleCoin:"USDC"}],["perpetual_coin",{category:"inverse"}],["option",{category:"option"}]]) {
    await bybitPositions(exchange,output,coverage,helpers,checks,kind,market);
  }
  return coverage.finish(Boolean(output.identity.uid || output.permissions.source));
}

async function okxContractSpecs(exchange, helpers) {
  const {positiveAmount} = helpers;
  try {
    const data = okxData(await exchange.publicGetPublicInstruments({instType: "SWAP"}), helpers);
    const specs = new Map();
    for (const row of data) {
      const base = typeof row.instId === "string" ? row.instId.match(okxPerpetual)?.[1] : null;
      if (!base) continue;
      const size = positiveAmount(row.ctVal);
      const multiplier = positiveAmount(row.ctMult);
      const knownSize = row.instType === "SWAP" && row.ctType === "linear" && row.ctValCcy === base
        && row.settleCcy === "USDT" && size !== null && Precise.stringGt(size, "0")
        && multiplier !== null && Precise.stringEq(multiplier, "1");
      specs.set(row.instId, !specs.has(row.instId) && knownSize ? {base, size} : null);
    }
    return specs;
  } catch {
    return new Map();
  }
}

async function okxPositions(exchange, output, helpers, verifying) {
  const {amount, fail, position} = helpers;
  const raw = okxData(await exchange.privateGetAccountPositions(), helpers);
  const current = [];
  for (const row of raw) {
    if (!["SWAP","FUTURES","OPTION","MARGIN"].includes(row.instType) || typeof row.instId !== "string" || !nativeInstrument.test(row.instId)) fail();
    const qty = amount(row.pos);
    if (qty === null) fail();
    if (Precise.stringEq(qty, "0")) continue;
    if (!["net", "long", "short"].includes(row.posSide) || (row.posSide !== "net" && qty.startsWith("-"))) fail();
    current.push({row, qty});
  }
  if (verifying || !current.length) return [];
  const specs = await okxContractSpecs(exchange, helpers);
  return current.map(({row, qty}) => {
    const spec = specs.get(row.instId);
    const normalized = spec ? amount(Precise.stringMul(qty, spec.size)) : null;
    if (normalized === null && okxPerpetual.test(row.instId)) output.warnings.push("OKX_CONTRACT_SIZE_UNVERIFIED");
    return position(row.instId, normalized ?? qty, row.posSide, normalized === null ? row.instType === "MARGIN" ? row.posCcy ?? null : "contracts" : spec.base, {
      mark_price: row.markPx, liquidation_price: row.liqPx, maintenance_margin: row.mmr,
      notional: row.notionalUsd, notional_currency: "USD", currency: row.ccy || (okxPerpetual.test(row.instId) ? "USDT" : null),
      margin: row.mgnMode === "isolated" ? row.margin : null,
      unrealized_pnl: row.upl,
      source: normalized === null ? okxPositionSource : okxPositionSource + " + /api/v5/public/instruments",
    });
  });
}

export async function readOkx(exchange, input) {
  const {operation, helpers, checks} = input;
  const {asset, collect, eligible, fail, rows, scopeRead, wallet} = helpers;
  const readConfig = async () => accountRow(okxData(await exchange.privateGetAccountConfig(), helpers), helpers);
  const config = await scopeRead(readConfig, checks);
  const output = okxMetadata(config, input);
  eligible(output, operation);
  const coverage = collect(output, checks);
  const source = "OKX /api/v5/account/balance";
  await coverage.wallet("unified", source, async () => {
    const account = accountRow(okxData(await exchange.privateGetAccountBalance(), helpers), helpers);
    const assets = rows(account.details).map(row => asset(row.ccy, {
      total: row.cashBal, available: row.availBal, locked: row.frozenBal, debt: row.liab, interest: row.interest,
      unrealized_pnl: row.upl, equity: row.eq, margin: row.imr,
    }));
    if (!checks) {
      // liab is currency-wide. Only assign its undeducted interest to cross when no isolated debt shares this currency.
      output.walletLoans = rows(account.details).filter(row => helpers.positiveAmount(row.crossLiab) !== null
        && helpers.positiveAmount(row.isoLiab) !== null && Precise.stringEq(row.isoLiab,"0")
        && helpers.positiveAmount(row.interest) !== null && (Precise.stringGt(row.crossLiab,"0") || Precise.stringGt(row.interest,"0")))
        .map(row => ({scope:"cross",source,status:"observed",instrument:row.ccy,
          debt:{amount:Precise.stringAdd(row.crossLiab,row.interest),currency:row.ccy}}));
      if (!output.walletLoans.length && assets.length && assets.every(row => row.debt !== null && row.interest !== null
        && Precise.stringEq(row.debt,"0") && Precise.stringEq(row.interest,"0"))) {
        output.walletLoans.push({scope:"cross",source,status:"none"});
      }
    }
    return tradingWallet(source, assets, account.totalEq, helpers, account.availEq, account.mmr);
  });
  const fundingSource = "OKX /api/v5/asset/balances";
  await coverage.wallet("funding", fundingSource, async () => {
    const data = okxData(await exchange.privateGetAssetBalances(), helpers);
    return wallet("funding", fundingSource, data.map(row => asset(row.ccy, {
      total: row.bal, available: row.availBal, locked: row.frozenBal, debt: "0",
    })));
  });
  if (String(config?.acctLv) !== "1") {
    await coverage.positions("perpetual", () => okxPositions(exchange, output, helpers, operation === "verify"));
  } else if (checks) checks.positions.perpetual = "NOT_APPLICABLE";
  return coverage.finish(Boolean(output.identity.uid || output.permissions.source));
}
