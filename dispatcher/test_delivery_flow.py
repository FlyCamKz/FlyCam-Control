from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .crypto import DataEncryptor
from .delivery_flow import DeliveryConflict, scenario_preview, validate_transition
from .server import Database, _validate_mission


class DeliveryFlowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.db"
        self.key = DataEncryptor({"test": bytes(range(32))}, "test")
        self.db = Database(self.path, encryptor=self.key)
        self.mission = self.db.create_mission(
            _validate_mission(
                {
                    "name": "Delivery",
                    "delivery": {
                        "orderReference": "PRIVATE-ORDER-100",
                        "payloadMassKg": 2,
                        "routeDraft": {
                            "scenario": "round_trip",
                            "warehouseSite": "W",
                            "deliverySite": "D",
                        },
                    },
                }
            )
        )
        self.id = self.mission["id"]

    def move(self, state, **extra):
        revision = self.db.delivery_progress(self.id)["revision"]
        return self.db.transition_delivery(
            self.id,
            {
                "state": state,
                "expectedRevision": revision,
                "requestId": f"request-{revision}",
                **extra,
            },
            "operator",
        )

    def test_complete_delivery_needs_evidence_and_keeps_encrypted_history(self):
        for state in ("validated", "scheduled", "loaded", "in_transit", "awaiting_handover"):
            self.move(state)
        with self.assertRaises(ValueError):
            self.move("delivered")
        self.move(
            "delivered", evidence={"method": "operator_attestation", "reference": "PRIVATE-ACT-100"}
        )
        reopened = Database(self.path, encryptor=self.key).delivery_progress(self.id)
        self.assertEqual(reopened["revision"], 6)
        self.assertEqual(reopened["allowedTransitions"], [])
        self.assertEqual(reopened["state"], "delivered")
        self.assertEqual(self.db.get_mission(self.id)["status"], "planned")
        with self.db._connection() as connection:
            raw = " ".join(
                row["payload"] for row in connection.execute("SELECT payload FROM delivery_journal")
            )
        self.assertNotIn("PRIVATE-ORDER", raw)
        self.assertNotIn("PRIVATE-ACT", raw)
        self.assertNotIn('"state"', raw)

    def test_retry_is_idempotent_even_after_later_transition(self):
        original = self.move("validated")
        self.move("scheduled")
        operation = original["event"]["operation"]
        repeated = self.db.transition_delivery(self.id, operation, "operator")
        self.assertTrue(repeated["replayed"])
        self.assertEqual(repeated["event"], original["event"])
        self.assertEqual(self.db.delivery_progress(self.id)["revision"], 2)
        with self.assertRaises(DeliveryConflict):
            self.db.transition_delivery(self.id, {**operation, "note": "changed"}, "operator")

    def test_concurrent_operators_cannot_overwrite_each_other(self):
        def write(index):
            try:
                self.db.transition_delivery(
                    self.id,
                    {
                        "state": "validated",
                        "expectedRevision": 0,
                        "requestId": str(index),
                    },
                    "operator",
                )
                return "ok"
            except DeliveryConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(write, range(2)))
        self.assertCountEqual(results, ["ok", "conflict"])
        self.assertEqual(self.db.delivery_progress(self.id)["revision"], 1)

    def test_skip_and_terminal_changes_rejected(self):
        with self.assertRaises(DeliveryConflict):
            self.move("loaded")
        self.move("cancelled", note="Customer cancelled")
        with self.assertRaises(DeliveryConflict):
            self.move("validated")
        self.assertEqual(self.db.delivery_progress(self.id)["revision"], 1)

    def test_return_flow_and_passport_lock(self):
        for state in ("validated", "scheduled", "loaded", "in_transit"):
            self.move(state)
        with self.assertRaises(ValueError):
            self.move("returning")
        self.move("returning", note="Delivery area occupied")
        self.move("returned", note="Warehouse accepted cargo")
        with self.assertRaises(DeliveryConflict):
            self.db.update_mission(self.id, {"delivery": None, "name": "Must not be saved"})
        self.assertEqual(self.db.get_mission(self.id)["name"], "Delivery")
        self.assertEqual(self.db.delivery_progress(self.id)["state"], "returned")

    def test_scenario_preview_covers_three_routes_without_commands(self):
        for scenario, extra, start, finish in (
            ("round_trip", {}, "W", "W"),
            ("one_way", {"landingSite": "L"}, "W", "L"),
            ("three_point", {"startSite": "S"}, "S", "S"),
        ):
            preview = scenario_preview(
                {"scenario": scenario, "warehouseSite": "W", "deliverySite": "D", **extra}
            )
            self.assertFalse(preview["commandsSent"])
            self.assertEqual(preview["steps"][0]["site"], start)
            self.assertEqual(preview["steps"][-1], {"action": "land", "site": finish})
            self.assertIn({"action": "load", "site": "W"}, preview["steps"])

    def test_invalid_transition_payloads(self):
        base = {"state": "validated", "expectedRevision": 0, "requestId": "unique"}
        for patch in (
            {"state": []},
            {"expectedRevision": True},
            {"expectedRevision": -1},
            {"requestId": ""},
            {"requestId": "a\nb"},
            {"state": "delivered"},
            {"evidence": {}},
            {"unsupported": 1},
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_transition({**base, **patch})
        self.assertEqual(json.loads(json.dumps(validate_transition(base))), base)
