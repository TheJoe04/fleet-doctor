"""HTTP endpoints and lifespan ownership of the fleet monitor."""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .adapters import Fault
from .monitor import Monitor

STATIC = Path(__file__).with_name("static")


class FaultRequest(BaseModel):
    fault: Fault


def create_app(monitor: Monitor) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        monitor.start()
        try:
            yield
        finally:
            await monitor.stop()

    app = FastAPI(title="Fleet Doctor", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def dashboard():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/fleet")
    async def fleet(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return monitor.snapshot()

    @app.post("/api/simulation/{device_id}/fault", status_code=204)
    async def change_fault(device_id: str, request: FaultRequest):
        if monitor.simulation is None:
            raise HTTPException(status_code=403, detail="Fault injection requires simulation mode")
        if device_id not in monitor.devices:
            raise HTTPException(status_code=404, detail="Unknown simulated device ID")
        monitor.inject(device_id, request.fault)
        return Response(status_code=204)

    return app
