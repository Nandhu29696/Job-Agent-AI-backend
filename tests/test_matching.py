"""
Phase 4 — job fit, filters and shortlisting (US3, US4 shortlisting, REQ-010–012, REQ-020).
"""
from datetime import date

import pytest
from sqlalchemy import select

from app.models.recruiting import Candidacy
from app.models.resume import Resume
from app.models.system import AuditLog
from app.models.user import UserRole
from app.services import job_fit, matching
from tests.test_sharing import PROTECTED, candidates_url, resume_data

TODAY = date(2026, 12, 1)
CRITERIA = {"required_skills": ["Python", "SQL", "Kubernetes"], "preferred_skills": ["FastAPI", "Go"],
            "min_experience_years": 4}


def snapshot(**overrides) -> dict:
    data = resume_data()
    data["experience"] = [
        {"id": "e1", "title": "Senior Developer", "company": "Widgets", "start": "Jan 2020", "end": "",
         "current": True, "bullets": ["Ran PostgreSQL and SQL reporting", "Deployed services to k8s"]},
        {"id": "e2", "title": "Developer", "company": "Gadgets", "start": "03/2018", "end": "12/2019",
         "current": False, "bullets": ["Built internal tools"]},
    ]
    data["skills"] = [{"id": "s1", "name": "Tech", "items": ["Python", "FastAPI"]}]
    data["summary"] = "Backend developer who enjoys building reliable services for growing teams."
    data.update(overrides)
    return data


# ── job-fit rules (pure) ─────────────────────────────────────────────────────

def test_fit_lists_matched_and_missing_requirements_with_evidence():
    fit = job_fit.assess(CRITERIA, snapshot(), today=TODAY)
    required = {r["skill"]: r for r in fit["required_skills"]}
    assert required["Python"]["evidence"] == ["skills"]
    assert required["SQL"]["evidence"] == ["experience"]
    assert required["Kubernetes"]["matched"] and required["Kubernetes"]["evidence"] == ["experience"]  # via k8s
    preferred = {r["skill"]: r for r in fit["preferred_skills"]}
    assert preferred["FastAPI"]["matched"] and not preferred["Go"]["matched"]
    assert fit["experience"] == {"required_years": 4, "candidate_years": 8.7, "meets": True,
                                 "dated_roles": 2, "undated_roles": 0}
    # 60 * 3/3 + 20 * 1/2 + 20 * 1
    assert fit["score"] == 90


def test_short_skills_are_matched_only_from_the_skills_list():
    fit = job_fit.assess({"required_skills": ["Go", "R"]},
                         snapshot(summary="I go to great lengths. R&D minded."), today=TODAY)
    assert [r["matched"] for r in fit["required_skills"]] == [False, False]
    fit = job_fit.assess({"required_skills": ["Go"]},
                         snapshot(skills=[{"id": "s", "name": "", "items": ["Golang"]}]), today=TODAY)
    assert fit["required_skills"][0]["evidence"] == ["skills"]


def test_c_does_not_match_cpp():
    fit = job_fit.assess({"required_skills": ["C"]},
                         snapshot(skills=[{"id": "s", "name": "", "items": ["C++"]}]), today=TODAY)
    assert fit["required_skills"][0]["matched"] is False


@pytest.mark.parametrize("start,end,current,years", [
    ("Jan 2020", "Jan 2022", False, 2.0),
    ("2019-06", "2020-06", False, 1.0),
    ("2018", "2020", False, 2.0),                     # bare years read as mid-year
    ("March 2025", "Present", False, 1.8),
    ("Mar 2025", "", True, 1.8),
])
def test_experience_parsing(start, end, current, years):
    snap = {"experience": [{"start": start, "end": end, "current": current}]}
    assert job_fit.experience_years(snap, TODAY)["years"] == years


def test_overlapping_roles_count_once_and_unreadable_dates_are_reported():
    snap = {"experience": [
        {"start": "Jan 2020", "end": "Jan 2022"},
        {"start": "Jan 2021", "end": "Jan 2023"},          # overlaps the first
        {"start": "sometime", "end": "later"},             # unreadable
        {"start": "Jan 2024", "end": "", "current": False},  # no end and not current
    ]}
    assert job_fit.experience_years(snap, TODAY) == {"years": 3.0, "dated_roles": 2, "undated_roles": 2}


