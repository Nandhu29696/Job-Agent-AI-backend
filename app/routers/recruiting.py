"""
HR side of candidate review (Phase 3; matching and shortlisting follow in Phase 4).

Owners, HR and the job's assigned managers see candidates who shared a
profile for that job, and only through a consent that has not ended. Every
lookup goes through app/services/org_access.py.
"""
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.recruiting import ShareConsent
from app.schemas.sharing import CandidateDetail, CandidateSummary
from app.services import sharing
from app.services.org_access import (
    OrgContext, get_org_job, get_visible_candidacy, org_access, visible_candidacies_query,
)

router = APIRouter()


@router.get("/{org_id}/jobs/{job_id}/candidates", response_model=list[CandidateSummary])
async def list_candidates(job_id: int, db: AsyncSession = Depends(get_db), ctx: OrgContext = Depends(org_access())):
    job = await get_org_job(db, ctx, job_id)
    rows = (await db.execute(visible_candidacies_query(job).order_by(ShareConsent.granted_at.desc()))).all()
    return [CandidateSummary(id=c.id, status=c.status, shared_at=s.granted_at, **sharing.summarize(s.snapshot))
            for c, s in rows]


@router.get("/{org_id}/jobs/{job_id}/candidates/{candidacy_id}", response_model=CandidateDetail)
async def candidate_detail(job_id: int, candidacy_id: int, db: AsyncSession = Depends(get_db),
                           ctx: OrgContext = Depends(org_access())):
    job, candidacy, consent = await get_visible_candidacy(db, ctx, job_id, candidacy_id)
    return CandidateDetail(id=candidacy.id, job_id=job.id, status=candidacy.status,
                           status_changed_at=candidacy.status_changed_at, shared_at=consent.granted_at,
                           profile=consent.snapshot)
