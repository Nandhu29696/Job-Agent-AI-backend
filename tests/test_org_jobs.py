"""
Phase 2 — organization jobs and hiring-manager assignment (REQ-003, REQ-005).

Covers SC-007 (managers see only assigned jobs) and the leak fixes: drafts,
closed jobs and jobs of deactivated organizations must not be reachable
through any public, staff or AI endpoint.
"""
import pytest
from sqlalchemy import select

from app.models.employee import Employee
from app.models.organization import OrgRole
from app.models.resume import Resume
from app.models.system import AuditLog
from app.models.user import UserRole
from app.schemas.resume import ResumeData
from app.services.ai_agent import AgentTools

JOB = {"title": "Backend Engineer", "description": "Build and run our APIs.", "location": "Remote",
       "required_skills": ["Python", "SQL"], "preferred_skills": ["FastAPI"], "min_experience_years": 3}


@pytest.fixture
async def team(make_user, make_org, add_member):
    """An organization with an owner, an HR member and a hiring manager."""
    owner, hr, manager = await make_user(), await make_user(), await make_user()
    org = await make_org(owner, "Acme Corp")
    await add_member(org["id"], hr, OrgRole.HR)
    await add_member(org["id"], manager, OrgRole.MANAGER)
    return {"org": org, "owner": owner, "hr": hr, "manager": manager}


@pytest.fixture
def create_job(client, auth_headers):
    async def _create(org_id, user, publish=False, **fields) -> dict:
        res = await client.post(f"/api/orgs/{org_id}/jobs", json={**JOB, **fields}, headers=auth_headers(user))
        assert res.status_code == 201, res.text
        job = res.json()
        if publish:
            res = await client.post(f"/api/orgs/{org_id}/jobs/{job['id']}/publish", headers=auth_headers(user))
            assert res.status_code == 200, res.text
            job = res.json()
        return job

    return _create


async def public_ids(client, headers=None) -> list[int]:
    res = await client.get("/api/jobs/", params={"limit": 100}, headers=headers or {})
    return [j["id"] for j in res.json()]


# ── creating and publishing (REQ-005) ────────────────────────────────────────

async def test_hr_creates_a_draft_owned_by_the_organization(client, team, auth_headers, create_job):
    job = await create_job(team["org"]["id"], team["hr"])
    assert job["status"] == "draft" and job["company"] == "Acme Corp"
    assert job["organization_id"] == team["org"]["id"] and job["requirements_revision"] == 1
    listed = (await client.get(f"/api/orgs/{team['org']['id']}/jobs", headers=auth_headers(team["owner"]))).json()
    assert [j["id"] for j in listed] == [job["id"]]


async def test_publishing_requires_description_and_required_skills(client, team, auth_headers, create_job):
    org_id, hr = team["org"]["id"], team["hr"]
    job = await create_job(org_id, hr, description=None, required_skills=[])
    res = await client.post(f"/api/orgs/{org_id}/jobs/{job['id']}/publish", headers=auth_headers(hr))
    assert res.status_code == 400
    assert "description" in res.json()["detail"] and "required skill" in res.json()["detail"]

    await client.patch(f"/api/orgs/{org_id}/jobs/{job['id']}", json={"description": "Ship it", "required_skills": ["Go"]},
                       headers=auth_headers(hr))
    res = await client.post(f"/api/orgs/{org_id}/jobs/{job['id']}/publish", headers=auth_headers(hr))
    assert res.status_code == 200 and res.json()["status"] == "published" and res.json()["posted_at"]


async def test_published_jobs_reach_the_public_board(client, team, make_user, auth_headers, create_job):
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    candidate = await make_user()
    headers = auth_headers(candidate)
    assert job["id"] in await public_ids(client, headers)
    detail = (await client.get(f"/api/jobs/{job['id']}", headers=headers)).json()
    assert detail["required_skills"] == ["Python", "SQL"] and detail["organization_id"] == team["org"]["id"]
    assert "requirements_revision" not in detail  # internal to the organization
    assert (await client.post("/api/applications/", json={"job_id": job["id"]}, headers=headers)).status_code == 201


# ── visibility outside the organization ──────────────────────────────────────

