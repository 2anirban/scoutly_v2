"""Pydantic v2 request/response schemas (including explicit-null PATCH guard)."""
from datetime import datetime
from typing import Any, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

WorkMode = Literal["Remote", "Hybrid", "On-site", "Any"]
JobStatus = Literal["discovered", "saved", "applied", "interviewing", "dismissed"]

NON_NULLABLE_PATCH_FIELDS = {"full_name", "target_role", "experience_level", "work_mode", "skills"}


class CandidateBase(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=120)
    email: EmailStr
    target_role: str = Field(..., min_length=2, max_length=150)
    experience_level: str = Field(default="Mid-Level", max_length=60)
    work_mode: WorkMode = "Remote"
    preferred_location: Optional[str] = Field(default=None, max_length=120)
    expected_salary: Optional[str] = Field(default=None, max_length=80)
    skills: List[str] = Field(default_factory=list)
    extra_preferences: Optional[str] = None

    @field_validator("email", mode="after")
    @classmethod
    def normalize_email(cls, value: EmailStr) -> str:
        return str(value).strip().lower()


class CandidateSignup(CandidateBase):
    password: str = Field(..., min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email", mode="after")
    @classmethod
    def normalize_email(cls, value: EmailStr) -> str:
        return str(value).strip().lower()


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    candidate_id: int


class CandidateUpdate(BaseModel):
    """Partial PATCH schema; explicitly rejects `null` on NOT NULL database columns with 422."""

    full_name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    target_role: Optional[str] = Field(default=None, min_length=2, max_length=150)
    experience_level: Optional[str] = Field(default=None, max_length=60)
    work_mode: Optional[WorkMode] = None
    preferred_location: Optional[str] = Field(default=None, max_length=120)
    expected_salary: Optional[str] = Field(default=None, max_length=80)
    skills: Optional[List[str]] = None
    extra_preferences: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def reject_explicit_nulls_on_required_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for field in NON_NULLABLE_PATCH_FIELDS:
                if field in data and data[field] is None:
                    raise ValueError(f"Field '{field}' cannot be null.")
        return data


class CandidateResponse(CandidateBase):
    id: int
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class DeleteApprovalResponse(BaseModel):
    approval_id: str
    action: str
    expires_in_seconds: int


class JobMatchResponse(BaseModel):
    id: int
    candidate_id: int
    title: str
    company: str
    location: str
    work_mode: str
    salary: Optional[str]
    apply_url: str
    match_score: int
    why_it_fits: str
    matched_skills: List[str]
    status: JobStatus
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class JobMatchStatusUpdate(BaseModel):
    status: JobStatus


class AgentScoutResponse(BaseModel):
    candidate_id: int
    agent_summary: str
    attempts_used: int
    degraded: bool = False
    shadow: bool = False
    jobs_found: List[JobMatchResponse]
