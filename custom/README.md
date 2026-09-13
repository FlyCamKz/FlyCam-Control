# FlyCam Delivery — Drone Delivery Platform

Custom FlyCam build based on QGroundControl v5.1.3.

Product name: **FlyCam Delivery — Drone Delivery Platform**

Brand: **FlyCam**

Windows display title: **FlyCam Delivery — Drone Delivery Platform**

## Delivery pilot customization

The delivery edition changes the application name, full-screen splash, map badge,
dispatcher dashboard and Windows package names. It adds a manually entered
delivery passport to dispatcher missions; see the API and limitations in
[`../dispatcher/README.md`](../dispatcher/README.md).

There is no live merchant integration or proof-of-delivery workflow yet. Cargo
actuation restrictions are unchanged: no new airborne release commands.
The product title is positioning, not a claim of autonomous delivery readiness.

The new application/package identity is `FlyCam-Delivery` / `kz.flycam.delivery`.
Qt settings therefore use a separate identity: review connections, cargo output
configuration and dispatcher access before use; do not blindly copy settings
from another aircraft/application profile. Dispatcher executable names, database
locations and environment variables stay compatible. Concurrent use of the old
and new desktop applications with the same local server is not validated.

## Inherited first-release profile

- Windows x64
- PX4 / Cube Orange
- USB/COM and RFD900/SiK telemetry
- Standard QGroundControl map, mission planning and telemetry
- Multi-vehicle map, active-vehicle selector and confirmed group actions
- FlyCam branding
- Protected Futaba S3001 cargo-bay control through PX4 generic actuators
- Local JSONL cargo command audit log
- Optional telemetry and event uplink for every connected vehicle to the FlyCam dispatcher
- Standalone RTSP/HTTP/USB/file video analytics for people and vehicles (ONNX model supplied separately)
- TLS 1.2+, optional mTLS, role-scoped API keys and security audit for the dispatcher
- Integrated QGC video display remains disabled until the production camera/protocol is selected
- ArduPilot UI disabled

The direct **Open** action is available only after PX4 finishes connecting and
the vehicle is disarmed and not flying. **Close** remains available while the
vehicle is connected. PX4 command acknowledgement is shown separately from
physical position: without a limit switch, neither QGC nor the dispatcher claims
that the door actually moved.

See [HARDWARE_SETUP_RU.md](HARDWARE_SETUP_RU.md) before connecting or testing the
servo. The remaining acceptance work is listed in
[RELEASE_CHECKLIST_RU.md](RELEASE_CHECKLIST_RU.md). The dispatcher service and
its tests are in [`../dispatcher`](../dispatcher). Video analytics is documented
in [`../analytics/README_RU.md`](../analytics/README_RU.md); the security and
certification-preparation set starts at
[`../docs/certification/SECURITY_PROFILE_RU.md`](../docs/certification/SECURITY_PROFILE_RU.md).

## Configure

Windows prerequisites are Qt 6.11.1 for MSVC 2022 x64, CMake, Ninja, Visual
Studio 2022 C++ tools and NSIS. From PowerShell at the repository root:

```powershell
$env:QT_ROOT_DIR = "C:\Qt\6.11.1\msvc2022_64"
.\custom\tools\build_windows.ps1
```

The GitHub Actions workflow `.github/workflows/flycam-windows.yml` builds and
verifies the x64 executable and NSIS installer when the project is hosted in a
GitHub fork.

The presence of this `custom` directory automatically enables the custom build.

Brand asset provenance is recorded in [BRANDING.md](BRANDING.md).