@pytest.mark.parametrize("viewer_role", [UserRole.EMPLOYEE, UserRole.ADMIN, UserRole.SUPER_ADMIN])
async def test_drafts_are_invisible_outside_the_organization(client, team, make_user, auth_headers, create_job,
                                                             viewer_role):
    job = await create_job(team["org"]["id"], team["hr"])
    viewer = await make_user(role=viewer_role)
    headers = auth_headers(viewer)
    assert job["id"] not in await public_ids(client, headers)
    assert job["id"] not in await public_ids(client)  # anonymous
    assert (await client.get(f"/api/jobs/{job['id']}", headers=headers)).status_code == 404
    assert (await client.post("/api/applications/", json={"job_id": job["id"]}, headers=headers)).status_code == 404
    staff_list = await client.get("/api/jobs/", params={"include_inactive": True, "limit": 100}, headers=headers)
    assert job["id"] not in [j["id"] for j in staff_list.json()]


async def test_closed_jobs_leave_the_board_but_stay_visible_to_people_who_saved_them(
        client, team, make_user, auth_headers, create_job):
    org_id = team["org"]["id"]
    job = await create_job(org_id, team["hr"], publish=True)
    saver, newcomer = await make_user(), await make_user()
    await client.post("/api/applications/", json={"job_id": job["id"]}, headers=auth_headers(saver))

    res = await client.post(f"/api/orgs/{org_id}/jobs/{job['id']}/close", headers=auth_headers(team["hr"]))
    assert res.status_code == 200 and res.json()["status"] == "closed"

    assert job["id"] not in await public_ids(client)
    assert (await client.get(f"/api/jobs/{job['id']}", headers=auth_headers(newcomer))).status_code == 404
    assert (await client.post("/api/applications/", json={"job_id": job["id"]},
                              headers=auth_headers(newcomer))).status_code == 404
    assert (await client.get(f"/api/jobs/{job['id']}", headers=auth_headers(saver))).status_code == 200


async def test_jobs_of_a_deactivated_organization_leave_the_board(client, team, make_user, auth_headers,
                                                                  create_job):
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    super_admin = await make_user(role=UserRole.SUPER_ADMIN)
    await client.patch(f"/api/admin/organizations/{team['org']['id']}", json={"is_active": False},
                       headers=auth_headers(super_admin))
    assert job["id"] not in await public_ids(client)
    assert (await client.get(f"/api/jobs/{job['id']}", headers=auth_headers(await make_user()))).status_code == 404


async def test_ai_endpoints_cannot_reach_draft_jobs(client, db, team, make_user, auth_headers, create_job):
    job = await create_job(team["org"]["id"], team["hr"], title="Secret Platform Engineer")
    candidate = await make_user()
    db.add(Employee(user_id=candidate.id, resume_text="Experienced engineer. " * 10))
    resume = Resume(user_id=candidate.id, title="CV", data=ResumeData().model_dump())
    db.add(resume)
    await db.commit()
    headers = auth_headers(candidate)

    assert (await client.post(f"/api/agent/cover-letter/{job['id']}", headers=headers)).status_code == 404
    assert (await client.post(f"/api/agent/match-score/{job['id']}", headers=headers)).status_code == 404
    assert (await client.post("/api/resume-ai/tailor", json={"resume_id": resume.id, "job_id": job["id"]},
                              headers=headers)).status_code == 404
    assert (await client.post("/api/resume-ai/cover-letter", json={"resume_id": resume.id, "job_id": job["id"]},
                              headers=headers)).status_code == 404

    tools = AgentTools(db, candidate)
    assert (await tools.search_jobs(query="Secret"))["count"] == 0
    assert "error" in await tools.get_job_details(job_id=job["id"])
    assert "error" in await tools.save_job(job_id=job["id"])


# ── managers (REQ-003, SC-007) ───────────────────────────────────────────────

async def test_managers_see_only_assigned_jobs(client, team, auth_headers, create_job):
    org_id, hr, manager = team["org"]["id"], team["hr"], team["manager"]
    first = await create_job(org_id, hr, title="First role")
    second = await create_job(org_id, hr, title="Second role")
    as_manager = auth_headers(manager)
    base = f"/api/orgs/{org_id}/jobs"

    assert (await client.get(base, headers=as_manager)).json() == []
    res = await client.post(f"{base}/{first['id']}/assignments", json={"user_id": manager.id},
                            headers=auth_headers(hr))
    assert res.status_code == 201 and [a["user_id"] for a in res.json()["assigned_managers"]] == [manager.id]

    assert [j["id"] for j in (await client.get(base, headers=as_manager)).json()] == [first["id"]]
    detail = await client.get(f"{base}/{first['id']}", headers=as_manager)
    assert detail.status_code == 200 and detail.json()["assigned_managers"] == []
    assert (await client.get(f"{base}/{second['id']}", headers=as_manager)).status_code == 404

    # unassigning revokes access immediately
    res = await client.delete(f"{base}/{first['id']}/assignments/{manager.id}", headers=auth_headers(hr))
    assert res.status_code == 204
    assert (await client.get(f"{base}/{first['id']}", headers=as_manager)).status_code == 404


