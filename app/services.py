"""Business logic & Postgres CRUD layer for Scoutly (all Slices 1-4)."""
import os
import time
from datetime import datetime, timezone
from typing import Any, List

from fastapi import HTTPException, status
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import create_access_token, hash_password, verify_password
from app.graph import POLICY_VERSION, scout_graph
from app.models import Candidate, JobMatch
from app.one_way_doors import OneWayDoorBlockedError, approval_store
from app.schemas import CandidateSignup, CandidateUpdate, LoginRequest
from app.security import is_safe_public_url, strip_external_markdown_images
from app.telemetry import get_otel_logger

tracer = trace.get_tracer("scoutly-api")
log = get_otel_logger("scoutly.services")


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


def _existing_matches(db: Session, candidate_id: int) -> List[JobMatch]:
    return list(
        db.scalars(
            select(JobMatch)
            .where(JobMatch.candidate_id == candidate_id)
            .order_by(JobMatch.match_score.desc())
            .limit(20)
        ).all()
    )


def _get_scout_mode() -> str:
    """3-state Anthropic FDE rollout mode: `off` | `shadow` | `live` (defaults to `live`)."""
    raw = os.getenv("AGENT_SCOUT_MODE", "").strip().lower()
    if raw in ("off", "shadow", "live"):
        return raw
    if os.getenv("AGENT_SCOUT_ENABLED", "true").strip().lower() != "true":
        return "off"
    return "live"


