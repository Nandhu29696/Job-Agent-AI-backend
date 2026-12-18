"""
Phase 3 — candidate consent and sharing (US2, REQ-006–009, REQ-020).

The SC-002 gate: employers see a candidate's profile for a job only after the
candidate opts in for that job, see exactly the approved snapshot, and lose
access the moment the candidate withdraws.
"""
import pytest
from sqlalchemy import select

from app.models.application import Application
from app.models.recruiting import ShareConsent
from app.models.resume import Resume
from app.models.user import UserRole
from app.schemas.resume import ResumeData
from app.services import sharing

PROTECTED = {"photo": "data:image/png;base64,AAAA", "date_of_birth": "1990-01-01", "nationality": "Atlantis",
             "marital_status": "Married", "gender": "Female"}


def resume_data(**personal) -> dict:
    data = ResumeData().model_dump()
    data["personal"].update({"full_name": "Dana Candidate", "email": "dana@example.com", "phone": "+1 555 0100",
                             "headline": "Backend developer", "location": "Lisbon", **personal})
    data["summary"] = "Backend developer with six years of Python and SQL experience building APIs."
    data["experience"] = [{"id": "e1", "title": "Senior Developer", "company": "Widgets Ltd", "location": "",
                           "start": "2019", "end": "", "current": True, "bullets": ["Built billing APIs"]}]
    data["skills"] = [{"id": "s1", "name": "Tech", "items": ["Python", "SQL", "FastAPI"]}]
    data["references"] = [{"id": "r1", "name": "Former Boss", "title": "CTO", "company": "Widgets", "contact": "boss@x"}]
    return data


@pytest.fixture
def make_resume(db):
    async def _make(user, data=None, title="My CV") -> Resume:
        resume = Resume(user_id=user.id, title=title, data=data if data is not None else resume_data())
        db.add(resume)
        await db.commit()
        await db.refresh(resume)
        return resume

    return _make


@pytest.fixture
async def shared(client, team, make_user, make_resume, auth_headers, create_job):
    """A published job with one candidate who shared a resume for it."""
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    candidate = await make_user()
    resume = await make_resume(candidate)
    res = await client.post("/api/sharing/", json={"job_id": job["id"], "resume_id": resume.id},
                            headers=auth_headers(candidate))
    assert res.status_code == 201, res.text
    return {**team, "job": job, "candidate": candidate, "resume": resume, "share": res.json()}


def candidates_url(org_id, job_id, candidacy_id=None):
    url = f"/api/orgs/{org_id}/jobs/{job_id}/candidates"
    return f"{url}/{candidacy_id}" if candidacy_id else url


# ── opting in (REQ-008, REQ-009) ─────────────────────────────────────────────

async def test_hr_sees_nobody_before_a_candidate_opts_in(client, team, make_user, make_resume, auth_headers,
                                                         create_job):
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    candidate = await make_user()
    await make_resume(candidate)  # has a resume, but has not shared it
    res = await client.get(candidates_url(team["org"]["id"], job["id"]), headers=auth_headers(team["hr"]))
    assert res.status_code == 200 and res.json() == {"items": [], "total": 0}


async def test_sharing_exposes_the_snapshot_to_the_jobs_reviewers(client, db, shared, auth_headers):
    org_id, job_id, cid = shared["org"]["id"], shared["job"]["id"], shared["share"]["id"]
    assert shared["share"]["status"] == "shared" and shared["share"]["active"] is True

    listing = (await client.get(candidates_url(org_id, job_id), headers=auth_headers(shared["hr"]))).json()["items"]
    assert [(c["id"], c["full_name"], c["latest_role"]) for c in listing] == [
        (cid, "Dana Candidate", "Senior Developer at Widgets Ltd")]
    detail = (await client.get(candidates_url(org_id, job_id, cid), headers=auth_headers(shared["owner"]))).json()
    assert detail["profile"]["personal"]["email"] == "dana@example.com"
    assert detail["profile"]["skills"][0]["items"] == ["Python", "SQL", "FastAPI"]

    # the job also lands on the candidate's own applications board
    app = (await db.execute(select(Application).where(Application.user_id == shared["candidate"].id))).scalar_one()
    assert app.job_id == job_id and app.status == "applied"


