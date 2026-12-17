import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from dotenv import load_dotenv
from fastapi import FastAPI, Path as P
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from .providers.base import ProviderError
from .providers.dev import DevProvider
from .providers.railradar import RailRadar
from .services import alerts, engine
from .services.journey import journey

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
provider = DevProvider(RailRadar()) if os.getenv("DEV_MODE", "").lower() in ("1", "true", "yes") else RailRadar()
PNR = r"^\d{10}$"


class Trip(BaseModel):
    pnr1: str = Field(pattern=PNR)
    pnr2: str = Field(pattern=PNR)


@asynccontextmanager
async def lifespan(_):
    task = asyncio.create_task(alerts.run(provider))
    yield
    task.cancel()


app = FastAPI(title="SaveGap", lifespan=lifespan)


def fail(status, code, message):
    return JSONResponse({"error": {"code": code, "message": message}}, status)


@app.exception_handler(ProviderError)
async def on_provider(_, e):
    return fail(e.status, e.code, e.message)


@app.exception_handler(RequestValidationError)
async def on_invalid(_, e):
    return fail(400, "INVALID_PNR", "A PNR is exactly 10 digits.")


@app.exception_handler(KeyError)
async def on_shape(_, e):
    return fail(502, "UNEXPECTED_DATA", f"RailRadar data is missing {e}.")


@app.post("/api/check")  # POST keeps PNRs out of access logs
async def post_check(t: Trip):
    return await engine.check(provider, t.pnr1, t.pnr2)


@app.get("/api/journey/{pnr}")
async def get_journey(pnr: str = P(pattern=PNR)):
    result = await journey(provider, pnr)
    result.pop("_run")
    return result


@app.post("/api/watch")
async def post_watch(t: Trip):
    return {"id": alerts.add(t.pnr1, t.pnr2)}


@app.get("/api/watch/{wid}")
async def get_watch(wid: str):
    w = alerts.WATCHES.get(wid)
    if not w:
        return fail(404, "NO_WATCH", "This alert has ended. Turn it on again.")
    return {k: w[k] for k in ("events", "active", "level")}
