#!/usr/bin/env python3
"""FlyCam read-only flight telemetry and mission dispatcher service."""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import sqlite3
import ssl
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

if TYPE_CHECKING:
    from collections.abc import Iterator

try:
    from .crypto import DataEncryptor, encryptor_from_environment
    from .delivery_flow import TRANSITIONS, DeliveryConflict, scenario_preview, validate_transition
except ImportError:
    from crypto import DataEncryptor, encryptor_from_environment
    from delivery_flow import TRANSITIONS, DeliveryConflict, scenario_preview, validate_transition

LOGGER = logging.getLogger("flycam.dispatcher")
MAX_REQUEST_BYTES = 1024 * 1024
MISSION_STATUSES = {"planned", "assigned", "in_progress", "completed", "cancelled"}
ROLE_PERMISSIONS = {
    "viewer": frozenset({"read"}),
    "ingest": frozenset({"ingest"}),
    "operator": frozenset({"read", "mission"}),
    "admin": frozenset({"read", "ingest", "mission", "admin"}),
}
DETECTION_CLASS_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_DETECTIONS_PER_REQUEST = 100
MAX_DETECTION_TELEMETRY_AGE = timedelta(seconds=10)
UTC_BOUND = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?Z")
WEB_ASSETS = {
    "/": ("index.html", "text/html"),
    "/monitor": ("monitor.html", "text/html"),
    "/monitor.js": ("monitor.js", "text/javascript"),
    "/export.js": ("export.js", "text/javascript"),
    "/track.js": ("track.js", "text/javascript"),
    "/monitor.css": ("monitor.css", "text/css"),
}


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _time_bound(query: dict[str, list[str]], name: str) -> str | None:
    """Normalize bounds to SQLite's fixed-width received_at representation."""
    if name not in query:
        return None
    values = query[name]
    if len(values) != 1 or not UTC_BOUND.fullmatch(values[0]):
        raise ValueError(f"{name} must be a single UTC time: YYYY-MM-DDTHH:mm:ss[.SSS]Z")
    try:
        instant = datetime.fromisoformat(values[0])
    except ValueError as error:
        raise ValueError(f"invalid UTC time for {name}") from error
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _history_filter(
    vehicle_id: int | None,
    start: str | None,
    end: str | None,
    object_class: str | None = None,
) -> tuple[str, list[Any]]:
    filters = []
    values = []
    for condition, value in (
        ("vehicle_id = ?", vehicle_id),
        ("received_at >= ?", start),
        ("received_at <= ?", end),
        ("object_class = ?", object_class),
    ):
        if value is not None:
            filters.append(condition)
            values.append(value)
    return ("WHERE " + " AND ".join(filters) if filters else ""), values


