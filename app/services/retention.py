"""
Retention of recruiting data (plan decision 1, Phase 6).

Withdrawal already hides everything from hiring teams immediately. This purge
then removes the content of hidden records once they are older than
RECRUITING_RETENTION_DAYS. With the default of 0, nothing is ever purged.

Purged:
  * snapshots of consents that ended (withdrawn or replaced) before the cutoff
    — the row stays, with an empty snapshot and `purged_at`, as the consent record;
  * job-fit and ATS results of candidacies withdrawn before the cutoff;
  * questions, answers and AI feedback of interviews hidden by a withdrawal
    before the cutoff.
Never touched: anything a hiring team can currently see.

Run it daily: `python -m app.jobs.purge_recruiting` (see docs/deployment.md).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, func, null, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.recruiting import (
    Candidacy, CandidacyStatus, InterviewEvaluation, InterviewSession, InterviewStatus, MatchAssessment, ShareConsent,
)
from app.services.audit import audit


async def purge(db: AsyncSession, days: int, now: datetime | None = None, dry_run: bool = False) -> dict:
    """Purge recruiting data hidden for longer than `days`. Returns counts per kind."""
    if days <= 0:
        return {"enabled": False}
    now = now or datetime.utcnow()
    cutoff = now - timedelta(days=days)

    consents = (ShareConsent.ended_at.is_not(None), ShareConsent.ended_at < cutoff, ShareConsent.purged_at.is_(None))
    withdrawn = select(Candidacy.id).where(Candidacy.status == CandidacyStatus.WITHDRAWN,
                                           Candidacy.status_changed_at < cutoff)
    assessments = (MatchAssessment.candidacy_id.in_(withdrawn),)
    sessions = (InterviewSession.status == InterviewStatus.WITHDRAWN, InterviewSession.updated_at < cutoff,
                InterviewSession.purged_at.is_(None))
    hidden_sessions = select(InterviewSession.id).where(
        InterviewSession.status == InterviewStatus.WITHDRAWN, InterviewSession.updated_at < cutoff)
    evaluations = (InterviewEvaluation.session_id.in_(hidden_sessions),)

    async def count(model, where) -> int:
        return await db.scalar(select(func.count()).select_from(model).where(*where)) or 0

    counts = {
        "snapshots": await count(ShareConsent, consents),
        "assessments": await count(MatchAssessment, assessments),
        "interviews": await count(InterviewSession, sessions),
        "evaluations": await count(InterviewEvaluation, evaluations),
    }
    if dry_run or not any(counts.values()):
        return {"enabled": True, "dry_run": dry_run, "cutoff": cutoff.isoformat(), **counts}

    await db.execute(update(ShareConsent).where(*consents).values(snapshot={}, purged_at=now)
                     .execution_options(synchronize_session=False))
    await db.execute(delete(MatchAssessment).where(*assessments).execution_options(synchronize_session=False))
    await db.execute(delete(InterviewEvaluation).where(*evaluations).execution_options(synchronize_session=False))
    # null() writes SQL NULL; plain None would store a JSON 'null'
    await db.execute(update(InterviewSession).where(*sessions).values(questions=null(), answers=null(), purged_at=now)
                     .execution_options(synchronize_session=False))
    await audit(db, "retention.purged", None, "recruiting", None, {"days": days, **counts}, None)
    return {"enabled": True, "dry_run": False, "cutoff": cutoff.isoformat(), **counts}
