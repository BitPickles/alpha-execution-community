"""Account- and order-scoped private wire admission. Network approval remains external."""

from collections import defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass, replace
import re
from threading import Lock
from time import time_ns

from lib.attribution import (
    AttributionBlocked, FinalWire, RequestSchema, Scope, assert_same_wire,
    require_network_permission,
)

from .private_final import AsterFormSchema, inspect_private_final
from .public_depth import PublicDepth
from .venue_facts_fixture import funding_fact_fixture, order_report_fixture
from .venue_order_fixture import FixtureAccount, order_reference_fixture, submit_fixture
from .venue_protocol import fill_history_fixture


IMPLEMENTATION = "phase3-private-rest-v1"
ORDER_OPERATIONS = frozenset({"submit", "cancel", "query", "fills"})
ORIGINS = {
    "binance": frozenset({"https://api.binance.com", "https://fapi.binance.com"}),
    "bitget": frozenset({"https://api.bitget.com"}),
    "gate": frozenset({"https://api.gateio.ws", "https://api.gate.com"}),
    "aster": frozenset({"https://sapi.asterdex.com", "https://fapi.asterdex.com"}),
    "hyperliquid": frozenset({"https://api.hyperliquid.xyz"}),
}
_LOCAL_ID = re.compile(r"[A-Za-z0-9_.:@/-]{1,100}", re.ASCII)
_ORDER_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)


@dataclass(frozen=True, repr=False)
class PrivateCredentials:
    api_key: str = ""
    secret: str = ""
    passphrase: str = ""
    user: str = ""
    signer: str = ""

    def __post_init__(self):
        if any(type(value) is not str or len(value) > 512 or not value.isascii()
               or any(ord(char) < 33 or ord(char) > 126 for char in value)
               for value in (self.api_key, self.secret, self.passphrase, self.user, self.signer)):
            raise AttributionBlocked("invalid_private_material")


@dataclass(frozen=True, repr=False)
class CredentialBinding:
    scope: Scope
    account_id: str
    remote_uid: str
    material: PrivateCredentials


@dataclass(frozen=True)
class PrivateGrant:
    scope: Scope
    account_id: str
    remote_uid: str
    mode: str
    symbols: frozenset[str]
    operations: frozenset[str]
    plan_ids: frozenset[str]
    expires_at_ms: int
    exclusive_funding: bool = False

    def __post_init__(self):
        if (type(self.scope) is not Scope or self.scope.exchange not in ORIGINS
                or self.scope.market not in {"SPOT", "PERP"} or self.scope.environment != "MAINNET"
                or self.scope.implementation != IMPLEMENTATION or type(self.expires_at_ms) is not int
                or self.expires_at_ms <= 0 or type(self.exclusive_funding) is not bool):
            raise AttributionBlocked("invalid_private_scope")
        values = (self.account_id, self.remote_uid, self.mode)
        if not all(type(value) is str and _LOCAL_ID.fullmatch(value) for value in values):
            raise AttributionBlocked("invalid_private_identity")
        for entries in (self.symbols, self.operations, self.plan_ids):
            if type(entries) is not frozenset or not all(type(value) is str and _LOCAL_ID.fullmatch(value)
                                                        for value in entries):
                raise AttributionBlocked("invalid_private_allowlist")
        if not self.symbols or not self.operations:
            raise AttributionBlocked("invalid_private_allowlist")


class CaptureResponseMissing(ValueError):
    """Final bytes were captured but no response was available."""


class CapturedPrivateTransport:
    """Consume explicit synthetic responses after checking final bytes. Has no network client."""

    def __init__(self):
        self._binding = None
        self._replies = defaultdict(deque)
        self._received = []
        self._lock = Lock()

    def bind(self, grant):
        binding = (grant.scope, grant.account_id, grant.remote_uid)
        with self._lock:
            if self._binding is not None and self._binding != binding:
                raise AttributionBlocked("private_capture_binding_mismatch")
            self._binding = binding

    def reply(self, operation, value):
        if type(value) not in {dict, list, str}:
            raise ValueError("capture_requires_explicit_json_reply")
        with self._lock:
            self._replies[operation].append(deepcopy(value))

    @property
    def requests(self):
        with self._lock:
            return tuple(self._received)

    def exchange(self, operation, wire, schema, *, candidate=None):
        outgoing = wire if candidate is None else candidate
        inspect_private_final(outgoing, schema)
        assert_same_wire(wire, outgoing)
        with self._lock:
            if self._binding is None or outgoing.scope != self._binding[0]:
                raise AttributionBlocked("private_capture_binding_mismatch")
            self._received.append((operation, outgoing))
            if not self._replies[operation]:
                raise CaptureResponseMissing("capture_response_missing")
            return self._replies[operation].popleft()


