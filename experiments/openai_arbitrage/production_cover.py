"""Reject legacy recovery grants on a new installation."""
from .production_risk import ProductionBlocked


def is_cover(approval):
    if approval.get("purpose") == "COVER_BITGET":
        raise ProductionBlocked("LEGACY_RECOVERY_UNAVAILABLE")
    return False


def cover_originals(store, plan):
    raise ProductionBlocked("LEGACY_RECOVERY_UNAVAILABLE")
