"""Read-only ADB probes and a deterministic stand-in for demonstrations."""

import asyncio
import json
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from io import BytesIO
from typing import Protocol

from PIL import Image

PNG_START = bytes.fromhex("89504E47 0D0A1A0A")


class Status(StrEnum):
    PENDING = "pending"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    OFFLINE = "offline"
    UNAUTHORIZED = "unauthorized"


class ProbeFailure(Exception):
    def __init__(self, status: Status, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Battery:
    percent: int | None = None
    temperature_c: float | None = None


class Adapter(Protocol):
    async def require_online(self, device_id: str) -> None: ...

    async def screenshot(self, device_id: str) -> bytes: ...

    async def battery(self, device_id: str) -> Battery: ...


def parse_battery(raw: bytes) -> Battery:
    values = {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        match = re.fullmatch(r"\s*(level|scale|temperature):\s*(-?[0-9]{1,9})\s*", line)
        if match:
            values[match[1]] = int(match[2])
    level, scale = values.get("level"), values.get("scale")
    temperature = values.get("temperature")
    percent = None
    if level is not None and scale is not None and 0 <= level <= scale and scale > 0:
        percent = round(100 * level / scale)
    temperature_c = temperature / 10 if temperature is not None and -500 <= temperature <= 1500 else None
    return Battery(percent, temperature_c)


async def run_command(*argv: str, env: dict[str, str] | None = None) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env,
    )
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        # A child of the killed client (an ADB shim's real adb, or a new ADB server) can keep
        # the pipes open. asyncio has no public way to close our ends, and wait() needs them closed.
        process._transport.close()
        await process.wait()
        raise
    return process.returncode, stdout, stderr


async def resolve_phone_harness_adb(executable: str) -> str:
    """Use the upstream public CLI's JSON config getter without telemetry."""
    env = {**os.environ, "DO_NOT_TRACK": "1", "PHONE_HARNESS_TELEMETRY": "0"}
    try:
        async with asyncio.timeout(5):
            code, stdout, _ = await run_command(executable, "config", "get", "android.adb", env=env)
    except (OSError, TimeoutError) as exc:
        raise ValueError("Could not execute Phone Harness config get android.adb") from exc
    if code != 0:
        raise ValueError(f"Phone Harness config get android.adb exited with code {code}")
    try:
        value = json.loads(stdout)
    except ValueError as exc:
        raise ValueError("Phone Harness returned invalid JSON for android.adb") from exc
    if not isinstance(value, str) or not value.strip() or any(char in value for char in "\x00\r\n"):
        raise ValueError("Phone Harness android.adb must be a nonempty executable name or path")
    return value


class AdbAdapter:
    def __init__(self, executable: str):
        self.executable = executable

    async def _adb(self, device_id: str, *args: str) -> bytes:
        try:
            code, stdout, stderr = await run_command(self.executable, "-s", device_id, *args)
        except OSError as exc:
            raise ProbeFailure(Status.DEGRADED, "Could not launch ADB") from exc
        if code == 0:
            return stdout
        message = (stderr + b"\n" + stdout[:512]).decode("utf-8", errors="replace").lower()
        if "unauthorized" in message:
            raise ProbeFailure(Status.UNAUTHORIZED, "ADB debugging authorization required")
        if ("device offline" in message or "no devices/emulators found" in message
                or re.search(r"\bdevice ['\"].*?['\"] not found", message)):
            raise ProbeFailure(Status.OFFLINE, "ADB device is disconnected or offline")
        operation = args[0] if args[0] == "get-state" else args[1]
        raise ProbeFailure(Status.DEGRADED, f"ADB {operation} failed (exit {code})")

    async def require_online(self, device_id: str) -> None:
        state = (await self._adb(device_id, "get-state")).strip()
        if state == b"device":
            return
        if state in (b"offline", b"unknown", b"disconnected"):
            raise ProbeFailure(Status.OFFLINE, "ADB device is disconnected or offline")
        if state == b"unauthorized":
            raise ProbeFailure(Status.UNAUTHORIZED, "ADB debugging authorization required")
        if state in (b"bootloader", b"recovery", b"sideload", b"rescue"):
            raise ProbeFailure(Status.DEGRADED, f"ADB is in {state.decode()} mode")
        raise ProbeFailure(Status.DEGRADED, "Unexpected ADB get-state response")

    async def screenshot(self, device_id: str) -> bytes:
        raw = await self._adb(device_id, "exec-out", "screencap", "-p")
        # exec-out merges stderr, so a multi-display warning can precede the PNG.
        start = raw.find(PNG_START, 0, 4096)
        return raw[start:] if start > 0 else raw

    async def battery(self, device_id: str) -> Battery:
        return parse_battery(await self._adb(device_id, "shell", "dumpsys", "battery"))


class Fault(StrEnum):
    NONE = "none"
    DISCONNECT = "disconnect"
    TIMEOUT = "timeout"
    MALFORMED = "malformed"
    UNAUTHORIZED = "unauthorized"


def _demo_png() -> bytes:
    output = BytesIO()
    Image.new("RGB", (108, 192), "#4888bc").save(output, format="PNG")
    return output.getvalue()


class SimulationAdapter:
    DEVICES = ("sim-pixel-01", "sim-pixel-02", "sim-pixel-03")

    def __init__(self):
        self.faults = dict.fromkeys(self.DEVICES, Fault.NONE)
        self._png = _demo_png()

    async def require_online(self, device_id: str) -> None:
        fault = self.faults[device_id]
        if fault == Fault.DISCONNECT:
            raise ProbeFailure(Status.OFFLINE, "Simulated disconnect")
        if fault == Fault.UNAUTHORIZED:
            raise ProbeFailure(Status.UNAUTHORIZED, "Simulated missing ADB authorization")

    async def screenshot(self, device_id: str) -> bytes:
        fault = self.faults[device_id]
        if fault == Fault.TIMEOUT:
            await asyncio.Event().wait()  # Stalls until the monitor cancels the attempt.
        await asyncio.sleep((self.DEVICES.index(device_id) + 1) * 0.035)
        return b"simulated invalid PNG" if fault == Fault.MALFORMED else self._png

    async def battery(self, device_id: str) -> Battery:
        index = self.DEVICES.index(device_id)
        return Battery(91 - index * 13, round(30.4 + index * 2.1, 1))
