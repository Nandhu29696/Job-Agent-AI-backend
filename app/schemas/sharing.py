from datetime import datetime

from pydantic import BaseModel


class ShareBody(BaseModel):
    job_id: int
    resume_id: int


class SharePreview(BaseModel):
    job_id: int
    job_title: str
    company: str
    snapshot: dict
    excluded: list[str]          # what the resume contains but will not be shared
    shareable: bool              # enough content for an employer to review
    already_shared: bool         # an active share exists; confirming replaces it


class MyShare(BaseModel):
    """A candidate's view of one of their candidacies."""
    id: int
    job_id: int
    job_title: str
    company: str
    job_status: str
    status: str
    active: bool
    shared_at: datetime | None
    status_changed_at: datetime
    resume_title: str | None


class MyShareDetail(MyShare):
    snapshot: dict | None        # what the employer currently sees; None once withdrawn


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


class CandidateDetail(BaseModel):
    id: int
    job_id: int
    status: str
    status_changed_at: datetime
    shared_at: datetime
    profile: dict