def default_database_path() -> Path:
    configured_path = os.getenv("FLYCAM_DB")
    if configured_path:
        return Path(configured_path)

    if os.name == "nt" and os.getenv("LOCALAPPDATA"):
        return (
            Path(os.environ["LOCALAPPDATA"]) / "FlyCam" / "Dispatcher" / "flycam-dispatcher.sqlite3"
        )
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "FlyCam"
            / "Dispatcher"
            / "flycam-dispatcher.sqlite3"
        )

    state_root = Path(os.getenv("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return state_root / "flycam-dispatcher" / "flycam-dispatcher.sqlite3"


def configure_logging(database_path: Path) -> None:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(database_path.parent / "flycam-dispatcher.log", encoding="utf-8")
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )


class Database:
    def __init__(
        self,
        path: Path,
        retention_days: int = 30,
        encryptor: DataEncryptor | None = None,
    ) -> None:
        self.path = path
        self.retention_days = max(1, retention_days)
        self.encryptor = encryptor
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._telemetry_insert_count = 0
        self._event_insert_count = 0
        self._detection_insert_count = 0
        self._initialize()

    @property
    def encryption_enabled(self) -> bool:
        return self.encryptor is not None

    @property
    def encryption_provider(self) -> str | None:
        return self.encryptor.provider_id if self.encryptor else None

    @property
    def active_key_id(self) -> str | None:
        return self.encryptor.active_key_id if self.encryptor else None

    def _protect(self, value: str | None, context: str) -> str | None:
        if value is None or self.encryptor is None:
            return value
        return self.encryptor.encrypt_text(value, context=context)

    def _unprotect(self, value: str | None, context: str) -> str | None:
        if value is None or self.encryptor is None:
            return value
        return self.encryptor.decrypt_text(value, context=context)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS telemetry_latest (
                    vehicle_id INTEGER PRIMARY KEY,
                    received_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telemetry_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_id INTEGER NOT NULL,
                    received_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS telemetry_history_vehicle_time
                    ON telemetry_history(vehicle_id, received_at DESC);

                CREATE TABLE IF NOT EXISTS missions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    vehicle_id INTEGER,
                    origin TEXT,
                    destination TEXT,
                    scheduled_at TEXT,
                    notes TEXT
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at TEXT NOT NULL,
                    vehicle_id INTEGER,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_time ON events(received_at DESC);
                CREATE INDEX IF NOT EXISTS events_vehicle_time
                    ON events(vehicle_id, received_at DESC);

                CREATE TABLE IF NOT EXISTS detections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at TEXT NOT NULL,
                    vehicle_id INTEGER NOT NULL,
                    object_class TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    source TEXT,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS detections_vehicle_time
                    ON detections(vehicle_id, received_at DESC);
                CREATE INDEX IF NOT EXISTS detections_class_time
                    ON detections(object_class, received_at DESC);
                CREATE INDEX IF NOT EXISTS detections_time ON detections(received_at DESC);

                CREATE TABLE IF NOT EXISTS security_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    remote_address TEXT NOT NULL,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    action TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    role TEXT,
                    detail TEXT
                );
                CREATE INDEX IF NOT EXISTS security_audit_time
                    ON security_audit(occurred_at DESC);

                CREATE TABLE IF NOT EXISTS delivery_journal (
                    mission_id INTEGER NOT NULL REFERENCES missions(id),
                    revision INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (mission_id, revision)
                );
                """
            )

            # Additive migration: existing missions remain valid without a delivery passport.
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(missions)")}
            if "delivery" not in columns:
                connection.execute("ALTER TABLE missions ADD COLUMN delivery TEXT")

    def store_telemetry(self, payload: dict[str, Any]) -> None:
        vehicle_id = int(payload["vehicleId"])
        received_at = utc_now()
        payload_json = self._protect(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            "telemetry.payload",
        )
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO telemetry_latest(vehicle_id, received_at, payload)
                VALUES (?, ?, ?)
                ON CONFLICT(vehicle_id) DO UPDATE SET
                    received_at = excluded.received_at,
                    payload = excluded.payload
                WHERE excluded.received_at >= telemetry_latest.received_at
                """,
                (vehicle_id, received_at, payload_json),
            )
            connection.execute(
                "INSERT INTO telemetry_history(vehicle_id, received_at, payload) VALUES (?, ?, ?)",
                (vehicle_id, received_at, payload_json),
            )

            self._telemetry_insert_count += 1
            if self._telemetry_insert_count % 1000 == 0:
                self._apply_retention(connection)

    def list_vehicles(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT vehicle_id, received_at, payload FROM telemetry_latest ORDER BY vehicle_id"
            ).fetchall()
        return [
            {
                **json.loads(self._unprotect(row["payload"], "telemetry.payload")),
                "receivedAt": row["received_at"],
            }
            for row in rows
        ]

    def telemetry_history(
        self,
        vehicle_id: int,
        limit: int,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        where, values = _history_filter(vehicle_id, start, end)
        with self._connection() as connection:
            rows = connection.execute(
                f"SELECT received_at, payload FROM telemetry_history {where} "
                "ORDER BY received_at DESC, id DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        return [
            {
                **json.loads(self._unprotect(row["payload"], "telemetry.payload")),
                "receivedAt": row["received_at"],
            }
            for row in rows
        ]

    def create_mission(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        status = str(payload.get("status", "planned"))
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO missions(
                    created_at, updated_at, name, status, vehicle_id,
                    origin, destination, scheduled_at, notes, delivery
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    now,
                    self._protect(payload["name"], "missions.name"),
                    status,
                    payload.get("vehicleId"),
                    self._protect(payload.get("origin"), "missions.origin"),
                    self._protect(payload.get("destination"), "missions.destination"),
                    payload.get("scheduledAt"),
                    self._protect(payload.get("notes"), "missions.notes"),
                    self._encode_delivery(payload.get("delivery")),
                ),
            )
            mission_id = int(cursor.lastrowid)
        return self.get_mission(mission_id)

    def get_mission(self, mission_id: int) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM missions WHERE id = ?", (mission_id,)
            ).fetchone()
        if row is None:
            raise KeyError(mission_id)
        return self._mission_row(row)

    def list_missions(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute("SELECT * FROM missions ORDER BY id DESC").fetchall()
        return [self._mission_row(row) for row in rows]

    def update_mission(self, mission_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        allowed_fields = {
            "name": "name",
            "status": "status",
            "vehicleId": "vehicle_id",
            "origin": "origin",
            "destination": "destination",
            "scheduledAt": "scheduled_at",
            "notes": "notes",
            "delivery": "delivery",
        }
        updates: list[str] = []
        values: list[Any] = []
        for api_name, column_name in allowed_fields.items():
            if api_name in payload:
                updates.append(f"{column_name} = ?")
                value = payload[api_name]
                if api_name == "delivery":
                    value = self._encode_delivery(value)
                if api_name in {"name", "origin", "destination", "notes"}:
                    value = self._protect(value, f"missions.{column_name}")
                values.append(value)
        if not updates:
            return self.get_mission(mission_id)

        updates.append("updated_at = ?")
        values.append(utc_now())
        values.append(mission_id)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                set(payload) & {"delivery", "origin", "destination"}
                and connection.execute(
                    "SELECT 1 FROM delivery_journal WHERE mission_id = ? LIMIT 1", (mission_id,)
                ).fetchone()
            ):
                raise DeliveryConflict(
                    "delivery passport and route are locked after journal creation"
                )
            cursor = connection.execute(
                f"UPDATE missions SET {', '.join(updates)} WHERE id = ?", values
            )
            if cursor.rowcount == 0:
                raise KeyError(mission_id)
        return self.get_mission(mission_id)

    def _delivery_records(self, connection: sqlite3.Connection, mission_id: int) -> list[dict]:
        rows = connection.execute(
            "SELECT revision, payload FROM delivery_journal WHERE mission_id = ? ORDER BY revision",
            (mission_id,),
        ).fetchall()
        return [
            json.loads(
                self._unprotect(row["payload"], f"delivery_journal.{mission_id}.{row['revision']}")
            )
            for row in rows
        ]

    def delivery_progress(self, mission_id: int) -> dict:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM missions WHERE id = ?", (mission_id,)
            ).fetchone()
            if row is None:
                raise KeyError(mission_id)
            records = self._delivery_records(connection, mission_id)
            passport = records[0]["passport"] if records else self._mission_row(row)["delivery"]
        state = records[-1]["state"] if records else "received"
        return {
            "missionId": mission_id,
            "state": state,
            "revision": len(records),
            "allowedTransitions": list(TRANSITIONS[state]) if passport else [],
            "passport": passport,
            "history": records,
            "evidenceSource": "operator_accounting",
        }

    def transition_delivery(self, mission_id: int, payload: Any, role: str | None) -> dict:
        operation = validate_transition(payload)
        with self._connection() as connection:
            # Serialize both revision checking and the journal append across HTTP workers.
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM missions WHERE id = ?", (mission_id,)
            ).fetchone()
            if row is None:
                raise KeyError(mission_id)
            records = self._delivery_records(connection, mission_id)
            for record in records:
                if record["operation"]["requestId"] == operation["requestId"]:
                    if record["operation"] != operation:
                        raise DeliveryConflict("requestId was already used with another operation")
                    return {"missionId": mission_id, "event": record, "replayed": True}
            revision = len(records)
            if operation["expectedRevision"] != revision:
                raise DeliveryConflict("delivery changed; reload its current revision")
            state = records[-1]["state"] if records else "received"
            if operation["state"] not in TRANSITIONS[state]:
                raise DeliveryConflict(
                    f"transition from {state} to {operation['state']} is not allowed"
                )
            passport = records[0]["passport"] if records else self._mission_row(row)["delivery"]
            if not passport:
                raise DeliveryConflict("a delivery passport is required")
            if operation["state"] in {"validated", "scheduled"} and not passport.get("routeDraft"):
                raise DeliveryConflict("a route draft is required before validation")
            record = {
                "revision": revision + 1,
                "state": operation["state"],
                "occurredAt": utc_now(),
                "role": role,
                "operation": operation,
                "source": "operator_accounting",
            }
            if not records:
                record["passport"] = passport
            connection.execute(
                "INSERT INTO delivery_journal(mission_id, revision, payload) VALUES (?, ?, ?)",
                (
                    mission_id,
                    revision + 1,
                    self._protect(
                        json.dumps(record, ensure_ascii=False),
                        f"delivery_journal.{mission_id}.{revision + 1}",
                    ),
                ),
            )
        return {"missionId": mission_id, "event": record, "replayed": False}

    def store_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        received_at = utc_now()
        event_type = str(payload.get("eventType", "operator-event"))
        payload_json = self._protect(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            "events.payload",
        )
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT INTO events(received_at, vehicle_id, event_type, payload) VALUES (?, ?, ?, ?)",
                (received_at, payload.get("vehicleId"), event_type, payload_json),
            )
            event_id = int(cursor.lastrowid)
            self._event_insert_count += 1
            if self._event_insert_count % 1000 == 0:
                self._apply_retention(connection)
        return {**payload, "id": event_id, "receivedAt": received_at}

    def list_events(
        self,
        limit: int,
        vehicle_id: int | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        where, values = _history_filter(vehicle_id, start, end)
        with self._connection() as connection:
            rows = connection.execute(
                f"SELECT id, received_at, payload FROM events {where} "
                "ORDER BY received_at DESC, id DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        return [
            {
                **json.loads(self._unprotect(row["payload"], "events.payload")),
                "id": row["id"],
                "receivedAt": row["received_at"],
            }
            for row in rows
        ]

    def store_detections(self, detections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        received_at = utc_now()
        received_time = datetime.fromisoformat(received_at)
        stored: list[dict[str, Any]] = []
        telemetry_cache: dict[int, tuple[dict[str, Any], str] | None] = {}
        with self._connection() as connection:
            for detection in detections:
                enriched_detection = dict(detection)
                enriched_detection.pop("telemetryReceivedAt", None)
                vehicle_id = int(enriched_detection["vehicleId"])
                if vehicle_id not in telemetry_cache:
                    telemetry_row = connection.execute(
                        "SELECT received_at, payload FROM telemetry_latest WHERE vehicle_id = ?",
                        (vehicle_id,),
                    ).fetchone()
                    telemetry_cache[vehicle_id] = (
                        (
                            json.loads(
                                self._unprotect(telemetry_row["payload"], "telemetry.payload")
                            ),
                            telemetry_row["received_at"],
                        )
                        if telemetry_row
                        else None
                    )
                latest_telemetry = telemetry_cache[vehicle_id]
                if latest_telemetry:
                    telemetry_payload, telemetry_received_at = latest_telemetry
                    age = received_time - datetime.fromisoformat(telemetry_received_at)
                    if (
                        timedelta(0) <= age <= MAX_DETECTION_TELEMETRY_AGE
                        and not telemetry_payload.get("linkLost")
                        and "latitude" not in enriched_detection
                        and "longitude" not in enriched_detection
                        and telemetry_payload.get("latitude") is not None
                        and telemetry_payload.get("longitude") is not None
                    ):
                        enriched_detection["latitude"] = telemetry_payload["latitude"]
                        enriched_detection["longitude"] = telemetry_payload["longitude"]
                        if telemetry_payload.get("altitude") is not None:
                            enriched_detection.setdefault("altitude", telemetry_payload["altitude"])
                        enriched_detection["telemetryReceivedAt"] = telemetry_received_at

                payload_json = self._protect(
                    json.dumps(enriched_detection, ensure_ascii=False, separators=(",", ":")),
                    "detections.payload",
                )
                cursor = connection.execute(
                    """
                    INSERT INTO detections(
                        received_at, vehicle_id, object_class, confidence, source, payload
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        received_at,
                        enriched_detection["vehicleId"],
                        enriched_detection["objectClass"],
                        enriched_detection["confidence"],
                        enriched_detection.get("source"),
                        payload_json,
                    ),
                )
                stored.append(
                    {**enriched_detection, "id": int(cursor.lastrowid), "receivedAt": received_at}
                )
                self._detection_insert_count += 1
            if self._detection_insert_count >= 1000:
                self._apply_retention(connection)
                self._detection_insert_count = 0
        return stored

    def list_detections(
        self,
        limit: int,
        vehicle_id: int | None = None,
        object_class: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        where, values = _history_filter(vehicle_id, start, end, object_class)
        with self._connection() as connection:
            rows = connection.execute(
                f"SELECT id, received_at, payload FROM detections {where} "
                "ORDER BY received_at DESC, id DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        return [
            {
                **json.loads(self._unprotect(row["payload"], "detections.payload")),
                "id": row["id"],
                "receivedAt": row["received_at"],
            }
            for row in rows
        ]

    def store_security_audit(
        self,
        *,
        remote_address: str,
        method: str,
        path: str,
        action: str,
        outcome: str,
        role: str | None = None,
        detail: str | None = None,
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO security_audit(
                    occurred_at, remote_address, method, path, action, outcome, role, detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now(),
                    remote_address[:100],
                    method[:16],
                    path[:500],
                    action[:100],
                    outcome[:32],
                    role[:32] if role else None,
                    self._protect(detail[:500], "security_audit.detail") if detail else None,
                ),
            )

    def list_security_audit(self, limit: int) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM security_audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "id": row["id"],
                "occurredAt": row["occurred_at"],
                "remoteAddress": row["remote_address"],
                "method": row["method"],
                "path": row["path"],
                "action": row["action"],
                "outcome": row["outcome"],
                "role": row["role"],
                "detail": self._unprotect(row["detail"], "security_audit.detail"),
            }
            for row in rows
        ]

    def _apply_retention(self, connection: sqlite3.Connection) -> None:
        cutoff = (datetime.now(UTC) - timedelta(days=self.retention_days)).isoformat()
        connection.execute("DELETE FROM telemetry_history WHERE received_at < ?", (cutoff,))
        connection.execute("DELETE FROM events WHERE received_at < ?", (cutoff,))
        connection.execute("DELETE FROM detections WHERE received_at < ?", (cutoff,))
        connection.execute("DELETE FROM security_audit WHERE occurred_at < ?", (cutoff,))

    def _encode_delivery(self, delivery: dict[str, Any] | None) -> str | None:
        if delivery is None:
            return None
        return self._protect(
            json.dumps(delivery, ensure_ascii=False, separators=(",", ":")),
            "missions.delivery",
        )

    def _mission_row(self, row: sqlite3.Row) -> dict[str, Any]:
        delivery_json = self._unprotect(row["delivery"], "missions.delivery")
        return {
            "id": row["id"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "name": self._unprotect(row["name"], "missions.name"),
            "status": row["status"],
            "vehicleId": row["vehicle_id"],
            "origin": self._unprotect(row["origin"], "missions.origin"),
            "destination": self._unprotect(row["destination"], "missions.destination"),
            "scheduledAt": row["scheduled_at"],
            "notes": self._unprotect(row["notes"], "missions.notes"),
            "delivery": json.loads(delivery_json) if delivery_json is not None else None,
        }


def _validate_telemetry(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("JSON object expected")
    if "vehicleId" not in payload:
        raise ValueError("vehicleId is required")
    payload["vehicleId"] = _validate_vehicle_id(payload["vehicleId"])
    payload.pop("receivedAt", None)
    if "linkLost" in payload and not isinstance(payload["linkLost"], bool):
        raise ValueError("linkLost must be a boolean")
    # Qt serializes an unknown (NaN) altitude from a 2D fix as JSON null.
    if payload.get("altitude") is None:
        payload.pop("altitude", None)

    for field, minimum, maximum in (
        ("latitude", -90.0, 90.0),
        ("longitude", -180.0, 180.0),
        ("mavlinkLossPercent", 0.0, 100.0),
        ("altitude", -math.inf, math.inf),
        ("groundSpeed", 0.0, math.inf),
        ("relativeAltitude", -math.inf, math.inf),
        ("batteryPercent", 0.0, 100.0),
    ):
        if field in payload:
            if isinstance(payload[field], bool):
                raise ValueError(f"{field} must be numeric")
            try:
                value = float(payload[field])
            except (TypeError, ValueError, OverflowError) as error:
                raise ValueError(f"{field} must be numeric") from error
            if not math.isfinite(value) or not minimum <= value <= maximum:
                raise ValueError(f"{field} is outside the allowed range")
            payload[field] = value

    payload.setdefault("timestampUtc", utc_now())
    return payload


def _validate_mission(payload: Any, partial: bool = False) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("JSON object expected")
    if not partial and not str(payload.get("name", "")).strip():
        raise ValueError("name is required")
    if "name" in payload:
        payload["name"] = str(payload["name"]).strip()[:200]
        if not payload["name"]:
            raise ValueError("name cannot be empty")
    if "status" in payload:
        payload["status"] = str(payload["status"])
        if payload["status"] not in MISSION_STATUSES:
            raise ValueError(f"status must be one of: {', '.join(sorted(MISSION_STATUSES))}")
    if "vehicleId" in payload and payload["vehicleId"] is not None:
        payload["vehicleId"] = _validate_vehicle_id(payload["vehicleId"])
    for field in ("origin", "destination", "scheduledAt", "notes"):
        if field in payload and payload[field] is not None:
            payload[field] = str(payload[field])[:2000]
    if "delivery" in payload and payload["delivery"] is not None:
        payload["delivery"] = _validate_delivery(payload["delivery"])
    return payload


def _validate_delivery(payload: Any) -> dict[str, Any]:
    """Validate manually entered metadata, not aircraft eligibility or proof of receipt."""
    if not isinstance(payload, dict):
        raise ValueError("delivery must be an object or null")
    allowed = {
        "orderReference",
        "payloadMassKg",
        "packageCount",
        "handling",
        "cargoDimensionsCm",
        "routeDraft",
    }
    if set(payload) - allowed:
        raise ValueError("delivery contains unsupported fields")
    reference = payload.get("orderReference")
    if not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 100:
        raise ValueError("delivery.orderReference must contain 1 to 100 characters")
    reference = reference.strip()
    if any(ord(character) < 32 or ord(character) == 127 for character in reference):
        raise ValueError("delivery.orderReference must not contain control characters")
    mass = payload.get("payloadMassKg")
    if isinstance(mass, bool) or not isinstance(mass, (int, float)):
        raise ValueError("delivery.payloadMassKg must be a positive finite number")
    try:
        mass = float(mass)
    except OverflowError as error:
        raise ValueError("delivery.payloadMassKg must be a positive finite number") from error
    if not math.isfinite(mass) or mass <= 0:
        raise ValueError("delivery.payloadMassKg must be a positive finite number")
    count = payload.get("packageCount", 1)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
        raise ValueError("delivery.packageCount must be an integer between 1 and 100")
    handling = payload.get("handling", "ambient")
    if not isinstance(handling, str) or handling not in {"ambient", "chilled", "frozen"}:
        raise ValueError("delivery.handling must be ambient, chilled or frozen")
    result: dict[str, Any] = {
        "orderReference": reference,
        "payloadMassKg": mass,
        "packageCount": count,
        "handling": handling,
    }
    if "cargoDimensionsCm" in payload:
        dimensions = payload["cargoDimensionsCm"]
        if not isinstance(dimensions, dict) or set(dimensions) != {"length", "width", "height"}:
            raise ValueError("delivery.cargoDimensionsCm must contain length, width and height")
        normalized = {}
        for axis, value in dimensions.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    f"delivery.cargoDimensionsCm.{axis} must be a positive finite number"
                )
            try:
                number = float(value)
            except OverflowError as error:
                raise ValueError(
                    f"delivery.cargoDimensionsCm.{axis} must be a positive finite number"
                ) from error
            if not math.isfinite(number) or number <= 0:
                raise ValueError(
                    f"delivery.cargoDimensionsCm.{axis} must be a positive finite number"
                )
            normalized[axis] = number
        result["cargoDimensionsCm"] = normalized
    if "routeDraft" in payload:
        result["routeDraft"] = _validate_route_draft(payload["routeDraft"])
    return result


def _validate_route_draft(payload: Any) -> dict[str, str]:
    """Store a business itinerary only; no coordinates, flight commands or release authority."""
    if not isinstance(payload, dict):
        raise ValueError("delivery.routeDraft must be an object")
    scenario = payload.get("scenario")
    fields_by_scenario = {
        "round_trip": {"warehouseSite", "deliverySite"},
        "one_way": {"warehouseSite", "deliverySite", "landingSite"},
        "three_point": {"warehouseSite", "deliverySite", "startSite"},
    }
    if not isinstance(scenario, str) or scenario not in fields_by_scenario:
        raise ValueError("delivery.routeDraft.scenario must be round_trip, one_way or three_point")
    fields = fields_by_scenario[scenario]
    if set(payload) != fields | {"scenario"}:
        raise ValueError(
            "delivery.routeDraft must contain exactly the sites required by its scenario"
        )
    result = {"scenario": scenario}
    for field in sorted(fields):
        site = payload[field]
        if not isinstance(site, str) or not 1 <= len(site.strip()) <= 100:
            raise ValueError(f"delivery.routeDraft.{field} must contain 1 to 100 characters")
        site = site.strip()
        if any(ord(character) < 32 or ord(character) == 127 for character in site):
            raise ValueError(f"delivery.routeDraft.{field} must not contain control characters")
        result[field] = site
    return result


def _validate_event(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("JSON object expected")
    payload.pop("id", None)
    payload.pop("receivedAt", None)
    if "vehicleId" in payload and payload["vehicleId"] is not None:
        payload["vehicleId"] = _validate_vehicle_id(payload["vehicleId"])
    if "eventType" in payload:
        payload["eventType"] = str(payload["eventType"])[:100]
    if "event" in payload:
        payload["event"] = str(payload["event"])[:200]
    return payload


def _validate_detection(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("each detection must be a JSON object")
    payload.pop("id", None)
    payload.pop("receivedAt", None)
    if "vehicleId" not in payload:
        raise ValueError("vehicleId is required")
    payload["vehicleId"] = _validate_vehicle_id(payload["vehicleId"])

    object_class = str(payload.get("objectClass", "")).strip().lower()
    if not DETECTION_CLASS_PATTERN.fullmatch(object_class):
        raise ValueError("objectClass must use 1-64 lowercase letters, digits, '_' or '-'")
    payload["objectClass"] = object_class

    try:
        confidence = float(payload.get("confidence"))
    except (TypeError, ValueError) as error:
        raise ValueError("confidence must be numeric") from error
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("confidence must be between 0 and 1")
    payload["confidence"] = confidence

    bbox = payload.get("bbox")
    if bbox is not None:
        if not isinstance(bbox, dict):
            raise ValueError("bbox must be an object")
        normalized_bbox: dict[str, float] = {}
        for field in ("x", "y", "width", "height"):
            try:
                value = float(bbox[field])
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"bbox.{field} must be numeric") from error
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"bbox.{field} must be between 0 and 1")
            normalized_bbox[field] = value
        if normalized_bbox["x"] + normalized_bbox["width"] > 1.001:
            raise ValueError("bbox exceeds frame width")
        if normalized_bbox["y"] + normalized_bbox["height"] > 1.001:
            raise ValueError("bbox exceeds frame height")
        payload["bbox"] = normalized_bbox

    for field, minimum, maximum in (
        ("latitude", -90.0, 90.0),
        ("longitude", -180.0, 180.0),
    ):
        if field in payload and payload[field] is not None:
            try:
                value = float(payload[field])
            except (TypeError, ValueError) as error:
                raise ValueError(f"{field} must be numeric") from error
            if not minimum <= value <= maximum:
                raise ValueError(f"{field} is outside the allowed range")
            payload[field] = value

    if "source" in payload:
        payload["source"] = str(payload["source"])[:200]
    if "trackId" in payload:
        payload["trackId"] = str(payload["trackId"])[:100]
    payload["timestampUtc"] = str(payload.get("timestampUtc") or utc_now())[:64]
    return payload


def _validate_detection_batch(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and "detections" in payload:
        raw_detections = payload["detections"]
    else:
        raw_detections = [payload]
    if not isinstance(raw_detections, list) or not raw_detections:
        raise ValueError("detections must be a non-empty array")
    if len(raw_detections) > MAX_DETECTIONS_PER_REQUEST:
        raise ValueError(f"no more than {MAX_DETECTIONS_PER_REQUEST} detections per request")
    return [_validate_detection(detection) for detection in raw_detections]


def _validate_vehicle_id(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("vehicleId must be an integer")
    try:
        vehicle_id = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("vehicleId must be an integer") from error
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("vehicleId must be an integer")
    if not 1 <= vehicle_id <= 255:
        raise ValueError("vehicleId must be between 1 and 255")
    return vehicle_id


class DispatcherRequestHandler(BaseHTTPRequestHandler):
    database: Database
    api_keys: tuple[tuple[str, str], ...]
    web_root: Path
    tls_enabled: bool
    client_certificate_required: bool
    authenticated_role: str | None = None
    server_version = "FlyCamDispatcher/1.1"

    def log_message(self, message_format: str, *args: Any) -> None:
        LOGGER.info("%s - %s", self.address_string(), message_format % args)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in WEB_ASSETS:
            filename, mime_type = WEB_ASSETS[parsed.path]
            self._serve_file(self.web_root / filename, mime_type + "; charset=utf-8")
            return
        if parsed.path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "timeUtc": utc_now(),
                    "tls": self.tls_enabled,
                    "clientCertificateRequired": self.client_certificate_required,
                    "dataAtRestEncryption": self.database.encryption_enabled,
                    "dataEncryptionProvider": self.database.encryption_provider,
                    "activeDataKeyId": self.database.active_key_id,
                },
            )
            return
        permission = "admin" if parsed.path == "/api/v1/security/audit" else "read"
        if not self._authorized(permission):
            return

        query = parse_qs(parsed.query, keep_blank_values=True)
        parts = parsed.path.strip("/").split("/")
        if (
            len(parts) == 5
            and parts[:3] == ["api", "v1", "missions"]
            and parts[4] in {"delivery", "scenario-preview"}
        ):
            try:
                progress = self.database.delivery_progress(int(parts[3]))
                if parts[4] == "scenario-preview":
                    route = (progress["passport"] or {}).get("routeDraft")
                    if not route:
                        raise ValueError("a route draft is required")
                    progress = scenario_preview(route)
                self._send_json(HTTPStatus.OK, progress)
            except KeyError:
                self._send_error_json(HTTPStatus.NOT_FOUND, "mission not found")
            except ValueError as error:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(error))
            return
        if parsed.path == "/api/v1/vehicles":
            self._send_json(
                HTTPStatus.OK, {"vehicles": self.database.list_vehicles(), "serverTime": utc_now()}
            )
        elif parsed.path == "/api/v1/missions":
            self._send_json(HTTPStatus.OK, {"missions": self.database.list_missions()})
        elif parsed.path in {"/api/v1/telemetry", "/api/v1/events", "/api/v1/detections"}:
            try:
                result = self._read_history(parts[-1], query)
            except ValueError as error:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(error))
                return
            self._send_json(HTTPStatus.OK, result)
        elif parsed.path == "/api/v1/security/audit":
            limit = _bounded_limit(query, default=100, maximum=1000)
            self._send_json(HTTPStatus.OK, {"audit": self.database.list_security_audit(limit)})
        else:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not found")

    def _read_history(self, resource: str, query: dict[str, list[str]]) -> dict[str, Any]:
        start = _time_bound(query, "from")
        end = _time_bound(query, "to")
        if start and end and start > end:
            raise ValueError("from must not be later than to")
        vehicle_id = None
        if "vehicleId" in query:
            if len(query["vehicleId"]) != 1:
                raise ValueError("expected a single vehicleId")
            vehicle_id = _validate_vehicle_id(query["vehicleId"][0])

        # One extra record distinguishes an exact fit from a truncated time window.
        if resource == "telemetry":
            if vehicle_id is None:
                raise ValueError("vehicleId query parameter is required")
            limit = _bounded_limit(query, default=300, maximum=5000)
            rows = self.database.telemetry_history(vehicle_id, limit + 1, start, end)
        elif resource == "events":
            limit = _bounded_limit(query, default=100, maximum=1000)
            rows = self.database.list_events(limit + 1, vehicle_id, start, end)
        else:
            object_class = query.get("class", [""])[0].strip().lower() or None
            if object_class and not DETECTION_CLASS_PATTERN.fullmatch(object_class):
                raise ValueError("invalid class filter")
            limit = _bounded_limit(query, default=100, maximum=5000)
            rows = self.database.list_detections(limit + 1, vehicle_id, object_class, start, end)

        result = {resource: rows[:limit], "limit": limit, "truncated": len(rows) > limit}
        if vehicle_id is not None:
            result["vehicleId"] = vehicle_id
        return result

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        delivery_action = (
            len(parts) == 6
            and parts[:3] == ["api", "v1", "missions"]
            and parts[4:] == ["delivery", "transitions"]
        )
        permission = "mission" if parsed.path == "/api/v1/missions" or delivery_action else "ingest"
        if not self._authorized(permission):
            return
        try:
            payload = self._read_json()
            if delivery_action:
                result = self.database.transition_delivery(
                    int(parts[3]), payload, self.authenticated_role
                )
                self._audit("delivery.transition", "allowed", detail=f"missionId={parts[3]}")
                self._send_json(HTTPStatus.OK if result["replayed"] else HTTPStatus.CREATED, result)
            elif parsed.path == "/api/v1/telemetry":
                telemetry = _validate_telemetry(payload)
                self.database.store_telemetry(telemetry)
                self._send_json(HTTPStatus.ACCEPTED, {"accepted": True})
            elif parsed.path == "/api/v1/missions":
                mission = self.database.create_mission(_validate_mission(payload))
                self._audit("mission.create", "allowed", detail=f"missionId={mission['id']}")
                self._send_json(HTTPStatus.CREATED, mission)
            elif parsed.path == "/api/v1/events":
                event = self.database.store_event(_validate_event(payload))
                self._send_json(HTTPStatus.CREATED, event)
            elif parsed.path == "/api/v1/detections":
                detections = self.database.store_detections(_validate_detection_batch(payload))
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "accepted": len(detections),
                        "detectionIds": [detection["id"] for detection in detections],
                    },
                )
            else:
                self._send_error_json(HTTPStatus.NOT_FOUND, "not found")
        except DeliveryConflict as error:
            self._send_error_json(HTTPStatus.CONFLICT, str(error))
        except KeyError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "mission not found")
        except ValueError as error:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(error))

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        if not self._authorized("mission"):
            return
        parts = parsed.path.strip("/").split("/")
        if len(parts) != 4 or parts[:3] != ["api", "v1", "missions"]:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not found")
            return
        try:
            mission_id = int(parts[3])
            payload = _validate_mission(self._read_json(), partial=True)
            mission = self.database.update_mission(mission_id, payload)
            self._audit("mission.update", "allowed", detail=f"missionId={mission_id}")
            self._send_json(HTTPStatus.OK, mission)
        except DeliveryConflict as error:
            self._send_error_json(HTTPStatus.CONFLICT, str(error))
        except ValueError as error:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(error))
        except KeyError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "mission not found")

    def _authorized(self, required_permission: str) -> bool:
        self.authenticated_role = None
        if not self.api_keys:
            return True
        supplied_key = self.headers.get("X-API-Key", "")
        authorization = self.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            supplied_key = authorization[7:]

        matched_role: str | None = None
        supplied_bytes = supplied_key.encode("utf-8")
        for role, configured_key in self.api_keys:
            if hmac.compare_digest(supplied_bytes, configured_key.encode("utf-8")):
                matched_role = role
        if matched_role is None:
            self._audit("authenticate", "denied", detail="invalid-or-missing-key")
            self._send_error_json(HTTPStatus.UNAUTHORIZED, "invalid or missing API key")
            return False

        self.authenticated_role = matched_role
        if required_permission in ROLE_PERMISSIONS[matched_role]:
            return True
        self._audit(
            "authorize",
            "denied",
            detail=f"permission={required_permission}",
        )
        self._send_error_json(HTTPStatus.FORBIDDEN, "API key does not grant this operation")
        return False

    def _audit(self, action: str, outcome: str, detail: str | None = None) -> None:
        try:
            self.database.store_security_audit(
                remote_address=str(self.client_address[0]),
                method=self.command,
                path=urlparse(self.path).path,
                action=action,
                outcome=outcome,
                role=self.authenticated_role,
                detail=detail,
            )
        except (OSError, sqlite3.Error):
            LOGGER.exception("Unable to write security audit record")

    def _read_json(self) -> Any:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ValueError("invalid Content-Length") from error
        if content_length <= 0:
            raise ValueError("request body is required")
        if content_length > MAX_REQUEST_BYTES:
            raise ValueError("request body is too large")
        raw_body = self.rfile.read(content_length)
        try:
            return json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("invalid JSON") from error

    def _serve_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "not found")
            return
        content = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self._security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _send_error_json(self, status: HTTPStatus, message: str) -> None:
        self._send_json(status, {"error": message})

    def _send_json(self, status: HTTPStatus, payload: Any) -> None:
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self._security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if self.tls_enabled:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self'; img-src 'self'; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )


def _bounded_limit(query: dict[str, list[str]], default: int, maximum: int) -> int:
    try:
        return max(1, min(maximum, int(query.get("limit", [str(default)])[0])))
    except ValueError:
        return default


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _is_loopback_host(host: str) -> bool:
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def create_server(
    host: str,
    port: int,
    database_path: Path,
    api_key: str = "",
    retention_days: int = 30,
    *,
    admin_key: str = "",
    ingest_key: str = "",
    viewer_key: str = "",
    operator_key: str = "",
    tls_cert: Path | None = None,
    tls_key: Path | None = None,
    tls_ca: Path | None = None,
    require_client_certificate: bool = False,
    allow_insecure_network: bool = False,
    data_encryptor: DataEncryptor | None = None,
    require_data_encryption: bool = False,
) -> ThreadingHTTPServer:
    api_keys = tuple(
        (role, key)
        for role, key in (
            ("viewer", viewer_key),
            ("ingest", ingest_key),
            ("operator", operator_key),
            ("admin", admin_key),
            ("admin", api_key),
        )
        if key
    )
    key_values = [key for _, key in api_keys]
    if len(key_values) != len(set(key_values)):
        raise ValueError("each API role must use a different key")
    if tls_key and not tls_cert:
        raise ValueError("--tls-key requires --tls-cert")
    if (tls_ca or require_client_certificate) and not tls_cert:
        raise ValueError("client certificate options require --tls-cert")
    if require_client_certificate and not tls_ca:
        raise ValueError("--require-client-cert requires --tls-ca")
    if require_data_encryption and data_encryptor is None:
        raise ValueError("data-at-rest encryption is required but no data key is configured")
    if (
        not _is_loopback_host(host)
        and not api_keys
        and not require_client_certificate
        and not allow_insecure_network
    ):
        raise ValueError(
            "refusing unauthenticated non-loopback listener; configure an API key or mTLS"
        )

    database = Database(database_path, retention_days, encryptor=data_encryptor)
    web_root = Path(__file__).resolve().parent / "web"

    class ConfiguredHandler(DispatcherRequestHandler):
        pass

    ConfiguredHandler.database = database
    ConfiguredHandler.api_keys = api_keys
    ConfiguredHandler.web_root = web_root
    ConfiguredHandler.tls_enabled = bool(tls_cert)
    ConfiguredHandler.client_certificate_required = require_client_certificate
    server = ThreadingHTTPServer((host, port), ConfiguredHandler)
    server.daemon_threads = True

    if tls_cert:
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(
                certfile=str(tls_cert), keyfile=str(tls_key) if tls_key else None
            )
            if tls_ca:
                context.load_verify_locations(cafile=str(tls_ca))
                context.verify_mode = (
                    ssl.CERT_REQUIRED if require_client_certificate else ssl.CERT_OPTIONAL
                )
            server.socket = context.wrap_socket(server.socket, server_side=True)
        except Exception:
            server.server_close()
            raise
    return server


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("FLYCAM_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("FLYCAM_PORT", "8088")))
    parser.add_argument(
        "--db",
        type=Path,
        default=default_database_path(),
    )
    parser.add_argument("--api-key", default=os.getenv("FLYCAM_API_KEY", ""))
    parser.add_argument("--admin-key", default=os.getenv("FLYCAM_ADMIN_KEY", ""))
    parser.add_argument("--ingest-key", default=os.getenv("FLYCAM_INGEST_KEY", ""))
    parser.add_argument("--viewer-key", default=os.getenv("FLYCAM_VIEWER_KEY", ""))
    parser.add_argument("--operator-key", default=os.getenv("FLYCAM_OPERATOR_KEY", ""))
    parser.add_argument("--tls-cert", type=Path, default=os.getenv("FLYCAM_TLS_CERT") or None)
    parser.add_argument("--tls-key", type=Path, default=os.getenv("FLYCAM_TLS_KEY") or None)
    parser.add_argument("--tls-ca", type=Path, default=os.getenv("FLYCAM_TLS_CA") or None)
    parser.add_argument(
        "--require-client-cert",
        action="store_true",
        default=_env_flag("FLYCAM_REQUIRE_CLIENT_CERT"),
    )
    parser.add_argument(
        "--allow-insecure-network",
        action="store_true",
        default=_env_flag("FLYCAM_ALLOW_INSECURE_NETWORK"),
        help="allow a non-loopback listener without API keys (unsafe; isolated test networks only)",
    )
    parser.add_argument(
        "--require-data-encryption",
        action="store_true",
        default=_env_flag("FLYCAM_REQUIRE_DATA_ENCRYPTION"),
        help="refuse startup unless FLYCAM_DATA_KEYS configures encryption at rest",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=int(os.getenv("FLYCAM_RETENTION_DAYS", "30")),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    configure_logging(args.db)
    try:
        data_encryptor = encryptor_from_environment()
        server = create_server(
            args.host,
            args.port,
            args.db,
            args.api_key,
            args.retention_days,
            admin_key=args.admin_key,
            ingest_key=args.ingest_key,
            viewer_key=args.viewer_key,
            operator_key=args.operator_key,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
            tls_ca=args.tls_ca,
            require_client_certificate=args.require_client_cert,
            allow_insecure_network=args.allow_insecure_network,
            data_encryptor=data_encryptor,
            require_data_encryption=args.require_data_encryption,
        )
    except (OSError, ssl.SSLError, ValueError) as error:
        raise SystemExit(f"Dispatcher configuration error: {error}") from error
    scheme = "https" if args.tls_cert else "http"
    LOGGER.info("FlyCam dispatcher listening on %s://%s:%s", scheme, args.host, server.server_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("Stopping dispatcher")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
