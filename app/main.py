"""FastAPI entrypoint for Scoutly + OpenTelemetry (Slice 1)."""
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import engine, get_db
from app.middleware import ObservabilityAndBodyLimitMiddleware
from app.telemetry import setup_telemetry, shutdown_telemetry


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    shutdown_telemetry()


app = FastAPI(
    title="Scoutly API + OpenTelemetry",
    description="Hardened B2C AI Job Finder with OpenTelemetry, Alembic, and LangGraph.",
    version="1.0.0",
    lifespan=lifespan,
)

telemetry_instruments: dict = {}
app.add_middleware(ObservabilityAndBodyLimitMiddleware, instruments=telemetry_instruments)
tracer, _created_instruments = setup_telemetry(app, engine=engine, service_name="scoutly-api")
telemetry_instruments.update(_created_instruments)


@app.get("/healthz", tags=["System"])
def liveness():
    """Liveness probe: fast Python check, NEVER touches Postgres."""
    return {"status": "alive"}


@app.get("/readyz", tags=["System"])
def readiness(db: Session = Depends(get_db)):
    """Readiness probe: confirms Postgres connectivity before receiving traffic."""
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ready"}
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database not ready.") from exc
