from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.recruiting import PersonRef
from app.services.interviews import MAX_ANSWER_CHARS


# ── Candidate side (never includes the evaluation or the criteria) ───────────

class Disclosure(BaseModel):
    version: str
    points: list[str]


class CandidateQuestion(BaseModel):
    id: str
    text: str


class MyInterview(BaseModel):
    id: int
    job_id: int
    job_title: str
    company: str
    status: str
    invited_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    question_count: int
    answered_count: int
    available: bool                  # the AI service is configured


class MyInterviewDetail(MyInterview):
    disclosure: Disclosure
    questions: list[CandidateQuestion]
    answers: dict[str, str]
    max_answer_chars: int = MAX_ANSWER_CHARS


class StartBody(BaseModel):
    accept_disclosure: bool
    disclosure_version: str = Field(max_length=20)


class AnswerBody(BaseModel):
    text: str = Field(max_length=MAX_ANSWER_CHARS)


class AnswerSaved(BaseModel):
    question_id: str
    answered_count: int


# ── Reviewer side ────────────────────────────────────────────────────────────

class ReviewQuestion(BaseModel):
    id: str
    text: str
    criterion: str
    answer: str | None


class EvaluationOut(BaseModel):
    status: str
    summary: str | None
    findings: list[dict]
    model: str | None
    error: str | None
    attempts: int
    updated_at: datetime
    can_retry: bool


class InterviewReview(BaseModel):
    id: int
    status: str
    invited_by: PersonRef | None
    invited_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    questions: list[ReviewQuestion]
    evaluation: EvaluationOut | None
    reviewed_by: PersonRef | None
    reviewed_at: datetime | None
