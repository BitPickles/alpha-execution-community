"""Fresh, disposable account books and a synthetic signing provider. No network transport."""
from copy import deepcopy
import json
from pathlib import Path
from secrets import token_hex
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest

from account_center.contracts import FRESH_FOR
from account_center.service import AccountCenter
from account_center.vault import WorkbenchCredentialEnvelope
from experiments.openai_arbitrage.workspace_binding import credential_identity, credential_proof
from monitoring.auth import Principal
from monitoring.contracts import Problem, now_ms


OWNER = Principal("synthetic-local-owner", "owner")
VENUES = ("gate", "bitget")


class SyntheticVault:
    def __init__(self):
        self.codec = WorkbenchCredentialEnvelope(bytes.fromhex(token_hex(32)))

    def seal(self, clear, context):
        return self.codec.seal(context.hex(), clear)

    def unseal(self, blob, context):
        return self.codec.unseal(context.hex(), blob)


class LiveEvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.offset = 0
        self.clock = lambda: now_ms() + self.offset
        self.vault = SyntheticVault()
        self.calls = []
        self.data = {}
        self.keys = {}
        self.legs = []
        self.center = self.reopen()
        for venue in VENUES:
            profile = "standard" if venue == "gate" else "unified"
            account = self.center.add_account(OWNER, {"venue": venue, "profile": profile, "name": "模拟 " + venue})
            aid = account["account"]["id"]
            synthetic = {"apiKey": token_hex(20), "secret": token_hex(32)}
            if venue == "bitget":
                synthetic["passphrase"] = token_hex(12)
            self.keys[venue] = synthetic
            scope = ({"coverage": "SPOT_PAIR_ALLOWLIST", "restricted": True, "ip_bound": True,
                      "pairs": ["TEST_USDT"]} if venue == "gate"
                     else {"coverage": "UTA_TRADING", "restricted": True})
            self.data[venue] = {
                "identity": {"uid": str(2**60 + int(token_hex(6), 16)), "parent_uid": None, "kind": "main"},
                "permissions": {"read": "allowed", "trade": "allowed", "transfer": "unknown" if venue == "bitget" else "denied",
                                "withdraw": "denied", "source": "Gate /api/v4/account/main_keys" if venue == "gate"
                                else "Bitget /api/v3/account/info"},
                "verification_checks": {"authenticated": True, "permissions": "OK",
                                        "balances": {"spot" if venue == "gate" else "unified": "OK"},
                                        "positions": {"perpetual": "PERMISSION_DENIED"},
                                        "trade": {"spot": "allowed", "perpetual": "denied"}, "live_scope": scope},
                "wallets": [], "positions": [], "warnings": [],
            }
            cid = self.center.add_credential(OWNER, aid, {"materials": synthetic, "label": "合成测试",
                                                         "purpose": "STRATEGY_REFERENCE"})["credentials"][0]["id"]
            self.legs.append({"accountId": aid, "credentialId": cid, "generation": 1, "venue": venue,
                              "product": "SPOT", "symbol": "TEST_USDT" if venue == "gate" else "TESTUSDT"})

    def reopen(self):
        def provider(venue, profile, materials, *, operation):
            self.assertEqual(operation, "verify")
            self.assertEqual(materials, self.keys[venue])
            self.calls.append(venue)
            return deepcopy(self.data[venue])
        return AccountCenter(self.directory, mode="PRIVATE_READONLY", auth=None, provider=provider,
                             strategies=list, valuation=lambda *args: {}, clock=self.clock, vault=self.vault)

    def retest(self, leg):
        return self.center.change_credential(OWNER, leg["accountId"], leg["credentialId"], "verify", {})

    def evidence(self, leg, **changes):
        actual = leg | changes
        return self.center.live_leg_evidence(actual["accountId"], actual["credentialId"], actual["product"],
                                             symbol=actual["symbol"], venue=actual["venue"],
                                             credential_version=actual["generation"])

    def test_legacy_prepared_scope_migrates_only_proven_current_versions(self):
        legacy,never_prepared='7b'*32,'83'*32
        with self.center.store.connect(write=True) as db:
            db.execute('DROP TABLE prepared_credential_scopes')
            db.execute('UPDATE credentials SET live_prepared_scope=?',(legacy,))
            db.execute('PRAGMA user_version=6')
        self.center=self.reopen()
        received=[]
        read=lambda scope:self.center.handoff_live_legs(self.legs,challenge=scope,original_read=True,
                                                        install=lambda keys,_:received.append(set(keys)))
        read(legacy)
        with self.assertRaises(Problem):
            read(never_prepared)
        self.center.handoff_live_legs(self.legs,challenge=never_prepared,install=lambda *_:None)
        self.center=self.reopen()
        read(legacy)
        read(never_prepared)
        self.assertEqual(received,[set(VENUES)]*3)
        leg=self.legs[0]
        self.center.change_credential(OWNER,leg['accountId'],leg['credentialId'],'replace',{'materials':self.keys[leg['venue']]})
        self.legs[0]=dict(leg,generation=leg['generation']+1)
        for old in (legacy,never_prepared):
            with self.assertRaises(Problem):
                read(old)

    def test_draft_retest_pins_generation_and_account_screen_uses_the_same_expiry(self):
        gate = self.legs[0]
        self.offset += FRESH_FOR + 1000
        old = self.center.detail(gate['accountId'])['credentials'][0]
        self.assertEqual(old['generation'], gate['generation'])
        self.assertEqual(old['live_verification']['state'], 'CURRENT')
        self.assertEqual(old['live_verification']['valid_until'], self.evidence(gate)['validUntilMs'])
        calls = len(self.calls)
        for changed in [dict(generation=2), dict(venue='bitget')]:
            with self.assertRaises(Problem) as caught:
                self.center.verify_strategy_leg(OWNER, gate | changed)
            self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(self.calls), calls)
        self.center.verify_strategy_leg(OWNER, gate)
        fresh = self.center.detail(gate['accountId'])['credentials'][0]['live_verification']
        self.assertEqual((fresh['state'], fresh['valid_until']), ('CURRENT', self.evidence(gate)['validUntilMs']))
        self.assertEqual(len(self.calls), calls + 1)
        self.assertTrue(self.evidence(gate)['ready'])

    def test_read_projection_native_proof_and_separate_install(self):
        self.center = self.reopen()
        candidate = self.center.live_candidates()
        self.assertEqual({row["venue"] for row in candidate["accounts"]}, set(VENUES))
        self.assertTrue(all(self.evidence(leg)["ready"] for leg in self.legs))
        challenge = token_hex(32)
        with self.center.hold_live_legs(self.legs, challenge=challenge) as proofs:
            for venue in VENUES:
                identity = credential_identity(venue, self.keys[venue], self.data[venue]["identity"]["uid"])
                self.assertEqual(proofs[venue], credential_proof(venue, self.keys[venue], challenge, identity))
        called = []
        def install(keys, accounts):
            for venue in VENUES:
                self.assertEqual(keys[venue]["api_secret"], self.keys[venue]["secret"])
                self.assertEqual(accounts[venue], self.data[venue]["identity"]["uid"])
            called.append(True)
            return keys  # The private callback can never return credentials through this method.
        self.assertIsNone(self.center.handoff_live_legs(self.legs, challenge=challenge, install=install))
        self.assertEqual(called, [True])
        visible = json.dumps([candidate, [self.evidence(leg) for leg in self.legs],
                              [self.center.detail(leg["accountId"]) for leg in self.legs]])
        on_disk = b"".join(file.read_bytes() for file in self.directory.iterdir() if file.is_file())
        for venue in VENUES:
            for private in [*self.keys[venue].values(), self.data[venue]["identity"]["uid"], proofs[venue]]:
                self.assertNotIn(private, visible)
                self.assertNotIn(private.encode(), on_disk)
        self.assertCountEqual(self.calls, VENUES)

    def test_legacy_purpose_one_receipt_survives_restart_and_rejection_is_scoped(self):
        gate, bitget = self.legs
        self.offset += 30 * 86_400_000
        with self.center.store.connect(write=True) as db:
            db.execute("UPDATE credentials SET purpose='READ_ONLY' WHERE id=?", (gate["credentialId"],))
        self.center = self.reopen()
        before = self.calls[:]
        self.assertTrue(self.center.detail(gate["accountId"])["account"]["asset_query_available"])
        for _ in range(3):
            self.assertTrue(self.evidence(gate)["ready"])
            self.center.refresh_live_legs(self.legs)
        self.assertEqual(self.calls, before)
        reject = self.center.record_trade_denial
        self.assertFalse(reject(gate["accountId"], gate["credentialId"], 2, "spot","TRADE_DENIED"))
        self.assertFalse(reject(gate["accountId"], gate["credentialId"], 1, "spot","INSUFFICIENT_BALANCE"))
        for _ in range(2):
            self.assertTrue(reject(gate["accountId"], gate["credentialId"], 1, "spot","TRADE_DENIED"))
        self.assertEqual(self.evidence(gate)["trade"], "DENIED")
        self.assertTrue(self.evidence(bitget)["ready"])
        view = self.center.detail(gate["accountId"])
        self.assertEqual(sum(item["action"] == "TRADE_REJECTED" for item in view["audit"]), 1)
        self.assertTrue(view["account"]["asset_query_available"])
        self.data["gate"]["verification_checks"].update(permissions="PERMISSION_DENIED",trade={})
        self.retest(gate)
        self.assertEqual(self.evidence(gate)["trade"], "DENIED")

    def test_normal_signing_reader_to_account_book_accepts_full_uid_and_joint_native_proof(self):
        fixture = Path(__file__).with_name("live-reader-fixture.mjs")
        def sign(venue, profile, materials, *, operation):
            body = {"request": {"venue": venue, "profile": profile, "materials": materials, "operation": operation},
                    "uid": self.data[venue]["identity"]["uid"]}
            run = subprocess.run(["node", str(fixture)], input=json.dumps(body).encode(), capture_output=True,
                                 timeout=20, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            result = json.loads(run.stdout)
            self.assertTrue(result["ok"])
            return result["result"]
        self.center.provider = sign
        # Re-test after the throttle interval, on the real local clock used by the signing reader.
        with self.center.store.connect(write=True) as db:
            db.execute("UPDATE credentials SET next_verify_at=0")
        for leg in self.legs:
            self.retest(leg)
            self.assertTrue(self.evidence(leg)["ready"])
        challenge = token_hex(32)
        with self.center.hold_live_legs(self.legs, challenge=challenge) as proofs:
            for venue in VENUES:
                full_uid = self.data[venue]["identity"]["uid"]
                identity = credential_identity(venue, self.keys[venue], full_uid)
                self.assertEqual(proofs[venue], credential_proof(venue, self.keys[venue], challenge, identity))

    def test_each_evidence_and_generation_can_block_separately(self):
        gate, other = self.legs
        self.assertFalse(self.evidence(gate, symbol="ANOTHER_USDT")["ready"])
        self.assertFalse(self.evidence(gate, venue="bitget")["ready"])
        self.assertEqual(self.evidence(gate, credentialId=other["credentialId"])["blockers"][0]["code"], "CREDENTIAL_MISSING")
        self.assertFalse(self.evidence(gate, generation=2)["ready"])
        self.offset += FRESH_FOR
        self.assertTrue(self.evidence(gate)["ready"])
        check = self.data["gate"]["verification_checks"]
        check.pop("live_scope")
        check["permissions"] = "PERMISSION_DENIED"
        self.data["gate"]["permissions"]["source"] = None
        self.retest(gate)
        evidence = self.evidence(gate)
        self.assertEqual((evidence["identity"], evidence["read"], evidence["trade"], evidence["ready"]),
                         ("VERIFIED", "VERIFIED", "UNKNOWN", True))
        self.assertEqual(evidence["blockers"], [])
        self.offset += 6000
        self.data["bitget"]["verification_checks"]["balances"]["unified"] = "PERMISSION_DENIED"
        self.retest(other)
        evidence = self.evidence(other)
        self.assertEqual((evidence["identity"], evidence["read"], evidence["trade"], evidence["ready"]),
                         ("VERIFIED", "DENIED", "VERIFIED", False))
        self.offset += 6000
        self.data["bitget"]["identity"]["uid"] = str(int(token_hex(9),16))
        self.retest(other)
        self.assertEqual(self.evidence(other)["identity"], "DENIED")

    def test_saved_receipts_are_reusable_but_invalid_clock_or_missing_identity_blocks(self):
        leg = self.legs[1]
        checks = self.data["bitget"]["verification_checks"]
        self.offset += 6000
        checks["scope_at"] = self.clock() - FRESH_FOR
        self.retest(leg)
        self.assertTrue(self.evidence(leg)["ready"])
        self.offset += 6000
        checks["scope_at"] = self.clock() + FRESH_FOR
        self.retest(leg)
        self.assertFalse(self.evidence(leg)["ready"])
        self.offset += 6000
        checks.pop("scope_at")
        checks["live_scope"]["restricted"] = False
        self.retest(leg)
        self.assertTrue(self.evidence(leg)["ready"])
        with self.center.store.connect(write=True) as db:
            db.execute("UPDATE credentials SET verification_checks=NULL WHERE id=?", (leg["credentialId"],))
        self.assertFalse(self.evidence(leg)["ready"])

    def test_explicit_read_only_blocks_even_when_fund_permissions_are_unknown(self):
        leg = self.legs[1]
        reply = self.data["bitget"]
        reply["warnings"].append("FUND_SCOPE_UNCONFIRMED")
        reply["permissions"].update(trade="denied", withdraw="unknown")
        reply["verification_checks"]["trade"].update(spot="denied", perpetual="denied")
        reply["verification_checks"]["live_scope"]["restricted"] = False
        self.offset += 6000
        self.retest(leg)
        evidence = self.evidence(leg)
        self.assertEqual((evidence["read"], evidence["trade"], evidence["ready"]), ("VERIFIED", "DENIED", False))
        self.assertEqual([item["code"] for item in evidence["blockers"]], ["TRADE_DENIED"])

    def test_revoke_waits_for_persisted_lease_after_confirmation_disconnect(self):
        gate = self.legs[0]
        expiry = self.clock() + 360
        with self.assertRaises(ConnectionError):
            with self.center.hold_live_legs(self.legs, challenge=token_hex(32), lease_until_ms=expiry):
                raise ConnectionError("synthetic local acknowledgement lost")
        self.center = self.reopen()
        self.center.change_credential(OWNER, gate["accountId"], gate["credentialId"], "disable", {})
        self.assertGreaterEqual(self.clock(), expiry)
        self.assertFalse(self.evidence(gate)["ready"])
        with self.assertRaises(Problem):
            with self.center.hold_live_legs(self.legs, challenge=token_hex(32)):
                self.fail()

    def test_confirm_fences_replace_and_renewal_does_not_probe_a_new_version(self):
        gate, other = self.legs
        started, finished = Event(), Event()
        old = self.keys["gate"]
        updated = {**old, "secret": token_hex(32)}
        def replace():
            started.set()
            self.center.change_credential(OWNER, gate["accountId"], gate["credentialId"], "replace", {"materials": updated})
            finished.set()
        with self.center.hold_live_legs(self.legs, challenge=token_hex(32)):
            updater = Thread(target=replace)
            updater.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(finished.wait(.07))
        updater.join(2)
        self.assertTrue(finished.is_set())
        self.offset += FRESH_FOR
        self.center.refresh_live_legs(self.legs)
        self.assertCountEqual(self.calls, VENUES)
        self.assertFalse(self.evidence(gate)["ready"])
        self.keys["gate"] = updated
        self.retest(gate)
        current = gate | {"generation": 2}
        self.retest(other)
        with self.center.hold_live_legs([current, other], challenge=token_hex(32), lease_until_ms=self.clock()+240):
            pass
        self.center.refresh_live_legs([current, other])
        self.assertEqual(len(self.calls), 4)
        self.offset += FRESH_FOR - 40_000
        self.center.refresh_live_legs([current, other])
        self.assertEqual(len(self.calls), 4)

    def test_deleting_or_moving_account_evidence_cannot_install_another_identity(self):
        gate, bitget = self.legs
        with self.center.store.connect(write=True) as db:
            db.execute("UPDATE credentials SET live_principal=(SELECT live_principal FROM credentials WHERE id=?) WHERE id=?",
                       (bitget["credentialId"], gate["credentialId"]))
        with self.assertRaises(Problem):
            self.center.handoff_live_legs(self.legs, challenge=token_hex(32), install=lambda *args: self.fail())
        self.center.delete_account(OWNER, gate["accountId"], {})
        self.assertFalse(self.evidence(gate)["ready"])
        self.assertEqual(self.evidence(gate)["href"], "#accounts")

    def test_preparation_and_idle_runtime_reuse_saved_receipts_across_restarts(self):
        gate, bitget = self.legs
        aid, cid = gate["accountId"], gate["credentialId"]
        extra = self.center.add_credential(OWNER, aid, {"label": "未选", "purpose": "STRATEGY_REFERENCE",
                                                       "materials": self.keys["gate"]})["credentials"]
        sibling = gate | {"credentialId": next(row["id"] for row in extra if row["id"] != cid)}
        def cancelled(*args):
            raise ConnectionError("synthetic cancelled installer")
        with self.assertRaises(ConnectionError):
            self.center.handoff_live_legs(self.legs, challenge=token_hex(32), install=cancelled)
        self.center = self.reopen()
        self.offset += FRESH_FOR - 20_000
        self.center.refresh_live_legs(self.legs)
        self.assertEqual(len(self.calls), 3)
        self.center.handoff_live_legs(self.legs, challenge=token_hex(32), install=lambda *args: None)
        self.center = self.reopen()
        self.center.refresh_live_legs(self.legs)
        self.assertEqual(len(self.calls), 3)
        self.offset += FRESH_FOR - 20_000
        self.center.refresh_live_legs([sibling, bitget])
        self.assertEqual(self.calls[3:], [])
        self.center.change_credential(OWNER, aid, cid, "disable", {})
        self.center.refresh_live_legs(self.legs)
        self.assertEqual(len(self.calls), 3)