def test_unknown_experience_is_not_assumed_to_meet_the_minimum():
    fit = job_fit.assess({"min_experience_years": 2}, {"experience": [{"start": "?", "end": "?"}]}, today=TODAY)
    assert fit["experience"]["meets"] is False and fit["score"] == 0


def test_a_job_without_criteria_has_no_fit_score():
    assert job_fit.assess({}, snapshot(), today=TODAY)["score"] is None


def test_personal_details_never_change_either_result():
    """REQ-020: two candidates who differ only in personal details get identical results."""
    class Job:
        title, description, requirements = "Backend Engineer", "Build APIs in Python", "SQL"
        required_skills, preferred_skills, min_experience_years = ["Python", "SQL", "Rust"], ["FastAPI"], 3

    base = snapshot()
    other = snapshot()
    other["personal"] = {"full_name": "Someone Else", "email": "", "phone": "", "location": "Elsewhere",
                         "headline": "Rust expert", "website": "https://rust.example", "linkedin": "https://x", **PROTECTED,
                         "visa_status": "Needs sponsorship"}
    other["country"] = "DE"
    assert matching.compute(base, Job) == matching.compute(other, Job)


def test_employer_ats_drops_personal_checks():
    class Job:
        title, description, requirements = "Engineer", "Python", None
        required_skills, preferred_skills, min_experience_years = ["Python"], [], None

    ats = matching.employer_ats(snapshot(), Job)
    assert {b["key"] for b in ats["breakdown"]} == {"sections", "keywords", "impact", "readability", "parsing"}
    assert 0 <= ats["score"] <= 100 and ats["not_scored"] == ["Contact information", "Country conventions"]


# ── API ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def share_as(client, db, make_user, auth_headers):
    async def _share(job, data, name="Candidate") -> dict:
        user = await make_user()
        data = {**data, "personal": {**data["personal"], "full_name": name}}
        resume = Resume(user_id=user.id, title="CV", data=data)
        db.add(resume)
        await db.commit()
        res = await client.post("/api/sharing/", json={"job_id": job["id"], "resume_id": resume.id},
                                headers=auth_headers(user))
        assert res.status_code == 201, res.text
        return {**res.json(), "user": user}

    return _share


@pytest.fixture
async def pool(team, create_job, share_as):
    """A published job (Python, SQL required; FastAPI preferred; 3 years) and three candidates."""
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    strong = await share_as(job, snapshot(), "Strong")
    no_sql = snapshot(experience=[{"id": "x", "title": "Developer", "start": "Jan 2015", "end": "", "current": True,
                                   "bullets": ["Built APIs"]}])
    partial = await share_as(job, no_sql, "Partial")
    junior = await share_as(job, snapshot(experience=[
        {"id": "j", "title": "Intern", "start": "Jun 2026", "end": "", "current": True, "bullets": ["SQL reports"]}]),
        "Junior")
    return {**team, "job": job, "strong": strong, "partial": partial, "junior": junior}


async def test_hr_sees_separate_ats_and_fit_results(client, pool, auth_headers):
    org_id, job_id = pool["org"]["id"], pool["job"]["id"]
    detail = (await client.get(candidates_url(org_id, job_id, pool["strong"]["id"]),
                               headers=auth_headers(pool["hr"]))).json()
    a = detail["assessment"]
    assert a["fit_score"] == a["fit"]["score"] and a["ats_score"] == a["ats"]["score"]
    assert {r["skill"]: r["matched"] for r in a["fit"]["required_skills"]} == {"Python": True, "SQL": True}
    assert a["stale"] is False and a["requirements_revision"] == a["current_revision"]

    listing = (await client.get(candidates_url(org_id, job_id), headers=auth_headers(pool["hr"]))).json()
    assert listing["total"] == 3
    assert [c["full_name"] for c in listing["items"]][0] == "Strong"   # sorted by fit
    partial = next(c for c in listing["items"] if c["full_name"] == "Partial")
    assert (partial["required_matched"], partial["required_total"]) == (1, 2)


