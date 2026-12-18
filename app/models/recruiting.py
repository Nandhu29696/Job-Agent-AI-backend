"""
Candidate consent and the HR-controlled recruiting pipeline.

A ShareConsent is a candidate's permission for one organization to see a
frozen snapshot of one resume for one job. A Candidacy is the candidate's
participation in that job's pipeline. HR may read a candidacy only while it
points at a consent that has not ended (see app/services/org_access.py).
A MatchAssessment caches the ATS and job-fit results for the active
consent. The candidate's personal `applications` tracker is separate and never read
or written by HR.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CandidacyStatus:
    SHARED = "shared"
    SHORTLISTED = "shortlisted"
    INTERVIEW_INVITED = "interview_invited"
    INTERVIEW_IN_PROGRESS = "interview_in_progress"
    INTERVIEW_COMPLETED = "interview_completed"
    DECISION_PENDING = "decision_pending"
    WITHDRAWN = "withdrawn"


class ConsentEnd:
    WITHDRAWN = "withdrawn"   # the candidate stopped sharing
    REPLACED = "replaced"     # the candidate shared an updated snapshot


class ShareConsent(Base):
    __tablename__ = "share_consents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The resume the snapshot was taken from; the snapshot never changes afterwards
    resume_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("resumes.id", ondelete="SET NULL"), nullable=True
    )
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_reason: Mapped[str | None] = mapped_column(String(20), nullable=True)


class Candidacy(Base):
    __tablename__ = "candidacies"
    __table_args__ = (UniqueConstraint("user_id", "job_id", name="uq_candidacy_user_job"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Null once the candidate withdraws; HR access requires a current consent
    active_consent_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("share_consents.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, default=CandidacyStatus.SHARED)
    status_changed_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    status_changed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # The shortlisting decision is always a person's (REQ-012); kept even after the status moves on
    shortlisted_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    shortlisted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MatchAssessment(Base):
    """ATS and job-fit results for a candidacy's current snapshot (REQ-010).

    Recomputed automatically when the candidate shares a new snapshot. When the
    job's requirements change, the stored result keeps its old revision so HR
    can see it is out of date until someone updates it.
    """
    __tablename__ = "match_assessments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    candidacy_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("candidacies.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    consent_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("share_consents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    requirements_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    ats_score: Mapped[int] = mapped_column(Integer, nullable=False)
    ats_result: Mapped[dict] = mapped_column(JSON, nullable=False)
    fit_score: Mapped[int | None] = mapped_column(Integer, nullable=True)  # None when the job has no criteria
    fit_result: Mapped[dict] = mapped_column(JSON, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
