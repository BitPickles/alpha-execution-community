// Evidence about reading orders/fills is independent of permission to submit them.
import ccxt from "ccxt";
import {AccountReadError} from "./account-transport.mjs";

const {Precise} = ccxt;
const one = {limit: 1};
const symbol = {symbol: "BTCUSDT"};

function historyRequests({venue, profile, materials}) {
  const entries = [];
  const pair = (market, orders, fills, params, fillParams = params) =>
    entries.push([market, "orders", orders, params], [market, "fills", fills, fillParams]);
  switch (venue) {
    case "binance":
      pair("spot", "privateGetOpenOrders", "privateGetMyTrades", symbol, {...symbol, ...one});
      pair("perpetual", "fapiPrivateGetOpenOrders", "fapiPrivateGetUserTrades", symbol, {...symbol, ...one});
      break;
    case "aster":
      pair("spot", "sapiPrivateGetV3OpenOrders", "sapiPrivateGetV3UserTrades", symbol, {...symbol, ...one});
      pair("perpetual", "fapiPrivateGetV3OpenOrders", "fapiPrivateGetV3UserTrades", symbol, {...symbol, ...one});
      break;
    case "bitget":
      if (profile === "unified") {
        for (const [market, category] of [["spot","SPOT"],["perpetual","USDT-FUTURES"]]) {
          pair(market, "privateUtaGetV3TradeUnfilledOrders", "privateUtaGetV3TradeFills", {category, ...one});
        }
      } else {
        pair("spot", "privateSpotGetV2SpotTradeUnfilledOrders", "privateSpotGetV2SpotTradeFills", {...symbol, ...one});
        pair("perpetual", "privateMixGetV2MixOrderOrdersPending", "privateMixGetV2MixOrderFills", {productType:"USDT-FUTURES", ...one});
      }
      break;
    case "gate":
      pair("spot", "privateSpotGetOpenOrders", "privateSpotGetMyTrades", one, {currency_pair:"BTC_USDT", ...one});
      pair("perpetual", "privateFuturesGetSettleOrders", "privateFuturesGetSettleMyTrades", {settle:"usdt", status:"open", ...one}, {settle:"usdt", ...one});
      break;
    case "bybit":
      for (const [market, category] of [["spot","spot"],["perpetual","linear"]]) pair(market, "privateGetV5OrderRealtime", "privateGetV5ExecutionList", {category, ...symbol, ...one});
      break;
    case "okx":
      for (const [market, instType] of [["spot","SPOT"],["perpetual","SWAP"]]) pair(market, "privateGetTradeOrdersPending", "privateGetTradeFills", {instType, ...one});
      break;
    case "hyperliquid":
      pair("unified","publicPostInfo","publicPostInfo",{type:"openOrders",user:materials.walletAddress},{type:"userFills",user:materials.walletAddress});
      break;
  }
  return entries;
}

function historyList(venue, raw) {
  if (venue === "bybit") return [0,"0"].includes(raw?.retCode) && Array.isArray(raw.result?.list);
  if (venue === "okx") return raw?.code === "0" && Array.isArray(raw.data);
  if (venue === "bitget") return raw?.code === "00000" && [raw.data, raw.data?.list, raw.data?.orderList,
    raw.data?.entrustedList, raw.data?.fillList].some(Array.isArray);
  return Array.isArray(raw);
}

export async function readHistory(exchange, input, checks) {
  checks.orders = {};
  checks.fills = {};
  for (const [market, group, method, parameters] of historyRequests(input)) {
    try {
      const raw = await exchange[method](parameters);
      checks[group][market] = historyList(input.venue,raw) ? "OK" : "INVALID_RESPONSE";
    } catch (error) {
      checks[group][market] = error instanceof AccountReadError ? error.code : "UNAVAILABLE";
    }
  }
}

async function gateLoans(exchange, {positiveAmount, equity, rows, fail}) {
  const source = "Gate /api/v4/loan/multi_collateral/orders";
  const rules = "Gate /api/v4/loan/multi_collateral/ltv";
  async function readTerm(term) {
    const active = new Map();
    const seenPages = new Set();
    let complete = false;
    try {
      for (let page = 1; ; page++) {
        const list = rows(await exchange.privateLoanGetMultiCollateralOrders({order_type:term, page, limit:100}));
        if (list.length >= 100) {
          const ids = JSON.stringify(list.map(row=>row.order_id));
          if (seenPages.has(ids)) break;
          seenPages.add(ids);
        }
        for (const row of list) {
          if (["finished","closed_liquidated","collateral_returning","initial"].includes(row.status)) continue;
          if (!["lent","repaying","liquidating","collateral_deducted"].includes(row.status)) fail();
          const id = row.order_id;
          if (typeof id !== "string" && !Number.isSafeInteger(id) || !/^\d{1,32}$/.test(String(id))) fail();
          if (active.has(String(id))) continue;
          // Both terms must fit the account snapshot's 5,000-item contract with room for coverage status.
          if (active.size >= 2400) fail();
          const current = positiveAmount(row.current_ltv);
          active.set(String(id), {scope:"loan", source, status:"observed", term, instrument:String(id),
            debt:equity(positiveAmount(row.total_left_repay_usdt),"USDT"),
            collateral:equity(positiveAmount(row.total_left_collateral_usdt),"USDT"),
            ltv_pct:current === null ? null : Precise.stringMul(current,"100")});
        }
        if (list.length < 100) { complete = true; break; }
      }
    } catch { /* Preserve the preceding pages and continue with the other loan term. */ }
    return {active, complete, term};
  }
  const active = new Map(), incomplete = [];
  for (const group of await Promise.all(["current", "fixed"].map(readTerm))) {
    for (const [id,row] of group.active) if (!active.has(id)) active.set(id,row);
    if (!group.complete) incomplete.push({scope:"loan", source, term:group.term, status:"partial"});
  }
  if (!active.size && !incomplete.length) return [{scope:"loan", source, term:"both", status:"none"}];
  if (active.size) {
    // This public rule applies exclusively to this multi-collateral lending product.
    let threshold = null;
    try {
      const raw = await exchange.publicLoanGetMultiCollateralLtv();
      if (typeof raw?.liquidate_ltv === "string") threshold = positiveAmount(raw.liquidate_ltv);
    } catch { /* A missing liquidation rule does not invalidate a signed outstanding order. */ }
    if (threshold !== null) {
      for (const row of active.values()) {
        row.liquidation_pct = Precise.stringMul(threshold,"100");
        row.liquidation_source = rules;
      }
    }
  }
  return [...active.values(), ...incomplete];
}

