from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

try:
    from .crypto import DataEncryptor
    from .server import create_server, default_database_path
except ImportError:
    from crypto import DataEncryptor
    from server import create_server, default_database_path


class DispatcherServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_directory.name) / "test.sqlite3"
        self.server = create_server("127.0.0.1", 0, database_path, "test-key")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp_directory.cleanup()

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        authorized: bool = True,
        api_key: str = "test-key",
    ) -> tuple[int, dict]:
        body = None if payload is None else json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["X-API-Key"] = api_key
        request = urllib.request.Request(
            self.base_url + path, data=body, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_health_does_not_require_authentication(self) -> None:
        status, payload = self.request("GET", "/health", authorized=False)
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["tls"])

    def test_delivery_journal_http_conflicts_and_preview(self) -> None:
        status, mission = self.request(
            "POST",
            "/api/v1/missions",
            {
                "name": "Journal API",
                "delivery": {
                    "orderReference": "A-1",
                    "payloadMassKg": 1,
                    "routeDraft": {
                        "scenario": "round_trip",
                        "warehouseSite": "W",
                        "deliverySite": "D",
                    },
                },
            },
        )
        self.assertEqual(status, 201)
        path = f"/api/v1/missions/{mission['id']}/delivery"
        operation = {"state": "validated", "requestId": "a", "expectedRevision": 0}
        self.assertEqual(
            self.request("POST", path + "/transitions", operation, authorized=False)[0], 401
        )
        self.assertEqual(self.request("POST", path + "/transitions", operation)[0], 201)
        self.assertEqual(self.request("POST", path + "/transitions", operation)[0], 200)
        self.assertEqual(
            self.request("POST", path + "/transitions", {**operation, "requestId": "b"})[0], 409
        )
        self.assertEqual(
            self.request("PATCH", f"/api/v1/missions/{mission['id']}", {"delivery": None})[0], 409
        )
        status, progress = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(progress["revision"], 1)
        status, preview = self.request("GET", f"/api/v1/missions/{mission['id']}/scenario-preview")
        self.assertEqual(status, 200)
        self.assertFalse(preview["commandsSent"])
        self.assertEqual(
            self.request("POST", "/api/v1/missions/999/delivery/transitions", operation)[0], 404
        )

    def test_dashboard_is_served(self) -> None:
        with urllib.request.urlopen(self.base_url + "/", timeout=2) as response:
            content = response.read().decode("utf-8")
        self.assertEqual(response.status, 200)
        self.assertIn("FlyCam", content)
        self.assertIn("диспетчерский центр", content)

    def test_monitor_assets_are_public_but_data_and_other_files_are_not(self) -> None:
        for path, mime in (
            ("/monitor", "text/html"),
            ("/monitor.css", "text/css"),
            ("/monitor.js", "text/javascript"),
            ("/export.js", "text/javascript"),
            ("/track.js", "text/javascript"),
        ):
            with self.subTest(path=path), urllib.request.urlopen(
                self.base_url + path, timeout=2
            ) as response:
                self.assertEqual(response.headers.get_content_type(), mime)
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertIn("connect-src 'self'", response.headers["Content-Security-Policy"])
                self.assertTrue(response.read())
        for kind in ("telemetry", "events", "detections"):
            path = f"/api/v1/{kind}?vehicleId=1"
            self.assertEqual(self.request("GET", path, authorized=False)[0], 401)
        self.assertEqual(self.request("GET", "/server.py")[0], 404)

    def test_database_path_can_be_configured_from_environment(self) -> None:
        configured_path = Path(self.temp_directory.name) / "configured.sqlite3"
        with patch.dict(os.environ, {"FLYCAM_DB": str(configured_path)}):
            self.assertEqual(default_database_path(), configured_path)

    def test_api_requires_key(self) -> None:
        status, payload = self.request("GET", "/api/v1/vehicles", authorized=False)
        self.assertEqual(status, 401)
        self.assertIn("API key", payload["error"])

        status, audit_payload = self.request("GET", "/api/v1/security/audit?limit=10")
        self.assertEqual(status, 200)
        self.assertEqual(audit_payload["audit"][0]["outcome"], "denied")
        self.assertNotIn("test-key", json.dumps(audit_payload))

    def test_telemetry_round_trip(self) -> None:
        telemetry = {
            "vehicleId": 1,
            "latitude": 43.2389,
            "longitude": 76.8897,
            "altitude": 121.5,
            "flightMode": "Mission",
            "flying": True,
            "armed": True,
        }
        status, payload = self.request("POST", "/api/v1/telemetry", telemetry)
        self.assertEqual(status, 202)
        self.assertTrue(payload["accepted"])

        status, payload = self.request("GET", "/api/v1/vehicles")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["vehicles"]), 1)
        self.assertEqual(payload["vehicles"][0]["vehicleId"], 1)
        self.assertRegex(payload["serverTime"], r"T\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertGreaterEqual(payload["serverTime"], payload["vehicles"][0]["receivedAt"])

    def test_history_uses_server_utc_and_limits_after_filtering(self) -> None:
        path = "/api/v1/telemetry"
        for vehicle, second, height in ((1, 0, 2), (1, 1, 5), (1, 1, 6), (2, 1, 7), (1, 2, 9)):
            now = f"2026-12-16T10:00:0{second}.100Z"
            data = {"vehicleId": vehicle, "relativeAltitude": height, "receivedAt": "spoofed"}
            with patch(f"{create_server.__module__}.utc_now", return_value=now):
                self.assertEqual(self.request("POST", path, data)[0], 202)

        path += "?vehicleId=1"
        status, legacy = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual([p["relativeAltitude"] for p in legacy["telemetry"]], [9, 6, 5, 2])
        self.assertEqual(legacy["limit"], 300)
        self.assertFalse(legacy["truncated"])
        self.assertEqual(legacy["telemetry"][0]["receivedAt"], "2026-12-16T10:00:02.100Z")

        period = path + "&from=2026-12-16T10:00:01.1Z&to=2026-12-16T10:00:01.100Z"
        _, exact = self.request("GET", period + "&limit=2")
        self.assertEqual([p["relativeAltitude"] for p in exact["telemetry"]], [6, 5])
        self.assertFalse(exact["truncated"])
        _, recent = self.request("GET", period + "&limit=1")
        self.assertEqual(recent["telemetry"], exact["telemetry"][:1])
        self.assertTrue(recent["truncated"])
        _, empty = self.request("GET", path + "&from=2026-12-16T10:00:03Z&limit=9999")
        self.assertEqual(empty["telemetry"], [])
        self.assertFalse(empty["truncated"])
        self.assertEqual(empty["limit"], 5000)

    def test_history_rejects_ambiguous_or_invalid_periods(self) -> None:
        for query in (
            "from=",
            "from=2026-12-16T10:00:00Z&from=2026-12-16T10:00:01Z",
            "to=2026-02-29T09:00:00Z",
            "to=2026-12-16T09:00:00",
            "from=2026-12-16T09:00:00.1234Z",
            "from=2026-12-16T09:00:01Z&to=2026-12-16T09:00:00Z",
        ):
            with self.subTest(query=query):
                status, _ = self.request("GET", "/api/v1/telemetry?vehicleId=1&" + query)
                self.assertEqual(status, 400)

    def test_optional_telemetry_fields(self) -> None:
        path = "/api/v1/telemetry"
        data = {"groundSpeed": 0, "relativeAltitude": -2.1, "batteryPercent": 0, "linkLost": False}
        self.assertEqual(self.request("POST", path, {"vehicleId": 1, **data})[0], 202)
        _, result = self.request("GET", path + "?vehicleId=1")
        for key, value in data.items():
            self.assertEqual(result["telemetry"][0][key], value)
        for key, value in (
            ("groundSpeed", -1),
            ("relativeAltitude", "NaN"),
            ("batteryPercent", 101),
            ("batteryPercent", True),
            ("linkLost", "false"),
        ):
            with self.subTest(field=key, value=value):
                self.assertEqual(self.request("POST", path, {"vehicleId": 1, key: value})[0], 400)

    def test_encrypted_database_round_trip_and_no_plaintext_at_rest(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        database_path = Path(self.temp_directory.name) / "encrypted.sqlite3"
        encryptor = DataEncryptor({"test-2026": bytes(range(32))}, "test-2026")
        self.server = create_server(
            "127.0.0.1",
            0,
            database_path,
            "test-key",
            data_encryptor=encryptor,
            require_data_encryption=True,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

        status, health = self.request("GET", "/health", authorized=False)
        self.assertEqual(status, 200)
        self.assertTrue(health["dataAtRestEncryption"])
        self.assertEqual(health["dataEncryptionProvider"], "aes-256-gcm")
        self.assertEqual(health["activeDataKeyId"], "test-2026")

        status, _ = self.request(
            "POST",
            "/api/v1/telemetry",
            {"vehicleId": 1, "flightMode": "SecretMission", "latitude": 43.2389},
        )
        self.assertEqual(status, 202)
        status, vehicles = self.request("GET", "/api/v1/vehicles")
        self.assertEqual(status, 200)
        self.assertEqual(vehicles["vehicles"][0]["flightMode"], "SecretMission")
        received = vehicles["vehicles"][0]["receivedAt"]
        _, history = self.request("GET", f"/api/v1/telemetry?vehicleId=1&to={received}")
        self.assertEqual(history["telemetry"], vehicles["vehicles"])

        connection = sqlite3.connect(database_path)
        try:
            stored = connection.execute("SELECT payload FROM telemetry_latest").fetchone()[0]
        finally:
            connection.close()
        self.assertTrue(stored.startswith("flycam:v1:test-2026:"))
        self.assertNotIn("SecretMission", stored)

    def test_required_data_encryption_refuses_missing_key(self) -> None:
        with self.assertRaisesRegex(ValueError, "no data key"):
            create_server(
                "127.0.0.1",
                0,
                Path(self.temp_directory.name) / "required.sqlite3",
                require_data_encryption=True,
            )

    def test_multiple_vehicles_are_stored_independently(self) -> None:
        for vehicle_id, flight_mode in ((1, "Hold"), (2, "Mission"), (7, "Return")):
            status, payload = self.request(
                "POST",
                "/api/v1/telemetry",
                {"vehicleId": vehicle_id, "flightMode": flight_mode, "armed": False},
            )
            self.assertEqual(status, 202)
            self.assertTrue(payload["accepted"])

        status, payload = self.request("GET", "/api/v1/vehicles")
        self.assertEqual(status, 200)
        self.assertEqual([vehicle["vehicleId"] for vehicle in payload["vehicles"]], [1, 2, 7])

    def test_mission_create_and_update(self) -> None:
        status, mission = self.request(
            "POST",
            "/api/v1/missions",
            {"name": "Доставка №1", "origin": "База FlyCam", "destination": "Clinic"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(mission["status"], "planned")

        status, updated = self.request(
            "PATCH", f"/api/v1/missions/{mission['id']}", {"status": "assigned", "vehicleId": 1}
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["status"], "assigned")
        self.assertEqual(updated["vehicleId"], 1)

    def test_mission_rejects_invalid_vehicle_id(self) -> None:
        status, payload = self.request(
            "POST",
            "/api/v1/missions",
            {"name": "Некорректное задание", "vehicleId": 0},
        )
        self.assertEqual(status, 400)
        self.assertIn("between 1 and 255", payload["error"])

    def test_delivery_passport_api_round_trip_and_validation(self) -> None:
        passport = {
            "orderReference": "PILOT-API-1",
            "payloadMassKg": 1.2,
            "packageCount": 1,
            "handling": "ambient",
        }
        status, mission = self.request(
            "POST", "/api/v1/missions", {"name": "Delivery", "delivery": passport}
        )
        self.assertEqual(status, 201)
        self.assertEqual(mission["delivery"], passport)
        status, result = self.request("GET", "/api/v1/missions")
        self.assertEqual(status, 200)
        self.assertEqual(result["missions"][0]["delivery"], passport)
        status, _ = self.request(
            "PATCH",
            f"/api/v1/missions/{mission['id']}",
            {"delivery": {**passport, "payloadMassKg": -1}},
        )
        self.assertEqual(status, 400)
        status, updated = self.request(
            "PATCH", f"/api/v1/missions/{mission['id']}", {"status": "completed"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["delivery"], passport)
        self.assertNotIn("deliveredAt", updated)

    def test_delivery_dashboard_explains_manual_status(self) -> None:
        with urllib.request.urlopen(self.base_url + "/", timeout=2) as response:
            content = response.read().decode("utf-8")
        self.assertIn("FlyCam Delivery", content)
        self.assertIn("не доказывают получение заказа", content)
        self.assertIn('name="payloadMassKg"', content)
        self.assertNotIn("AeroScope", content)

    def test_route_draft_api_replacement_and_invalid_patch_are_atomic(self) -> None:
        passport = {
            "orderReference": "ROUTE-API-1",
            "payloadMassKg": 1.2,
            "packageCount": 1,
            "handling": "ambient",
            "cargoDimensionsCm": {"length": 20, "width": 30, "height": 40},
            "routeDraft": {
                "scenario": "round_trip",
                "warehouseSite": "STORE",
                "deliverySite": "SITE",
            },
        }
        status, mission = self.request(
            "POST", "/api/v1/missions", {"name": "Route", "delivery": passport}
        )
        self.assertEqual(status, 201)
        self.assertEqual(mission["delivery"], passport)
        url = f"/api/v1/missions/{mission['id']}"
        updated_passport = {
            **passport,
            "routeDraft": {
                **passport["routeDraft"],
                "scenario": "three_point",
                "startSite": "DEPOT",
            },
        }
        status, mission = self.request("PATCH", url, {"delivery": updated_passport})
        self.assertEqual(status, 200)
        self.assertEqual(mission["delivery"], updated_passport)
        invalid = {**passport, "routeDraft": {**passport["routeDraft"], "scenario": "one_way"}}
        status, _ = self.request("PATCH", url, {"name": "Must not persist", "delivery": invalid})
        self.assertEqual(status, 400)
        _, data = self.request("GET", "/api/v1/missions")
        saved = next(item for item in data["missions"] if item["id"] == mission["id"])
        self.assertEqual(saved["name"], "Route")
        self.assertEqual(saved["delivery"], updated_passport)
        status, saved = self.request("PATCH", url, {"status": "completed"})
        self.assertEqual(status, 200)
        self.assertEqual(saved["delivery"], updated_passport)
        self.assertNotIn("deliveredAt", saved)

    def test_event_round_trip(self) -> None:
        status, created = self.request(
            "POST",
            "/api/v1/events",
            {"eventType": "cargo-bay", "event": "open-acknowledged", "vehicleId": 1},
        )
        self.assertEqual(status, 201)
        self.assertEqual(created["event"], "open-acknowledged")

        status, payload = self.request("GET", "/api/v1/events?limit=10")
        self.assertEqual(status, 200)
        self.assertEqual(payload["events"][0]["eventType"], "cargo-bay")

    def test_event_rejects_invalid_vehicle_id(self) -> None:
        status, payload = self.request(
            "POST",
            "/api/v1/events",
            {"eventType": "cargo-bay", "vehicleId": 1.5},
        )
        self.assertEqual(status, 400)
        self.assertIn("must be an integer", payload["error"])

    def test_activity_filters_vehicle_and_time_before_limit(self) -> None:
        for kind, fields in (
            ("events", {"event": "test"}),
            ("detections", {"objectClass": "car", "confidence": 0.9}),
        ):
            with self.subTest(kind=kind):
                path = "/api/v1/" + kind
                for vehicle, second in ((3, 1), (3, 2), (8, 2), (3, 3)):
                    now = f"2026-12-16T10:00:0{second}.000Z"
                    data = {"vehicleId": vehicle, "receivedAt": "invalid", "id": -1, **fields}
                    with patch(f"{create_server.__module__}.utc_now", return_value=now):
                        status, posted = self.request("POST", path, data)
                    self.assertEqual(status, 201)
                    if kind == "events":
                        self.assertEqual(posted["receivedAt"], now)
                        self.assertGreater(posted["id"], 0)
                    else:
                        self.assertGreater(posted["detectionIds"][0], 0)
                query = path + "?vehicleId=3&limit=1&to=2026-12-16T10:00:02Z"
                _, result = self.request("GET", query)
                self.assertTrue(result["truncated"])
                self.assertEqual(len(result[kind]), 1)
                row = result[kind][0]
                self.assertEqual(row["vehicleId"], 3)
                self.assertEqual(row["receivedAt"], "2026-12-16T10:00:02.000Z")
                self.assertGreater(row["id"], 0)
                _, result = self.request("GET", query + "&from=2026-12-16T10:00:02Z")
                self.assertFalse(result["truncated"])
                self.assertEqual(result[kind], [row])

    def test_detections_skip_stale_or_disconnected_vehicle_position(self) -> None:
        for vehicle, second, lost in ((1, 0, False), (2, 11, True)):
            location = {"latitude": 43.2, "longitude": 76.9, "altitude": 100}
            data = {"vehicleId": vehicle, "linkLost": lost, **location}
            now = f"2026-12-16T10:00:{second:02d}.000Z"
            with patch(f"{create_server.__module__}.utc_now", return_value=now):
                self.assertEqual(self.request("POST", "/api/v1/telemetry", data)[0], 202)
        batch = [{"vehicleId": n, "objectClass": "car", "confidence": 0.8} for n in (1, 2)]
        path = "/api/v1/detections"
        with patch(f"{create_server.__module__}.utc_now", return_value="2026-12-16T10:00:11.000Z"):
            self.assertEqual(self.request("POST", path, {"detections": batch})[0], 201)
        _, result = self.request("GET", path)
        self.assertEqual(len(result["detections"]), 2)
        for detection in result["detections"]:
            for key in ("latitude", "longitude", "altitude", "telemetryReceivedAt"):
                self.assertNotIn(key, detection)

    def test_detection_batch_round_trip(self) -> None:
        status, _ = self.request(
            "POST",
            "/api/v1/telemetry",
            {"vehicleId": 2, "latitude": 43.2389, "longitude": 76.8897, "altitude": 120},
        )
        self.assertEqual(status, 202)
        status, accepted = self.request(
            "POST",
            "/api/v1/detections",
            {
                "detections": [
                    {
                        "vehicleId": 2,
                        "objectClass": "person",
                        "confidence": 0.93,
                        "source": "rtsp-camera-1",
                        "bbox": {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.4},
                    },
                    {
                        "vehicleId": 2,
                        "objectClass": "car",
                        "confidence": 0.88,
                    },
                ]
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(accepted["accepted"], 2)
        self.assertEqual(len(accepted["detectionIds"]), 2)

        status, payload = self.request(
            "GET", "/api/v1/detections?vehicleId=2&class=person&limit=10"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["detections"]), 1)
        self.assertEqual(payload["detections"][0]["objectClass"], "person")
        self.assertEqual(payload["detections"][0]["bbox"]["width"], 0.3)
        self.assertEqual(payload["detections"][0]["latitude"], 43.2389)
        self.assertIn("telemetryReceivedAt", payload["detections"][0])

    def test_detection_validation_rejects_invalid_bbox(self) -> None:
        status, payload = self.request(
            "POST",
            "/api/v1/detections",
            {
                "vehicleId": 1,
                "objectClass": "person",
                "confidence": 0.8,
                "bbox": {"x": 0.9, "y": 0.1, "width": 0.2, "height": 0.2},
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("frame width", payload["error"])

    def test_role_scoped_keys_enforce_least_privilege(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        database_path = Path(self.temp_directory.name) / "roles.sqlite3"
        self.server = create_server(
            "127.0.0.1",
            0,
            database_path,
            admin_key="admin-secret",
            ingest_key="ingest-secret",
            viewer_key="viewer-secret",
            operator_key="operator-secret",
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

        status, _ = self.request(
            "POST",
            "/api/v1/telemetry",
            {"vehicleId": 1},
            api_key="ingest-secret",
        )
        self.assertEqual(status, 202)
        status, _ = self.request("GET", "/api/v1/vehicles", api_key="ingest-secret")
        self.assertEqual(status, 403)
        status, _ = self.request("GET", "/api/v1/vehicles", api_key="viewer-secret")
        self.assertEqual(status, 200)
        status, _ = self.request(
            "POST",
            "/api/v1/missions",
            {"name": "Restricted mission"},
            api_key="viewer-secret",
        )
        self.assertEqual(status, 403)
        status, _ = self.request(
            "POST",
            "/api/v1/missions",
            {"name": "Operator mission"},
            api_key="operator-secret",
        )
        self.assertEqual(status, 201)
        status, audit = self.request("GET", "/api/v1/security/audit", api_key="admin-secret")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(audit["audit"]), 2)

        status, mission = self.request(
            "POST",
            "/api/v1/missions",
            {
                "name": "Role delivery",
                "delivery": {
                    "orderReference": "R-1",
                    "payloadMassKg": 1,
                    "routeDraft": {
                        "scenario": "round_trip",
                        "warehouseSite": "W",
                        "deliverySite": "D",
                    },
                },
            },
            api_key="operator-secret",
        )
        self.assertEqual(status, 201)
        path = f"/api/v1/missions/{mission['id']}/delivery"
        operation = {"state": "validated", "requestId": "role-check", "expectedRevision": 0}
        for key in ("viewer-secret", "ingest-secret"):
            self.assertEqual(
                self.request("POST", path + "/transitions", operation, api_key=key)[0], 403
            )
        self.assertEqual(
            self.request("POST", path + "/transitions", operation, api_key="operator-secret")[0],
            201,
        )
        self.assertEqual(self.request("GET", path, api_key="viewer-secret")[0], 200)
        self.assertEqual(self.request("GET", path, api_key="ingest-secret")[0], 403)

    def test_duplicate_role_keys_are_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "different key"):
            create_server(
                "127.0.0.1",
                0,
                Path(self.temp_directory.name) / "duplicate.sqlite3",
                admin_key="same-secret",
                viewer_key="same-secret",
            )

    def test_unauthenticated_network_listener_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "refusing unauthenticated"):
            create_server("0.0.0.0", 0, Path(self.temp_directory.name) / "unsafe.sqlite3")

    def test_client_certificate_requires_ca(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires --tls-ca"):
            create_server(
                "127.0.0.1",
                0,
                Path(self.temp_directory.name) / "mtls.sqlite3",
                tls_cert=Path("server.pem"),
                require_client_certificate=True,
            )


if __name__ == "__main__":
    unittest.main()
