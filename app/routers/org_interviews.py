"""
Reviewer side of L1 interviews (REQ-013, REQ-016, REQ-017, REQ-019).

Owners and HR invite a shortlisted candidate, cancel an unstarted invitation,
retry a failed AI evaluation and mark an interview reviewed. Owners, HR and
the job's assigned managers can read the questions, answers and AI feedback.
Every read goes through get_visible_candidacy, so a withdrawn consent or a
removed assignment cuts access immediately.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import interview_ai_limiter
from app.database import get_db
from app.models.organization import OrgRole
from app.models.recruiting import (
    Candidacy, CandidacyStatus, InterviewEvaluation, InterviewSession, InterviewStatus,
)
from app.models.user import User
from app.schemas.interview import EvaluationOut, InterviewReview, ReviewQuestion
from app.schemas.recruiting import PersonRef
from app.services import gemini, interviews
from app.services.audit import audit
from app.services.org_access import OrgContext, get_visible_candidacy, org_access
from app.services.pipeline import locked_candidacy, set_status

router = APIRouter()

BASE = "/{org_id}/jobs/{job_id}/candidates/{candidacy_id}/interview"
# Sessions reviewers can see; cancelled and withdrawn ones are history, not current interviews
REVIEWABLE = (InterviewStatus.INVITED, InterviewStatus.IN_PROGRESS, InterviewStatus.COMPLETED)


async def _session(db: AsyncSession, candidacy: Candidacy, lock: bool = False) -> InterviewSession | None:
    stmt = select(InterviewSession).where(InterviewSession.candidacy_id == candidacy.id)
    if lock:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


async def _person(db: AsyncSession, user_id: int | None) -> PersonRef | None:
    user = await db.get(User, user_id) if user_id else None
    return PersonRef(name=user.full_name or "", email=user.email) if user else None


async def _review_out(db: AsyncSession, session: InterviewSession) -> InterviewReview:
    evaluation = await db.scalar(select(InterviewEvaluation).where(InterviewEvaluation.session_id == session.id))
    answers = session.answers or {}
    return InterviewReview(
        id=session.id, status=session.status, invited_by=await _person(db, session.invited_by),
        invited_at=session.invited_at, started_at=session.started_at, completed_at=session.completed_at,
        questions=[ReviewQuestion(id=q["id"], text=q["text"], criterion=q.get("criterion", ""),
                                  answer=answers.get(q["id"])) for q in session.questions or []],
        evaluation=EvaluationOut(
            status=evaluation.status, summary=evaluation.summary, findings=evaluation.findings or [],
            model=evaluation.model, error=evaluation.error, attempts=evaluation.attempts or 0,
            updated_at=evaluation.updated_at, can_retry=interviews.can_retry(evaluation),
        ) if evaluation else None,
        reviewed_by=await _person(db, session.reviewed_by), reviewed_at=session.reviewed_at,
    )


@router.get(BASE, response_model=InterviewReview | None)
async def get_interview(job_id: int, candidacy_id: int, db: AsyncSession = Depends(get_db),
                        ctx: OrgContext = Depends(org_access())):
    """The current interview for this candidate, or null if there is none."""
    _, candidacy, _ = await get_visible_candidacy(db, ctx, job_id, candidacy_id)
    session = await _session(db, candidacy)
    if session is None or session.status not in REVIEWABLE:
        return None
    return await _review_out(db, session)


@router.post(BASE, response_model=InterviewReview, status_code=201)
async def invite(job_id: int, candidacy_id: int, request: Request, db: AsyncSession = Depends(get_db),
                 ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    """REQ-013: only a shortlisted candidate, only by an owner or HR member."""
    if not gemini.enabled():
        raise gemini.GeminiDisabled()
    job, candidacy, _ = await locked_candidacy(db, ctx, job_id, candidacy_id)
    if candidacy.status != CandidacyStatus.SHORTLISTED:
        raise HTTPException(status_code=409, detail="Shortlist the candidate before inviting them to an interview")
    session = await _session(db, candidacy, lock=True)
    if session is not None and session.status in REVIEWABLE:
        raise HTTPException(status_code=409, detail="This candidate already has an interview")
    if session is None:
        session = InterviewSession(candidacy_id=candidacy.id)
        db.add(session)
    else:  # a cancelled or withdrawn earlier invitation: start over, keeping nothing from it
        old_evaluation = await db.scalar(
            select(InterviewEvaluation).where(InterviewEvaluation.session_id == session.id))
        if old_evaluation is not None:
            await db.delete(old_evaluation)
    session.user_id, session.job_id, session.organization_id = candidacy.user_id, job.id, ctx.org.id
    session.status, session.invited_by, session.invited_at = InterviewStatus.INVITED, ctx.user.id, datetime.utcnow()
    session.questions = session.answers = session.model = None
    session.started_at = session.completed_at = session.reviewed_by = session.reviewed_at = None
    session.disclosure_version = session.disclosure_accepted_at = session.purged_at = None
    set_status(candidacy, CandidacyStatus.INTERVIEW_INVITED, ctx.user)
    await db.flush()
    await audit(db, "interview.invited", ctx.user.id, "interview", session.id,
                {"job_id": job.id, "candidacy_id": candidacy.id}, request, organization_id=ctx.org.id)
    return await _review_out(db, session)


@router.delete(BASE, response_model=InterviewReview)
async def cancel(job_id: int, candidacy_id: int, request: Request, db: AsyncSession = Depends(get_db),
                 ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job, candidacy, _ = await locked_candidacy(db, ctx, job_id, candidacy_id)
    session = await _session(db, candidacy, lock=True)
    if session is None or session.status != InterviewStatus.INVITED:
        raise HTTPException(status_code=409, detail="Only an invitation the candidate hasn't started can be cancelled")
    session.status = InterviewStatus.CANCELLED
    set_status(candidacy, CandidacyStatus.SHORTLISTED, ctx.user)
    await audit(db, "interview.cancelled", ctx.user.id, "interview", session.id,
                {"job_id": job.id, "candidacy_id": candidacy.id}, request, organization_id=ctx.org.id)
    return await _review_out(db, session)


@router.post(f"{BASE}/evaluation/retry", response_model=InterviewReview,
             dependencies=[Depends(interview_ai_limiter)])
async def retry_evaluation(job_id: int, candidacy_id: int, request: Request, db: AsyncSession = Depends(get_db),
                           ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job, candidacy, consent = await locked_candidacy(db, ctx, job_id, candidacy_id)
    session = await _session(db, candidacy, lock=True)
    if session is None or session.status != InterviewStatus.COMPLETED:
        raise HTTPException(status_code=409, detail="The interview has not been completed")
    evaluation = await db.scalar(select(InterviewEvaluation).where(InterviewEvaluation.session_id == session.id))
    if not interviews.can_retry(evaluation):
        raise HTTPException(status_code=409, detail="The evaluation is already available or still running")
    if not gemini.enabled():
        raise gemini.GeminiDisabled()
    if evaluation is None:
        evaluation = InterviewEvaluation(session_id=session.id, attempts=0)
        db.add(evaluation)
    candidate = await db.get(User, candidacy.user_id)
    terms = interviews.redaction_terms((consent.snapshot or {}).get("personal"),
                                       extra=[candidate.full_name if candidate else None,
                                              candidate.email if candidate else None])
    await audit(db, "interview.evaluation_retried", ctx.user.id, "interview", session.id, {"job_id": job.id},
                request, organization_id=ctx.org.id)
    await interviews.run_evaluation(db, job, session, candidacy, evaluation, terms)
    return await _review_out(db, session)


@router.post(f"{BASE}/review", response_model=InterviewReview)
async def mark_reviewed(job_id: int, candidacy_id: int, request: Request, db: AsyncSession = Depends(get_db),
                        ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    """A person has looked at the answers (with or without AI feedback); the decision is now theirs."""
    job, candidacy, _ = await locked_candidacy(db, ctx, job_id, candidacy_id)
    session = await _session(db, candidacy, lock=True)
    if session is None or session.status != InterviewStatus.COMPLETED:
        raise HTTPException(status_code=409, detail="The interview has not been completed")
    if session.reviewed_at is not None:
        raise HTTPException(status_code=409, detail="This interview has already been marked as reviewed")
    session.reviewed_by, session.reviewed_at = ctx.user.id, datetime.utcnow()
    if candidacy.status == CandidacyStatus.INTERVIEW_COMPLETED:
        set_status(candidacy, CandidacyStatus.DECISION_PENDING, ctx.user)
    await audit(db, "interview.reviewed", ctx.user.id, "interview", session.id,
                {"job_id": job.id, "candidacy_id": candidacy.id}, request, organization_id=ctx.org.id)
    return await _review_out(db, session)