def run_job_scout_for_candidate(
    db: Session,
    candidate: Candidate,
    instruments: dict[str, Any] | None = None,
) -> dict:
    candidate_id = candidate.id
    mode = _get_scout_mode()
    inst = instruments or {}
    agent_duration = inst.get("agent_duration")
    agent_runs = inst.get("agent_runs")
    grounded_dropped = inst.get("grounded_dropped")

    with tracer.start_as_current_span("service.run_job_scout") as span:
        span.set_attribute("candidate.id", candidate_id)
        span.set_attribute("agent.mode", mode)
        span.set_attribute("agent.policy_version", POLICY_VERSION)

        # State 1 (`off`): 1-Click Kill-Switch -> degrade cleanly without calling LLM or Tavily
        if mode == "off":
            span.set_attribute("agent.degraded", True)
            if agent_runs is not None:
                agent_runs.add(1, {"mode": "off", "outcome": "degraded"})
            return {
                "candidate_id": candidate_id,
                "agent_summary": "AI scouting is temporarily paused; showing previously saved matches.",
                "attempts_used": 0,
                "degraded": True,
                "shadow": False,
                "jobs_found": _existing_matches(db, candidate_id),
            }

        # Snapshot profile into plain Python RAM, then RELEASE Postgres connection before LLM runs!
        initial_state = {
            "candidate_profile": {
                "full_name": candidate.full_name,
                "target_role": candidate.target_role,
                "experience_level": candidate.experience_level,
                "work_mode": candidate.work_mode,
                "preferred_location": candidate.preferred_location,
                "expected_salary": candidate.expected_salary,
                "skills": list(candidate.skills),
                "extra_preferences": candidate.extra_preferences,
            },
            "search_queries": [],
            "all_queries_used": [],
            "raw_results": [],
            "evaluated_jobs": [],
            "agent_summary": "",
            "attempts": 0,
            "hallucinated_dropped": 0,
            "trajectory": [],
        }
        db.rollback()  # Critical System Engineering habit: zero DB connections held during LLM call!

        t0 = time.monotonic()
        try:
            final_state = scout_graph.invoke(initial_state)
        except Exception as exc:
            elapsed = time.monotonic() - t0
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            span.set_attribute("agent.degraded", True)
            log.warning("Scout agent degraded on upstream error", extra={"fields": {"error": str(exc)}})
            if agent_duration is not None:
                agent_duration.record(elapsed, {"mode": mode, "outcome": "degraded"})
            if agent_runs is not None:
                agent_runs.add(1, {"mode": mode, "outcome": "degraded"})
            return {
                "candidate_id": candidate_id,
                "agent_summary": "Live AI scouting is temporarily unavailable; showing cached matches.",
                "attempts_used": 0,
                "degraded": True,
                "shadow": mode == "shadow",
                "jobs_found": _existing_matches(db, candidate_id),
            }

        elapsed = time.monotonic() - t0
        hallucinated_count = int(final_state.get("hallucinated_dropped", 0))
        if grounded_dropped is not None and hallucinated_count > 0:
            grounded_dropped.add(hallucinated_count, {"reason": "hallucinated_url"})

        # Sanitize text & run DNS/SSRF checks OUTSIDE the DB write transaction!
        clean_summary = strip_external_markdown_images(final_state.get("agent_summary", ""))
        safe_jobs: list[dict] = []
        ssrf_dropped = 0
        for job in final_state.get("evaluated_jobs", []):
            url = str(job.get("apply_url", "")).strip()
            if not is_safe_public_url(url):
                ssrf_dropped += 1
                continue
            safe_jobs.append(
                {
                    "title": str(job["title"])[:200],
                    "company": str(job["company"])[:150],
                    "location": str(job.get("location", "Flexible"))[:150],
                    "work_mode": str(job.get("work_mode", "Unknown"))[:50],
                    "salary": str(job["salary"])[:100] if job.get("salary") else None,
                    "apply_url": url,
                    "match_score": max(0, min(100, int(job["match_score"]))),
                    "why_it_fits": strip_external_markdown_images(str(job["why_it_fits"])),
                    "matched_skills": list(job.get("matched_skills", [])),
                }
            )

        if grounded_dropped is not None and ssrf_dropped > 0:
            grounded_dropped.add(ssrf_dropped, {"reason": "ssrf_blocked"})

        # State 2 (`shadow`): Anthropic FDE Shadow Mode — log/trace real outputs, write 0 rows to Postgres!
        if mode == "shadow":
            outcome = "ok" if safe_jobs else "empty"
            if agent_duration is not None:
                agent_duration.record(elapsed, {"mode": "shadow", "outcome": outcome})
            if agent_runs is not None:
                agent_runs.add(1, {"mode": "shadow", "outcome": outcome})
            now = datetime.now(timezone.utc)
            shadow_preview = [
                {"id": 0, "candidate_id": candidate_id, "status": "discovered", "created_at": now, **job}
                for job in safe_jobs
            ]
            log.info(
                "scout_shadow_run",
                extra={
                    "fields": {
                        "shadow": True,
                        "policy_version": POLICY_VERSION,
                        "jobs_evaluated": len(shadow_preview),
                        "ssrf_dropped": ssrf_dropped,
                    }
                },
            )
            span.set_attribute("agent.shadow_jobs_evaluated", len(shadow_preview))
            return {
                "candidate_id": candidate_id,
                "agent_summary": clean_summary,
                "attempts_used": final_state.get("attempts", 1),
                "degraded": False,
                "shadow": True,
                "jobs_found": shadow_preview,
            }

        # State 3 (`live`): Short atomic DB write with SAVEPOINT deduplication per URL
        saved_matches: List[JobMatch] = []
        for job in safe_jobs:
            match = JobMatch(candidate_id=candidate_id, status="discovered", **job)
            try:
                with db.begin_nested():
                    db.add(match)
                    db.flush()
                saved_matches.append(match)
            except IntegrityError:
                continue

        db.commit()
        for match in saved_matches:
            db.refresh(match)

        outcome = "ok" if safe_jobs else "empty"
        if agent_duration is not None:
            agent_duration.record(elapsed, {"mode": "live", "outcome": outcome})
        if agent_runs is not None:
            agent_runs.add(1, {"mode": "live", "outcome": outcome})

        span.set_attribute("agent.saved_matches", len(saved_matches))
        return {
            "candidate_id": candidate_id,
            "agent_summary": clean_summary,
            "attempts_used": final_state.get("attempts", 1),
            "degraded": False,
            "shadow": False,
            "jobs_found": saved_matches,
        }


def list_candidate_jobs(
    db: Session,
    candidate_id: int,
    status_filter: str | None = None,
) -> List[JobMatch]:
    with tracer.start_as_current_span("service.list_candidate_jobs"):
        stmt = select(JobMatch).where(JobMatch.candidate_id == candidate_id)
        if status_filter:
            stmt = stmt.where(JobMatch.status == status_filter)
        return list(db.scalars(stmt.order_by(JobMatch.match_score.desc())).all())


def update_job_status(db: Session, candidate_id: int, job_id: int, new_status: str) -> JobMatch:
    with tracer.start_as_current_span("service.update_job_status"):
        job = db.scalars(
            select(JobMatch).where(JobMatch.id == job_id, JobMatch.candidate_id == candidate_id)
        ).first()
        if not job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job match {job_id} not found.",
            )
        job.status = new_status
        db.commit()
        db.refresh(job)
        return job


def delete_job_match(db: Session, candidate_id: int, job_id: int) -> None:
    with tracer.start_as_current_span("service.delete_job_match"):
        job = db.scalars(
            select(JobMatch).where(JobMatch.id == job_id, JobMatch.candidate_id == candidate_id)
        ).first()
        if not job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job match {job_id} not found.",
            )
        db.delete(job)
        db.commit()

