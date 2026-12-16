# FlyCam Dispatcher

Local or server-side dispatcher for FlyCam Delivery — Drone Delivery Platform. It stores live
vehicle telemetry, a retained telemetry history, delivery missions, operator
events, video-analytics detections and a security audit in SQLite. The browser
dashboard is available at `http://127.0.0.1:8088/`.

The service deliberately has no endpoint for flight control or cargo-bay actuation.

## Telemetry monitor

Open `http://127.0.0.1:8088/monitor` or select a vehicle ID on the dashboard.
Use the viewer role for read-only access. The live view and archive share one UTC
timeline for track, charts and per-vehicle logs. See [Мониторинг и разбор полётов](MONITOR_RU.md)
for freshness rules, exports, API limits and the bench checklist.

## Delivery journal (v0.3)

The dashboard's **Журнал доставки** opens a mission by ID. It shows its current
delivery stage, available next stages, operator notes, evidence reference and full
history. This journal is independent of the legacy, manually edited flight status.
Completing a flight does not mark cargo delivered.

Normal sequence: `received → validated → scheduled → loaded → in_transit →
awaiting_handover → delivered`. Before loading an operator can cancel; before
validation an operator can reject. Loaded cargo can be returned to the warehouse;
in transit or awaiting handover it first enters `returning`, then `returned`.
Cancellation, rejection and return require a reason. Terminal states cannot reopen.

`validated` means an operator checked the record, not aircraft eligibility or flight
approval. A passport with a route draft is required for validation. The first journal
entry freezes the passport and route: corrections require a new mission (and the
appropriate cancellation or return record for the original). These rules also apply
to API clients. Legacy flight status and vehicle assignment remain separate records.

| Endpoint | Permission | Purpose |
| --- | --- | --- |
| `GET /api/v1/missions/{id}/delivery` | viewer/operator/admin | State, revision, frozen passport and history |
| `POST /api/v1/missions/{id}/delivery/transitions` | operator/admin | Append an accounting event |
| `GET /api/v1/missions/{id}/scenario-preview` | viewer/operator/admin | Business sequence for any of the three route scenarios |

Example transition body:

```json
{"state":"validated","expectedRevision":0,"requestId":"unique-request-123"}
```

Supply the last read `revision` as `expectedRevision`. Every new operation needs a
unique `requestId` within that mission. Retry an uncertain request with exactly the
same body: it returns the original event (`replayed: true`) without another write.
Reusing the ID with changed data or writing a stale revision returns HTTP 409.
The revision check and append are one SQLite write transaction.

The `delivered` transition additionally requires
`evidence: {"method":"operator_attestation","reference":"handover record reference"}`.
This is a manual attestation, not sensor-verified release, a recipient digital
signature, or verified external evidence. Role keys identify roles, not individuals.
Use operational procedures to identify the responsible person in the referenced record.

The additive `delivery_journal` table retains history without telemetry expiry.
Its payloads use the configured encryption provider, including notes, evidence,
request IDs and the passport snapshot. Mission IDs and revisions remain plaintext.
Journal entries have no edit/delete API; this is not tamper-proof external storage.
Include the table in database backups and capacity planning.

Scenario preview is a deterministic business walkthrough, explicitly labelled
`business_preview` with `commandsSent: false`. It includes loading, handover-area
verification, cargo lowering, detachment, cable recovery and landing. It does not
simulate aircraft dynamics, confirm hardware support, or operate a drone.

Run verification from the repository root:

```bash
python -m unittest -v dispatcher.test_crypto dispatcher.test_server dispatcher.test_delivery dispatcher.test_delivery_flow
```

Remaining integration work includes aircraft performance profiles and eligibility,
geographic route approval, real winch/landing-station adapters, flight simulation
and hardware tests, cloud manual control, live video, shop API contracts and
individual user authentication. v0.3 does not claim these features are completed.

Local verification of this revision: 56 Python tests passed across dispatcher,
encryption, delivery, video analytics and branding; Ruff and dashboard JavaScript
syntax checks passed. The dashboard has not been visually verified in a browser.
The Windows executable, Docker image, Qt build and physical hardware were not
built or tested here; the full `just` gates are unavailable in this environment.

## Installed Windows build

