import asyncio
import json
import socket
from contextlib import asynccontextmanager
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import uvicorn

from fleet_doctor.adapters import AdbAdapter, SimulationAdapter
from fleet_doctor.app import create_app
from fleet_doctor.monitor import Monitor, Settings


@asynccontextmanager
async def running_dashboard(monitor):
    config = uvicorn.Config(create_app(monitor), lifespan="on", log_config=None, access_log=False)
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        task.result()
                        raise RuntimeError("Dashboard exited before startup")
                    await asyncio.sleep(0.01)
            yield address
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)


def request(address, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = Request(address + path, data=data, headers={"Content-Type": "application/json"} if data else {})
    try:
        response = urlopen(req, timeout=2)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read()


def test_dashboard_and_simulation_api():
    async def scenario():
        adapter = SimulationAdapter()
        serial, other, *_ = adapter.DEVICES
        monitor = Monitor(adapter, adapter.DEVICES, Settings())
        fault_url = f"/api/simulation/{serial}/fault"

        async def until_status(address, status):
            async with asyncio.timeout(4):
                while True:
                    code, headers, body = await asyncio.to_thread(request, address, "/api/fleet")
                    assert code == 200
                    assert headers["Cache-Control"] == "no-store"
                    snapshot = json.loads(body)
                    assert snapshot["mode"] == "simulation"
                    devices = {device["id"]: device for device in snapshot["devices"]}
                    if devices[serial]["status"] == status and devices[other]["status"] == "healthy":
                        return snapshot
                    await asyncio.sleep(0.015)

        async with running_dashboard(monitor) as address:
            code, _, body = await asyncio.to_thread(request, address, "/")
            assert code == 200 and b"Fleet Doctor" in body
            for path in ("/static/app.js", "/static/style.css"):
                assert (await asyncio.to_thread(request, address, path))[0] == 200
            await until_status(address, "healthy")
            for path, fault, expected in (
                ("/api/simulation/missing/fault", "disconnect", 404),
                (fault_url, "unknown", 422),
                (fault_url, "disconnect", 204),
            ):
                assert (await asyncio.to_thread(request, address, path, {"fault": fault}))[0] == expected
            await until_status(address, "offline")
            assert (await asyncio.to_thread(request, address, fault_url, {"fault": "none"}))[0] == 204
            fleet = await until_status(address, "healthy")
            assert any(event["kind"] == "recovered" and event["device_id"] == serial for event in fleet["events"])
        assert not monitor._tasks

    asyncio.run(scenario())


def test_live_adb_api_rejects_fault_injection():
    async def scenario():
        monitor = Monitor(AdbAdapter("nonexistent-fleet-doctor-adb"), ("usb-serial",), Settings())
        async with running_dashboard(monitor) as address:
            _, _, body = await asyncio.to_thread(request, address, "/api/fleet")
            fleet = json.loads(body)
            assert fleet["mode"] == "adb"
            assert fleet["devices"][0]["fault"] is None
            code, _, _ = await asyncio.to_thread(
                request, address, "/api/simulation/usb-serial/fault", {"fault": "disconnect"},
            )
            assert code == 403

    asyncio.run(scenario())
