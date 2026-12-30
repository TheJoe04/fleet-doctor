"""Probe scheduling, health transitions, and a bounded in-memory event history."""

import asyncio
import logging
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from io import BytesIO
from math import isfinite
from time import perf_counter

from PIL import Image

from .adapters import Adapter, Battery, Fault, ProbeFailure, SimulationAdapter, Status

logger = logging.getLogger(__name__)
FAILURE_STATES = {Status.DEGRADED, Status.OFFLINE, Status.UNAUTHORIZED}
PNG_END = bytes.fromhex("00000000 49454E44 AE426082")


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def validate_screenshot(png: bytes) -> tuple[int, int]:
    error = ProbeFailure(Status.DEGRADED, "Screenshot is not a valid PNG within size limits")
    if not isinstance(png, bytes) or len(png) > 32 * 1024 * 1024 or not png.endswith(PNG_END):
        raise error
    try:
        with Image.open(BytesIO(png), formats=["PNG"]) as image:
            width, height = image.size
            if not 0 < width * height <= 20_000_000:
                raise error
            image.verify()
        # verify() checks the PNG structure. load() also checks the compressed pixel data.
        with Image.open(BytesIO(png), formats=["PNG"]) as image:
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise error from exc
    return width, height


@dataclass(frozen=True)
class Settings:
    interval: float = 5.0
    timeout: float = 2.0
    backoff: float = 0.5
    retries: int = 2
    concurrency: int = 8

    def __post_init__(self):
        if any(not isfinite(value) or value <= 0 for value in (self.interval, self.timeout, self.backoff)):
            raise ValueError("Interval, timeout, and backoff must be finite and positive")
        if not 0 <= self.retries <= 10 or self.concurrency < 1:
            raise ValueError("Retries must be 0–10 and concurrency must be positive")


@dataclass
class Reading:
    status: Status = Status.PENDING
    detail: str = "Waiting for the first probe"
    checked_at: str | None = None
    latency_ms: int | None = None
    screenshot_px: tuple[int, int] | None = None
    battery_percent: int | None = None
    temperature_c: float | None = None
    telemetry_note: str | None = None


@dataclass
class Device:
    reading: Reading = field(default_factory=Reading)
    retries_used: int = 0
    retry_limit_reported: bool = False
    revision: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class Monitor:
    def __init__(self, adapter: Adapter, device_ids: tuple[str, ...], settings: Settings):
        if not device_ids or len(set(device_ids)) != len(device_ids):
            raise ValueError("Configure at least one unique device ID")
        self.adapter = adapter
        self.settings = settings
        self.devices = {serial: Device() for serial in device_ids}
        self.events: deque[dict] = deque(maxlen=160)
        self._event_id = 0
        self._tasks: list[asyncio.Task] = []
        self._slots = asyncio.Semaphore(settings.concurrency)

    @property
    def simulation(self) -> SimulationAdapter | None:
        return self.adapter if isinstance(self.adapter, SimulationAdapter) else None

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._watch(serial), name=f"probe:{serial}") for serial in self.devices]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def snapshot(self) -> dict:
        simulation = self.simulation
        return {
            "mode": "simulation" if simulation else "adb",
            "interval_seconds": self.settings.interval,
            "timeout_seconds": self.settings.timeout,
            "retry_limit": self.settings.retries,
            "devices": [
                {
                    "id": serial,
                    **asdict(device.reading),
                    "retries_used": device.retries_used,
                    "fault": simulation.faults[serial] if simulation else None,
                }
                for serial, device in self.devices.items()
            ],
            "events": list(reversed(self.events)),
        }

    def _event(self, serial: str, kind: str, detail: str, **fields: str) -> None:
        self._event_id += 1
        self.events.append({
            "id": self._event_id, "at": utc_now(), "device_id": serial,
            "kind": kind, "detail": detail, **fields,
        })

    def inject(self, serial: str, fault: Fault) -> None:
        simulation = self.simulation
        if simulation is None:
            raise ValueError("Fault injection requires simulation mode")
        device = self.devices[serial]
        if simulation.faults[serial] == fault:
            return
        simulation.faults[serial] = fault
        device.revision += 1
        device.changed.set()
        message = "Fault cleared. Waiting for a fresh probe." if fault == Fault.NONE else f"Injected {fault.value}"
        self._event(serial, "simulation", message)

    async def _probe(self, serial: str) -> Reading:
        started = perf_counter()
        stage = "transport"
        try:
            async with asyncio.timeout(self.settings.timeout):
                await self.adapter.require_online(serial)
                stage = "screenshot"
                png = await self.adapter.screenshot(serial)
                dimensions = await asyncio.to_thread(validate_screenshot, png)
                del png
        except TimeoutError:
            return Reading(Status.DEGRADED, f"{stage.capitalize()} timed out", utc_now(), round((perf_counter() - started) * 1000))
        except ProbeFailure as failure:
            return Reading(failure.status, str(failure), utc_now(), round((perf_counter() - started) * 1000))

        latency = round((perf_counter() - started) * 1000)
        battery = Battery()
        note = None
        try:
            async with asyncio.timeout(min(1.0, self.settings.timeout)):
                battery = await self.adapter.battery(serial)
            if battery.percent is None or battery.temperature_c is None:
                note = "Battery telemetry incomplete or unavailable"
        except ProbeFailure as failure:
            if failure.status in {Status.OFFLINE, Status.UNAUTHORIZED}:
                return Reading(failure.status, str(failure), utc_now(), latency)
            note = "Battery telemetry unavailable"
        except TimeoutError:
            note = "Battery telemetry timed out"
        return Reading(
            status=Status.HEALTHY, detail="Transport and screenshot verified", checked_at=utc_now(),
            latency_ms=latency, screenshot_px=dimensions, battery_percent=battery.percent,
            temperature_c=battery.temperature_c, telemetry_note=note,
        )

    async def _watch(self, serial: str) -> None:
        device = self.devices[serial]
        while True:
            device.changed.clear()
            revision = device.revision
            async with self._slots:
                if revision != device.revision:
                    continue
                try:
                    reading = await self._probe(serial)
                except Exception:
                    logger.exception("Unexpected probe error for %s", serial)
                    reading = Reading(Status.DEGRADED, "Unexpected probe error", utc_now())
            if revision != device.revision:
                continue  # A probe from before simulation changed cannot verify the new state.

            previous = device.reading.status
            device.reading = reading
            if previous != reading.status:
                recovered = previous in FAILURE_STATES and reading.status == Status.HEALTHY
                self._event(
                    serial, "recovered" if recovered else "transition", reading.detail,
                    previous=previous, status=reading.status,
                )

            delay = self.settings.interval
            if reading.status == Status.HEALTHY:
                device.retries_used = 0
                device.retry_limit_reported = False
            elif reading.status in {Status.DEGRADED, Status.OFFLINE}:
                if device.retries_used < self.settings.retries:
                    delay = min(self.settings.backoff * 2 ** device.retries_used, 4.0)
                    try:
                        await asyncio.wait_for(device.changed.wait(), delay)
                    except TimeoutError:
                        if revision == device.revision:
                            device.retries_used += 1
                            self._event(
                                serial, "retry", f"Read-only retry {device.retries_used}/{self.settings.retries} after {delay:g}s",
                            )
                    continue
                if self.settings.retries and not device.retry_limit_reported:
                    device.retry_limit_reported = True
                    self._event(serial, "retry_limit", "Retry budget exhausted. Periodic monitoring continues.")

            try:
                await asyncio.wait_for(device.changed.wait(), delay)
            except TimeoutError:
                pass