class PrivateNonce:
    """Share an in-process monotonic timestamp across sessions for the same signing identity."""

    def __init__(self):
        self._last = {}
        self._lock = Lock()

    def next(self, scope, identity, now):
        key = (scope.exchange, scope.environment, identity)
        with self._lock:
            value = max(now, self._last.get(key, 0) + 1)
            if value - now > 1000:
                raise AttributionBlocked("private_signing_clock_outside_window")
            self._last[key] = value
            return value


_SHARED_NONCE = PrivateNonce()


def now_ms():
    return time_ns() // 1_000_000


def _protocol(venue):
    if venue in {"binance", "bitget", "gate"}:
        from . import private_cex

        return private_cex
    from . import private_wallet

    return private_wallet


class PrivateSession:
    """Build actual exchange request bytes inside an admitted account session."""

    def __init__(self, grant, binding, transport, *, clock=now_ms, nonce=None):
        if (type(grant) is not PrivateGrant or type(binding) is not CredentialBinding
                or type(binding.material) is not PrivateCredentials
                or (binding.scope, binding.account_id, binding.remote_uid) !=
                   (grant.scope, grant.account_id, grant.remote_uid)):
            raise AttributionBlocked("private_credential_binding_mismatch")
        if type(transport) is not CapturedPrivateTransport:
            require_network_permission(grant.scope, "connect")
        else:
            transport.bind(grant)
        if (grant.scope.exchange in {"aster", "hyperliquid"} and
                binding.material.user.lower() != grant.remote_uid.lower()):
            raise AttributionBlocked("private_wallet_identity_mismatch")
        self._grant = grant
        self._binding = binding
        self._transport = transport
        self._clock = clock
        self._nonce = nonce if nonce is not None else _SHARED_NONCE
        self._protocol = _protocol(grant.scope.exchange)
        self._accounts = {}
        self._known_orders = {}
        self._submitted = set()

    @property
    def grant(self):
        return self._grant

    @property
    def captured(self):
        return type(self._transport) is CapturedPrivateTransport

    def _check(self, operation, depth, account_id, intent=None):
        grant = self.grant
        if (type(depth) is not PublicDepth or account_id != grant.account_id
                or (depth.market.venue, depth.market.product) != (grant.scope.exchange, grant.scope.market)
                or depth.market.symbol not in grant.symbols or operation not in grant.operations
                or not 0 < self._clock() < grant.expires_at_ms):
            raise AttributionBlocked("private_operation_outside_grant")
        if operation in ORDER_OPERATIONS and (
            type(intent) is not dict or intent.get("plan_id") not in grant.plan_ids
            or intent.get("terminal_plan_id", intent.get("plan_id")) not in grant.plan_ids
            or type(intent.get("id")) is not str or not _ORDER_ID.fullmatch(intent["id"])
        ):
            raise AttributionBlocked("private_order_outside_grant")

    def _send(self, operation, depth, account_id, wire, schema, intent=None):
        self._check(operation, depth, account_id, intent)
        if (type(wire) is not FinalWire or type(schema) not in {RequestSchema, AsterFormSchema}
                or wire.scope != self.grant.scope or schema.scope != self.grant.scope
                or schema.origin not in ORIGINS[self.grant.scope.exchange]
                or not schema.origin.startswith("https://")):
            raise AttributionBlocked("private_final_scope_mismatch")
        inspect_private_final(wire, schema)
        if self.captured:
            return self._transport.exchange(operation, wire, schema)
        require_network_permission(self.grant.scope, operation)
        return self._transport.send_checked(operation, wire, schema)

    def _stamp(self):
        material = self._binding.material
        identity = material.signer or self.grant.remote_uid
        return self._nonce.next(self.grant.scope, identity, self._clock())

    def read_account(self, depth, account_id, *, fx=None):
        operations = self._protocol.account_reads(depth)
        for operation in operations:
            self._check(operation, depth, account_id)
        self._accounts.pop(depth.market.symbol, None)
        started = self._clock()
        replies = {}
        for operation in operations:
            wire, schema = self._protocol.sign_account_read(
                self.grant.scope, depth, operation, self._binding.material, now_ms=self._stamp(),
            )
            replies[operation] = self._send(operation, depth, account_id, wire, schema)
        wallet = self.grant.scope.exchange in {"aster", "hyperliquid"}
        proof = {"expected_signer": self._binding.material.signer, "fx_to_usdt": fx} if wallet else {}
        verified = self._protocol.decode_account(
            depth, replies, expected_uid=self.grant.remote_uid, expected_mode=self.grant.mode,
            observed_at=started / 1000, now=self._clock() / 1000, **proof,
        )
        if type(verified) is not FixtureAccount or verified.mode != self.grant.mode:
            raise AttributionBlocked("private_account_proof_missing")
        self._accounts[depth.market.symbol] = verified
        return verified

    def read_funding(self, depth, account_id, *, start_ms, end_ms):
        operation = "funding"
        self._check(operation, depth, account_id)
        verified = self._accounts.get(depth.market.symbol)
        now = self._clock()
        if (depth.market.product != "PERP" or verified is None
                or not 0 <= now / 1000 - float(verified.observed_at) <= 5):
            raise AttributionBlocked("private_funding_account_proof_missing")
        if (type(start_ms) is not int or type(end_ms) is not int
                or not 10**12 <= start_ms < end_ms <= now or end_ms - start_ms > 86_400_000):
            raise AttributionBlocked("private_funding_window_invalid")
        wire, schema = self._protocol.sign_funding_read(
            self.grant.scope, depth, self._binding.material, now_ms=self._stamp(),
            start_ms=start_ms, end_ms=end_ms,
        )
        reply = self._send(operation, depth, account_id, wire, schema)
        facts = {}
        for raw in self._protocol.decode_funding_page(depth, reply):
            fact = funding_fact_fixture(depth, raw)
            if fact is None or not start_ms <= fact.occurred_at * 1000 <= end_ms:
                raise AttributionBlocked("private_funding_fact_outside_window")
            if fact.reference in facts and facts[fact.reference] != fact:
                raise AttributionBlocked("private_funding_duplicate_conflict")
            facts[fact.reference] = fact
        return tuple(sorted(facts.values(), key=lambda fact: (fact.occurred_at, fact.reference)))

    def order(self, operation, depth, account_id, intent, *, account=None, venue_order_id=None, fx=None,
              minimum_fx=None, plan_position_base=None):
        if operation not in ORDER_OPERATIONS:
            raise AttributionBlocked("unsupported_private_order_operation")
        self._check(operation, depth, account_id, intent)
        verified = self._accounts.get(depth.market.symbol)
        if verified is None or not 0 <= self._clock() / 1000 - float(verified.observed_at) <= 5:
            raise AttributionBlocked("private_account_proof_missing")
        persisted_venue_id = intent.get("venue_order_id")
        if venue_order_id is not None and venue_order_id != (persisted_venue_id or self._known_orders.get(intent["id"])):
            raise AttributionBlocked("private_order_reference_mismatch")
        if operation == "submit":
            if (account is not verified or intent.get("state") != "PENDING" or persisted_venue_id is not None
                    or intent["id"] in self._submitted):
                raise AttributionBlocked("private_submit_without_pending_authority")
            if plan_position_base is not None:
                account = replace(account, plan_position_base=plan_position_base)
            template = submit_fixture(depth, intent, account, now=self._clock() / 1000, fx=fx,
                                      minimum_fx=minimum_fx)
        elif operation == "fills":
            template = fill_history_fixture(depth, venue_order_id=venue_order_id, persisted_client_id=intent["id"])
        else:
            if operation == "cancel" and (intent.get("state") != "CANCEL_PENDING" or not venue_order_id):
                raise AttributionBlocked("private_cancel_without_known_authority")
            template = order_reference_fixture(depth, operation, venue_order_id=venue_order_id,
                                               persisted_client_id=intent["id"])
        wire, schema = self._protocol.sign_template(
            self.grant.scope, depth, template, self._binding.material, now_ms=self._stamp(),
        )
        try:
            reply = self._send(operation, depth, account_id, wire, schema, intent)
        except CaptureResponseMissing:
            if operation == "submit":
                self._submitted.add(intent["id"])
            raise
        if operation == "submit":
            self._submitted.add(intent["id"])
        if operation == "query":
            report = order_report_fixture(depth, reply, intent=intent, venue_order_id=venue_order_id)
            if report is not None:
                self._known_orders[intent["id"]] = report.venue_order_id
            return report
        return reply