async def test_snapshot_excludes_protected_characteristics_and_references(client, team, make_user, make_resume,
                                                                          auth_headers, create_job):
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    candidate = await make_user()
    data = resume_data(**PROTECTED, visa_status="Work permit")
    data["hidden_sections"] = ["projects", "interests"]
    data["interests"] = ["Chess"]
    resume = await make_resume(candidate, data)
    body = {"job_id": job["id"], "resume_id": resume.id}

    preview = (await client.post("/api/sharing/preview", json=body, headers=auth_headers(candidate))).json()
    for label in ("Photo", "Date of birth", "Nationality", "Marital status", "Gender", "References",
                  "Hidden section: interests"):
        assert label in preview["excluded"]
    assert preview["shareable"] is True and preview["already_shared"] is False

    share = (await client.post("/api/sharing/", json=body, headers=auth_headers(candidate))).json()
    profile = (await client.get(candidates_url(team["org"]["id"], job["id"], share["id"]),
                                headers=auth_headers(team["hr"]))).json()["profile"]
    assert preview["snapshot"] == profile  # HR sees exactly what the candidate previewed
    assert not set(PROTECTED) & set(profile["personal"])
    assert profile["personal"]["visa_status"] == "Work permit"
    for key in ("references", "declaration", "interests", "projects", "hidden_sections", "section_order"):
        assert key not in profile


async def test_resume_edits_after_sharing_do_not_reach_the_employer(client, db, shared, auth_headers):
    org_id, job_id, cid = shared["org"]["id"], shared["job"]["id"], shared["share"]["id"]
    resume = shared["resume"]
    resume.data = {**resume.data, "summary": "Edited after sharing"}
    await db.commit()

    url = candidates_url(org_id, job_id, cid)
    profile = (await client.get(url, headers=auth_headers(shared["hr"]))).json()["profile"]
    assert profile["summary"].startswith("Backend developer")

    # sharing again replaces the snapshot, keeps the same candidacy and ends the old consent
    again = await client.post("/api/sharing/", json={"job_id": job_id, "resume_id": resume.id},
                              headers=auth_headers(shared["candidate"]))
    assert again.status_code == 201 and again.json()["id"] == cid
    assert (await client.get(url, headers=auth_headers(shared["hr"]))).json()["profile"]["summary"] == \
        "Edited after sharing"
    consents = (await db.execute(select(ShareConsent).order_by(ShareConsent.id))).scalars().all()
    assert [c.end_reason for c in consents] == ["replaced", None]


async def test_what_cannot_be_shared(client, team, make_user, make_resume, auth_headers, create_job):
    org_id, hr = team["org"]["id"], team["hr"]
    candidate = await make_user()
    headers = auth_headers(candidate)
    resume = await make_resume(candidate)

    draft = await create_job(org_id, hr)
    closed = await create_job(org_id, hr, publish=True)
    await client.post(f"/api/orgs/{org_id}/jobs/{closed['id']}/close", headers=auth_headers(hr))
    legacy = (await client.post("/api/jobs/", json={"title": "Legacy", "company": "Old Co"},
                                headers=auth_headers(await make_user(role=UserRole.ADMIN)))).json()
    published = await create_job(org_id, hr, publish=True)
    empty = await make_resume(candidate, ResumeData().model_dump(), title="Empty")
    someone_elses = await make_resume(await make_user())

    cases = [
        ({"job_id": draft["id"], "resume_id": resume.id}, 404),
        ({"job_id": closed["id"], "resume_id": resume.id}, 404),
        ({"job_id": legacy["id"], "resume_id": resume.id}, 400),
        ({"job_id": published["id"], "resume_id": someone_elses.id}, 404),
        ({"job_id": published["id"], "resume_id": empty.id}, 400),
    ]
    for body, expected in cases:
        res = await client.post("/api/sharing/", json=body, headers=headers)
        assert res.status_code == expected, (body, res.text)
    assert (await client.get("/api/sharing/", headers=headers)).json() == []


# ── withdrawal (REQ-008, REQ-009, SC-002) ────────────────────────────────────

