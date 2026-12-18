"""
Phase 6 — retention of recruiting data (plan decision 1).

Hidden data (ended consents' snapshots, and the results and interviews of
candidates who stopped sharing) is purged once older than the retention
period. Anything a hiring team can still see is never touched.
"""
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text, update

from app.models.recruiting import (
    Candidacy, InterviewEvaluation, InterviewSession, MatchAssessment, ShareConsent,
)
from app.models.resume import Resume
from app.models.system import AuditLog
from app.services import retention
from tests.test_interviews import fake_gemini, invited, shortlisted, start_and_answer  # noqa: F401 (fixtures)
from tests.test_matching import share_as, snapshot  # noqa: F401 (fixture)
from tests.test_sharing import candidates_url

BACKEND = Path(__file__).resolve().parents[1]


async def backdate(db, days: int, *, consents=(), candidacies=(), sessions=()):
    then = datetime.utcnow() - timedelta(days=days)
    if consents:
        await db.execute(update(ShareConsent).where(ShareConsent.id.in_(consents)).values(ended_at=then))
    if candidacies:
        await db.execute(update(Candidacy).where(Candidacy.id.in_(candidacies)).values(status_changed_at=then))
    if sessions:
        await db.execute(update(InterviewSession).where(InterviewSession.id.in_(sessions)).values(updated_at=then))
    await db.commit()


@pytest.fixture
async def history(client, db, invited, share_as, auth_headers):  # noqa: F811
    """Dana interviewed, then stopped sharing. Sam still shares, after replacing an earlier snapshot."""
    s = await invited()
    dana = auth_headers(s["candidate"])
    await start_and_answer(client, s, dana)
    await client.post(f"/api/interviews/{s['session_id']}/finish", headers=dana)
    await client.post(f"/api/sharing/{s['share']['id']}/withdraw", headers=dana)

    sam = await share_as(s["job"], snapshot(), "Sam")
    sam_resume = (await db.execute(select(Resume.id).where(Resume.user_id == sam["user"].id))).scalar_one()
    await client.post("/api/sharing/", json={"job_id": s["job"]["id"], "resume_id": sam_resume},
                      headers=auth_headers(sam["user"]))      # replaces Sam's first consent
    await client.get(candidates_url(s["org"]["id"], s["job"]["id"]), headers=auth_headers(s["hr"]))

    consents = (await db.execute(select(ShareConsent.id, ShareConsent.user_id, ShareConsent.ended_at)
                                 .order_by(ShareConsent.id))).all()
    ended = [c.id for c in consents if c.ended_at is not None]
    active = [c.id for c in consents if c.ended_at is None]
    assert len(ended) == 2 and len(active) == 1
    return {**s, "sam": sam, "ended": ended, "active": active[0]}


async def test_retention_is_off_by_default(db, history):
    await backdate(db, 400, consents=history["ended"], candidacies=[history["share"]["id"]],
                   sessions=[history["session_id"]])
    assert await retention.purge(db, 0) == {"enabled": False}
    assert (await db.execute(select(ShareConsent.purged_at))).scalars().all() == [None, None, None]


async def test_recent_data_is_kept(db, history):
    await backdate(db, 10, consents=history["ended"], candidacies=[history["share"]["id"]],
                   sessions=[history["session_id"]])
    result = await retention.purge(db, 30)
    assert (result["snapshots"], result["assessments"], result["interviews"], result["evaluations"]) == (0, 0, 0, 0)


async def test_purge_removes_only_hidden_data_past_the_period(client, db, history, auth_headers):
    # Sam's pipeline status is old too: a candidate still sharing must be protected by the
    # "withdrawn only" rule, not merely by being recent
    await backdate(db, 40, consents=history["ended"], candidacies=[history["share"]["id"], history["sam"]["id"]],
                   sessions=[history["session_id"]])

    preview = await retention.purge(db, 30, dry_run=True)
    assert (preview["snapshots"], preview["assessments"], preview["interviews"], preview["evaluations"]) == \
        (2, 1, 1, 1)
    assert (await db.execute(select(ShareConsent.purged_at))).scalars().all() == [None, None, None]  # dry run

    result = await retention.purge(db, 30)
    await db.commit()
    assert (result["snapshots"], result["assessments"], result["interviews"], result["evaluations"]) == (2, 1, 1, 1)

    # re-read only these rows; expiring everything would also expire the test's user objects
    fresh = {"populate_existing": True}
    for consent in (await db.execute(select(ShareConsent).where(ShareConsent.id.in_(history["ended"]))
                                     .execution_options(**fresh))).scalars():
        assert consent.snapshot == {} and consent.purged_at is not None
    active = await db.get(ShareConsent, history["active"], populate_existing=True)
    assert active.snapshot["personal"]["full_name"] == "Sam" and active.purged_at is None

    # the interview content is gone (SQL NULL, not JSON null), the record remains
    row = (await db.execute(text("SELECT questions IS NULL, answers IS NULL, purged_at IS NOT NULL, status "
                                 "FROM interview_sessions WHERE id = :id"), {"id": history["session_id"]})).one()
    assert tuple(row) == (True, True, True, "withdrawn")
    assert (await db.execute(select(InterviewEvaluation))).scalars().all() == []
    assessments = (await db.execute(select(MatchAssessment.candidacy_id))).scalars().all()
    assert assessments == [history["sam"]["id"]]

    # Sam is untouched for the hiring team
    detail = await client.get(candidates_url(history["org"]["id"], history["job"]["id"], history["sam"]["id"]),
                              headers=auth_headers(history["hr"]))
    assert detail.status_code == 200 and detail.json()["profile"]["personal"]["full_name"] == "Sam"

    entry = (await db.execute(select(AuditLog).where(AuditLog.action == "retention.purged"))).scalar_one()
    assert entry.user_id is None and entry.detail["snapshots"] == 2

    again = await retention.purge(db, 30)       # idempotent
    assert (again["snapshots"], again["assessments"], again["interviews"], again["evaluations"]) == (0, 0, 0, 0)


async def test_a_purged_candidate_can_share_and_interview_again(client, db, history, auth_headers):
    await backdate(db, 40, consents=history["ended"], candidacies=[history["share"]["id"]],
                   sessions=[history["session_id"]])
    await retention.purge(db, 30)
    await db.commit()

    dana = auth_headers(history["candidate"])
    resume_id = (await db.execute(select(Resume.id).where(Resume.user_id == history["candidate"].id))).scalar_one()
    assert (await client.post("/api/sharing/", json={"job_id": history["job"]["id"], "resume_id": resume_id},
                              headers=dana)).status_code == 201
    hr = auth_headers(history["hr"])
    assert (await client.get(history["interview_url"], headers=hr)).json() is None
    await client.post(f"{history['base']}/shortlist", headers=hr)
    res = await client.post(history["interview_url"], headers=hr)
    assert res.status_code == 201 and res.json()["questions"] == []
    session = await db.get(InterviewSession, history["session_id"], populate_existing=True)
    assert session.purged_at is None and session.status == "invited"


def test_purge_command(tmp_path):
    """The CLI runs against the same (test) database settings it inherits."""
    run = lambda *args: subprocess.run([sys.executable, "-m", "app.jobs.purge_recruiting", *args],  # noqa: E731
                                       cwd=BACKEND, capture_output=True, text=True, timeout=120)
    disabled = run("--days", "0")
    assert disabled.returncode == 0 and "disabled" in disabled.stdout
    dry = run("--days", "30", "--dry-run")
    assert dry.returncode == 0, dry.stderr
    report = json.loads(dry.stdout)
    assert report["enabled"] is True and report["dry_run"] is True
