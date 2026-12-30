# Fleet Doctor

Continuous Android fleet monitoring for Phone Harness setups. Phone Harness’s built-in doctor diagnoses the device its helpers would drive. Fleet Doctor keeps an explicit fleet under observation, checks that each device can return a decodable screenshot, and records when a failed device passes the check again.

## Windows setup

Install Python 3.12 and run these commands in PowerShell. The default mode uses three synthetic devices and needs no phone, ADB executable, or Phone Harness installation.

```powershell
Set-Location 'C:\Users\Owner\projects\FleetDoctor'
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m fleet_doctor
```

Open [the local dashboard](http://127.0.0.1:8765/). Stop it with `Ctrl+C`. Pass `--port 8766` if another process owns the default port.

### Real Android devices

Install Android Platform Tools if needed. Open a new PowerShell window after installation. Use a phone or emulator that you already administer and have configured for ADB. `adb devices -l` lists the host’s known targets. Use the exact identifier from the first column, including the port for a network target.

```powershell
winget install --id Google.PlatformTools --exact
```

```powershell
Set-Location 'C:\Users\Owner\projects\FleetDoctor'
adb devices -l
$serial = 'REPLACE_WITH_ADB_SERIAL'
.\.venv\Scripts\python.exe -m fleet_doctor --mode adb --device $serial
```

Repeat `--device SERIAL` for each target. Use `--adb 'C:\path\to\adb.exe'` to select a specific executable. If Phone Harness is already installed, use its configured ADB executable with the same explicit device list.

```powershell
$phoneHarness = (Get-Command phone-harness -ErrorAction Stop).Source
.\.venv\Scripts\python.exe -m fleet_doctor --mode adb --device $serial --phone-harness $phoneHarness
```

## Architecture and safety

FastAPI owns an asyncio loop per configured device through its application lifespan. A fleet-wide semaphore limits in-flight probes to eight by default. Each device has a five-second gap after an ordinary attempt and each functional check has a deadline of two seconds in simulation and ten seconds in ADB mode, where full-resolution captures over Wi-Fi can be slow. `--interval`, `--timeout`, and `--concurrency` tune those settings.

1. **Transport.** `adb -s SERIAL get-state` identifies a ready, offline, or unauthorized target. An unexpected state or ADB error degrades the device. Device IDs are caller-supplied and fixed for the lifetime of an ADB run.
2. **Functional check.** `adb -s SERIAL exec-out screencap -p` captures a PNG into memory. A `screencap` warning ahead of the PNG, as on multi-display devices, is skipped. Pillow verifies the structure and decodes the pixel data under size limits. The displayed latency covers the transport check, screenshot capture, and validation. The service discards screenshot bytes after validation and returns only dimensions and timing.
3. **Telemetry.** `adb -s SERIAL shell dumpsys battery` provides charge and battery temperature when available, with a separate deadline of at most one second. Missing or malformed readings appear as unavailable. If the telemetry command detects a newly offline or unauthorized target, that state takes precedence.
4. **Recovery.** The first failed attempt updates health immediately. Each incident gets at most two extra read-only attempts, after 0.5 and 1 second. Unauthorized targets wait for ordinary polls, and exhausted incidents continue at ordinary cadence. A fresh passing transport and PNG check is required to record verified recovery and replenish the retry budget. Cancellation terminates and reaps the timed-out host-side ADB client, and does not wait for any child process still holding its output pipes.

These three read-only commands are the entire ADB device-operation set. Fleet Doctor has no commands for reboot, reset, unlock, screen wake, app launch, or user data changes. At startup in ADB mode, Fleet Doctor runs the host-side `adb start-server` once so that server launch time does not fail the first probes. If a cable or authorization needs attention, physical intervention remains with the operator and the monitor verifies the result on a later probe.

The dashboard polls `GET /api/fleet` once a second and shows the current reading per device and the latest 160 events. `POST /api/simulation/{device_id}/fault` accepts `disconnect`, `timeout`, `malformed`, `unauthorized`, and `none` as the `fault` value. `none` schedules a fresh probe. Changes supersede any in-flight simulation result from the preceding scenario. The endpoint returns 403 in live ADB mode.

### Verified Phone Harness integration

Inspected upstream commit `69e1fe5ea45e738cf4fec0554b7b5eb55eee48c2` (`phone-harness` 0.3.4). Fleet Doctor’s `--phone-harness` option calls the public **`phone-harness config get android.adb`** command once at startup and parses its JSON string result. It disables telemetry for that invocation. The actual CLI from this checkout returned `"adb"` when called through Fleet Doctor’s resolver. [`config.py` at the inspected commit](https://github.com/phone-harness/phone-harness/blob/69e1fe5ea45e738cf4fec0554b7b5eb55eee48c2/src/phone_harness/config.py#L389-L399)

The upstream transport exposes `connect` and a `send` operation vocabulary. Core helpers bind a default phone, and the agent workspace adds task-specific helpers such as `tap_icon`. The Android doctor calls `session.state`, reads screen bounds, and tries the accessibility tree. Android’s constructor pins the serial via process-wide `ANDROID_SERIAL`, session checks can wake the screen, and the screenshot path reads bounds and writes a local PNG. Fleet Doctor uses separate ADB commands for explicit per-call targeting, async cancellation, and in-memory read-only checks. [`transport.py`](https://github.com/phone-harness/phone-harness/blob/69e1fe5ea45e738cf4fec0554b7b5eb55eee48c2/src/phone_harness/transport.py) · [`admin.py`](https://github.com/phone-harness/phone-harness/blob/69e1fe5ea45e738cf4fec0554b7b5eb55eee48c2/src/phone_harness/admin.py#L147-L185) · [`android.py`](https://github.com/phone-harness/phone-harness/blob/69e1fe5ea45e738cf4fec0554b7b5eb55eee48c2/src/phone_harness/android.py) · [`helpers.py`](https://github.com/phone-harness/phone-harness/blob/69e1fe5ea45e738cf4fec0554b7b5eb55eee48c2/src/phone_harness/helpers.py) · [`agent_helpers.py`](https://github.com/phone-harness/phone-harness/blob/69e1fe5ea45e738cf4fec0554b7b5eb55eee48c2/agent-workspace/agent_helpers.py)

## Verification

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

- **34 tests passed on Windows with Python 3.12.4.** Coverage includes state transitions, timeout isolation, malformed PNG and telemetry responses, retry exhaustion, stale simulation results, subprocess cancellation (including a surviving child process), ADB startup, and HTTP requests against the running server.
- The CLI smoke run injected a disconnect and a screenshot timeout on separate devices, observed a healthy peer, and recorded two verified recovery events after clearing the faults.
- `node --check fleet_doctor/static/app.js` passed. The live HTTP tests served the dashboard HTML, CSS, and JavaScript assets.
- The ADB command tests used scripted replies. A separate manual run drove ADB mode through a fake `adb.cmd` with one good, one multi-display, and one hung target. The Phone Harness config getter was exercised against the installed upstream checkout. Physical Android hardware was unavailable for this run.

## Limitations

- The dashboard’s mode banner distinguishes synthetic devices and metrics from the live ADB adapter. Simulation faults and battery readings are fixed inputs, and latency is measured wall-clock probe duration.
- A decodable screenshot confirms the capture path. It can contain a lock screen, a blank frame, or protected content. App workflows, touch input, and OCR are outside the probe’s scope.
- Prefer the real `adb.exe` over a package-manager shim. After a timeout, a shim’s own child process can linger until its ADB call ends.
- This is a single-process, localhost-only POC. State and the event timeline are in memory. The ADB fleet is a static allowlist, and Wi-Fi and USB entries for the same physical device appear as distinct targets.

## 90-second demo

| Time | Live action | What to say |
| --- | --- | --- |
| 0–15s | Open the dashboard in default simulation mode. | “Phone Harness’s doctor is a point-in-time diagnosis. Fleet Doctor keeps probing each configured device. These are three synthetic targets.” |
| 15–30s | Select `sim-pixel-01` and inject **Disconnect**. | “This serial goes offline immediately. The other targets keep updating. The timeline shows the state change and bounded retries.” |
| 30–50s | Select `sim-pixel-02` and inject **Screenshot timeout**. | “Transport answers on this device, but the functional path hangs. After two seconds it becomes degraded. The third device still reports healthy.” |
| 50–75s | Restore `sim-pixel-02`, then restore `sim-pixel-01`. | “Restoring removes the injected fault. Recovery is recorded only after the next transport check and PNG decode both pass.” |
| 75–90s | Point to both verified recovery events and the fresh screenshot dimensions. | “The hardware adapter uses the same state machine. It runs three read-only ADB commands, pins every command to a serial, and can read the ADB executable from Phone Harness.” |
