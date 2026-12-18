from datetime import datetime

from pydantic import BaseModel


class AssessmentOut(BaseModel):
    """ATS and job fit are separate results (REQ-010)."""
    ats_score: int
    ats: dict
    fit_score: int | None
    fit: dict
    requirements_revision: int      # the job revision this result was computed against
    current_revision: int
    stale: bool                     # the job's requirements changed since
    computed_at: datetime


class CandidateSummary(BaseModel):
    id: int
    status: str
    shared_at: datetime
    full_name: str
    headline: str
    email: str
    location: str
    latest_role: str
    skills: list[str]
    fit_score: int | None
    ats_score: int
    stale: bool
    required_matched: int
    required_total: int
    experience_years: float | None
    meets_experience: bool | None


class CandidateList(BaseModel):
    items: list[CandidateSummary]
    total: int                      # visible candidates before filters; filters never change status


class PersonRef(BaseModel):
    name: str
    email: str


class CandidateDetail(BaseModel):
    id: int
    job_id: int
    status: str
    status_changed_at: datetime
    shared_at: datetime
    profile: dict
    assessment: AssessmentOut
    shortlisted_by: PersonRef | None = None
    shortlisted_at: datetime | None = None
    interviews_available: bool = False   # Gemini is configured


class RefreshResult(BaseModel):
    updated: int


class ShortlistOut(BaseModel):
    id: int
    status: str
    shortlisted_by: PersonRef | None = None
    shortlisted_at: datetime | None = None

