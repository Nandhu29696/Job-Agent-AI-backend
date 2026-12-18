"""
Recruiting organizations: workspaces, members and invitations (Phase 1).

Every route with `{org_id}` resolves access through `org_access`, which
returns 404 to non-members. See app/services/org_access.py.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import invite_limiter
from app.database import get_db
from app.dependencies import get_current_user
from app.models.job import Job
from app.models.organization import Organization, OrganizationInvite, OrganizationMember, OrgRole
from app.models.system import AuditLog
from app.models.user import User
from app.schemas.organization import (
    InviteCreate, InviteOut, InviteToken, MemberOut, MemberUpdate, OrgCreate, OrgOut, OrgUpdate,
)
from app.services import organizations as org_service
from app.services.audit import audit
from app.services.org_access import OrgContext, org_access

router = APIRouter()

INVALID_INVITE = "This invitation is invalid or has expired"
# Actions taken by candidates; the org log never shows who they are
CANDIDATE_ACTIONS = ("consent.", "interview.started", "interview.completed")


def _member_out(member: OrganizationMember, user: User) -> MemberOut:
    return MemberOut(id=member.id, user_id=member.user_id, email=user.email, full_name=user.full_name,
                     role=member.role, is_active=member.is_active, created_at=member.created_at)


async def _pending_invite(db: AsyncSession, token: str, *, lock: bool = False) -> tuple[OrganizationInvite, Organization]:
    stmt = select(OrganizationInvite).where(
        OrganizationInvite.token_hash == org_service.hash_invite_token(token))
    if lock:
        stmt = stmt.with_for_update()
    invite = (await db.execute(stmt)).scalar_one_or_none()
    if (invite is None or invite.accepted_at or invite.revoked_at
            or invite.expires_at <= datetime.utcnow()):
        raise HTTPException(status_code=404, detail=INVALID_INVITE)
    org = await db.get(Organization, invite.organization_id)
    if org is None or not org.is_active:
        raise HTTPException(status_code=404, detail=INVALID_INVITE)
    return invite, org


# ── Invitations (recipient side) ─────────────────────────────────────────────
# Declared before the /{org_id} routes; they take the token in the body so it
# never appears in URLs or access logs.

@router.post("/invites/preview")
async def preview_invite(body: InviteToken, db: AsyncSession = Depends(get_db),
                         user: User = Depends(get_current_user)):
    invite, org = await _pending_invite(db, body.token)
    return {"organization_name": org.name, "role": invite.role, "email": invite.email,
            "email_matches": user.email.lower() == invite.email}


@router.post("/invites/accept", response_model=OrgOut)
async def accept_invite(body: InviteToken, request: Request, db: AsyncSession = Depends(get_db),
                        user: User = Depends(get_current_user)):
    invite, org = await _pending_invite(db, body.token, lock=True)
    if user.email.lower() != invite.email:
        raise HTTPException(status_code=403, detail="This invitation was sent to a different email address. "
                                                    "Sign in with that account to accept it.")
    if not user.is_verified:
        raise HTTPException(status_code=403, detail="Verify your email before accepting an invitation")

    member = (await db.execute(select(OrganizationMember).where(
        OrganizationMember.organization_id == org.id, OrganizationMember.user_id == user.id))).scalar_one_or_none()
    if member and member.is_active:
        raise HTTPException(status_code=409, detail="You are already a member of this organization")
    if member:  # previously removed: rejoin with the invited role
        member.role, member.is_active, member.invited_by = invite.role, True, invite.invited_by
    else:
        member = OrganizationMember(organization_id=org.id, user_id=user.id, role=invite.role,
                                    invited_by=invite.invited_by)
        db.add(member)
    invite.accepted_at = datetime.utcnow()
    invite.accepted_by = user.id
    await db.flush()
    await audit(db, "member.joined", user.id, "member", member.id, {"role": invite.role, "invite_id": invite.id},
                request, organization_id=org.id)
    return OrgOut.build(org, member.role)


# ── Organizations ────────────────────────────────────────────────────────────

@router.get("/", response_model=list[OrgOut])
async def my_organizations(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    rows = (await db.execute(select(OrganizationMember).where(
        OrganizationMember.user_id == user.id, OrganizationMember.is_active == True)  # noqa: E712
        .order_by(OrganizationMember.created_at))).scalars().all()
    return [OrgOut.build(m.organization, m.role) for m in rows]


@router.post("/", response_model=OrgOut, status_code=201)
async def create_organization(body: OrgCreate, request: Request, db: AsyncSession = Depends(get_db),
                              user: User = Depends(get_current_user)):
    if not user.is_verified:
        raise HTTPException(status_code=403, detail="Verify your email before creating an organization")
    created = await db.scalar(select(func.count(Organization.id)).where(Organization.created_by == user.id))
    if created >= org_service.MAX_ORGS_CREATED_PER_USER:
        raise HTTPException(status_code=400, detail=f"You can create at most "
                                                    f"{org_service.MAX_ORGS_CREATED_PER_USER} organizations")
    org = Organization(name=body.name, slug=await org_service.unique_slug(db, body.name), created_by=user.id)
    db.add(org)
    await db.flush()
    db.add(OrganizationMember(organization_id=org.id, user_id=user.id, role=OrgRole.OWNER))
    await audit(db, "org.created", user.id, "organization", org.id, {"name": org.name}, request,
                organization_id=org.id)
    return OrgOut.build(org, OrgRole.OWNER)


@router.get("/{org_id}", response_model=OrgOut)
async def get_organization(ctx: OrgContext = Depends(org_access())):
    return OrgOut.build(ctx.org, ctx.role)


@router.patch("/{org_id}", response_model=OrgOut)
async def update_organization(body: OrgUpdate, request: Request, db: AsyncSession = Depends(get_db),
                              ctx: OrgContext = Depends(org_access(OrgRole.OWNER))):
    old = ctx.org.name
    ctx.org.name = body.name
    # Jobs show the company name publicly; keep it in step with the organization
    await db.execute(update(Job).where(Job.organization_id == ctx.org.id).values(company=body.name))
    await audit(db, "org.updated", ctx.user.id, "organization", ctx.org.id, {"name": [old, body.name]}, request,
                organization_id=ctx.org.id)
    await db.flush()
    return OrgOut.build(ctx.org, ctx.role)


# ── Members ──────────────────────────────────────────────────────────────────

@router.get("/{org_id}/members", response_model=list[MemberOut])
async def list_members(db: AsyncSession = Depends(get_db), ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    rows = (await db.execute(
        select(OrganizationMember, User).join(User, User.id == OrganizationMember.user_id)
        .where(OrganizationMember.organization_id == ctx.org.id)
        .order_by(OrganizationMember.is_active.desc(), OrganizationMember.created_at)
    )).all()
    return [_member_out(m, u) for m, u in rows]


@router.patch("/{org_id}/members/{member_id}", response_model=MemberOut)
async def update_member(member_id: int, body: MemberUpdate, request: Request, db: AsyncSession = Depends(get_db),
                        ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    member = (await db.execute(select(OrganizationMember).where(
        OrganizationMember.id == member_id, OrganizationMember.organization_id == ctx.org.id))).scalar_one_or_none()
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found")
    if member.user_id == ctx.user.id:
        raise HTTPException(status_code=400, detail="You cannot change your own membership")
    changes = body.model_dump(exclude_none=True)
    if ctx.role != OrgRole.OWNER and (member.role == OrgRole.OWNER or changes.get("role") == OrgRole.OWNER):
        raise HTTPException(status_code=403, detail="Only an owner can manage owners")

    new_role = changes.get("role", member.role)
    new_active = changes.get("is_active", member.is_active)
    if member.role == OrgRole.OWNER and member.is_active and (new_role != OrgRole.OWNER or not new_active):
        other_owners = await db.scalar(select(func.count(OrganizationMember.id)).where(
            OrganizationMember.organization_id == ctx.org.id, OrganizationMember.id != member.id,
            OrganizationMember.role == OrgRole.OWNER, OrganizationMember.is_active == True))  # noqa: E712
        if not other_owners:
            raise HTTPException(status_code=400, detail="An organization needs at least one active owner")

    before = {"role": member.role, "is_active": member.is_active}
    member.role, member.is_active = new_role, new_active
    await db.flush()
    await audit(db, "member.updated", ctx.user.id, "member", member.id,
                {"user_id": member.user_id, "before": before, "after": {"role": new_role, "is_active": new_active}},
                request, organization_id=ctx.org.id)
    return _member_out(member, await db.get(User, member.user_id))


# ── Invitations (organization side) ──────────────────────────────────────────

@router.get("/{org_id}/invites", response_model=list[InviteOut])
async def list_invites(db: AsyncSession = Depends(get_db), ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    rows = (await db.execute(select(OrganizationInvite).where(
        OrganizationInvite.organization_id == ctx.org.id,
        OrganizationInvite.accepted_at.is_(None), OrganizationInvite.revoked_at.is_(None),
        OrganizationInvite.expires_at > datetime.utcnow(),
    ).order_by(OrganizationInvite.created_at.desc()))).scalars().all()
    return rows


@router.post("/{org_id}/invites", status_code=201, dependencies=[Depends(invite_limiter)])
async def create_invite(body: InviteCreate, request: Request, db: AsyncSession = Depends(get_db),
                        ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    email = body.email.lower()
    already = (await db.execute(
        select(OrganizationMember.id).join(User, User.id == OrganizationMember.user_id).where(
            OrganizationMember.organization_id == ctx.org.id, OrganizationMember.is_active == True,  # noqa: E712
            func.lower(User.email) == email))).first()
    if already:
        raise HTTPException(status_code=409, detail="This person is already a member")

    now = datetime.utcnow()
    pending = (await db.execute(select(OrganizationInvite).where(
        OrganizationInvite.organization_id == ctx.org.id, OrganizationInvite.email == email,
        OrganizationInvite.accepted_at.is_(None), OrganizationInvite.revoked_at.is_(None)))).scalars().all()
    for old in pending:  # re-inviting replaces any earlier link
        old.revoked_at = now

    token, token_hash = org_service.new_invite_token()
    invite = OrganizationInvite(organization_id=ctx.org.id, email=email, role=body.role, token_hash=token_hash,
                                expires_at=now + org_service.INVITE_TTL, invited_by=ctx.user.id)
    db.add(invite)
    await db.flush()
    await audit(db, "member.invited", ctx.user.id, "invite", invite.id, {"email": email, "role": body.role},
                request, organization_id=ctx.org.id)
    sent = await org_service.send_invite_email(email, ctx.org.name, body.role, ctx.user.full_name or ctx.user.email,
                                               org_service.invite_url(token))
    return {"invite": InviteOut.model_validate(invite), "email_sent": sent}


@router.delete("/{org_id}/invites/{invite_id}", status_code=204)
async def revoke_invite(invite_id: int, request: Request, db: AsyncSession = Depends(get_db),
                        ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    invite = (await db.execute(select(OrganizationInvite).where(
        OrganizationInvite.id == invite_id, OrganizationInvite.organization_id == ctx.org.id,
        OrganizationInvite.accepted_at.is_(None), OrganizationInvite.revoked_at.is_(None)))).scalar_one_or_none()
    if invite is None:
        raise HTTPException(status_code=404, detail="Invitation not found")
    invite.revoked_at = datetime.utcnow()
    await audit(db, "invite.revoked", ctx.user.id, "invite", invite.id, {"email": invite.email}, request,
                organization_id=ctx.org.id)


# ── Audit trail ──────────────────────────────────────────────────────────────

@router.get("/{org_id}/audit-logs")
async def organization_audit_logs(page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
                                  db: AsyncSession = Depends(get_db),
                                  ctx: OrgContext = Depends(org_access(*OrgRole.ADMINS))):
    stmt = (select(AuditLog, User.email).outerjoin(User, User.id == AuditLog.user_id)
            .where(AuditLog.organization_id == ctx.org.id))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (await db.execute(stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                             .offset((page - 1) * page_size).limit(page_size))).all()
    # Consent events are performed by candidates. Their identity is not shown here, so a
    # candidate who withdraws is not left visible to the organization through its audit log.
    return {"total": total, "items": [{
        "id": a.id, "user_email": None if a.action.startswith(CANDIDATE_ACTIONS) else email,
        "actor": "candidate" if a.action.startswith(CANDIDATE_ACTIONS) else "member",
        "action": a.action, "target_type": a.target_type, "target_id": a.target_id, "detail": a.detail,
        "created_at": a.created_at} for a, email in rows]}
