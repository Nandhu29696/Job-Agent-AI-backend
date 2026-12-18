"""
Candidate side of L1 interviews: see invitations, accept the notice, start,
answer and submit. Candidates never see the AI evaluation or the criteria
attached to each question.

Only an HR invitation creates a session (SC-005); a candidate can reach only
their own sessions, and only while they still share their profile for the job.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.rate_limit import interview_ai_limiter
from app.database import get_db
from app.dependencies import get_current_user
from app.models.job import Job
from app.models.recruiting import (
    Candidacy, CandidacyStatus, InterviewEvaluation, InterviewSession, InterviewStatus, ShareConsent,
)
from app.models.user import User
from app.schemas.interview import (
    AnswerBody, AnswerSaved, CandidateQuestion, Disclosure, MyInterview, MyInterviewDetail, StartBody,
)
from app.services import gemini, interviews
from app.services.audit import audit
from app.services.pipeline import set_status

router = APIRouter()

VISIBLE = (InterviewStatus.INVITED, InterviewStatus.IN_PROGRESS, InterviewStatus.COMPLETED)


def _mine():
    """The caller's sessions that are still backed by an active share."""
    return (
        select(InterviewSession, Candidacy, Job)
        .join(Candidacy, Candidacy.id == InterviewSession.candidacy_id)
        .join(Job, Job.id == InterviewSession.job_id)
        .where(InterviewSession.status.in_(VISIBLE),
               Candidacy.active_consent_id.is_not(None),
               Candidacy.status != CandidacyStatus.WITHDRAWN)
    )


async def _own(db: AsyncSession, user: User, session_id: int, lock: bool = False):
    row = (await db.execute(_mine().where(InterviewSession.id == session_id,
                                          InterviewSession.user_id == user.id))).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Interview not found")
    session, candidacy, job = row
    if lock:
        await db.refresh(candidacy, with_for_update=True)
        await db.refresh(session, with_for_update=True)
        if session.status not in VISIBLE or candidacy.active_consent_id is None:
            raise HTTPException(status_code=404, detail="Interview not found")
    return session, candidacy, job


def _answered(session: InterviewSession) -> int:
    answers = session.answers or {}
    return sum(1 for q in session.questions or [] if (answers.get(q["id"]) or "").strip())


def _summary(session: InterviewSession, job: Job) -> dict:
    return dict(id=session.id, job_id=job.id, job_title=job.title, company=job.company, status=session.status,
                invited_at=session.invited_at, started_at=session.started_at, completed_at=session.completed_at,
                question_count=len(session.questions or []), answered_count=_answered(session),
                available=gemini.enabled())


def _detail(session: InterviewSession, job: Job) -> MyInterviewDetail:
    count = len(session.questions or []) or interviews.QUESTION_COUNT
    return MyInterviewDetail(
        **_summary(session, job),
        disclosure=Disclosure(**interviews.disclosure(job, count)),
        questions=[CandidateQuestion(id=q["id"], text=q["text"]) for q in session.questions or []],
        answers=session.answers or {},
    )


@router.get("/", response_model=list[MyInterview])
async def my_interviews(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    rows = (await db.execute(_mine().where(InterviewSession.user_id == user.id)
                             .order_by(InterviewSession.invited_at.desc()))).all()
    return [MyInterview(**_summary(s, j)) for s, _, j in rows]


@router.get("/{session_id}", response_model=MyInterviewDetail)
async def get_interview(session_id: int, db: AsyncSession = Depends(get_db),
                        user: User = Depends(get_current_user)):
    session, _, job = await _own(db, user, session_id)
    return _detail(session, job)


@router.post("/{session_id}/start", response_model=MyInterviewDetail, dependencies=[Depends(interview_ai_limiter)])
async def start(session_id: int, body: StartBody, request: Request, db: AsyncSession = Depends(get_db),
                user: User = Depends(get_current_user)):
    session, _, job = await _own(db, user, session_id)
    if session.status == InterviewStatus.IN_PROGRESS:
        return _detail(session, job)
    if session.status != InterviewStatus.INVITED:
        raise HTTPException(status_code=409, detail="This interview has already been submitted")
    if not body.accept_disclosure:
        raise HTTPException(status_code=400, detail="Please read and accept the notice to start the interview")
    if body.disclosure_version != interviews.DISCLOSURE_VERSION:
        raise HTTPException(status_code=409, detail="The notice has changed. Please review it again.")

    # Generate before taking any lock: on failure nothing changes and the candidate can simply retry
    questions = await interviews.generate_questions(job)

    session, candidacy, job = await _own(db, user, session_id, lock=True)
    if session.status != InterviewStatus.INVITED:  # a parallel request started it first
        return _detail(session, job)
    now = datetime.utcnow()
    session.questions, session.answers, session.model = questions, {}, settings.gemini_model
    session.status, session.started_at = InterviewStatus.IN_PROGRESS, now
    session.disclosure_version, session.disclosure_accepted_at = body.disclosure_version, now
    set_status(candidacy, CandidacyStatus.INTERVIEW_IN_PROGRESS, user)
    await audit(db, "interview.started", user.id, "interview", session.id,
                {"job_id": job.id, "disclosure_version": body.disclosure_version}, request,
                organization_id=session.organization_id)
    return _detail(session, job)


@router.put("/{session_id}/answers/{question_id}", response_model=AnswerSaved)
async def save_answer(session_id: int, question_id: str, body: AnswerBody, db: AsyncSession = Depends(get_db),
                      user: User = Depends(get_current_user)):
    session, _, _ = await _own(db, user, session_id, lock=True)
    if session.status != InterviewStatus.IN_PROGRESS:
        raise HTTPException(status_code=409, detail="Answers can only be changed while the interview is in progress")
    if question_id not in {q["id"] for q in session.questions or []}:
        raise HTTPException(status_code=404, detail="Question not found")
    session.answers = {**(session.answers or {}), question_id: body.text}  # new dict so the JSON change is saved
    return AnswerSaved(question_id=question_id, answered_count=_answered(session))


@router.post("/{session_id}/finish", response_model=MyInterviewDetail, dependencies=[Depends(interview_ai_limiter)])
async def finish(session_id: int, request: Request, db: AsyncSession = Depends(get_db),
                 user: User = Depends(get_current_user)):
    session, candidacy, job = await _own(db, user, session_id, lock=True)
    if session.status != InterviewStatus.IN_PROGRESS:
        raise HTTPException(status_code=409, detail="This interview is not in progress")
    missing = [q["id"] for q in session.questions or [] if not (session.answers or {}).get(q["id"], "").strip()]
    if missing:
        raise HTTPException(status_code=400, detail={"message": "Please answer every question before submitting",
                                                     "missing": missing})
    session.status, session.completed_at = InterviewStatus.COMPLETED, datetime.utcnow()
    set_status(candidacy, CandidacyStatus.INTERVIEW_COMPLETED, user)
    evaluation = await db.scalar(select(InterviewEvaluation).where(InterviewEvaluation.session_id == session.id))
    if evaluation is None:
        evaluation = InterviewEvaluation(session_id=session.id, attempts=0)
        db.add(evaluation)
    await audit(db, "interview.completed", user.id, "interview", session.id, {"job_id": job.id}, request,
                organization_id=session.organization_id)

    consent = await db.get(ShareConsent, candidacy.active_consent_id)
    terms = interviews.redaction_terms((consent.snapshot or {}).get("personal"),
                                       extra=[user.full_name, user.email])
    # Evaluation failures are recorded for HR to retry; the candidate's submission stands either way
    await interviews.run_evaluation(db, job, session, candidacy, evaluation, terms)
    return _detail(session, job)
