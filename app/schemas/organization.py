from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field


class OrgCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=150)

    model_config = {"str_strip_whitespace": True}


class OrgUpdate(OrgCreate):
    pass


class OrgOut(BaseModel):
    id: int
    name: str
    slug: str
    is_active: bool
    created_at: datetime
    role: str  # the caller's role in this organization

    @classmethod
    def build(cls, org, role: str) -> "OrgOut":
        return cls(id=org.id, name=org.name, slug=org.slug, is_active=org.is_active,
                   created_at=org.created_at, role=role)


class MemberOut(BaseModel):
    id: int
    user_id: int
    email: str
    full_name: str | None
    role: str
    is_active: bool
    created_at: datetime


class MemberUpdate(BaseModel):
    role: Literal["owner", "hr", "manager"] | None = None
    is_active: bool | None = None


class InviteCreate(BaseModel):
    email: EmailStr
    role: Literal["hr", "manager"]


class InviteOut(BaseModel):
    id: int
    email: str
    role: str
    expires_at: datetime
    created_at: datetime

    model_config = {"from_attributes": True}


class InviteToken(BaseModel):
    token: str = Field(..., min_length=20, max_length=200)
