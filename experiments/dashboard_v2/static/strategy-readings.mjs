import {knownNumber} from "./trade-display.mjs";
import {M4_STATUS_MAX_AGE_MS} from "./m4-permissions.mjs";
import {M4_ACCOUNT_MAX_AGE_MS} from "./m4-source.mjs";

const positive = value => knownNumber(value) && Number(value) > 0;
const recent = (at,now,age) => Number.isSafeInteger(at) && at > 0 && at <= now && now-at <= age;

export function latestReading(cache,key,current) {
  const previous = cache.get(key);
  const live = Number.isSafeInteger(current?.at) && current.at >= (previous?.at ?? 1);
  if (live) cache.set(key,current);
  return {value:live ? current : previous,live};
}

// Each side keeps its own price and depth timestamps. An update with only a
// best price must never give old quantities the timestamp of the new price.
export function bookSide(cache, market, side, book) {
  const key = market+"/"+side, saved = cache.get(key) ?? {};
  const price = book[side], at = book[side+"At"] ?? book.at;
  const live = positive(price) && Number.isSafeInteger(at) && at >= (saved.top?.at ?? 1);
  let depthLive = false;
  if (live) {
    const raw = book[side+"s"];
    const ordered = (Array.isArray(raw) ? raw : []).filter(row => Array.isArray(row) && positive(row[0]) && positive(row[1]))
      .sort((a,b) => side === "ask" ? Number(a[0])-Number(b[0]) : Number(b[0])-Number(a[0]));
    const levels = ordered.filter((row,i) => !i || Number(row[0]) !== Number(ordered[i-1][0])).slice(0,5);
    saved.top = {price,at,source:book.source,quote:book.quote};
    if (levels.length && Number(levels[0][0]) === Number(price)) {
      saved.depth = {levels,at,source:book.source};
      depthLive = true;
    }
    cache.set(key,saved);
  }
  return {...saved,live,depthLive};
}

function nativeEstimates(native, item, legs, now) {
  if (native?.state !== "WAITING" || !Array.isArray(native.estimates) || !recent(native.at,now,M4_STATUS_MAX_AGE_MS) ||
      !legs.every(leg => {
        const book = native.books?.[leg.venue];
        return leg.kind === "SPOT" && book?.symbol === leg.symbol && book.state === "FRESH" &&
          recent(book.observedAtMs ?? book.receivedAtMs,now,M4_STATUS_MAX_AGE_MS) && positive(book.bid) && positive(book.ask);
      })) return [];
  const scoped = native.binding?.id === item.id && native.binding.revision === item.revision &&
    native.accountReady && recent(native.accountAt,now,M4_ACCOUNT_MAX_AGE_MS);
  return native.estimates.flatMap(q => {
    if (!q || q.executable !== false) return [];
    if (q.estimateSource === "PUBLIC_BOOK_AND_HISTORICAL_FEE_MODEL" && knownNumber(q.top_net_bps))
      return [{buy_venue:q.buy_venue,sell_venue:q.sell_venue,netEdgeBp:q.top_net_bps,kind:"reference",basis:"盘口估算 · 历史费率",at:native.at}];
    if (scoped && q.estimateSource === "RECONCILED_ACCOUNT_PROJECTION" && knownNumber(q.netEdgeBp) &&
        ["APPROVED_POOL","ACCOUNT_OBSERVATION"].includes(q.fundingBasis))
      return [{buy_venue:q.buy_venue,sell_venue:q.sell_venue,netEdgeBp:q.netEdgeBp,canonicalQuantity:q.canonicalQuantity,
        kind:"account",basis:"盘口估算 · 已核对账户费率",at:native.at}];
    return [];
  });
}

export function marketDirections(cache, item, legs, native, progress, now, online, blocked) {
  if (blocked) cache.clear();
  if (legs.length !== 2 || legs[0].id === legs[1].id) return [];
  const scoped = online && !blocked && progress?.strategyId === item.id && progress.strategyRevision === item.revision &&
    Number.isSafeInteger(progress.observedAtMs) && progress.observedAtMs > 0 && progress.observedAtMs <= now;
  const estimates = online && !blocked ? nativeEstimates(native,item,legs,now) : [];
  return legs.map((buy,i) => {
    const sell = legs[1-i];
    const previous = cache.get(buy.id);
    const since = previous?.at ?? 0;
    const matches = row => buy.venue !== sell.venue && row?.buy_venue === buy.venue && row.sell_venue === sell.venue && knownNumber(row.netEdgeBp);
    const projection = scoped && progress.observedAtMs >= since && Array.isArray(progress.directions) && progress.directions.find(matches);
    const live = projection ? {...projection,kind:"strategy",basis:"策略拟成交量 · 已扣两腿费用",at:progress.observedAtMs} :
      estimates.find(row => row.at >= since && matches(row));
    if (live) cache.set(buy.id,live);
    const sample = live || previous;
    return {...sample,buy_venue:buy.venue,sell_venue:sell.venue,
      buyMarket:buy.venue === sell.venue ? buy.symbol : null,sellMarket:buy.venue === sell.venue ? sell.symbol : null,
      reading:live ? "live" : sample ? "last" : "waiting"};
  });
}
