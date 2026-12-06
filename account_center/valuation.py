"""Value only distinct, current accounts using auditable spot observations."""
from collections import defaultdict
from decimal import Decimal, localcontext

from monitoring.contracts import MINUTE, decimal
from monitoring.market import READABLE, wire


MAX_ACCOUNT_AGE = 5 * MINUTE
CURRENCY = "USDT"
REFERENCE = {"rate": "1", "source": "USDT 计价单位", "priced_at": None, "quality": "REFERENCE"}


def public_quotes(book, now):
    markets, fx, _ = book.snapshot(now)
    quotes = {
        asset: {"rate": row["rate"], "source": row["source"], "priced_at": row["source_at"],
                "quality": row["quality"]}
        for asset, row in fx.items() if asset != CURRENCY
    }
    for market in markets.values():
        asset = market["asset_id"]
        if (market["kind"] != "SPOT" or market["mapping"] != "VERIFIED_MAPPING"
                or market["quote"] != CURRENCY or asset in {CURRENCY, "USDC", "USD"}):
            continue
        price = market["prices"].get("last")
        rate = decimal((price or {}).get("value"))
        if rate is None or rate <= 0 or price["quality"] not in READABLE:
            continue
        at = price["source_at"] if price["source_at"] is not None else price["observed_at"]
        previous = quotes.get(asset)
        rank = (price["quality"] == "FRESH", at)
        if previous and rank <= (previous["quality"] == "FRESH", previous["priced_at"]):
            continue
        quotes[asset] = {"rate": price["value"], "source": f'{market["id"]} · 最新成交价',
                         "priced_at": at, "quality": price["quality"]}
    return quotes


def _select(entries, now):
    """Use one complete, recent observation per verified exchange identity."""
    selected = {}
    excluded = []
    pending = []
    for account, snapshot in entries:
        account_id = account["id"]
        identity = account.get("identity") or {}
        key = (account["venue"], identity["id"]) if identity.get("verified") and identity.get("id") else None
        at = (snapshot or {}).get("observed_at")
        reason = None
        if not snapshot:
            reason = "NOT_CONNECTED" if account.get("status") == "UNVERIFIED" else "NO_SNAPSHOT"
        elif snapshot.get("stale") or type(at) is not int or not 0 <= now - at <= MAX_ACCOUNT_AGE:
            reason = "STALE"
        elif key is None:
            reason = "IDENTITY_UNVERIFIED"
        if reason:
            pending.append((account_id, key, reason))
            continue
        rank = (snapshot["status"] == "CURRENT", at, account_id)
        current = selected.get(key)
        if current and rank <= current[0]:
            excluded.append({"account_id": account_id, "reason": "DUPLICATE_ACCOUNT"})
            continue
        if current:
            excluded.append({"account_id": current[1]["id"], "reason": "DUPLICATE_ACCOUNT"})
        selected[key] = (rank, account, snapshot)
    excluded.extend({"account_id": account_id, "reason": "DUPLICATE_ACCOUNT" if key in selected else reason}
                    for account_id, key, reason in pending)
    return selected.values(), excluded


def _wallet_amounts(wallet):
    if wallet["count_mode"] == "EQUITY":
        row = wallet.get("equity") or {}
        return [(row.get("currency"), decimal(row.get("amount")))]
    amounts = []
    for row in wallet["assets"]:
        net = decimal(row.get("equity"))
        if net is None:
            total, debt = decimal(row.get("total")), decimal(row.get("debt"))
            if total is not None and debt is not None:
                net = total - debt
        amounts.append((row["asset"], net))
    return amounts


def value_accounts(entries, now, prices=None):
    selected, excluded = _select(entries, now)
    prices = prices or {}
    per_venue = defaultdict(Decimal)
    by_asset = defaultdict(Decimal)
    missing = set()
    with localcontext() as ctx:
        ctx.prec = 96
        for _, account, snapshot in selected:
            wallets = snapshot["wallets"]
            partial = snapshot["status"] != "CURRENT" or not wallets
            counted_wallets = set()
            for wallet in wallets:
                state, kind = wallet["state"], wallet["kind"]
                partial |= state != "ok"
                if wallet["count_mode"] == "EXCLUDED" or state not in {"ok", "partial"}:
                    continue
                if kind in counted_wallets:
                    partial = True
                    continue
                counted_wallets.add(kind)
                amounts = _wallet_amounts(wallet)
                if not amounts and state == "ok":
                    per_venue[account["venue"]] += 0
                for asset, amount in amounts:
                    quote = REFERENCE if asset == CURRENCY else prices.get(asset, {})
                    rate = decimal(quote.get("rate"))
                    if amount is None or (amount != 0 and (rate is None or rate <= 0)):
                        if asset:
                            missing.add(asset)
                        partial = True
                        continue
                    per_venue[account["venue"]] += amount * rate if amount else 0
                    if amount:
                        by_asset[asset] += amount
            if not counted_wallets or partial:
                excluded.append({"account_id": account["id"], "reason": "PARTIAL_COVERAGE"})
        composition = []
        for asset, amount in sorted(by_asset.items()):
            quote = REFERENCE if asset == CURRENCY else prices[asset]
            composition.append({"asset": asset, "amount": wire(amount),
                                "value": wire(amount * decimal(quote["rate"])), "price": quote["rate"],
                                "source": quote["source"], "priced_at": quote["priced_at"],
                                "quality": quote["quality"]})
        distribution = [{"venue": venue, "amount": wire(value)} for venue, value in sorted(per_venue.items())]
        known = wire(sum(per_venue.values(), Decimal(0))) if per_venue else None
    incomplete = any(row["reason"] not in {"DUPLICATE_ACCOUNT", "NOT_CONNECTED"} for row in excluded)
    status = "PARTIAL" if incomplete else "COMPLETE" if known is not None else "EMPTY"
    return {"currency": CURRENCY, "total": known if status == "COMPLETE" else None, "known_total": known,
            "status": status, "distribution": distribution, "composition": composition,
            "excluded": sorted(excluded, key=lambda row: (row["account_id"], row["reason"])),
            "missing_assets": sorted(missing)}
