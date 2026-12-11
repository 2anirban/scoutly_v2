"""FastAPI entrypoint for Scoutly + OpenTelemetry."""
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import schemas, services
from app.auth import get_current_candidate, require_owner
from app.db import engine, get_db
from app.middleware import ObservabilityAndBodyLimitMiddleware
from app.models import Candidate
from app.rate_limit import scout_rate_limiter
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


@app.post(
    "/auth/signup",
    response_model=schemas.CandidateResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Auth"],
)
def signup(payload: schemas.CandidateSignup, db: Session = Depends(get_db)):
    return services.signup_candidate(db, payload)


@app.post("/auth/login", response_model=schemas.TokenResponse, tags=["Auth"])
def login(payload: schemas.LoginRequest, db: Session = Depends(get_db)):
    return services.login_candidate(db, payload)


@app.get("/candidates/{candidate_id}", response_model=schemas.CandidateResponse, tags=["Candidates"])
def get_candidate(
    candidate_id: int,
    current: Candidate = Depends(get_current_candidate),
):
    return require_owner(candidate_id, current)


@app.patch("/candidates/{candidate_id}", response_model=schemas.CandidateResponse, tags=["Candidates"])
def patch_candidate(
    candidate_id: int,
    payload: schemas.CandidateUpdate,
    db: Session = Depends(get_db),
    current: Candidate = Depends(get_current_candidate),
):
    owner = require_owner(candidate_id, current)
    return services.update_candidate(db, owner, payload)


@app.post(
    "/candidates/{candidate_id}/delete-approval",
    response_model=schemas.DeleteApprovalResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Candidates"],
)
def create_delete_approval(
    candidate_id: int,
    current: Candidate = Depends(get_current_candidate),
):
    owner = require_owner(candidate_id, current)
    return services.mint_delete_approval(owner)


@app.delete(
    "/candidates/{candidate_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Candidates"],
)
def delete_candidate(
    candidate_id: int,
    x_approval_id: Optional[str] = Header(default=None, alias="X-Approval-Id"),
    db: Session = Depends(get_db),
    current: Candidate = Depends(get_current_candidate),
):
    owner = require_owner(candidate_id, current)
    services.delete_candidate_with_guard(db, owner, x_approval_id)


@app.post(
    "/candidates/{candidate_id}/scout",
    response_model=schemas.AgentScoutResponse,
    tags=["AI Job Agent"],
)
def scout_jobs(
    candidate_id: int,
    db: Session = Depends(get_db),
    current: Candidate = Depends(get_current_candidate),
):
    owner = require_owner(candidate_id, current)
    scout_rate_limiter.check_or_raise(f"scout:{owner.id}")
    return services.run_job_scout_for_candidate(
        db,
        owner,
        instruments=telemetry_instruments,
    )


@app.get(
    "/candidates/{candidate_id}/jobs",
    response_model=List[schemas.JobMatchResponse],
    tags=["Job Matches"],
)
def list_jobs(
    candidate_id: int,
    status_filter: Optional[schemas.JobStatus] = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    current: Candidate = Depends(get_current_candidate),
):
    owner = require_owner(candidate_id, current)
    return services.list_candidate_jobs(db, owner.id, status_filter=status_filter)


@app.patch(
    "/candidates/{candidate_id}/jobs/{job_id}/status",
    response_model=schemas.JobMatchResponse,
    tags=["Job Matches"],
)
def update_job_status(
    candidate_id: int,
    job_id: int,
    payload: schemas.JobMatchStatusUpdate,
    db: Session = Depends(get_db),
    current: Candidate = Depends(get_current_candidate),
):
    owner = require_owner(candidate_id, current)
    return services.update_job_status(db, owner.id, job_id, payload.status)


@app.delete(
    "/candidates/{candidate_id}/jobs/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Job Matches"],
)
def delete_job(
    candidate_id: int,
    job_id: int,
    db: Session = Depends(get_db),
    current: Candidate = Depends(get_current_candidate),
):
    owner = require_owner(candidate_id, current)
    services.delete_job_match(db, owner.id, job_id)

