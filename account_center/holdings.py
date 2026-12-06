"""Amounts and risk observations within one exchange account and collateral scope."""
from collections import defaultdict
from decimal import Decimal, localcontext

from monitoring.contracts import decimal
from monitoring.market import wire
from .contracts import FRESH_FOR


def snapshot_loans(venue, data):
    """Recover distinct loan scopes from this same snapshot, including legacy stored wallet balances."""
    loans = list(data.get("loans") or [])
    gate_orders = "Gate /api/v4/loan/multi_collateral/orders"
    if venue == "gate" and any(row["source"] == gate_orders and not row.get("term") for row in loans):
        # Older signed requests omitted order_type, which only read flexible-term orders.
        loans = [dict(row, term="current") if row["source"] == gate_orders and not row.get("term") else row
                 for row in loans if row["source"] != gate_orders or row.get("term") or row["status"] != "none"]
        if not any(row["source"] == gate_orders and row.get("term") in {"fixed", "both"} for row in loans):
            loans.append({"scope": "loan", "source": gate_orders, "term": "fixed", "status": "partial"})
    source_scope = {
        "bitget": ("Bitget /api/v3/account/assets", "uta_margin"),
        "gate": ("Gate /api/v4/unified/accounts", "cross"),
        "bybit": ("Bybit /v5/account/wallet-balance", "cross"),
        "okx": ("OKX /api/v5/account/balance", "account_margin"),
    }
    if venue not in source_scope:
        return loans
    source, scope = source_scope[venue]
    wallet = next((row for row in data["wallets"] if row["kind"] == "unified" and row["source"] == source), None)
    if not wallet:
        return loans
    existing = [row for row in loans if row["source"] == source]
    if wallet["state"] not in {"ok", "partial"} or wallet.get("history_at"):
        return [row for row in loans if row["source"] != source] + [{"scope": scope, "source": source, "status": "unavailable"}]
    incomplete = False
    if venue == "gate":
        # Only the native account mode that publishes a cross borrowing total emits this row.
        positive_assets = any((decimal(asset.get("debt")) or 0) > 0 for asset in wallet["assets"])
        reported = [decimal((row.get("debt") or {}).get("amount")) for row in existing]
        if any(value is not None and (value > 0 or not positive_assets) for value in reported):
            return loans
        if not existing and not positive_assets:
            return loans
        incomplete = positive_assets and Decimal(0) in reported
        existing = []
    known = {row["debt"]["currency"] for row in existing if (row.get("debt") or {}).get("amount") is not None}
    observations = [row for row in existing if (row.get("debt") or {}).get("amount") is not None]
    for asset in wallet["assets"]:
        currency = asset["asset"]
        if currency in known:
            continue
        debt = decimal(asset.get("debt"))
        if debt is None:
            incomplete = True
            if venue != "okx" or not (decimal(asset.get("interest")) or 0) > 0:
                continue
            debt = Decimal(0)
        if venue == "okx":
            interest = decimal(asset.get("interest"))
            if interest is None:
                incomplete = True
            else:
                with localcontext() as context:
                    context.prec = 96
                    debt += interest
        if debt > 0:
            observations.append({"scope": scope, "source": source, "status": "observed", "instrument": currency,
                                 "debt": {"currency": currency, "amount": wire(debt)}})
    if incomplete or not wallet["assets"]:
        observations.append({"scope": scope, "source": source, "status": "partial" if observations else "unavailable"})
    elif not observations:
        observations.append({"scope": scope, "source": source, "status": "none"})
    return [row for row in loans if row["source"] != source] + observations


def _amounts(rows):
    amounts = defaultdict(Decimal)
    with localcontext() as context:
        context.prec = 96
        for row in rows:
            if row and row.get("currency") and (value := decimal(row.get("amount"))) is not None:
                amounts[row["currency"]] += value
    return [{"currency": currency, "amount": wire(value)} for currency, value in sorted(amounts.items())]