The FlyCam Windows installer includes `FlyCam-Dispatcher-Server.exe`. When the
server address in FlyCam is `http://127.0.0.1:8088`, the application starts and
stops this local server automatically. Enable telemetry in **Cargo Bay → Server**
and use **Мониторинг БПЛА** for telemetry or **Доставка** for the dashboard.

The SQLite database and server log are stored in the current user's local
application-data directory, so the installation folder remains read-only.

## Run directly

Requires Python 3.11 or newer. Install the pinned encryption dependency first:

```bash
python -m pip install -r dispatcher/requirements.txt
python dispatcher/server.py --host 127.0.0.1 --port 8088
```

For a network-accessible deployment, use TLS and separate strong keys for each
role. The server refuses an unauthenticated non-loopback listener by default:

```bash
FLYCAM_TLS_CERT="/etc/flycam/server.pem" \
FLYCAM_TLS_KEY="/etc/flycam/server.key" \
FLYCAM_ADMIN_KEY="a-long-random-admin-key" \
FLYCAM_INGEST_KEY="a-different-long-random-key" \
FLYCAM_VIEWER_KEY="another-long-random-key" \
FLYCAM_OPERATOR_KEY="third-long-random-key" \
python server.py --host 0.0.0.0 --port 8443
```

Enter the HTTPS URL and ingest key in **Cargo Bay → Server** inside the custom
QGC. An internal CA must be installed in the trusted Windows certificate store.
The legacy `FLYCAM_API_KEY` remains available and grants the `admin` role;
new deployments should use the explicit `FLYCAM_ADMIN_KEY`.

Roles are intentionally separated:

- `ingest`: POST telemetry, events and detections;
- `viewer`: read telemetry, missions, events and detections;
- `operator`: viewer rights plus create/update missions;
- `admin`: every operation plus security-audit access.

Optional mTLS is enabled with `FLYCAM_TLS_CA=/path/ca.pem` and
`FLYCAM_REQUIRE_CLIENT_CERT=1`.

## Encryption of data at rest

Sensitive JSON payloads and mission text fields can be protected before they
reach SQLite with versioned AES-256-GCM envelopes. Authentication tags detect
modification, and the field context is authenticated to prevent substitution
between tables. Generate a 256-bit key locally:

```bash
python -m dispatcher.crypto --generate-key
```

Configure the returned value through the process environment, never in Git:

```bash
FLYCAM_DATA_KEYS="2026-09:<generated-base64-key>" \
FLYCAM_ACTIVE_DATA_KEY="2026-09" \
FLYCAM_REQUIRE_DATA_ENCRYPTION=1 \
python dispatcher/server.py --host 127.0.0.1 --port 8088
```

For rotation, add the new key alongside the old key and change only the active
identifier. Old keys must remain available while records encrypted with them
exist. Existing plaintext rows remain readable for controlled migration; every
new or updated protected value uses the active key. `/health` reports whether
encryption is active, the provider identifier and active key ID, but never key
material.

This AES-GCM provider is an engineering security control, not a claim of
Kazakhstan national cryptographic certification. A provider approved for the
selected certification scheme must be integrated and evaluated separately.

On Windows, the helper script creates the data directory and starts the local
service from source when the packaged executable is not available:

```powershell
.\dispatcher\run_windows.ps1
```

Then open <http://127.0.0.1:8088/>. The PowerShell helper also accepts role keys,
certificate paths and `-RequireClientCertificate`; see its parameter list. Keep
the service behind a firewall even when TLS is enabled.

## Docker

```bash
cp .env.example .env
docker compose up --build -d
```

The supplied Compose file exposes the service on localhost only. Change the port
binding only when firewall, authentication and TLS/VPN protection are in place.

## API

- `GET /health`
- `POST /api/v1/telemetry`
- `GET /api/v1/vehicles`
- `GET /api/v1/telemetry?vehicleId=1&limit=300`
- `POST|GET /api/v1/missions`
- `PATCH /api/v1/missions/{id}`
- `POST|GET /api/v1/events`
- `POST|GET /api/v1/detections`
- `GET /api/v1/security/audit` (`admin` only)

When `FLYCAM_API_KEY` is set, pass it in `X-API-Key` or as a Bearer token.
Role-specific keys use the same header. Detection POST supports one object or a
batch `{ "detections": [...] }` with up to 100 objects.

The bundled video sidecar is documented in [`../analytics/README_RU.md`](../analytics/README_RU.md).
Deployment and certification boundaries are described in
[`../docs/certification/SECURITY_PROFILE_RU.md`](../docs/certification/SECURITY_PROFILE_RU.md).

