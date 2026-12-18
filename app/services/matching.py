"""
Employer-facing ATS and job-fit results for shared snapshots (REQ-010, REQ-020).

Both are deterministic. The ATS result reuses the candidate-side ATS checker
but with the personal block emptied, and without its contact-information and
country-convention checks: those reward or penalise personal details (and the
photo the snapshot deliberately strips), which must not count for employers.
Results are cached per candidacy and tagged with the job's requirements
revision so HR can tell when one is out of date.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.job import Job
from app.models.recruiting import Candidacy, MatchAssessment, ShareConsent
from app.services import ats, job_fit

EMPLOYER_EXCLUDED_ATS_CHECKS = {"contact": "Contact information", "country": "Country conventions"}


def job_criteria(job: Job) -> dict:
    return {"required_skills": job.required_skills or [], "preferred_skills": job.preferred_skills or [],
            "min_experience_years": job.min_experience_years}


def job_text(job: Job) -> str:
    """The job's own words, used as the ATS keyword source."""
    return "\n".join(x for x in [
        job.title, job.description or "", job.requirements or "",
        ", ".join(job.required_skills or []), ", ".join(job.preferred_skills or []),
    ] if x)


def employer_ats(snapshot: dict, job: Job) -> dict:
    data = {k: v for k, v in (snapshot or {}).items() if k not in ("resume_title", "country", "personal")}
    data["personal"] = {}  # personal details never reach an employer-facing score
    result = ats.analyze(data=data, job_description=job_text(job), country=None)
    checks = [b for b in result["breakdown"] if b["key"] not in EMPLOYER_EXCLUDED_ATS_CHECKS]
    earned, possible = sum(b["score"] for b in checks), sum(b["max"] for b in checks)
    return {
        "score": round(100 * earned / possible) if possible else 0,
        "breakdown": checks,
        "keywords": result["keywords"],
        "stats": result["stats"],
        "not_scored": list(EMPLOYER_EXCLUDED_ATS_CHECKS.values()),
    }


def compute(snapshot: dict, job: Job) -> tuple[dict, dict]:
    return employer_ats(snapshot, job), job_fit.assess(job_criteria(job), snapshot)


def upsert_statement(dialect: str, candidacy_id: int, values: dict):
    """Insert-or-update on the unique candidacy_id, so two reviewers loading the list at
    once never collide. DB_TYPE allows PostgreSQL and MySQL/MariaDB."""
    if dialect == "postgresql":
        return (pg_insert(MatchAssessment).values(candidacy_id=candidacy_id, **values)
                .on_conflict_do_update(index_elements=[MatchAssessment.candidacy_id], set_=values))
    if dialect in ("mysql", "mariadb"):
        return mysql_insert(MatchAssessment).values(candidacy_id=candidacy_id, **values).on_duplicate_key_update(**values)
    raise RuntimeError(f"Unsupported database dialect for match results: {dialect}")


def is_stale(assessment: MatchAssessment, job: Job) -> bool:
    return assessment.requirements_revision != job.requirements_revision


async def assessments_for(db: AsyncSession, job: Job, rows: list[tuple[Candidacy, ShareConsent]],
                          refresh_stale: bool = False) -> tuple[dict[int, MatchAssessment], int]:
    """Results for visible candidacies, computing any that are missing or belong
    to an older snapshot. Results for an older requirements revision are kept
    (and shown as out of date) unless refresh_stale is set.
    Returns ({candidacy_id: assessment}, number computed)."""
    ids = [c.id for c, _ in rows]
    if not ids:
        return {}, 0
    existing = {a.candidacy_id: a for a in (await db.execute(
        select(MatchAssessment).where(MatchAssessment.candidacy_id.in_(ids)))).scalars()}
    todo = [(c, s) for c, s in rows
            if (a := existing.get(c.id)) is None or a.consent_id != s.id or (refresh_stale and is_stale(a, job))]
    dialect = db.get_bind().dialect.name
    for candidacy, consent in todo:
        ats_result, fit_result = compute(consent.snapshot, job)
        values = {
            "consent_id": consent.id, "requirements_revision": job.requirements_revision,
            "ats_score": ats_result["score"], "ats_result": ats_result,
            "fit_score": fit_result["score"], "fit_result": fit_result, "computed_at": datetime.utcnow(),
        }
        await db.execute(upsert_statement(dialect, candidacy.id, values))
    if todo:
        result = await db.execute(select(MatchAssessment).where(MatchAssessment.candidacy_id.in_(ids))
                                  .execution_options(populate_existing=True))
        existing = {a.candidacy_id: a for a in result.scalars()}
    return existing, len(todo)