def _debt_value(rows, prices, observed_at):
    evidence, missing = [], set()
    total = Decimal(0)
    with localcontext() as context:
        context.prec = 96
        for row in rows:
            value, currency = decimal(row.get("amount")), row["currency"]
            if value is None:
                missing.add(currency)
                continue
            if currency == "USDT" or value == 0:
                total += value
                continue
            quote = prices.get(currency, {})
            at, rate = quote.get("priced_at"), decimal(quote.get("rate"))
            if (type(at) is not int or abs(at - observed_at) > FRESH_FOR or rate is None or rate <= 0
                    or quote.get("quality") not in {"FRESH", "FIXTURE"}):
                missing.add(currency)
                continue
            total += value * rate
            evidence.append({"currency": currency, "rate": wire(rate), "source": quote.get("source"), "priced_at": at})
    converted = {"amount": wire(total), "currency": "USDT"} if rows and not missing else None
    return converted, {"missing": sorted(missing), "quotes": evidence}


def account_holdings(snapshot, prices=None):
    if snapshot is None:
        return None
    available, equity, maintenance, debts = [], [], [], []
    loans = list(snapshot.get("loans") or [])
    for wallet in snapshot["wallets"]:
        if wallet["state"] not in {"ok", "partial"} or wallet.get("history_at"):
            continue
        if wallet.get("maintenance_margin"):
            maintenance.append(wallet["maintenance_margin"])
        if wallet["count_mode"] == "EXCLUDED":
            continue
        assets = wallet.get("assets", [])
        if wallet.get("equity"):
            equity.append(wallet["equity"])
        elif wallet["count_mode"] == "BALANCES":
            for asset in assets:
                value = decimal(asset.get("equity"))
                if value is None:
                    balance, debt = decimal(asset.get("total")), decimal(asset.get("debt"))
                    if balance is not None and debt is not None:
                        value = balance - debt
                if value is not None:
                    equity.append({"currency": asset["asset"], "amount": wire(value)})
        if wallet.get("available"):
            available.append(wallet["available"])
        else:
            available.extend({"currency": a["asset"], "amount": a.get("available")} for a in assets)
    for loan in loans:
        if loan.get("debt") and loan["status"] == "observed":
            debts.append(loan["debt"])
    debts = _amounts(debts)
    converted, valuation = _debt_value(debts, prices or {}, snapshot["observed_at"])
    coverage_partial = any(row["status"] in {"partial", "unavailable"} or
                           row["status"] == "observed" and not (row.get("debt") or {}).get("amount") for row in loans)
    return {"equity": _amounts(equity), "available": _amounts(available), "maintenance": _amounts(maintenance),
            "debt": debts, "known_debt_value": converted, "debt_valuation": valuation, "loans": loans,
            "loan_coverage_partial": coverage_partial,
            "position_count": len(snapshot["positions"]), "positions_complete": not any(
                value.startswith("POSITIONS_") for value in snapshot["warnings"]),
            "observed_at": snapshot["observed_at"], "stale": snapshot["stale"]}


def venue_holdings(accounts):
    """Consolidate only accounts with distinct verified identities at the same exchange."""
    by_venue = defaultdict(list)
    for account in accounts:
        by_venue[account["venue"]].append(account)
    result = []
    for venue, accounts in by_venue.items():
        identities = {}
        partial = False
        for account in accounts:
            identity = account["identity"]
            if not identity["verified"]:
                partial = True
                continue
            previous = identities.get(identity["id"])
            def rank(value):
                return (value["asset_status"] == "CURRENT", value["asset_status"] == "PARTIAL",
                        value["last_success_at"] or 0)
            if previous is None or rank(account) > rank(previous):
                identities[identity["id"]] = account
        selected = []
        for account in identities.values():
            holdings = account["holdings"]
            if not holdings or holdings["stale"]:
                partial = True
                continue
            partial |= account["asset_status"] != "CURRENT"
            selected.append(holdings)
        debt_values = [h["known_debt_value"] for h in selected if h["known_debt_value"]]
        result.append({"venue": venue, "account_count": len(accounts), "partial": partial,
                       "equity": _amounts(row for h in selected for row in h["equity"]),
                       "available": _amounts(row for h in selected for row in h["available"]),
                       "known_debt_value": _amounts(debt_values),
                       "loan_coverage_partial": partial or any(not h["loans"] or h["loan_coverage_partial"]
                                                               or h["debt_valuation"]["missing"] for h in selected),
                       "loans_observed": sum(1 for h in selected for loan in h["loans"] if loan["status"] == "observed")})
    return result
