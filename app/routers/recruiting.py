"""
HR side of candidate review: matching, filters and shortlisting.

Owners, HR and the job's assigned managers see candidates who shared a
profile for that job, and only through a consent that has not ended. Every
lookup goes through app/services/org_access.py.

ATS and job-fit results are shown separately and never change a candidate's
status (REQ-010, REQ-011). Shortlisting is an explicit decision by an owner or
HR member, recorded with who made it and when (REQ-012).
"""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.job import Job
from app.models.organization import OrgRole
from app.models.recruiting import Candidacy, CandidacyStatus, MatchAssessment, ShareConsent
from app.models.user import User
from app.schemas.recruiting import (
    AssessmentOut, CandidateDetail, CandidateList, CandidateSummary, PersonRef, RefreshResult, ShortlistOut,
)
from app.services import job_fit, matching, sharing
from app.services.audit import audit
from app.services.org_access import (
    OrgContext, get_org_job, get_visible_candidacy, org_access, visible_candidacies_query,
)

router = APIRouter()

# Statuses HR can filter by; withdrawn candidates are never visible here
ReviewStatus = Literal["shared", "shortlisted", "interview_invited", "interview_in_progress",
                       "interview_completed", "decision_pending"]


def _assessment_out(a: MatchAssessment, job: Job) -> AssessmentOut:
    return AssessmentOut(ats_score=a.ats_score, ats=a.ats_result, fit_score=a.fit_score, fit=a.fit_result,
                         requirements_revision=a.requirements_revision, current_revision=job.requirements_revision,
                         stale=matching.is_stale(a, job), computed_at=a.computed_at)


def _summary(c: Candidacy, s: ShareConsent, a: MatchAssessment, job: Job) -> CandidateSummary:
    fit = a.fit_result
    required = fit.get("required_skills") or []
    exp = fit.get("experience") or {}
    return CandidateSummary(
        id=c.id, status=c.status, shared_at=s.granted_at, **sharing.summarize(s.snapshot),
        fit_score=a.fit_score, ats_score=a.ats_score, stale=matching.is_stale(a, job),
        required_matched=sum(1 for r in required if r.get("matched")), required_total=len(required),
        experience_years=exp.get("candidate_years"), meets_experience=exp.get("meets"),
    )


async def _person(db: AsyncSession, user_id: int | None) -> PersonRef | None:
    user = await db.get(User, user_id) if user_id else None
    return PersonRef(name=user.full_name or "", email=user.email) if user else None


@router.get("/{org_id}/jobs/{job_id}/candidates", response_model=CandidateList)
async def list_candidates(
    job_id: int,
    skill: list[str] = Query(default=[], max_length=20, description="Only candidates showing every listed skill"),
    min_fit: int | None = Query(None, ge=0, le=100),
    meets_experience: bool = False,
    status: ReviewStatus | None = None,
    sort: Literal["fit", "ats", "recent"] = "fit",
    db: AsyncSession = Depends(get_db),
    ctx: OrgContext = Depends(org_access()),
):
    """Filters narrow this view only; they never reject anyone or change a status (REQ-011)."""
    job = await get_org_job(db, ctx, job_id)
    rows = (await db.execute(visible_candidacies_query(job).order_by(ShareConsent.granted_at.desc()))).all()
    assessments, _ = await matching.assessments_for(db, job, rows)

    wanted = [w.strip() for w in skill if w.strip()]
    shown = []
    for c, s in rows:
        a = assessments[c.id]
        if status and c.status != status:
            continue
        if min_fit is not None and (a.fit_score or 0) < min_fit:
            continue
        if meets_experience and (a.fit_result.get("experience") or {}).get("meets") is not True:
            continue
        if wanted and not all(job_fit.has_skill(s.snapshot, w) for w in wanted):
            continue
        shown.append(_summary(c, s, a, job))

    if sort == "fit":
        shown.sort(key=lambda x: (x.fit_score is None, -(x.fit_score or 0), -x.ats_score))
    elif sort == "ats":
        shown.sort(key=lambda x: -x.ats_score)
    return CandidateList(items=shown, total=len(rows))