async def test_filters_hide_candidates_without_changing_their_status(client, db, pool, auth_headers):
    org_id, job_id = pool["org"]["id"], pool["job"]["id"]
    headers = auth_headers(pool["hr"])

    async def names(**params):
        res = await client.get(candidates_url(org_id, job_id), params=params, headers=headers)
        assert res.status_code == 200, res.text
        return sorted(c["full_name"] for c in res.json()["items"]), res.json()["total"]

    assert await names(skill=["SQL"]) == (["Junior", "Strong"], 3)
    assert await names(skill=["sql", "fastapi"]) == (["Junior", "Strong"], 3)   # case-insensitive, all required
    assert await names(meets_experience=True) == (["Partial", "Strong"], 3)
    assert (await names(min_fit=90))[0] == ["Strong"]
    assert (await names(status="shortlisted"))[0] == []

    statuses = (await db.execute(select(Candidacy.status))).scalars().all()
    assert statuses == ["shared"] * 3
    assert (await names())[0] == ["Junior", "Partial", "Strong"]


async def test_requirement_changes_mark_results_out_of_date_until_refreshed(client, pool, auth_headers):
    org_id, job_id = pool["org"]["id"], pool["job"]["id"]
    headers = auth_headers(pool["hr"])
    url = candidates_url(org_id, job_id, pool["partial"]["id"])
    before = (await client.get(url, headers=headers)).json()["assessment"]
    await client.get(candidates_url(org_id, job_id), headers=headers)  # results exist for everyone

    res = await client.patch(f"/api/orgs/{org_id}/jobs/{job_id}", json={"required_skills": ["Python"]},
                             headers=headers)
    assert res.status_code == 200
    stale = (await client.get(url, headers=headers)).json()["assessment"]
    assert stale["stale"] is True and stale["fit"] == before["fit"]     # kept, but flagged
    listing = (await client.get(candidates_url(org_id, job_id), headers=headers)).json()
    assert all(c["stale"] for c in listing["items"])

    res = await client.post(f"/api/orgs/{org_id}/jobs/{job_id}/assessments/refresh", headers=headers)
    assert res.json() == {"updated": 3}
    fresh = (await client.get(url, headers=headers)).json()["assessment"]
    assert fresh["stale"] is False and [r["skill"] for r in fresh["fit"]["required_skills"]] == ["Python"]
    assert fresh["fit_score"] > before["fit_score"]


async def test_resharing_recomputes_the_result(client, db, pool, auth_headers):
    org_id, job_id, cid = pool["org"]["id"], pool["job"]["id"], pool["partial"]["id"]
    url = candidates_url(org_id, job_id, cid)
    before = (await client.get(url, headers=auth_headers(pool["hr"]))).json()["assessment"]
    resume = (await db.execute(select(Resume).where(Resume.user_id == pool["partial"]["user"].id))).scalar_one()
    resume.data = snapshot()
    await db.commit()
    await client.post("/api/sharing/", json={"job_id": job_id, "resume_id": resume.id},
                      headers=auth_headers(pool["partial"]["user"]))
    after = (await client.get(url, headers=auth_headers(pool["hr"]))).json()["assessment"]
    assert after["fit_score"] > before["fit_score"]


async def test_shortlisting_is_attributed_and_audited(client, db, pool, auth_headers):
    org_id, job_id, cid = pool["org"]["id"], pool["job"]["id"], pool["partial"]["id"]
    hr = pool["hr"]
    url = f"{candidates_url(org_id, job_id, cid)}/shortlist"
    res = await client.post(url, headers=auth_headers(hr))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "shortlisted" and res.json()["shortlisted_by"]["email"] == hr.email

    detail = (await client.get(candidates_url(org_id, job_id, cid), headers=auth_headers(pool["owner"]))).json()
    assert detail["status"] == "shortlisted" and detail["shortlisted_by"]["email"] == hr.email
    candidacy = await db.get(Candidacy, cid)
    assert candidacy.status_changed_by == hr.id and candidacy.shortlisted_by == hr.id

    entry = (await db.execute(select(AuditLog).where(AuditLog.action == "candidacy.shortlisted"))).scalar_one()
    assert entry.user_id == hr.id and entry.organization_id == org_id
    assert entry.detail["fit_score"] == detail["assessment"]["fit_score"]

    # a second shortlist is a conflict, not a silent success
    assert (await client.post(url, headers=auth_headers(hr))).status_code == 409
    # moving back clears the decision, and it can be made again
    res = await client.delete(url, headers=auth_headers(pool["owner"]))
    assert res.status_code == 200 and res.json()["status"] == "shared"
    assert (await client.delete(url, headers=auth_headers(pool["owner"]))).status_code == 409
    assert (await client.post(url, headers=auth_headers(hr))).status_code == 200


