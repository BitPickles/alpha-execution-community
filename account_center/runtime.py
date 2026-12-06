"""Wire Account Center into the existing loopback Dashboard."""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
from threading import BoundedSemaphore

from monitoring.auth import Auth, Principal
from monitoring.contracts import Problem, dump, load
from monitoring.process import instance_lock

from .contracts import public_gate_checks, public_verification_checks
from .service import AccountCenter, ProviderError
from .valuation import public_quotes, value_accounts


READER = Path(__file__).resolve().parents[1] / "monitoring" / "feed" / "account-reader.mjs"
FIXTURE_ADDRESSES = {
    "0x00000000000000000000000000000000000000a1": "fixture-main",
    "0x00000000000000000000000000000000000000b1": "fixture-other",
}
ERRORS = {
    "AUTH_INVALID", "PASSPHRASE_INVALID", "IP_RESTRICTED", "PERMISSION_DENIED", "RATE_LIMIT",
    "UNAVAILABLE", "UNSUPPORTED", "INVALID_RESPONSE", "WRITE_PERMISSION", "AUTH_SCOPE_UNCONFIRMED", "FUND_SCOPE_UNCONFIRMED",
    "ENVIRONMENT_MISMATCH", "CLOCK_SKEW", "ACCESS_BLOCKED", "ACCOUNT_PREREQUISITE", "SIGNER_EXPIRED",
    "SIGNER_NOT_LISTED", "ADDRESS_IS_AGENT", "ADDRESS_NOT_FOUND", "IDENTITY_MISMATCH", "IDENTITY_UNVERIFIED", "KEY_EXPIRED",
}
FIXTURE_FAILURES = {
    "fixture-invalid": "AUTH_INVALID",
    "fixture-ip": "IP_RESTRICTED",
    "fixture-rate": "RATE_LIMIT",
    "fixture-denied": "PERMISSION_DENIED",
    "fixture-outage": "UNAVAILABLE",
}


def _asset(asset, total, *, available=None, locked=None, debt="0", equity=None, margin=None, pnl=None):
    return {"asset": asset, "total": total, "available": available, "locked": locked, "debt": debt,
            "equity": equity, "margin": margin, "unrealized_pnl": pnl}


def _wallet(venue, kind, assets=(), *, state="ok", count_mode="BALANCES", equity=None):
    return {"kind": kind, "state": state, "source": f"FIXTURE · {venue}/{kind}", "assets": list(assets),
            "equity": equity, "count_mode": count_mode}


def _fixture_data(venue, profile, suffix):
    # USDT balances and contract equity use disjoint wallets. Detail-only rows can overlap.
    offset = 100 if suffix != "fixture-main" else 0
    spot = _wallet(venue, "spot", [
        _asset("USDT", str(1000 + offset), available=str(900 + offset), locked="100"),
        _asset("BTC", "0.015", available="0.015", locked="0"),
    ])
    funding = _wallet(venue, "funding", [_asset("USDT", "150", available="150", locked="0")])
    derivative = _wallet(venue, "perpetual", [
        _asset("USDT", "350", available="270", locked="80", equity="355", margin="85", pnl="5"),
    ], count_mode="EQUITY", equity={"amount": "355", "currency": "USDT"})
    position = {"symbol": "BTC/USDT", "side": "long", "quantity": "0.01", "quantity_unit": "BTC",
                "notional": "600", "notional_currency": "USDT", "margin": "85",
                "unrealized_pnl": "5", "currency": "USDT", "source": f"FIXTURE · {venue}/perpetual"}
    if profile == "unified" or venue == "okx":
        unified = _wallet(venue, "unified", [
            _asset("USDT", str(1350 + offset), available=str(1170 + offset), locked="180",
                   equity=str(1355 + offset), margin="85", pnl="5"),
            spot["assets"][1],
        ],
                          count_mode="EQUITY", equity={"amount": str(2255 + offset), "currency": "USDT"})
        return [unified, funding], [position]
    if venue == "hyperliquid":
        spot = _wallet(venue, "spot", [_asset("USDC", "1000", available="900", locked="100")])
        derivative = _wallet(venue, "perpetual", count_mode="EQUITY",
                             equity={"amount": "355", "currency": "USDC"})
        return [spot, derivative], [dict(position, symbol="BTC/USDC", currency="USDC", notional_currency="USDC")]
    if venue == "aster":
        return [spot, derivative, _wallet(venue, "funding", state="unsupported", count_mode="EXCLUDED")], [position]
    return [spot, funding, derivative], [position]