async def test_withdrawal_cuts_off_every_hr_read_path(client, shared, auth_headers):
    org_id, job_id, cid = shared["org"]["id"], shared["job"]["id"], shared["share"]["id"]
    res = await client.post(f"/api/sharing/{cid}/withdraw", headers=auth_headers(shared["candidate"]))
    assert res.status_code == 200 and res.json()["status"] == "withdrawn" and res.json()["active"] is False

    for reviewer in (shared["owner"], shared["hr"]):
        assert (await client.get(candidates_url(org_id, job_id), headers=auth_headers(reviewer))).json()["items"] == []
        assert (await client.get(candidates_url(org_id, job_id, cid),
                                 headers=auth_headers(reviewer))).status_code == 404

    mine = (await client.get(f"/api/sharing/{cid}", headers=auth_headers(shared["candidate"]))).json()
    assert mine["status"] == "withdrawn" and mine["snapshot"] is None
    # withdrawing twice is an error, not a silent success
    assert (await client.post(f"/api/sharing/{cid}/withdraw",
                              headers=auth_headers(shared["candidate"]))).status_code == 400


async def test_sharing_again_after_withdrawing_restarts_the_pipeline(client, shared, auth_headers):
    cid = shared["share"]["id"]
    headers = auth_headers(shared["candidate"])
    await client.post(f"/api/sharing/{cid}/withdraw", headers=headers)
    res = await client.post("/api/sharing/", json={"job_id": shared["job"]["id"], "resume_id": shared["resume"].id},
                            headers=headers)
    assert res.status_code == 201 and res.json()["id"] == cid and res.json()["status"] == "shared"
    listing = await client.get(candidates_url(shared["org"]["id"], shared["job"]["id"]),
                               headers=auth_headers(shared["hr"]))
    assert [c["id"] for c in listing.json()["items"]] == [cid]


async def test_candidates_only_reach_their_own_shares(client, shared, make_user, auth_headers):
    other = await make_user()
    cid = shared["share"]["id"]
    assert (await client.get(f"/api/sharing/{cid}", headers=auth_headers(other))).status_code == 404
    assert (await client.post(f"/api/sharing/{cid}/withdraw", headers=auth_headers(other))).status_code == 404
    assert (await client.get("/api/sharing/", headers=auth_headers(other))).json() == []


# ── scoping (REQ-004, REQ-003, REQ-021) ──────────────────────────────────────

async def test_consent_is_scoped_to_one_job(client, shared, auth_headers, create_job):
    other_job = await create_job(shared["org"]["id"], shared["hr"], publish=True, title="Data Engineer")
    org_id, cid = shared["org"]["id"], shared["share"]["id"]
    assert (await client.get(candidates_url(org_id, other_job["id"]), headers=auth_headers(shared["hr"]))).json()["items"] == []
    assert (await client.get(candidates_url(org_id, other_job["id"], cid),
                             headers=auth_headers(shared["hr"]))).status_code == 404


async def test_other_organizations_see_nothing(client, shared, make_user, make_org, auth_headers, create_job):
    owner_b = await make_user()
    org_b = await make_org(owner_b, "Org B")
    job_b = await create_job(org_b["id"], owner_b, publish=True)
    org_a, job_a, cid = shared["org"]["id"], shared["job"]["id"], shared["share"]["id"]
    headers = auth_headers(owner_b)

    assert (await client.get(candidates_url(org_a, job_a), headers=headers)).status_code == 404
    assert (await client.get(candidates_url(org_a, job_a, cid), headers=headers)).status_code == 404
    # org B's own paths with org A's ids
    assert (await client.get(candidates_url(org_b["id"], job_a), headers=headers)).status_code == 404
    assert (await client.get(candidates_url(org_b["id"], job_b["id"], cid), headers=headers)).status_code == 404
    assert (await client.get(candidates_url(org_b["id"], job_b["id"]), headers=headers)).json()["items"] == []


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.SUPER_ADMIN])
async def test_platform_staff_cannot_see_candidates(client, shared, make_user, auth_headers, role):
    staff = await make_user(role=role)
    org_id, job_id, cid = shared["org"]["id"], shared["job"]["id"], shared["share"]["id"]
    assert (await client.get(candidates_url(org_id, job_id), headers=auth_headers(staff))).status_code == 404
    assert (await client.get(candidates_url(org_id, job_id, cid), headers=auth_headers(staff))).status_code == 404


