import hashlib
import hmac
import logging
import re
import secrets
from datetime import timedelta
from html import escape

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.organization import Organization
from app.services.email import send_email

logger = logging.getLogger("job_agent.organizations")

INVITE_TTL = timedelta(days=7)
MAX_ORGS_CREATED_PER_USER = 5

ROLE_LABEL = {"owner": "Owner", "hr": "HR", "manager": "Hiring manager"}


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "org"


async def unique_slug(db: AsyncSession, name: str) -> str:
    base = slugify(name)
    slug = base
    for _ in range(5):
        if not await db.scalar(select(Organization.id).where(Organization.slug == slug)):
            return slug
        slug = f"{base}-{secrets.token_hex(3)}"
    raise HTTPException(status_code=409, detail="Could not create a unique organization address. Try another name.")


def hash_invite_token(token: str) -> str:
    return hmac.new(settings.secret_key.encode(), f"org-invite:{token}".encode(), hashlib.sha256).hexdigest()


def new_invite_token() -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    return token, hash_invite_token(token)


def invite_url(token: str) -> str:
    return f"{settings.frontend_url.rstrip('/')}/org-invite?token={token}"


async def send_invite_email(to: str, org_name: str, role: str, inviter: str, url: str) -> bool:
    role_label = ROLE_LABEL.get(role, role)
    days = INVITE_TTL.days
    text = (f"{inviter} invited you to join {org_name} on JobAgent AI as {role_label}.\n\n"
            f"Accept the invitation: {url}\n\n"
            f"Sign in with this email address to accept. The link expires in {days} days. "
            "If you weren't expecting this, you can ignore this email.")
    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:480px;margin:auto;padding:24px;border:1px solid #e5e7eb;border-radius:12px">
      <h2 style="color:#4f46e5;margin:0 0 8px">Join {escape(org_name)} on JobAgent AI</h2>
      <p style="color:#374151">{escape(inviter)} invited you to join <b>{escape(org_name)}</b> as
      <b>{escape(role_label)}</b>.</p>
      <p style="margin:24px 0"><a href="{escape(url)}" style="background:#4f46e5;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none">Accept invitation</a></p>
      <p style="color:#6b7280;font-size:13px">Sign in with this email address to accept. The link expires in {days} days.
      If you weren't expecting this, you can ignore this email.</p>
    </div>"""
    sent = await send_email(to, f"Invitation to join {org_name} on JobAgent AI", text, html)
    if not sent and not settings.is_production:
        # Dev convenience so the flow can be tested without SMTP (mirrors OTP emails)
        logger.warning("[DEV] Organization invite link for %s: %s", to, url)
    return sent