def fixture_reader(venue, profile, materials, *, operation):
    if venue == "hyperliquid":
        uid = FIXTURE_ADDRESSES.get(materials.get("walletAddress", "").lower())
        if uid is None:
            raise ProviderError("AUTH_INVALID")
        key = "fixture-main-a"
    else:
        key = materials.get("apiKey") or "fixture-main-a"
        if key in FIXTURE_FAILURES:
            raise ProviderError(FIXTURE_FAILURES[key])
        if venue in {"bitget", "okx"} and materials.get("passphrase") != "fixture-passphrase":
            raise ProviderError("PASSPHRASE_INVALID")
        if venue == "aster":
            if materials.get("walletAddress", "").lower() not in FIXTURE_ADDRESSES:
                raise ProviderError("AUTH_INVALID")
            if materials.get("privateKey", "").removeprefix("0x") not in {"0" * 63 + digit for digit in ("1", "2")}:
                raise ProviderError("AUTH_INVALID")
            uid = FIXTURE_ADDRESSES[materials["walletAddress"].lower()]
        elif (materials.get("secret") == "fixture-secret" and key in {
                "fixture-main-a", "fixture-main-b", "fixture-sub-a", "fixture-trade", "fixture-unsafe",
                "fixture-unknown", "fixture-unknown-id"}):
            uid = "fixture-sub" if key == "fixture-sub-a" else "fixture-main"
        else:
            raise ProviderError("AUTH_INVALID")
    unknown_permissions = key == "fixture-unknown"
    identity = {"uid": None if key == "fixture-unknown-id" else uid,
                "parent_uid": "fixture-main" if uid == "fixture-sub" else None,
                "kind": "sub" if uid == "fixture-sub" else "main"}
    permissions = {"read": "allowed", "trade": "allowed" if key in {"fixture-trade", "fixture-unsafe"} else "denied",
                   "transfer": "denied", "withdraw": "allowed" if key == "fixture-unsafe" else "denied",
                   "source": "FIXTURE"}
    if venue == "okx":
        permissions["transfer"] = permissions["trade"]
    if venue == "aster":
        permissions["transfer"] = "unknown"
    if unknown_permissions or venue == "hyperliquid":
        permissions.update(trade="unknown", transfer="unknown", withdraw="unknown", source=None)
    wallets, positions = [], []
    if operation == "fetch":
        wallets, positions = _fixture_data(venue, profile, uid)
    else:
        sample_wallets, _ = _fixture_data(venue, profile, uid)
        return {"identity": identity, "permissions": permissions, "wallets": [], "positions": [], "warnings": [],
                "verification_checks": {
                    ("address_verified" if venue == "hyperliquid" else "authenticated"): True,
                    "permissions": ("NOT_APPLICABLE" if venue == "hyperliquid" else
                                    "UNCONFIRMED" if unknown_permissions else "OK"),
                    "balances": {wallet["kind"]: "OK" for wallet in sample_wallets if wallet["state"] == "ok"},
                    "positions": {"perpetual": "OK"},
                    "orders": {"spot": "OK", "perpetual": "OK"}, "fills": {"spot": "OK", "perpetual": "OK"},
                    "trade": {} if venue == "hyperliquid" else {"spot": permissions["trade"], "perpetual": permissions["trade"]},
                }}
    return {"identity": identity, "permissions": permissions, "wallets": wallets,
            "positions": positions, "warnings": []}


