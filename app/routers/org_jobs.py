"""
Organization jobs and hiring-manager assignment (Phase 2, REQ-003, REQ-005).

Owners and HR create, edit, publish and close jobs and assign managers.
Managers can read only the jobs assigned to them. All lookups are scoped by
app/services/org_access.py; public visibility of published jobs is decided by
app/services/job_visibility.py.
"""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.job import Job, JobStatus
from app.models.organization import JobAssignment, OrganizationMember, OrgRole
from app.models.user import User
from app.schemas.org_job import AssignBody, AssigneeOut, OrgJobCreate, OrgJobOut, OrgJobUpdate
from app.services.audit import audit
from app.services.org_access import OrgContext, get_org_job, org_access, org_jobs_query

router = APIRouter()

# Fields that feed candidate matching; changing one makes earlier match results outdated
REQUIREMENT_FIELDS = {"required_skills", "preferred_skills", "min_experience_years", "requirements"}
NOT_NULL_FIELDS = {"title", "remote"}
SKILL_FIELDS = {"required_skills", "preferred_skills"}


async def _assignees(db: AsyncSession, job_ids: list[int]) -> dict[int, list[AssigneeOut]]:
    if not job_ids:
        return {}
    rows = (await db.execute(
        select(JobAssignment.job_id, User).join(User, User.id == JobAssignment.user_id)
        .where(JobAssignment.job_id.in_(job_ids)).order_by(JobAssignment.created_at)
    )).all()
    out: dict[int, list[AssigneeOut]] = {}
    for job_id, user in rows:
        out.setdefault(job_id, []).append(AssigneeOut(user_id=user.id, email=user.email, full_name=user.full_name))
    return out


def _out(job: Job, assignees: list[AssigneeOut] | None = None) -> OrgJobOut:
    return OrgJobOut(
        id=job.id, organization_id=job.organization_id, title=job.title, company=job.company,
        location=job.location, description=job.description, requirements=job.requirements,
        salary_min=job.salary_min, salary_max=job.salary_max, job_type=job.job_type, remote=bool(job.remote),
        required_skills=job.required_skills or [], preferred_skills=job.preferred_skills or [],
        min_experience_years=job.min_experience_years, status=job.status,
        requirements_revision=job.requirements_revision, posted_at=job.posted_at, created_at=job.created_at,
        assigned_managers=assignees or [],
    )


async def _detail(db: AsyncSession, ctx: OrgContext, job: Job) -> OrgJobOut:
    if ctx.role not in OrgRole.ADMINS:
        return _out(job)
    return _out(job, (await _assignees(db, [job.id])).get(job.id, []))


# ── Jobs ─────────────────────────────────────────────────────────────────────

@router.get("/{org_id}/jobs", response_model=list[OrgJobOut])
async def list_org_jobs(status: Literal["draft", "published", "closed"] | None = None,
                        db: AsyncSession = Depends(get_db), ctx: OrgContext = Depends(org_access())):
    stmt = org_jobs_query(ctx)
    if status:
        stmt = stmt.where(Job.status == status)
    jobs = (await db.execute(stmt.order_by(Job.created_at.desc(), Job.id.desc()))).scalars().all()
    assignees = await _assignees(db, [j.id for j in jobs]) if ctx.role in OrgRole.ADMINS else {}
    return [_out(j, assignees.get(j.id)) for j in jobs]


