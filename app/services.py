"""Business logic & Postgres CRUD layer for Scoutly."""
from fastapi import HTTPException, status
from opentelemetry import trace
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import create_access_token, hash_password, verify_password
from app.models import Candidate
from app.one_way_doors import OneWayDoorBlockedError, approval_store
from app.schemas import CandidateSignup, CandidateUpdate, LoginRequest

tracer = trace.get_tracer("scoutly-api")


def signup_candidate(db: Session, payload: CandidateSignup) -> Candidate:
    with tracer.start_as_current_span("service.signup_candidate") as span:
        existing = db.scalars(
            select(Candidate).where(func.lower(Candidate.email) == payload.email)
        ).first()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A candidate with this email already exists.",
            )

        data = payload.model_dump(exclude={"password"})
        candidate = Candidate(**data, hashed_password=hash_password(payload.password))
        db.add(candidate)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A candidate with this email already exists.",
            ) from exc
        db.refresh(candidate)
        span.set_attribute("candidate.id", candidate.id)
        return candidate


def login_candidate(db: Session, payload: LoginRequest) -> dict:
    with tracer.start_as_current_span("service.login_candidate"):
        candidate = db.scalars(
            select(Candidate).where(func.lower(Candidate.email) == payload.email)
        ).first()
        if not candidate or not verify_password(payload.password, candidate.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
            )
        if not candidate.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Candidate account is disabled.",
            )
        token = create_access_token(candidate.id, candidate.email)
        return {"access_token": token, "token_type": "bearer", "candidate_id": candidate.id}


def update_candidate(db: Session, candidate: Candidate, payload: CandidateUpdate) -> Candidate:
    with tracer.start_as_current_span("service.update_candidate"):
        update_data = payload.model_dump(exclude_unset=True)
        for field, value in update_data.items():
            setattr(candidate, field, value)
        db.commit()
        db.refresh(candidate)
        return candidate


def mint_delete_approval(candidate: Candidate) -> dict:
    record = approval_store.grant_approval(
        action_name="delete_candidate",
        payload={"candidate_id": candidate.id},
        approved_by_user_id=candidate.id,
    )
    return {
        "approval_id": record.approval_id,
        "action": record.action_name,
        "expires_in_seconds": 300,
    }


def delete_candidate_with_guard(db: Session, candidate: Candidate, approval_id: str | None) -> None:
    with tracer.start_as_current_span("service.delete_candidate") as span:
        try:
            approval_store.consume_approval(
                approval_id=approval_id,
                action_name="delete_candidate",
                payload={"candidate_id": candidate.id},
                actor_user_id=candidate.id,
            )
        except OneWayDoorBlockedError as exc:
            span.set_attribute("one_way_door.blocked", True)
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

        db.delete(candidate)
        db.commit()
