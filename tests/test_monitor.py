import asyncio

import pytest

from fleet_doctor.adapters import Battery, Fault, SimulationAdapter, Status
from fleet_doctor.monitor import Monitor, Settings


async def wait_until(condition, timeout=3):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize(
    ("fault", "status", "detail"),
    [
        (Fault.DISCONNECT, Status.OFFLINE, "disconnect"),
        (Fault.UNAUTHORIZED, Status.UNAUTHORIZED, "authorization"),
        (Fault.MALFORMED, Status.DEGRADED, "valid PNG"),
    ],
)
def test_fleet_transitions_and_verified_recovery(fault, status, detail):
    async def scenario():
        adapter = SimulationAdapter()
        serial = adapter.DEVICES[0]
        monitor = Monitor(adapter, adapter.DEVICES, Settings(interval=0.1, timeout=0.5))
        device = monitor.devices[serial]
        assert device.reading.status == Status.PENDING
        monitor.start()
        try:
            await wait_until(lambda: all(item.reading.status == Status.HEALTHY for item in monitor.devices.values()))
            monitor.inject(serial, fault)
            await wait_until(lambda: device.reading.status == status)
            assert detail in device.reading.detail
            assert device.reading.screenshot_px is None
            assert all(monitor.devices[other].reading.status == Status.HEALTHY for other in adapter.DEVICES[1:])

            monitor.inject(serial, Fault.NONE)
            assert device.reading.status == status
            await wait_until(lambda: device.reading.status == Status.HEALTHY)
            assert device.reading.screenshot_px == (108, 192)
            assert device.reading.battery_percent == 91
            recovered = [event for event in monitor.events if event["kind"] == "recovered"]
            assert [(item["device_id"], item["previous"], item["status"]) for item in recovered] == [
                (serial, status, Status.HEALTHY),
            ]
        finally:
            await monitor.stop()

    asyncio.run(scenario())


def test_timeout_cancels_one_probe_and_other_devices_continue():
    class HangingSimulation(SimulationAdapter):
        async def screenshot(self, device_id):
            if device_id == self.DEVICES[0] and self.faults[device_id] == Fault.TIMEOUT:
                self.entered.set()
                try:
                    await super().screenshot(device_id)
                finally:
                    self.cancelled.set()
            return await super().screenshot(device_id)

    async def scenario():
        adapter = HangingSimulation()
        adapter.entered = asyncio.Event()
        adapter.cancelled = asyncio.Event()
        slow, fast, *_ = adapter.DEVICES
        monitor = Monitor(adapter, (slow, fast), Settings(interval=0.04, timeout=0.4, retries=0))
        monitor.inject(slow, Fault.TIMEOUT)
        monitor.start()
        try:
            await asyncio.wait_for(adapter.entered.wait(), 2)
            await wait_until(lambda: monitor.devices[fast].reading.status == Status.HEALTHY)
            assert monitor.devices[slow].reading.status == Status.PENDING
            first_check = monitor.devices[fast].reading.checked_at
            await asyncio.wait_for(adapter.cancelled.wait(), 2)
            await wait_until(lambda: monitor.devices[slow].reading.status == Status.DEGRADED)
            assert monitor.devices[slow].reading.detail == "Screenshot timed out"
            assert monitor.devices[fast].reading.checked_at != first_check
            monitor.inject(slow, Fault.NONE)
            await wait_until(lambda: monitor.devices[slow].reading.status == Status.HEALTHY)
        finally:
            await monitor.stop()

    asyncio.run(scenario())


def test_retry_budget_stays_bounded_until_verified_recovery():
    class CountingSimulation(SimulationAdapter):
        attempts = 0

        async def require_online(self, device_id):
            self.attempts += 1
            await super().require_online(device_id)

    async def scenario():
        adapter = CountingSimulation()
        serial = adapter.DEVICES[0]
        monitor = Monitor(adapter, (serial,), Settings(interval=0.05, backoff=0.01, retries=2))
        monitor.inject(serial, Fault.DISCONNECT)
        monitor.start()
        try:
            await wait_until(lambda: adapter.attempts >= 5)
            assert monitor.devices[serial].retries_used == 2
            assert [event["detail"] for event in monitor.events if event["kind"] == "retry"] == [
                "Read-only retry 1/2 after 0.01s", "Read-only retry 2/2 after 0.02s",
            ]
            assert sum(event["kind"] == "retry_limit" for event in monitor.events) == 1

            monitor.inject(serial, Fault.UNAUTHORIZED)
            await wait_until(lambda: monitor.devices[serial].reading.status == Status.UNAUTHORIZED)
            count = adapter.attempts
            await wait_until(lambda: adapter.attempts > count)
            assert sum(event["kind"] == "retry" for event in monitor.events) == 2

            monitor.inject(serial, Fault.NONE)
            await wait_until(lambda: monitor.devices[serial].reading.status == Status.HEALTHY)
            assert monitor.devices[serial].retries_used == 0
            monitor.inject(serial, Fault.DISCONNECT)
            await wait_until(lambda: sum(event["kind"] == "retry_limit" for event in monitor.events) == 2)
            assert sum(event["kind"] == "retry" for event in monitor.events) == 4
        finally:
            await monitor.stop()

    asyncio.run(scenario())


def test_result_from_before_fault_change_is_discarded():
    class PausedSimulation(SimulationAdapter):
        async def screenshot(self, device_id):
            self.entered.set()
            await self.proceed.wait()
            return self._png

    async def scenario():
        adapter = PausedSimulation()
        adapter.entered = asyncio.Event()
        adapter.proceed = asyncio.Event()
        serial = adapter.DEVICES[0]
        monitor = Monitor(adapter, (serial,), Settings())
        monitor.start()
        try:
            await asyncio.wait_for(adapter.entered.wait(), 2)
            monitor.inject(serial, Fault.DISCONNECT)
            adapter.proceed.set()
            await wait_until(lambda: monitor.devices[serial].reading.status == Status.OFFLINE)
            assert not any(event.get("status") == Status.HEALTHY for event in monitor.events)
        finally:
            await monitor.stop()

    asyncio.run(scenario())


def test_missing_battery_data_does_not_mask_a_working_screenshot():
    class NoBattery(SimulationAdapter):
        async def battery(self, device_id):
            return Battery()

    async def scenario():
        adapter = NoBattery()
        serial = adapter.DEVICES[0]
        monitor = Monitor(adapter, (serial,), Settings())
        reading = await monitor._probe(serial)
        assert reading.status == Status.HEALTHY
        assert reading.battery_percent is None
        assert reading.temperature_c is None
        assert reading.telemetry_note

    asyncio.run(scenario())