def fixture_quotes(now):
    return {asset: {"rate": rate, "source": "FIXTURE · 受控样本报价", "priced_at": now, "quality": "FIXTURE"}
            for asset, rate in (("BTC", "60000"), ("USDC", "0.9998"))}


class NodeAccountReader:
    """The separate one-shot reader receives secrets only over its private stdin."""
    def __init__(self):
        self.slots = BoundedSemaphore(3)

    def __call__(self, venue, profile, materials, *, operation):
        if not self.slots.acquire(blocking=False):
            raise ProviderError("RATE_LIMIT")
        try:
            env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP")
                   if key in os.environ}
            proc = subprocess.run(
                ["node", "--max-old-space-size=128", str(READER)],
                input=dump({"venue": venue, "profile": profile, "materials": materials, "operation": operation})
                      .encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=45,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode or len(proc.stdout) > 2_000_000:
                raise ProviderError("UNAVAILABLE")
            reply = load(proc.stdout.decode("utf-8"))
            if type(reply) is not dict:
                raise ProviderError("INVALID_RESPONSE")
            if reply.get("ok") is not True:
                error = reply.get("error")
                gate_checks = public_gate_checks(reply.get("gate_checks")) if venue == "gate" else None
                raise ProviderError(error if isinstance(error, str) and error in ERRORS else "UNAVAILABLE",
                                    gate_checks=gate_checks,
                                    verification_checks=public_verification_checks(reply.get("verification_checks")))
            if type(reply.get("result")) is not dict:
                raise ProviderError("INVALID_RESPONSE")
            return reply["result"]
        except ProviderError:
            raise
        except (OSError, subprocess.SubprocessError):
            raise ProviderError("UNAVAILABLE") from None
        except (ValueError, UnicodeError, Problem):
            raise ProviderError("INVALID_RESPONSE") from None
        finally:
            self.slots.release()


def args_for(parser):
    parser.add_argument("--account-center-mode", choices=("fixture", "private-readonly"))
    parser.add_argument("--account-center-dir", type=Path)


def _auth(monitoring):
    if monitoring:
        return monitoring.auth
    return Auth([(token, Principal(actor, role)) for key, actor, role in (
        ("MONITOR_OWNER_TOKEN", "3D", "owner"), ("MONITOR_MOBILE_TOKEN", "mobile", "mobile"),
    ) if (token := os.getenv(key))])


def account_directory(mode, base=None):
    if mode is None:
        return None
    fixture = mode == "fixture"
    if base is None:
        local_app_data = os.getenv("LOCALAPPDATA")
        if not fixture and not local_app_data:
            raise ValueError("请为私有只读账户配置受保护的数据目录")
        base = Path("tmp/account-center-v1") if fixture else Path(local_app_data) / "AlphaExecutionCommunity" / "account-center-v1"
    return base / mode


@contextmanager
def from_args(args, monitoring, strategies):
    if args.account_center_mode is None:
        yield None
        return
    fixture = args.account_center_mode == "fixture"
    mode = "FIXTURE" if fixture else "PRIVATE_READONLY"
    directory = account_directory(args.account_center_mode, args.account_center_dir)
    provider = fixture_reader if fixture else NodeAccountReader()

    def quotes(now):
        if fixture:
            return fixture_quotes(now)
        if monitoring and monitoring.mode == "PUBLIC":
            return public_quotes(monitoring.book, now)
        return {}

    def valuation(entries, now):
        return value_accounts(entries, now, quotes(now))

    with instance_lock(directory / "account-center.lock"):
        runtime = AccountCenter(directory, mode=mode, auth=_auth(monitoring), provider=provider,
                                strategies=strategies, valuation=valuation, quotes=quotes)
        yield runtime
