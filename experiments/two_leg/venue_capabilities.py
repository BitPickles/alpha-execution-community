"""Execution capabilities scoped to the locked Windows build."""

from copy import deepcopy


_CAPABILITIES = (
    {
        "venue": "binance",
        "label": "Binance",
        "markets": [
            {"product": "SPOT", "scopes": ["spot"], "account_mode": "预充值现货", "reduce_only": False},
            {"product": "PERP", "scopes": ["linear"], "account_mode": "USDⓈ-M 单向全仓", "reduce_only": True},
        ],
        "nautilus_adapter": "binance",
        "reason": "Windows 执行产物的现货与 USDⓈ-M 最终请求、风控和恢复仍待分别核验。",
    },
    {
        "venue": "bitget",
        "label": "Bitget",
        "markets": [
            {"product": "SPOT", "scopes": ["SPOT"], "account_mode": "UTA 现货实额", "reduce_only": False},
            {"product": "PERP", "scopes": ["USDT-FUTURES", "USDC-FUTURES"], "account_mode": "UTA 单向全仓", "reduce_only": True},
        ],
        "nautilus_adapter": None,
        "reason": "锁定的 Nautilus 运行时无 Bitget 执行适配器。UTA 缩量单替换及对账待验。",
    },
    {
        "venue": "gate",
        "label": "Gate",
        "markets": [
            {"product": "SPOT", "scopes": ["spot"], "account_mode": "预充值现货", "reduce_only": False},
            {"product": "PERP", "scopes": ["usdt"], "account_mode": "USDT 线性合约单向全仓", "reduce_only": True},
        ],
        "nautilus_adapter": None,
        "reason": "锁定的 Nautilus 运行时无 Gate 执行适配器。合约单位、统一账户与最终对账待验。",
    },
    {
        "venue": "hyperliquid",
        "label": "Hyperliquid",
        "markets": [
            {"product": "SPOT", "scopes": ["spot"], "account_mode": "预充值现货", "reduce_only": False},
            {"product": "PERP", "scopes": ["swap"], "account_mode": "原生 USDC 全仓", "reduce_only": True},
        ],
        "nautilus_adapter": "hyperliquid",
        "reason": "锁定的连接器有默认 Builder 归因风险，须以受审构建验证最终签名动作及账户模式。",
    },
    {
        "venue": "aster",
        "label": "Aster",
        "markets": [
            {"product": "SPOT", "scopes": ["spot"], "account_mode": "V3 预充值现货", "reduce_only": False},
            {"product": "PERP", "scopes": ["swap"], "account_mode": "V3 单向全仓", "reduce_only": True},
        ],
        "nautilus_adapter": None,
        "reason": "锁定的 Nautilus 运行时无 Aster 执行适配器。V3 签名、账户、Builder 与恢复待验。",
    },
)


def venue_catalog():
    """Return public observation scopes and separately gated execution status."""
    result = deepcopy(_CAPABILITIES)
    for venue in result:
        venue.update(controlled_execution_status="PASS", execution_status="PENDING", live_enabled=False,
                     native_factory_available=venue["nautilus_adapter"] is not None)
        for market in venue["markets"]:
            market.update(public_depth="SUPPORTED", controlled_execution_status="PASS",
                          controlled_scopes=market["scopes"][:1], execution_status="PENDING")
    return list(result)


def validate_market(venue, product, scope):
    for item in _CAPABILITIES:
        if item["venue"] == venue and any(
            market["product"] == product and scope in market["scopes"] for market in item["markets"]
        ):
            return
    raise ValueError("unsupported_market_scope")
