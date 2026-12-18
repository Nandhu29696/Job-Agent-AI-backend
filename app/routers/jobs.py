from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_

from app.database import get_db
from app.models.job import Job
from app.models.employee import Employee
from app.schemas.job import JobCreate, JobOut, JobUpdate
from app.dependencies import get_current_user, get_optional_user, require_admin
from app.models.user import User, UserRole
from app.services.job_visibility import get_viewable_job, public_job_clause

router = APIRouter()


async def _legacy_job(db: AsyncSession, job_id: int) -> Job:
    """Staff endpoints manage only legacy board jobs; organization jobs belong to their HR team."""
    job = (await db.execute(
        select(Job).where(Job.id == job_id, Job.organization_id.is_(None)))).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.get("/", response_model=list[JobOut])
async def list_jobs(
    q: str | None = Query(None, description="Search in title, company, description"),
    location: str | None = None,
    remote: bool | None = None,
    job_type: str | None = None,
    match_skills: bool = Query(False, description="Filter jobs matching the logged-in employee's skills"),
    include_inactive: bool = Query(False, description="Admins only: include unlisted jobs"),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    if include_inactive and current_user and current_user.role in UserRole.STAFF:
        stmt = select(Job).where(Job.organization_id.is_(None))  # staff manage legacy jobs only
    else:
        stmt = select(Job).where(public_job_clause())

    if q:
        stmt = stmt.where(
            or_(
                Job.title.ilike(f"%{q}%"),
                Job.company.ilike(f"%{q}%"),
                Job.description.ilike(f"%{q}%"),
            )
        )
    if location:
        stmt = stmt.where(Job.location.ilike(f"%{location}%"))
    if remote is not None:
        stmt = stmt.where(Job.remote == remote)
    if job_type:
        stmt = stmt.where(Job.job_type == job_type)

    # Skills-based filtering: match employee skills against job title/requirements/description
    if match_skills and current_user and current_user.role == UserRole.EMPLOYEE:
        emp_result = await db.execute(
            select(Employee).where(Employee.user_id == current_user.id)
        )
        employee = emp_result.scalar_one_or_none()
        if employee and employee.skills:
            skill_list = [s.strip() for s in employee.skills.split(",") if s.strip()]
            if skill_list:
                skill_filters = [
                    or_(
                        Job.title.ilike(f"%{skill}%"),
                        Job.description.ilike(f"%{skill}%"),
                        Job.requirements.ilike(f"%{skill}%"),
                    )
                    for skill in skill_list
                ]
                stmt = stmt.where(or_(*skill_filters))

    stmt = stmt.order_by(Job.created_at.desc()).offset(skip).limit(limit)
    result = await db.execute(stmt)
    return result.scalars().all()


@router.post("/", response_model=JobOut, status_code=201)
async def create_job(
    data: JobCreate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    job = Job(**data.model_dump())
    db.add(job)
    await db.flush()
    await db.refresh(job)
    return job


@router.get("/{job_id}", response_model=JobOut)
async def get_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    job = await get_viewable_job(db, job_id, current_user)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.patch("/{job_id}", response_model=JobOut)
async def update_job(
    job_id: int,
    data: JobUpdate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    job = await _legacy_job(db, job_id)
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(job, field, value)
    await db.flush()
    await db.refresh(job)
    return job


@router.delete("/{job_id}", status_code=204)
async def delete_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    job = await _legacy_job(db, job_id)
    await db.delete(job)