@router.post("/{org_id}/jobs/{job_id}/assessments/refresh", response_model=RefreshResult)
async def refresh_assessments(job_id: int, db: AsyncSession = Depends(get_db),
                              ctx: OrgContext = Depends(org_access())):
    """Recompute results that predate the job's current requirements."""
    job = await get_org_job(db, ctx, job_id)
    rows = (await db.execute(visible_candidacies_query(job))).all()
    _, updated = await matching.assessments_for(db, job, rows, refresh_stale=True)
    return RefreshResult(updated=updated)


@router.get("/{org_id}/jobs/{job_id}/candidates/{candidacy_id}", response_model=CandidateDetail)
async def candidate_detail(job_id: int, candidacy_id: int, db: AsyncSession = Depends(get_db),
                           ctx: OrgContext = Depends(org_access())):
    job, candidacy, consent = await get_visible_candidacy(db, ctx, job_id, candidacy_id)
    assessments, _ = await matching.assessments_for(db, job, [(candidacy, consent)])
    return CandidateDetail(
        id=candidacy.id, job_id=job.id, status=candidacy.status, status_changed_at=candidacy.status_changed_at,
        shared_at=consent.granted_at, profile=consent.snapshot,
        assessment=_assessment_out(assessments[candidacy.id], job),
        shortlisted_by=await _person(db, candidacy.shortlisted_by), shortlisted_at=candidacy.shortlisted_at,
    )


async def _locked_candidacy(db: AsyncSession, ctx: OrgContext, job_id: int, candidacy_id: int):
    job, candidacy, consent = await get_visible_candidacy(db, ctx, job_id, candidacy_id)
    # Lock, then re-check: a concurrent withdrawal or decision must not be overwritten
    await db.refresh(candidacy, with_for_update=True)
    if candidacy.active_consent_id != consent.id or candidacy.status == CandidacyStatus.WITHDRAWN:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return job, candidacy, consent


def _set_status(candidacy: Candidacy, status: str, user: User) -> None:
    candidacy.status = status
    candidacy.status_changed_by = user.id
    candidacy.status_changed_at = datetime.utcnow()


@router.post("/{org_id}/jobs/{job_id}/candidates/{candidacy_id}/shortlist", response_model=ShortlistOut)
async def shortlist(job_id: int, candidacy_id: int, request: Request, db: AsyncSession = Depends(get_db),
                    ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job, candidacy, consent = await _locked_candidacy(db, ctx, job_id, candidacy_id)
    if candidacy.status != CandidacyStatus.SHARED:
        raise HTTPException(status_code=409, detail="Only candidates who are still under review can be shortlisted")
    assessments, _ = await matching.assessments_for(db, job, [(candidacy, consent)])
    a = assessments[candidacy.id]
    _set_status(candidacy, CandidacyStatus.SHORTLISTED, ctx.user)
    candidacy.shortlisted_by, candidacy.shortlisted_at = ctx.user.id, candidacy.status_changed_at
    # Record what the decision-maker was looking at
    await audit(db, "candidacy.shortlisted", ctx.user.id, "candidacy", candidacy.id,
                {"job_id": job.id, "fit_score": a.fit_score, "ats_score": a.ats_score,
                 "requirements_revision": a.requirements_revision, "result_was_stale": matching.is_stale(a, job)},
                request, organization_id=ctx.org.id)
    return ShortlistOut(id=candidacy.id, status=candidacy.status,
                        shortlisted_by=PersonRef(name=ctx.user.full_name or "", email=ctx.user.email),
                        shortlisted_at=candidacy.shortlisted_at)


@router.delete("/{org_id}/jobs/{job_id}/candidates/{candidacy_id}/shortlist", response_model=ShortlistOut)
async def undo_shortlist(job_id: int, candidacy_id: int, request: Request, db: AsyncSession = Depends(get_db),
                         ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job, candidacy, _ = await _locked_candidacy(db, ctx, job_id, candidacy_id)
    if candidacy.status != CandidacyStatus.SHORTLISTED:
        raise HTTPException(status_code=409, detail="Only a shortlisted candidate who has not been invited "
                                                    "to an interview can be moved back")
    _set_status(candidacy, CandidacyStatus.SHARED, ctx.user)
    candidacy.shortlisted_by = candidacy.shortlisted_at = None
    await audit(db, "candidacy.unshortlisted", ctx.user.id, "candidacy", candidacy.id, {"job_id": job.id},
                request, organization_id=ctx.org.id)
    return ShortlistOut(id=candidacy.id, status=candidacy.status)
