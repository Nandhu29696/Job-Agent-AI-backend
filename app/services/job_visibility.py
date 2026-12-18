"""
Who may see a job outside its organization's recruiting area.

- Public: listed (is_active), published, and either a legacy board job or
  owned by an active organization. Drafts, closed jobs and jobs of
  deactivated organizations are never public.
- Viewable by a user: public, or a job the user already saved to their own
  applications (they saw it while it was public), or — for platform staff —
  a legacy board job they manage. Staff get nothing extra for organization
  jobs (REQ-021).

Organization members reach their own jobs through app/services/org_access.py,
not through this module.
"""
from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models.application import Application
from app.models.job import Job, JobStatus
from app.models.organization import Organization
from app.models.user import User


def public_job_clause() -> ColumnElement[bool]:
    return and_(
        Job.is_active == True,  # noqa: E712
        Job.status == JobStatus.PUBLISHED,
        or_(
            Job.organization_id.is_(None),
            Job.organization_id.in_(select(Organization.id).where(Organization.is_active == True)),  # noqa: E712
        ),
    )


def viewable_job_clause(user: User | None) -> ColumnElement[bool]:
    if user is None:
        return public_job_clause()
    saved = Job.id.in_(select(Application.job_id).where(Application.user_id == user.id))
    staff_legacy = Job.organization_id.is_(None) if user.is_staff else false()
    return or_(public_job_clause(), saved, staff_legacy)


async def get_public_job(db: AsyncSession, job_id: int | None) -> Job | None:
    if not job_id:
        return None
    return (await db.execute(select(Job).where(Job.id == job_id, public_job_clause()))).scalar_one_or_none()


async def get_viewable_job(db: AsyncSession, job_id: int | None, user: User | None) -> Job | None:
    if not job_id:
        return None
    return (await db.execute(
        select(Job).where(Job.id == job_id, viewable_job_clause(user)))).scalar_one_or_none()