async def test_only_owners_and_hr_can_shortlist(client, pool, make_user, auth_headers):
    org_id, job_id, cid = pool["org"]["id"], pool["job"]["id"], pool["strong"]["id"]
    url = f"{candidates_url(org_id, job_id, cid)}/shortlist"
    await client.post(f"/api/orgs/{org_id}/jobs/{job_id}/assignments", json={"user_id": pool["manager"].id},
                      headers=auth_headers(pool["hr"]))
    # an assigned manager can review the candidate but not decide
    assert (await client.get(candidates_url(org_id, job_id, cid),
                             headers=auth_headers(pool["manager"]))).status_code == 200
    assert (await client.post(url, headers=auth_headers(pool["manager"]))).status_code == 403
    for outsider in (await make_user(role=UserRole.SUPER_ADMIN), await make_user(), pool["strong"]["user"]):
        assert (await client.post(url, headers=auth_headers(outsider))).status_code == 404


async def test_withdrawn_candidates_cannot_be_shortlisted(client, pool, auth_headers):
    org_id, job_id, share = pool["org"]["id"], pool["job"]["id"], pool["strong"]
    await client.post(f"/api/sharing/{share['id']}/withdraw", headers=auth_headers(share["user"]))
    res = await client.post(f"{candidates_url(org_id, job_id, share['id'])}/shortlist",
                            headers=auth_headers(pool["hr"]))
    assert res.status_code == 404


async def test_other_organizations_cannot_shortlist_or_refresh(client, pool, make_user, make_org, auth_headers,
                                                                create_job):
    owner_b = await make_user()
    org_b = await make_org(owner_b, "Org B")
    job_b = await create_job(org_b["id"], owner_b, publish=True)
    org_a, job_a, cid = pool["org"]["id"], pool["job"]["id"], pool["strong"]["id"]
    headers = auth_headers(owner_b)
    assert (await client.post(f"{candidates_url(org_a, job_a, cid)}/shortlist", headers=headers)).status_code == 404
    assert (await client.post(f"{candidates_url(org_b['id'], job_b['id'], cid)}/shortlist",
                              headers=headers)).status_code == 404
    assert (await client.post(f"/api/orgs/{org_a}/jobs/{job_a}/assessments/refresh",
                              headers=headers)).status_code == 404
    assert (await client.post(f"/api/orgs/{org_b['id']}/jobs/{job_a}/assessments/refresh",
                              headers=headers)).status_code == 404


def test_result_cache_upsert_supports_every_configured_database():
    """DB_TYPE allows PostgreSQL and MySQL/MariaDB; the tests run on PostgreSQL, so check the
    MySQL statement compiles to an upsert too."""
    from sqlalchemy.dialects import mysql, postgresql

    values = {"consent_id": 1, "requirements_revision": 1, "ats_score": 50, "ats_result": {},
              "fit_score": None, "fit_result": {}}
    assert "ON DUPLICATE KEY UPDATE" in str(
        matching.upsert_statement("mysql", 7, values).compile(dialect=mysql.dialect()))
    assert "ON DUPLICATE KEY UPDATE" in str(
        matching.upsert_statement("mariadb", 7, values).compile(dialect=mysql.dialect()))
    assert "ON CONFLICT (candidacy_id) DO UPDATE" in str(
        matching.upsert_statement("postgresql", 7, values).compile(dialect=postgresql.dialect()))
    with pytest.raises(RuntimeError):
        matching.upsert_statement("sqlite", 7, values)
