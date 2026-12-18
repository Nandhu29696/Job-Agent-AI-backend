"""
Candidate side of consent (Phase 3, US2, REQ-006–009).

A candidate shares a frozen snapshot of one of their resumes with the
organization behind one published job, can review what they shared, share
an updated snapshot, and withdraw at any time. Only the candidate's own
candidacies are reachable here.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.application import Application
from app.models.job import Job
from app.models.recruiting import Candidacy, CandidacyStatus, ConsentEnd, ShareConsent
from app.models.resume import Resume
from app.models.user import User
from app.schemas.sharing import MyShare, MyShareDetail, ShareBody, SharePreview
from app.services import interviews, sharing
from app.services.audit import audit
from app.services.job_visibility import get_public_job

router = APIRouter()

NOT_SHAREABLE = "Add your experience, skills or summary to this resume before sharing it"


async def _shareable_job(db: AsyncSession, job_id: int) -> Job:
    job = await get_public_job(db, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.organization_id is None:
        raise HTTPException(status_code=400, detail="This listing isn't managed by a hiring team on JobAgent, "
                                                    "so profiles can't be shared with it")
    return job


async def _own_resume(db: AsyncSession, user: User, resume_id: int) -> Resume:
    resume = await db.get(Resume, resume_id)
    if resume is None or resume.user_id != user.id:
        raise HTTPException(status_code=404, detail="Resume not found")
    return resume


async def _own_candidacy(db: AsyncSession, user: User, candidacy_id: int, *, lock: bool = False) -> Candidacy:
    stmt = select(Candidacy).where(Candidacy.id == candidacy_id, Candidacy.user_id == user.id)
    if lock:
        stmt = stmt.with_for_update()
    candidacy = (await db.execute(stmt)).scalar_one_or_none()
    if candidacy is None:
        raise HTTPException(status_code=404, detail="Shared profile not found")
    return candidacy


def _my_share(c: Candidacy, job: Job, consent: ShareConsent | None, cls=MyShare, **extra):
    active = consent is not None and consent.ended_at is None
    return cls(id=c.id, job_id=job.id, job_title=job.title, company=job.company, job_status=job.status,
               status=c.status, active=active, shared_at=consent.granted_at if active else None,
               status_changed_at=c.status_changed_at,
               resume_title=(consent.snapshot or {}).get("resume_title") if active else None, **extra)


@router.post("/preview", response_model=SharePreview)
async def preview_share(body: ShareBody, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    job = await _shareable_job(db, body.job_id)
    resume = await _own_resume(db, user, body.resume_id)
    snapshot = sharing.build_snapshot(resume)
    existing = (await db.execute(select(Candidacy.id).where(
        Candidacy.user_id == user.id, Candidacy.job_id == job.id,
        Candidacy.active_consent_id.is_not(None)))).first()
    return SharePreview(job_id=job.id, job_title=job.title, company=job.company, snapshot=snapshot,
                        excluded=sharing.excluded_labels(resume), shareable=sharing.is_shareable(snapshot),
                        already_shared=existing is not None)


@router.post("/", response_model=MyShare, status_code=201)
async def share_profile(body: ShareBody, request: Request, db: AsyncSession = Depends(get_db),
                        user: User = Depends(get_current_user)):
    job = await _shareable_job(db, body.job_id)
    resume = await _own_resume(db, user, body.resume_id)
    snapshot = sharing.build_snapshot(resume)
    if not sharing.is_shareable(snapshot):
        raise HTTPException(status_code=400, detail=NOT_SHAREABLE)

    now = datetime.utcnow()
    candidacy = (await db.execute(select(Candidacy).where(
        Candidacy.user_id == user.id, Candidacy.job_id == job.id).with_for_update())).scalar_one_or_none()
    replaced = False
    if candidacy is not None and candidacy.active_consent_id:
        previous = await db.get(ShareConsent, candidacy.active_consent_id)
        if previous is not None and previous.ended_at is None:
            previous.ended_at, previous.end_reason = now, ConsentEnd.REPLACED
            replaced = True

    consent = ShareConsent(user_id=user.id, job_id=job.id, organization_id=job.organization_id,
                           resume_id=resume.id, snapshot=snapshot, granted_at=now)
    db.add(consent)
    await db.flush()

    if candidacy is None:
        candidacy = Candidacy(user_id=user.id, job_id=job.id, organization_id=job.organization_id,
                              active_consent_id=consent.id, status=CandidacyStatus.SHARED,
                              status_changed_by=user.id, status_changed_at=now)
        db.add(candidacy)
    else:
        candidacy.active_consent_id = consent.id
        if candidacy.status == CandidacyStatus.WITHDRAWN:  # sharing again restarts the pipeline
            candidacy.status, candidacy.status_changed_by, candidacy.status_changed_at = (
                CandidacyStatus.SHARED, user.id, now)

    # Keep the job on the candidate's own applications board (and viewable after it closes)
    tracked = (await db.execute(select(Application.id).where(
        Application.user_id == user.id, Application.job_id == job.id))).first()
    if not tracked:
        db.add(Application(user_id=user.id, job_id=job.id, status="applied", applied_at=now))

    await db.flush()
    await audit(db, "consent.granted", user.id, "candidacy", candidacy.id,
                {"job_id": job.id, "consent_id": consent.id, "replaced": replaced}, request,
                organization_id=job.organization_id)
    return _my_share(candidacy, job, consent)


@router.get("/", response_model=list[MyShare])
async def my_shares(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    rows = (await db.execute(
        select(Candidacy, Job, ShareConsent).join(Job, Job.id == Candidacy.job_id)
        .outerjoin(ShareConsent, ShareConsent.id == Candidacy.active_consent_id)
        .where(Candidacy.user_id == user.id).order_by(Candidacy.updated_at.desc())
    )).all()
    return [_my_share(c, j, s) for c, j, s in rows]


@router.get("/{candidacy_id}", response_model=MyShareDetail)
async def my_share(candidacy_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    candidacy = await _own_candidacy(db, user, candidacy_id)
    job = await db.get(Job, candidacy.job_id)
    consent = await db.get(ShareConsent, candidacy.active_consent_id) if candidacy.active_consent_id else None
    active = consent is not None and consent.ended_at is None
    return _my_share(candidacy, job, consent, MyShareDetail, snapshot=consent.snapshot if active else None)


@router.post("/{candidacy_id}/withdraw", response_model=MyShare)
async def withdraw(candidacy_id: int, request: Request, db: AsyncSession = Depends(get_db),
                   user: User = Depends(get_current_user)):
    candidacy = await _own_candidacy(db, user, candidacy_id, lock=True)
    consent = await db.get(ShareConsent, candidacy.active_consent_id) if candidacy.active_consent_id else None
    if consent is None or consent.ended_at is not None:
        raise HTTPException(status_code=400, detail="You are not sharing your profile for this job")
    now = datetime.utcnow()
    consent.ended_at, consent.end_reason = now, ConsentEnd.WITHDRAWN
    candidacy.active_consent_id = None
    candidacy.status, candidacy.status_changed_by, candidacy.status_changed_at = (
        CandidacyStatus.WITHDRAWN, user.id, now)
    await interviews.hide_on_withdrawal(db, candidacy)
    await db.flush()
    await audit(db, "consent.withdrawn", user.id, "candidacy", candidacy.id,
                {"job_id": candidacy.job_id, "consent_id": consent.id}, request,
                organization_id=candidacy.organization_id)
    return _my_share(candidacy, await db.get(Job, candidacy.job_id), None)
