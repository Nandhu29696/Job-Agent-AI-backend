"""
Shared helpers for changing a candidacy's pipeline status.

Every status change goes through set_status, which records who made it and
when. Callers lock the candidacy first (locked_candidacy) so a concurrent
withdrawal or decision is never overwritten.
"""
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.job import Job
from app.models.recruiting import Candidacy, CandidacyStatus, ShareConsent
from app.models.user import User
from app.services.org_access import OrgContext, get_visible_candidacy


async def locked_candidacy(db: AsyncSession, ctx: OrgContext, job_id: int,
                           candidacy_id: int) -> tuple[Job, Candidacy, ShareConsent]:
    job, candidacy, consent = await get_visible_candidacy(db, ctx, job_id, candidacy_id)
    await db.refresh(candidacy, with_for_update=True)
    if candidacy.active_consent_id != consent.id or candidacy.status == CandidacyStatus.WITHDRAWN:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return job, candidacy, consent


def set_status(candidacy: Candidacy, status: str, user: User | None) -> None:
    candidacy.status = status
    candidacy.status_changed_by = user.id if user else None
    candidacy.status_changed_at = datetime.utcnow()