async def test_managers_see_candidates_only_for_assigned_jobs(client, shared, auth_headers):
    org_id, job_id, cid = shared["org"]["id"], shared["job"]["id"], shared["share"]["id"]
    manager, hr = shared["manager"], shared["hr"]
    detail_url = candidates_url(org_id, job_id, cid)
    assert (await client.get(detail_url, headers=auth_headers(manager))).status_code == 404

    await client.post(f"/api/orgs/{org_id}/jobs/{job_id}/assignments", json={"user_id": manager.id},
                      headers=auth_headers(hr))
    assert (await client.get(detail_url, headers=auth_headers(manager))).status_code == 200

    await client.delete(f"/api/orgs/{org_id}/jobs/{job_id}/assignments/{manager.id}", headers=auth_headers(hr))
    assert (await client.get(detail_url, headers=auth_headers(manager))).status_code == 404


async def test_closing_the_job_keeps_existing_candidates_reviewable(client, shared, auth_headers):
    org_id, job_id = shared["org"]["id"], shared["job"]["id"]
    await client.post(f"/api/orgs/{org_id}/jobs/{job_id}/close", headers=auth_headers(shared["hr"]))
    listing = await client.get(candidates_url(org_id, job_id), headers=auth_headers(shared["hr"]))
    assert [c["id"] for c in listing.json()["items"]] == [shared["share"]["id"]]


# ── audit (REQ-019) ──────────────────────────────────────────────────────────

async def test_consent_events_are_audited_without_revealing_the_candidate(client, shared, auth_headers):
    cid = shared["share"]["id"]
    await client.post(f"/api/sharing/{cid}/withdraw", headers=auth_headers(shared["candidate"]))
    log = (await client.get(f"/api/orgs/{shared['org']['id']}/audit-logs",
                            headers=auth_headers(shared["owner"]))).json()["items"]
    consent_events = [i for i in log if i["action"].startswith("consent.")]
    assert [i["action"] for i in consent_events] == ["consent.withdrawn", "consent.granted"]
    assert all(i["user_email"] is None and i["actor"] == "candidate" for i in consent_events)
    assert shared["candidate"].email not in str(log)


def test_snapshot_helpers_ignore_unknown_and_layout_fields():
    resume = Resume(title="CV", country="US", data={**resume_data(), "section_order": ["skills"], "bogus": 1})
    snap = sharing.build_snapshot(resume)
    assert "bogus" not in snap and "section_order" not in snap
    assert sharing.summarize(snap)["skills"] == ["Python", "SQL", "FastAPI"]


async def test_read_filter_holds_even_if_records_disagree(client, db, shared, auth_headers, create_job):
    """The API keeps candidacy and consent in step; the HR read filter must not depend on that."""
    from sqlalchemy import func, update

    from app.models.recruiting import Candidacy

    org_id, job_id, cid = shared["org"]["id"], shared["job"]["id"], shared["share"]["id"]
    url = candidates_url(org_id, job_id, cid)
    headers = auth_headers(shared["hr"])
    consent_id = (await db.execute(select(Candidacy.active_consent_id).where(Candidacy.id == cid))).scalar_one()
    other_job = await create_job(org_id, shared["hr"], publish=True, title="Other")

    async def set_and_check(stmt) -> int:
        await db.execute(stmt)
        await db.commit()
        return (await client.get(url, headers=headers)).status_code

    consent = update(ShareConsent).where(ShareConsent.id == consent_id)
    assert (await client.get(url, headers=headers)).status_code == 200
    # ended (e.g. by a retention job) without clearing the candidacy's pointer
    assert await set_and_check(consent.values(ended_at=func.now())) == 404
    # a consent that was given for a different job
    await set_and_check(consent.values(ended_at=None))
    assert await set_and_check(consent.values(job_id=other_job["id"])) == 404
    # candidacy marked withdrawn while the consent still looks active
    await set_and_check(consent.values(job_id=job_id))
    assert (await client.get(url, headers=headers)).status_code == 200
    assert await set_and_check(update(Candidacy).where(Candidacy.id == cid).values(status="withdrawn")) == 404
