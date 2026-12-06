"""Inspect Aster's exact form body without changing the sealed global checker."""

from dataclasses import dataclass, replace

from lib.attribution import AttributionBlocked, FinalWire, RequestSchema, inspect_final

_ASTER_FORM_ENDPOINTS = {
    "SPOT": ("https://sapi.asterdex.com", "/api/v3/order"),
    "PERP": ("https://fapi.asterdex.com", "/fapi/v3/order"),
}
_FORM_TYPE = "application/x-www-form-urlencoded"


@dataclass(frozen=True, repr=False)
class AsterFormSchema:
    contract: RequestSchema

    def __post_init__(self):
        contract = self.contract
        if (type(contract) is not RequestSchema or contract.scope.exchange != "aster"
                or contract.scope.environment != "MAINNET"
                or contract.scope.implementation != "phase3-private-rest-v1"
                or _ASTER_FORM_ENDPOINTS.get(contract.scope.market) != (contract.origin, contract.path)
                or contract.channel != "REST" or contract.method not in {"POST", "DELETE"}
                or contract.header_fields != frozenset({"content-type"})
                or contract.header_fields != contract.required_header_fields
                or contract.body_paths or contract.query_fields != contract.required_query_fields):
            raise AttributionBlocked("invalid_aster_form_contract")

    @property
    def scope(self):
        return self.contract.scope

    @property
    def origin(self):
        return self.contract.origin


def inspect_private_final(wire, schema):
    """Apply the global field rules and keep the immutable original for capture."""
    if type(schema) is RequestSchema:
        return inspect_final(wire, schema)
    if type(schema) is not AsterFormSchema or type(wire) is not FinalWire:
        raise AttributionBlocked("private_final_contract_missing")
    contract = schema.contract
    if (wire.url != contract.origin + contract.path or not 0 < len(wire.body) < 8192
            or len(wire.headers) != 1 or wire.headers[0][0].lower() != "content-type"
            or wire.headers[0][1] != _FORM_TYPE):
        raise AttributionBlocked("invalid_aster_form_envelope")
    try:
        encoded = wire.body.decode("ascii")
    except UnicodeError:
        raise AttributionBlocked("invalid_aster_form_encoding") from None
    # The form is the exact URL encoding used as the signing preimage.
    # This projection is checked only. The original URL and body remain unchanged.
    return inspect_final(replace(wire, url=wire.url + "?" + encoded, body=b""), contract)