## Test

```bash
python -m unittest -v dispatcher.test_crypto dispatcher.test_server dispatcher.test_delivery dispatcher.test_delivery_flow analytics.test_video_analytics custom.test.test_delivery_branding
```

## Delivery passport (pilot, manually entered)

`POST /api/v1/missions` and `PATCH /api/v1/missions/{id}` accept an optional
`delivery` object. PATCH replaces the entire passport; omission preserves it,
and `null` explicitly removes it. Existing mission clients remain compatible.

```json
{
  "name": "Pilot route",
  "origin": "BASE-01",
  "destination": "BASE-01",
  "delivery": {
    "orderReference": "PILOT-001",
    "payloadMassKg": 1.25,
    "packageCount": 1,
    "handling": "ambient",
    "cargoDimensionsCm": {"length": 20, "width": 30, "height": 40},
    "routeDraft": {
      "scenario": "round_trip",
      "warehouseSite": "BASE-01",
      "deliverySite": "SITE-01"
    }
  }
}
```

- `orderReference`: required nonempty string, up to 100 characters. Use an opaque
  order reference, not the recipient's name or telephone number.
- `payloadMassKg`: required positive finite JSON number, including packaging.
- `packageCount`: integer 1–100, defaults to 1. This is a record-format limit,
  not the number of packages an aircraft is approved to carry.
- `handling`: `ambient`, `chilled` or `frozen`; defaults to `ambient`. This is a
  requested handling class, not evidence of measured temperature or suitability.
- `cargoDimensionsCm`: optional object with exactly `length`, `width` and `height`,
  each a positive finite JSON number in centimetres. Measure the complete loaded
  cargo envelope, including all packages and their packaging. All three dimensions
  must be supplied together. This does not validate fit against an aircraft.
- `routeDraft`: optional business itinerary described below. It contains site
  references, not navigable waypoints, and grants no approval to fly or unload.
- Unknown passport fields are rejected. No partner-specific API is connected;
  references are not deduplicated or validated against a merchant system.

The server adds a nullable `missions.delivery` column without removing old
records. The passport uses the existing `missions.delivery` encryption context
when data encryption is configured. It is plaintext when that feature is off.
Back up the database before upgrading. The server executable name, default data
path, API endpoints and `FLYCAM_*` environment variables are unchanged.

Mission statuses are manually maintained flight/task statuses. `completed`
does not prove that a customer received a package. No order state machine,
OTP/QR verification, capacity check, temperature monitoring or airborne cargo
release was added. Physical lock feedback still requires sensors and hardware
validation. The dispatcher has no flight-control endpoint.

## Delivery scenarios (draft itineraries)

The browser form and API can store three scenarios inside `delivery.routeDraft`:

| `scenario` | Required site fields | Intended sequence |
| --- | --- | --- |
| `round_trip` | `warehouseSite`, `deliverySite` | Load at warehouse, deliver, return to warehouse |
| `one_way` | `warehouseSite`, `deliverySite`, `landingSite` | Load at warehouse, deliver, land near the delivery site |
| `three_point` | `warehouseSite`, `deliverySite`, `startSite` | Start, fly to warehouse and load, deliver, return to start |

Site references are trimmed nonempty strings up to 100 characters with no control
characters. Each scenario requires exactly its listed fields plus `scenario`;
missing or extra fields are rejected. Site existence, proximity, geometry and
separation are not validated. The browser displays the complete sequence, with
return and landing shown separately from cargo delivery. For new browser-created
records, legacy `origin` and `destination` describe the first and final sites;
`routeDraft` carries the full business itinerary. Old records keep their original
origin/destination display.

No route is uploaded to PX4. Coordinates, altitudes, terrain, obstacle avoidance,
energy reserves, loading, winch control and automatic scenario execution require
separate implementation and validation. A manually selected `completed` status
does not assert that those actions were executed. Aircraft performance limits
must come from an approved hardware profile; the passport does not impose a
hard-coded mass or dimensions limit.

The optional fields remain absent on old passports. To remove one, PATCH a full
replacement `delivery` object without it; nested `null` values are invalid. An
invalid passport rejects the whole request before any mission fields are saved.
Itineraries and dimensions use the existing passport encryption when enabled.
