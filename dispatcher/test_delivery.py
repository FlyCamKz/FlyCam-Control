from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from .crypto import DataEncryptor
from .server import Database, _validate_mission


class DeliveryPassportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "delivery.sqlite3"
        self.passport = {
            "orderReference": "PILOT-001",
            "payloadMassKg": 1.25,
            "packageCount": 1,
            "handling": "chilled",
        }

    def test_round_trip_update_and_restart(self) -> None:
        database = Database(self.path)
        created = database.create_mission(
            _validate_mission({"name": "Pilot", "delivery": self.passport})
        )
        self.assertEqual(created["delivery"], self.passport)
        database.update_mission(created["id"], {"status": "completed"})
        reopened = Database(self.path).get_mission(created["id"])
        self.assertEqual(reopened["delivery"], self.passport)
        self.assertNotIn("deliveredAt", reopened)
        replacement = {**self.passport, "handling": "ambient"}
        updated = database.update_mission(
            created["id"], _validate_mission({"delivery": replacement}, partial=True)
        )
        self.assertEqual(updated["delivery"], replacement)
        self.assertEqual(Database(self.path).list_missions()[0]["delivery"], replacement)
        cleared = database.update_mission(created["id"], {"delivery": None})
        self.assertIsNone(cleared["delivery"])

    def test_legacy_database_migration_is_additive_and_repeatable(self) -> None:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "CREATE TABLE missions (id INTEGER PRIMARY KEY, created_at TEXT, updated_at TEXT, "
                "name TEXT, status TEXT, vehicle_id INTEGER, origin TEXT, destination TEXT, "
                "scheduled_at TEXT, notes TEXT)"
            )
            connection.execute(
                "INSERT INTO missions (id, name, status, notes) VALUES (1, 'Legacy', 'planned', 'Keep me')"
            )
        for _ in range(2):
            legacy = Database(self.path).get_mission(1)
            self.assertEqual(legacy["name"], "Legacy")
            self.assertEqual(legacy["notes"], "Keep me")
            self.assertIsNone(legacy["delivery"])

    def test_passport_is_encrypted_when_data_encryption_is_enabled(self) -> None:
        self.passport["cargoDimensionsCm"] = {"length": 20, "width": 30, "height": 40}
        self.passport["routeDraft"] = {
            "scenario": "round_trip",
            "warehouseSite": "WAREHOUSE",
            "deliverySite": "SITE",
        }
        encryptor = DataEncryptor({"pilot-key": bytes(range(32))}, "pilot-key")
        database = Database(self.path, encryptor=encryptor)
        created = database.create_mission({"name": "Pilot", "delivery": self.passport})
        database.update_mission(created["id"], {"delivery": self.passport})
        self.assertEqual(
            Database(self.path, encryptor=encryptor).get_mission(created["id"])["delivery"],
            self.passport,
        )
        with closing(sqlite3.connect(self.path)) as connection:
            stored = connection.execute("SELECT delivery FROM missions").fetchone()[0]
        self.assertTrue(stored.startswith("flycam:v1:pilot-key:"))
        self.assertNotIn("PILOT-001", stored)
        self.assertEqual(
            json.loads(encryptor.decrypt_text(stored, context="missions.delivery")), self.passport
        )

    def test_defaults_and_trimmed_reference(self) -> None:
        result = _validate_mission(
            {
                "name": "Pilot",
                "delivery": {
                    "orderReference": "  TEST-1  ",
                    "payloadMassKg": 1,
                },
            }
        )["delivery"]
        self.assertEqual(
            result,
            {
                "orderReference": "TEST-1",
                "payloadMassKg": 1.0,
                "packageCount": 1,
                "handling": "ambient",
            },
        )

    def test_invalid_passports_are_rejected(self) -> None:
        invalid = [False, [], "order", {}, {**self.passport, "deliveredAt": "now"}]
        for field, values in (
            ("orderReference", [None, 123, "", " " * 20, "x" * 101, "A\nB"]),
            ("payloadMassKg", [None, True, "1.5", 0, -1, float("nan"), float("inf"), 10**400]),
            ("packageCount", [True, 0, -1, 101, 1.5, "2", None]),
            ("handling", [None, [], {}, "unknown"]),
        ):
            invalid.extend({**self.passport, field: value} for value in values)
        for passport in invalid:
            with self.subTest(passport=passport), self.assertRaises(ValueError):
                _validate_mission({"name": "Pilot", "delivery": passport})

    def test_legacy_payload_is_still_accepted(self) -> None:
        created = Database(self.path).create_mission(_validate_mission({"name": "Legacy API"}))
        self.assertIsNone(created["delivery"])

    def test_all_scenarios_and_dimensions_survive_restart(self) -> None:
        for scenario, extra in (
            ("round_trip", {}),
            ("one_way", {"landingSite": "LAND"}),
            ("three_point", {"startSite": "DEPOT"}),
        ):
            with self.subTest(scenario=scenario):
                draft = {
                    "scenario": scenario,
                    "warehouseSite": "  STORE  ",
                    "deliverySite": "SITE",
                    **extra,
                }
                passport = {
                    **self.passport,
                    "routeDraft": draft,
                    "cargoDimensionsCm": {"length": 20, "width": 30, "height": 40},
                }
                created = Database(self.path).create_mission(
                    _validate_mission({"name": "Scenario", "delivery": passport})
                )
                saved = Database(self.path).get_mission(created["id"])["delivery"]
                self.assertEqual(saved["routeDraft"], {**draft, "warehouseSite": "STORE"})
                self.assertEqual(saved["cargoDimensionsCm"], passport["cargoDimensionsCm"])
                self.assertNotIn("approved", saved)

    def test_incomplete_or_invalid_dimensions_are_rejected(self) -> None:
        dimensions = {"length": 20, "width": 30, "height": 40}
        invalid = [
            None,
            [],
            "20x30x40",
            {},
            {"length": 20, "width": 30},
            {**dimensions, "unit": "cm"},
        ]
        for axis in dimensions:
            invalid.extend(
                {**dimensions, axis: value}
                for value in [None, True, "20", 0, -1, float("nan"), float("inf"), 10**400]
            )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                _validate_mission(
                    {"name": "Size", "delivery": {**self.passport, "cargoDimensionsCm": value}}
                )

    def test_invalid_itineraries_do_not_silently_change_scenario(self) -> None:
        draft = {"scenario": "round_trip", "warehouseSite": "STORE", "deliverySite": "SITE"}
        invalid = [
            None,
            [],
            "route",
            {},
            {**draft, "scenario": []},
            {**draft, "scenario": "unknown"},
            {**draft, "scenario": "one_way"},
            {**draft, "scenario": "three_point"},
            {**draft, "landingSite": "LAND"},
            {**draft, "autoRelease": True},
            {"scenario": "round_trip", "warehouseSite": "STORE"},
        ]
        for field in ("warehouseSite", "deliverySite"):
            invalid.extend(
                {**draft, field: value} for value in [None, 1, [], "", "  ", "x" * 101, "A\nB"]
            )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                _validate_mission(
                    {"name": "Route", "delivery": {**self.passport, "routeDraft": value}}
                )

    def test_record_format_does_not_invent_aircraft_performance_limits(self) -> None:
        passport = {
            **self.passport,
            "payloadMassKg": 12,
            "cargoDimensionsCm": {"length": 50, "width": 50, "height": 50},
        }
        # These values are metadata; eligibility belongs to an approved aircraft profile.
        saved = _validate_mission({"name": "Unapproved load", "delivery": passport})["delivery"]
        self.assertEqual(saved["payloadMassKg"], 12)
        self.assertNotIn("eligible", saved)


if __name__ == "__main__":
    unittest.main()