@router.post("/{org_id}/jobs", response_model=OrgJobOut, status_code=201)
async def create_org_job(body: OrgJobCreate, request: Request, db: AsyncSession = Depends(get_db),
                         ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job = Job(**body.model_dump(), company=ctx.org.name, organization_id=ctx.org.id, status=JobStatus.DRAFT,
              source="organization", is_active=True, requirements_revision=1, created_by=ctx.user.id)
    db.add(job)
    await db.flush()
    await audit(db, "job.created", ctx.user.id, "job", job.id, {"title": job.title}, request,
                organization_id=ctx.org.id)
    return _out(job)


@router.get("/{org_id}/jobs/{job_id}", response_model=OrgJobOut)
async def get_org_job_detail(job_id: int, db: AsyncSession = Depends(get_db),
                             ctx: OrgContext = Depends(org_access())):
    return await _detail(db, ctx, await get_org_job(db, ctx, job_id))


@router.patch("/{org_id}/jobs/{job_id}", response_model=OrgJobOut)
async def update_org_job(job_id: int, body: OrgJobUpdate, request: Request, db: AsyncSession = Depends(get_db),
                         ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job = await get_org_job(db, ctx, job_id)
    changes = body.model_dump(exclude_unset=True)
    for field in NOT_NULL_FIELDS & changes.keys():
        if changes[field] is None:
            raise HTTPException(status_code=422, detail=f"{field} cannot be empty")
    for field in SKILL_FIELDS & changes.keys():
        changes[field] = changes[field] or []

    lo = changes.get("salary_min", job.salary_min)
    hi = changes.get("salary_max", job.salary_max)
    if lo is not None and hi is not None and lo > hi:
        raise HTTPException(status_code=422, detail="salary_min cannot be greater than salary_max")
    if job.status == JobStatus.PUBLISHED and "required_skills" in changes and not changes["required_skills"]:
        raise HTTPException(status_code=400, detail="A published job needs at least one required skill")

    def current(field):
        value = getattr(job, field)
        return (value or []) if field in SKILL_FIELDS else value

    changed = sorted(f for f, v in changes.items() if current(f) != v)
    for field in changed:
        setattr(job, field, changes[field])
    if REQUIREMENT_FIELDS.intersection(changed):
        job.requirements_revision += 1
    if changed:
        await audit(db, "job.updated", ctx.user.id, "job", job.id,
                    {"fields": changed, "requirements_revision": job.requirements_revision}, request,
                    organization_id=ctx.org.id)
    await db.flush()
    return await _detail(db, ctx, job)


@router.post("/{org_id}/jobs/{job_id}/publish", response_model=OrgJobOut)
async def publish_org_job(job_id: int, request: Request, db: AsyncSession = Depends(get_db),
                          ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job = await get_org_job(db, ctx, job_id)
    if job.status == JobStatus.PUBLISHED:
        raise HTTPException(status_code=400, detail="This job is already published")
    missing = [label for label, ok in (("a description", bool((job.description or "").strip())),
                                       ("at least one required skill", bool(job.required_skills)))
               if not ok]
    if missing:
        raise HTTPException(status_code=400, detail=f"Add {' and '.join(missing)} before publishing")
    job.status = JobStatus.PUBLISHED
    job.company = ctx.org.name
    job.posted_at = job.posted_at or datetime.utcnow()
    await audit(db, "job.published", ctx.user.id, "job", job.id, {"title": job.title}, request,
                organization_id=ctx.org.id)
    await db.flush()
    return await _detail(db, ctx, job)


@router.post("/{org_id}/jobs/{job_id}/close", response_model=OrgJobOut)
async def close_org_job(job_id: int, request: Request, db: AsyncSession = Depends(get_db),
                        ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job = await get_org_job(db, ctx, job_id)
    if job.status == JobStatus.CLOSED:
        raise HTTPException(status_code=400, detail="This job is already closed")
    job.status = JobStatus.CLOSED
    await audit(db, "job.closed", ctx.user.id, "job", job.id, {"title": job.title}, request,
                organization_id=ctx.org.id)
    await db.flush()
    return await _detail(db, ctx, job)


# ── Manager assignment ───────────────────────────────────────────────────────

@router.post("/{org_id}/jobs/{job_id}/assignments", response_model=OrgJobOut, status_code=201)
async def assign_manager(job_id: int, body: AssignBody, request: Request, db: AsyncSession = Depends(get_db),
                         ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job = await get_org_job(db, ctx, job_id)
    member = (await db.execute(select(OrganizationMember).where(
        OrganizationMember.organization_id == ctx.org.id, OrganizationMember.user_id == body.user_id,
        OrganizationMember.is_active == True,  # noqa: E712
        OrganizationMember.role == OrgRole.MANAGER))).scalar_one_or_none()
    if member is None:
        raise HTTPException(status_code=400, detail="Only active hiring managers in this organization can be assigned")
    exists = (await db.execute(select(JobAssignment.id).where(
        JobAssignment.job_id == job.id, JobAssignment.user_id == body.user_id))).first()
    if exists:
        raise HTTPException(status_code=409, detail="This manager is already assigned to the job")
    db.add(JobAssignment(job_id=job.id, user_id=body.user_id, assigned_by=ctx.user.id))
    await db.flush()
    await audit(db, "job.manager_assigned", ctx.user.id, "job", job.id, {"user_id": body.user_id}, request,
                organization_id=ctx.org.id)
    return await _detail(db, ctx, job)


@router.delete("/{org_id}/jobs/{job_id}/assignments/{user_id}", status_code=204)
async def unassign_manager(job_id: int, user_id: int, request: Request, db: AsyncSession = Depends(get_db),
                           ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    job = await get_org_job(db, ctx, job_id)
    assignment = (await db.execute(select(JobAssignment).where(
        JobAssignment.job_id == job.id, JobAssignment.user_id == user_id))).scalar_one_or_none()
    if assignment is None:
        raise HTTPException(status_code=404, detail="Assignment not found")
    await db.delete(assignment)
    await audit(db, "job.manager_unassigned", ctx.user.id, "job", job.id, {"user_id": user_id}, request,
                organization_id=ctx.org.id)
