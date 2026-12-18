from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

Skill = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
SkillList = Annotated[list[Skill], Field(max_length=30)]


def _dedupe(skills: list[str] | None) -> list[str] | None:
    """Drop case-insensitive duplicates, keeping the first spelling."""
    if skills is None:
        return None
    seen, out = set(), []
    for s in skills:
        if s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


class _SalaryCheck(BaseModel):
    @model_validator(mode="after")
    def _salary_range(self):
        lo, hi = getattr(self, "salary_min", None), getattr(self, "salary_max", None)
        if lo is not None and hi is not None and lo > hi:
            raise ValueError("salary_min cannot be greater than salary_max")
        return self


class OrgJobCreate(_SalaryCheck):
    title: str = Field(..., min_length=2, max_length=255)
    location: str | None = Field(None, max_length=255)
    description: str | None = Field(None, max_length=20000)
    requirements: str | None = Field(None, max_length=10000)
    salary_min: float | None = Field(None, ge=0)
    salary_max: float | None = Field(None, ge=0)
    job_type: str | None = Field(None, max_length=50)
    remote: bool = False
    required_skills: SkillList = []
    preferred_skills: SkillList = []
    min_experience_years: float | None = Field(None, ge=0, le=50)

    model_config = {"str_strip_whitespace": True}

    @field_validator("required_skills", "preferred_skills")
    @classmethod
    def _dedupe_skills(cls, v):
        return _dedupe(v)


class OrgJobUpdate(_SalaryCheck):
    title: str | None = Field(None, min_length=2, max_length=255)
    location: str | None = Field(None, max_length=255)
    description: str | None = Field(None, max_length=20000)
    requirements: str | None = Field(None, max_length=10000)
    salary_min: float | None = Field(None, ge=0)
    salary_max: float | None = Field(None, ge=0)
    job_type: str | None = Field(None, max_length=50)
    remote: bool | None = None
    required_skills: SkillList | None = None
    preferred_skills: SkillList | None = None
    min_experience_years: float | None = Field(None, ge=0, le=50)

    model_config = {"str_strip_whitespace": True}

    @field_validator("required_skills", "preferred_skills")
    @classmethod
    def _dedupe_skills(cls, v):
        return _dedupe(v)


class AssigneeOut(BaseModel):
    user_id: int
    email: str
    full_name: str | None


class OrgJobOut(BaseModel):
    id: int
    organization_id: int
    title: str
    company: str
    location: str | None
    description: str | None
    requirements: str | None
    salary_min: float | None
    salary_max: float | None
    job_type: str | None
    remote: bool
    required_skills: list[str]
    preferred_skills: list[str]
    min_experience_years: float | None
    status: str
    requirements_revision: int
    posted_at: datetime | None
    created_at: datetime
    # Only filled for owners and HR; managers see the jobs, not who else is assigned
    assigned_managers: list[AssigneeOut] = []


class AssignBody(BaseModel):
    user_id: int
