"""Start the single-process local server with an explicit adapter and target set."""

import argparse
import asyncio
import re
import shutil
import subprocess

import uvicorn

from .adapters import AdbAdapter, SimulationAdapter, resolve_phone_harness_adb
from .app import create_app
from .monitor import Monitor, Settings

SERIAL = re.compile(r"[A-Za-z0-9\[][A-Za-z0-9_.:%\[\]-]{0,127}\Z")


def start_adb_server(path: str) -> None:
    """Launch the host ADB server up front so its startup time does not fail the first probes."""
    try:
        subprocess.run(
            [path, "start-server"], check=True, timeout=20, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Could not start the ADB server with {path!r}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description="Monitor a local fleet of Android devices")
    parser.add_argument("--mode", choices=("simulation", "adb"), default="simulation")
    parser.add_argument("--device", action="append", metavar="SERIAL", help="ADB serial to monitor. Repeat for each target.")
    executable = parser.add_mutually_exclusive_group()
    executable.add_argument("--adb", metavar="PATH", help="ADB executable name or path (default: adb)")
    executable.add_argument("--phone-harness", metavar="PATH", help="Read android.adb from the Phone Harness CLI at PATH")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--interval", type=float, default=5.0, metavar="SECONDS")
    parser.add_argument("--timeout", type=float, metavar="SECONDS", help="Functional check deadline (default: 2 simulated, 10 ADB)")
    parser.add_argument("--concurrency", type=int, default=8, metavar="COUNT")
    args = parser.parse_args()
    try:
        timeout = args.timeout if args.timeout is not None else (2.0 if args.mode == "simulation" else 10.0)
        settings = Settings(interval=args.interval, timeout=timeout, concurrency=args.concurrency)
        if not 1 <= args.port <= 65535:
            raise ValueError("Port must be between 1 and 65535")
        if args.mode == "simulation":
            if args.device or args.adb or args.phone_harness:
                raise ValueError("--device, --adb, and --phone-harness require --mode adb")
            adapter = SimulationAdapter()
            device_ids = SimulationAdapter.DEVICES
        else:
            if not args.device or any(not SERIAL.fullmatch(serial) for serial in args.device):
                raise ValueError("ADB mode requires explicit, valid --device SERIAL arguments")
            if len(set(args.device)) != len(args.device):
                raise ValueError("Each --device SERIAL must be unique")
            device_ids = tuple(args.device)
            adb = asyncio.run(resolve_phone_harness_adb(args.phone_harness)) if args.phone_harness else (args.adb or "adb")
            path = shutil.which(adb)
            if path is None:
                raise ValueError(f"ADB executable not found: {adb!r}. Install Android platform-tools or pass --adb.")
            start_adb_server(path)
            adapter = AdbAdapter(path)
        monitor = Monitor(adapter, device_ids, settings)
    except ValueError as exc:
        parser.error(str(exc))

    uvicorn.run(create_app(monitor), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
