import asyncio
import struct
import sys
import zlib
from io import BytesIO
from time import perf_counter

import pytest
from PIL import Image

from fleet_doctor import adapters
from fleet_doctor.adapters import PNG_START, AdbAdapter, Battery, ProbeFailure, Status, parse_battery
from fleet_doctor.monitor import validate_screenshot


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"Current Battery Service state:\r\n  level: 55\r\n  scale: 100\r\n  temperature: 324\r\n", Battery(55, 32.4)),
        (b"level: 33\nscale: 50\ntemperature: -24", Battery(66, -2.4)),
        (b"level: 105\nscale: 100\ntemperature: bogus", Battery()),
        (b"level: three\nscale: nope\ntemperature: 330", Battery(None, 33.0)),
        (b"\xffPermission Denial", Battery()),
    ],
)
def test_battery_handles_malformed_and_partial_responses(raw, expected):
    assert parse_battery(raw) == expected


def test_png_validation_decodes_pixels_and_rejects_malformed_responses():
    output = BytesIO()
    Image.new("RGBA", (4, 6)).save(output, format="PNG")
    valid = output.getvalue()
    offset = valid.index(b"IDAT")
    old_length = int.from_bytes(valid[offset - 4:offset], "big")
    bad_idat = b"IDAT" + b"bad compressed data"
    replacement = struct.pack(">I", len(bad_idat) - 4) + bad_idat + struct.pack(">I", zlib.crc32(bad_idat))
    undecodable = valid[:offset - 4] + replacement + valid[offset + 8 + old_length:]
    assert validate_screenshot(valid) == (4, 6)
    for raw in (b"", b"not a png", valid[:38], valid[:-1], undecodable):
        with pytest.raises(ProbeFailure, match="valid PNG"):
            validate_screenshot(raw)


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ((1, b"", b"error: device 'test-123' not found"), Status.OFFLINE),
        ((1, b"", b"error: device offline"), Status.OFFLINE),
        ((1, b"", b"error: device unauthorized. Please check the confirmation dialog"), Status.UNAUTHORIZED),
        ((0, b"recovery\n", b""), Status.DEGRADED),
        ((0, b"garbage", b""), Status.DEGRADED),
    ],
)
def test_adb_state_mapping(monkeypatch, reply, status):
    async def run(*argv):
        assert argv == ("adb", "-s", "test-123", "get-state")
        return reply

    monkeypatch.setattr(adapters, "run_command", run)
    with pytest.raises(ProbeFailure) as error:
        asyncio.run(AdbAdapter("adb").require_online("test-123"))
    assert error.value.status == status


def test_adb_commands_pin_each_explicit_target_and_are_read_only(monkeypatch):
    async def run(*argv):
        calls.append(argv)
        output = {"get-state": b"device\r\n", "exec-out": b"png", "shell": b"level: 52\nscale: 100\n"}
        return 0, output[argv[3]], b""

    async def scenario():
        adb = AdbAdapter("configured-adb.exe")
        await adb.require_online("usb-device")
        assert await adb.screenshot("[::1]:5555") == b"png"
        assert await adb.battery("usb-device") == Battery(52, None)

    calls = []
    monkeypatch.setenv("ANDROID_SERIAL", "unrelated-device")
    monkeypatch.setattr(adapters, "run_command", run)
    asyncio.run(scenario())
    assert calls == [
        ("configured-adb.exe", "-s", "usb-device", "get-state"),
        ("configured-adb.exe", "-s", "[::1]:5555", "exec-out", "screencap", "-p"),
        ("configured-adb.exe", "-s", "usb-device", "shell", "dumpsys", "battery"),
    ]


@pytest.mark.parametrize("stdout", [b"not-json", b"null", b'""', b'{"adb": "custom.exe"}'])
def test_phone_harness_config_rejects_malformed_output(monkeypatch, stdout):
    async def run(*argv, env):
        assert argv == ("phone-harness.exe", "config", "get", "android.adb")
        assert env["PHONE_HARNESS_TELEMETRY"] == "0"
        return 0, stdout, b""

    monkeypatch.setattr(adapters, "run_command", run)
    with pytest.raises(ValueError, match="Phone Harness"):
        asyncio.run(adapters.resolve_phone_harness_adb("phone-harness.exe"))


def test_timeout_reaps_a_real_subprocess(monkeypatch):
    original = asyncio.create_subprocess_exec

    async def scenario():
        started = asyncio.Event()
        process = None

        async def spawn(*args, **kwargs):
            nonlocal process
            process = await original(*args, **kwargs)
            started.set()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        task = asyncio.create_task(adapters.run_command(sys.executable, "-c", "import time; time.sleep(30)"))
        await asyncio.wait_for(started.wait(), 5)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(task, 0.03)
        assert process.returncode is not None

    asyncio.run(scenario())


def test_timeout_does_not_wait_for_a_grandchild_holding_the_output_pipe(tmp_path):
    """ADB shims and a newly launched ADB server can outlive the client that we kill."""
    ready = tmp_path / "ready"
    script = (
        "import pathlib, subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'], stdout=sys.stdout, stderr=sys.stderr)\n"
        "pathlib.Path(sys.argv[1]).touch()\n"
        "time.sleep(30)\n"
    )

    async def scenario():
        task = asyncio.create_task(adapters.run_command(sys.executable, "-c", script, str(ready)))
        async with asyncio.timeout(5):
            while not ready.exists():
                await asyncio.sleep(0.01)
        started = perf_counter()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert perf_counter() - started < 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"[Warning] Multiple displays were found\n" + PNG_START + b"data", PNG_START + b"data"),
        (b"screencap: permission denied", b"screencap: permission denied"),
        (b"x" * 5000 + PNG_START, b"x" * 5000 + PNG_START),
    ],
)
def test_screenshot_skips_only_a_short_screencap_warning(monkeypatch, raw, expected):
    async def run(*_argv):
        return 0, raw, b""

    monkeypatch.setattr(adapters, "run_command", run)
    assert asyncio.run(AdbAdapter("adb").screenshot("foldable")) == expected
