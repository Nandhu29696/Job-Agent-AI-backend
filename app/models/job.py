from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Integer
from datetime import datetime
from sqlalchemy import String, DateTime, Text, Float, Boolean, ForeignKey, JSON, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from app.models.application import Application


class JobStatus:
    DRAFT = "draft"
    PUBLISHED = "published"
    CLOSED = "closed"


class Job(Base):
    """A job listing.

    Legacy board jobs have no organization and are managed by platform staff
    through is_active. Organization jobs belong to a recruiting tenant and are
    governed by status (draft -> published -> closed). Who may see which job is
    decided in app/services/job_visibility.py.
    """
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    company: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    location: Mapped[str] = mapped_column(String(255), nullable=True)
    description: Mapped[str] = mapped_column(Text, nullable=True)
    requirements: Mapped[str] = mapped_column(Text, nullable=True)
    salary_min: Mapped[float] = mapped_column(Float, nullable=True)
    salary_max: Mapped[float] = mapped_column(Float, nullable=True)
    job_type: Mapped[str] = mapped_column(String(50), nullable=True)  # full-time, part-time, contract
    remote: Mapped[bool] = mapped_column(Boolean, default=False)
    url: Mapped[str] = mapped_column(String(500), nullable=True)
    source: Mapped[str] = mapped_column(String(100), nullable=True)  # linkedin, indeed, manual, organization
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    posted_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    # ── Recruiting (organization jobs) ───────────────────────────────────────
    organization_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # Legacy rows default to published, so one visibility rule covers both kinds
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=JobStatus.PUBLISHED, server_default=JobStatus.PUBLISHED
    )
    required_skills: Mapped[list | None] = mapped_column(JSON, nullable=True)
    preferred_skills: Mapped[list | None] = mapped_column(JSON, nullable=True)
    min_experience_years: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Bumped whenever matching criteria change, so older match results can be flagged as outdated
    requirements_revision: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    applications: Mapped[list["Application"]] = relationship(
        "Application", back_populates="job", cascade="all, delete-orphan"
    )