export async function readLoans(exchange, input, {amount, positiveAmount, equity, rows, fail, record}) {
  const {venue, profile} = input;
  const loans = [];
  const ratio = (n, d) => n !== null && d !== null && Precise.stringGt(d,"0")
    ? Precise.stringDiv(Precise.stringMul(n,"100"), d, 10) : null;
  async function read(scope, source, fetch) {
    try {
      const list = await fetch();
      if (!list.length) loans.push({scope, source, status:"none"});
      else loans.push(...list.map(row => ({scope, source, status:"observed", ...row})));
    } catch {
      loans.push({scope, source, status:"unavailable"});
    }
  }
  if (venue === "binance") {
    await read("cross","Binance /sapi/v1/margin/account",async () => {
      const raw = record(await exchange.sapiGetMarginAccount());
      if (raw.created === false) return [];
      if (!["MARGIN_1","MARGIN_2"].includes(raw.accountType)) fail();
      const debt = equity(positiveAmount(raw.totalLiabilityOfBtc), "BTC");
      const coverage = positiveAmount(raw.collateralMarginLevel);
      if ((!debt || Precise.stringEq(debt.amount,"0")) && Array.isArray(raw.userAssets)) {
        const coinDebts = [];
        let incomplete = false;
        for (const asset of raw.userAssets) {
          const principal = positiveAmount(asset.borrowed), interest = positiveAmount(asset.interest);
          if (principal === null || interest === null) incomplete = true;
          const known = Precise.stringAdd(principal ?? "0", interest ?? "0");
          if (!Precise.stringGt(known,"0")) continue;
          if (typeof asset.asset !== "string" || !/^[A-Z0-9]{1,30}$/.test(asset.asset)) incomplete = true;
          else coinDebts.push({instrument:asset.asset, debt:equity(known,asset.asset)});
        }
        if (coinDebts.length) return [...coinDebts, ...(debt || incomplete ? [{status:"partial"}] : [])];
        if (incomplete) return [{status:"partial"}];
      }
      // Binance defines this specific level as haircut collateral / (liability + interest).
      return [{debt, ltv_pct: debt && Precise.stringEq(debt.amount,"0") ? "0" : ratio("1",coverage),
        collateral: equity(positiveAmount(raw.totalCollateralValueInUSDT ?? raw.TotalCollateralValueInUSDT),"USDT")}];
    });
    await read("isolated","Binance /sapi/v1/margin/isolated/account",async () => {
      const raw = record(await exchange.sapiGetMarginIsolatedAccount());
      return rows(raw.assets).filter(row => row.enabled !== false).map(row => {
        const base = row.baseAsset ?? {}, quote = row.quoteAsset ?? {};
        const inputs = [base.borrowed,base.interest,quote.borrowed,quote.interest,row.indexPrice].map(positiveAmount);
        const currency = quote.asset;
        if (!/^[A-Z0-9]{1,30}$/.test(currency) || inputs.some(value => value === null)) fail();
        const [basePrincipal,baseInterest,quotePrincipal,quoteInterest,price] = inputs;
        const debt = Precise.stringAdd(Precise.stringMul(Precise.stringAdd(basePrincipal,baseInterest),price),Precise.stringAdd(quotePrincipal,quoteInterest));
        return {instrument:row.symbol, debt:equity(debt,currency), ltv_pct:Precise.stringEq(debt,"0") ? "0" : ratio("1",positiveAmount(row.marginLevel))};
      });
    });
  } else if (venue === "gate") {
    return gateLoans(exchange,{positiveAmount, equity, rows, fail});
  } else if (venue === "bitget") {
    const unified = profile === "unified";
    await read("loan","Bitget " + (unified ? "/api/v3/loan/borrow-ongoing" : "/api/v2/earn/loan/ongoing-orders"),async () => {
      const raw = unified ? await exchange.privateUtaGetV3LoanBorrowOngoing() : await exchange.privateEarnGetV2EarnLoanOngoingOrders();
      if (raw?.code !== "00000") fail();
      return rows(raw.data).map(row => {
        const principal = positiveAmount(row.loanAmount), interest = positiveAmount(row.interestAmount);
        if (![row.loanCoin,row.pledgeCoin].every(v => typeof v === "string" && /^[A-Z0-9]{1,30}$/.test(v))) fail();
        return {instrument:String(row.orderId), debt:equity(principal !== null && interest !== null ? Precise.stringAdd(principal,interest) : null,row.loanCoin),
          collateral:equity(amount(row.pledgeAmount),row.pledgeCoin), ltv_pct:positiveAmount(row.pledgeRate), liquidation_pct:positiveAmount(row.forceRate)};
      });
    });
  }
  return loans;
}