async def test_managers_cannot_change_jobs(client, team, auth_headers, create_job):
    org_id, manager = team["org"]["id"], team["manager"]
    job = await create_job(org_id, team["hr"])
    await client.post(f"/api/orgs/{org_id}/jobs/{job['id']}/assignments", json={"user_id": manager.id},
                      headers=auth_headers(team["hr"]))
    base = f"/api/orgs/{org_id}/jobs"
    attempts = [
        ("POST", base, JOB),
        ("PATCH", f"{base}/{job['id']}", {"title": "Changed"}),
        ("POST", f"{base}/{job['id']}/publish", None),
        ("POST", f"{base}/{job['id']}/close", None),
        ("POST", f"{base}/{job['id']}/assignments", {"user_id": manager.id}),
        ("DELETE", f"{base}/{job['id']}/assignments/{manager.id}", None),
    ]
    for method, url, body in attempts:
        res = await client.request(method, url, json=body, headers=auth_headers(manager))
        assert res.status_code == 403, f"{method} {url} -> {res.status_code}"


async def test_only_active_managers_of_the_organization_can_be_assigned(
        client, team, make_user, make_org, add_member, auth_headers, create_job):
    org_id, hr = team["org"]["id"], team["hr"]
    job = await create_job(org_id, hr)
    url = f"/api/orgs/{org_id}/jobs/{job['id']}/assignments"

    outsider = await make_user()
    other_org_manager = await make_user()
    other_org = await make_org(await make_user(), "Other Co")
    await add_member(other_org["id"], other_org_manager, OrgRole.MANAGER)
    removed_manager = await make_user()
    await add_member(org_id, removed_manager, OrgRole.MANAGER, is_active=False)

    for user in (team["hr"], outsider, other_org_manager, removed_manager):
        res = await client.post(url, json={"user_id": user.id}, headers=auth_headers(hr))
        assert res.status_code == 400, user.id

    assert (await client.post(url, json={"user_id": team["manager"].id}, headers=auth_headers(hr))).status_code == 201
    assert (await client.post(url, json={"user_id": team["manager"].id}, headers=auth_headers(hr))).status_code == 409


# ── isolation (REQ-004, REQ-021, SC-001) ─────────────────────────────────────

def job_endpoints(org_id: int, job_id: int, user_id: int) -> list[tuple[str, str, dict | None]]:
    base = f"/api/orgs/{org_id}/jobs"
    return [
        ("GET", base, None),
        ("POST", base, JOB),
        ("GET", f"{base}/{job_id}", None),
        ("PATCH", f"{base}/{job_id}", {"title": "Hijacked"}),
        ("POST", f"{base}/{job_id}/publish", None),
        ("POST", f"{base}/{job_id}/close", None),
        ("POST", f"{base}/{job_id}/assignments", {"user_id": user_id}),
        ("DELETE", f"{base}/{job_id}/assignments/{user_id}", None),
    ]


async def test_other_organizations_cannot_reach_jobs(client, team, make_user, make_org, auth_headers, create_job):
    job = await create_job(team["org"]["id"], team["hr"])
    owner_b = await make_user()
    org_b = await make_org(owner_b, "Org B")
    headers = auth_headers(owner_b)

    for method, url, body in job_endpoints(team["org"]["id"], job["id"], team["manager"].id):
        res = await client.request(method, url, json=body, headers=headers)
        assert res.status_code == 404, f"{method} {url} -> {res.status_code}"
    # Org A's job id under org B's own path must not resolve either
    for method, url, body in job_endpoints(org_b["id"], job["id"], team["manager"].id)[2:]:
        res = await client.request(method, url, json=body, headers=headers)
        assert res.status_code == 404, f"{method} {url} -> {res.status_code}"


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.SUPER_ADMIN])
async def test_platform_staff_cannot_manage_organization_jobs(client, team, make_user, auth_headers, create_job,
                                                              role):
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    staff = await make_user(role=role)
    headers = auth_headers(staff)
    for method, url, body in job_endpoints(team["org"]["id"], job["id"], team["manager"].id):
        res = await client.request(method, url, json=body, headers=headers)
        assert res.status_code == 404, f"{method} {url} -> {res.status_code}"
    # nor through the legacy staff job endpoints
    assert (await client.patch(f"/api/jobs/{job['id']}", json={"title": "Hijacked"},
                               headers=headers)).status_code == 404
    assert (await client.delete(f"/api/jobs/{job['id']}", headers=headers)).status_code == 404


