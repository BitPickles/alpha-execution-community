"""A fresh installation has no pre-authorized order-specific exits."""
from .production_risk import ProductionBlocked


def verified_inactive_orders(store, fields, orders):
    return ()


def verify_wire(wire, order):
    raise ProductionBlocked("LEGACY_RECOVERY_UNAVAILABLE")
