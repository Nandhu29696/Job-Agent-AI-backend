"""
The single place that decides who may act inside a recruiting organization.

Rules:
- Access comes only from an active OrganizationMember row. The global
  users.role (admin, super_admin) grants nothing here (REQ-021).
- A user who is not an active member gets 404, so the organization's
  existence is not revealed to outsiders.
- A member of a deactivated organization, or whose organization role is not
  allowed for the action, gets 403.

Every recruiting endpoint must obtain its OrgContext from `org_access(...)`
and scope its queries by `ctx.org.id`; never trust an organization id taken
from a request body.
"""
from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.job import Job
from app.models.organization import JobAssignment, Organization, OrganizationMember, OrgRole
from app.models.recruiting import Candidacy, CandidacyStatus, ShareConsent
from app.models.user import User


@dataclass
class OrgContext:
    org: Organization
    member: OrganizationMember
    user: User

    @property
    def role(self) -> str:
        return self.member.role


def org_not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found")


async def load_org_context(db: AsyncSession, user: User, org_id: int,
                           roles: tuple[str, ...] = OrgRole.ALL) -> OrgContext:
    member = (await db.execute(select(OrganizationMember).where(
        OrganizationMember.organization_id == org_id,
        OrganizationMember.user_id == user.id,
        OrganizationMember.is_active == True,  # noqa: E712
    ))).scalar_one_or_none()
    if member is None:
        raise org_not_found()
    if not member.organization.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="This organization has been deactivated")
    if member.role not in roles:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Your role in this organization does not allow this")
    return OrgContext(org=member.organization, member=member, user=user)


def org_jobs_query(ctx: OrgContext) -> Select:
    """Jobs the caller may see in this organization: all of them for owners and
    HR, only explicitly assigned ones for managers (REQ-003)."""
    stmt = select(Job).where(Job.organization_id == ctx.org.id)
    if ctx.role == OrgRole.MANAGER:
        stmt = stmt.where(Job.id.in_(
            select(JobAssignment.job_id).where(JobAssignment.user_id == ctx.user.id)))
    return stmt


async def get_org_job(db: AsyncSession, ctx: OrgContext, job_id: int) -> Job:
    job = (await db.execute(org_jobs_query(ctx).where(Job.id == job_id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return job


def visible_candidacies_query(job: Job) -> Select:
    """Candidacies HR may see for a job: only those backed by a consent that
    has not ended, for this exact job and organization (REQ-009, SC-002)."""
    return (
        select(Candidacy, ShareConsent)
        .join(ShareConsent, ShareConsent.id == Candidacy.active_consent_id)
        .where(
            Candidacy.job_id == job.id,
            Candidacy.organization_id == job.organization_id,
            Candidacy.status != CandidacyStatus.WITHDRAWN,
            ShareConsent.job_id == job.id,
            ShareConsent.organization_id == job.organization_id,
            ShareConsent.ended_at.is_(None),
        )
    )


async def get_visible_candidacy(db: AsyncSession, ctx: OrgContext, job_id: int,
                                candidacy_id: int) -> tuple[Job, Candidacy, ShareConsent]:
    job = await get_org_job(db, ctx, job_id)  # also enforces manager assignment
    row = (await db.execute(visible_candidacies_query(job).where(Candidacy.id == candidacy_id))).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found")
    return job, row[0], row[1]


def org_access(*roles: str):
    """FastAPI dependency for routes with an `{org_id}` path parameter."""
    allowed = roles or OrgRole.ALL

    async def dependency(
        org_id: int,
        db: AsyncSession = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> OrgContext:
        return await load_org_context(db, user, org_id, allowed)

    return dependency
