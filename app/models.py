"""SQLAlchemy 2.0 ORM tables: Candidate and JobMatch."""
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Core job preferences
    target_role: Mapped[str] = mapped_column(String(150), nullable=False)
    experience_level: Mapped[str] = mapped_column(String(60), default="Mid-Level", nullable=False)
    work_mode: Mapped[str] = mapped_column(String(40), default="Remote", nullable=False)
    preferred_location: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    expected_salary: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    skills: Mapped[List[str]] = mapped_column(ARRAY(String), default=list, nullable=False)
    extra_preferences: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    job_matches: Mapped[List["JobMatch"]] = relationship(
        "JobMatch", back_populates="candidate", cascade="all, delete-orphan"
    )


# Functional case-insensitive unique index on LOWER(email) managed automatically by Alembic
Index("ix_candidates_email_lower", func.lower(Candidate.email), unique=True)


class JobMatch(Base):
    __tablename__ = "job_matches"
    __table_args__ = (
        UniqueConstraint("candidate_id", "apply_url", name="uq_candidate_job_url"),
        CheckConstraint("match_score >= 0 AND match_score <= 100", name="ck_job_matches_score_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    candidate_id: Mapped[int] = mapped_column(
        ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False, index=True
    )

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    company: Mapped[str] = mapped_column(String(150), nullable=False)
    location: Mapped[str] = mapped_column(String(150), default="Flexible", nullable=False)
    work_mode: Mapped[str] = mapped_column(String(50), default="Unknown", nullable=False)
    salary: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    apply_url: Mapped[str] = mapped_column(Text, nullable=False)

    match_score: Mapped[int] = mapped_column(Integer, nullable=False)
    why_it_fits: Mapped[str] = mapped_column(Text, nullable=False)
    matched_skills: Mapped[List[str]] = mapped_column(ARRAY(String), default=list, nullable=False)
    status: Mapped[str] = mapped_column(String(40), default="discovered", nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )

    candidate: Mapped["Candidate"] = relationship("Candidate", back_populates="job_matches")