async def test_legacy_job_board_still_works_for_staff(client, make_user, auth_headers):
    admin = await make_user(role=UserRole.ADMIN)
    headers = auth_headers(admin)
    res = await client.post("/api/jobs/", json={"title": "Legacy", "company": "Old Co", "source": "manual"},
                            headers=headers)
    assert res.status_code == 201
    job_id = res.json()["id"]
    assert job_id in await public_ids(client)

    assert (await client.patch(f"/api/jobs/{job_id}", json={"is_active": False}, headers=headers)).status_code == 200
    assert job_id not in await public_ids(client)
    staff_list = await client.get("/api/jobs/", params={"include_inactive": True}, headers=headers)
    assert job_id in [j["id"] for j in staff_list.json()]
    assert (await client.get(f"/api/jobs/{job_id}", headers=headers)).status_code == 200
    assert (await client.get(f"/api/jobs/{job_id}", headers=auth_headers(await make_user()))).status_code == 404
    assert (await client.delete(f"/api/jobs/{job_id}", headers=headers)).status_code == 204


# ── editing and audit ────────────────────────────────────────────────────────

async def test_requirements_revision_tracks_matching_criteria(client, db, team, auth_headers, create_job):
    org_id, hr = team["org"]["id"], team["hr"]
    job = await create_job(org_id, hr)
    url = f"/api/orgs/{org_id}/jobs/{job['id']}"

    async def patch(body):
        res = await client.patch(url, json=body, headers=auth_headers(hr))
        assert res.status_code == 200, res.text
        return res.json()["requirements_revision"]

    assert await patch({"location": "Berlin"}) == 1                       # not a matching criterion
    assert await patch({"required_skills": ["python", "Python", "SQL"]}) == 2  # dedupes, but spelling changed
    assert await patch({"required_skills": ["python", "SQL"]}) == 2         # identical: no bump
    assert await patch({"min_experience_years": 5}) == 3
    assert await patch({"requirements": "On-call rotation"}) == 4

    entries = (await db.execute(select(AuditLog).where(AuditLog.action == "job.updated")
                                .order_by(AuditLog.id))).scalars().all()
    assert entries[0].detail["fields"] == ["location"] and entries[0].organization_id == org_id
    assert len(entries) == 4  # the no-op edit is not logged


async def test_invalid_edits_are_rejected(client, team, auth_headers, create_job):
    org_id, hr = team["org"]["id"], team["hr"]
    job = await create_job(org_id, hr, publish=True, salary_min=50000)
    url = f"/api/orgs/{org_id}/jobs/{job['id']}"
    assert (await client.patch(url, json={"title": None}, headers=auth_headers(hr))).status_code == 422
    assert (await client.patch(url, json={"salary_max": 10}, headers=auth_headers(hr))).status_code == 422
    assert (await client.patch(url, json={"required_skills": []}, headers=auth_headers(hr))).status_code == 400


async def test_renaming_the_organization_updates_its_jobs(client, team, auth_headers, create_job):
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    await client.patch(f"/api/orgs/{team['org']['id']}", json={"name": "Acme Global"},
                       headers=auth_headers(team["owner"]))
    assert (await client.get(f"/api/jobs/{job['id']}")).json()["company"] == "Acme Global"


async def test_job_events_are_in_the_organization_audit_log(client, team, auth_headers, create_job):
    org_id, hr = team["org"]["id"], team["hr"]
    job = await create_job(org_id, hr, publish=True)
    await client.post(f"/api/orgs/{org_id}/jobs/{job['id']}/assignments", json={"user_id": team["manager"].id},
                      headers=auth_headers(hr))
    await client.post(f"/api/orgs/{org_id}/jobs/{job['id']}/close", headers=auth_headers(hr))
    log = (await client.get(f"/api/orgs/{org_id}/audit-logs", headers=auth_headers(team["owner"]))).json()
    actions = [i["action"] for i in log["items"]]
    assert actions[:4] == ["job.closed", "job.manager_assigned", "job.published", "job.created"]
