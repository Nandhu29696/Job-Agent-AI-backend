"""
Phase 5 — L1 interviews with Gemini (US4 invite, US5, REQ-013–017, REQ-019, SC-005–007).

Gemini is replaced by an httpx MockTransport that records every request, so the
tests can check exactly what would leave the server.
"""
import inspect
import json
import re

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models.recruiting import Candidacy, CandidacyStatus, InterviewSession
from app.models.resume import Resume
from app.models.system import AuditLog
from app.models.user import UserRole
from app.services import gemini, interviews
from tests.test_matching import share_as, snapshot  # noqa: F401  (share_as is a fixture)
from tests.test_sharing import candidates_url

QUESTIONS = {"questions": [{"text": f"Tell us about a time you used skill number {i} at work.",
                            "criterion": "Python" if i % 2 else "SQL"} for i in range(1, 7)]}
EVALUATION = {"summary": "Clear, specific answers about Python services and SQL reporting.",
              "findings": [{"criterion": "Python", "rating": "strong",
                            "explanation": "Describes building billing APIs in Python.", "question_ids": ["q1", "q3"]},
                           {"criterion": "SQL", "rating": "adequate",
                            "explanation": "Mentions SQL reporting work.", "question_ids": ["q2"]}]}


def reply(data) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(data)}]},
                                                     "finishReason": "STOP"}]})


class FakeGemini:
    def __init__(self):
        self.requests: list[dict] = []
        self.queue: list = []   # queued replies (dict → JSON reply, Response → as is); defaults otherwise

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append({"url": str(request.url), "headers": dict(request.headers), "body": body,
                              "raw": request.content.decode()})
        if self.queue:
            item = self.queue.pop(0)
            return item if isinstance(item, httpx.Response) else reply(item)
        is_evaluation = "findings" in json.dumps(body["generationConfig"]["responseSchema"])
        return reply(EVALUATION if is_evaluation else QUESTIONS)


@pytest.fixture
def fake_gemini(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(settings, "gemini_api_key", "test-gemini-key")
    monkeypatch.setattr(settings, "gemini_model", "gemini-test")
    monkeypatch.setattr(gemini, "_transport", httpx.MockTransport(fake.handler))
    return fake


@pytest.fixture
async def shortlisted(client, team, create_job, share_as, auth_headers):  # noqa: F811
    job = await create_job(team["org"]["id"], team["hr"], publish=True)
    data = snapshot()
    data["personal"].update({"email": "dana.candidate@example.com", "phone": "+1 555 0100"})
    share = await share_as(job, data, "Dana Candidate")
    base = candidates_url(team["org"]["id"], job["id"], share["id"])
    res = await client.post(f"{base}/shortlist", headers=auth_headers(team["hr"]))
    assert res.status_code == 200, res.text
    return {**team, "job": job, "share": share, "candidate": share["user"], "base": base,
            "interview_url": f"{base}/interview"}


@pytest.fixture
def invited(client, shortlisted, fake_gemini, auth_headers):
    async def _invite() -> dict:
        res = await client.post(shortlisted["interview_url"], headers=auth_headers(shortlisted["hr"]))
        assert res.status_code == 201, res.text
        return {**shortlisted, "session_id": res.json()["id"]}
    return _invite


async def status_of(db, candidacy_id) -> str:
    # a column select always reads the committed value; no need to expire loaded objects
    return (await db.execute(select(Candidacy.status).where(Candidacy.id == candidacy_id))).scalar_one()


async def start_and_answer(client, s, headers, answers=None) -> dict:
    url = f"/api/interviews/{s['session_id']}"
    detail = (await client.get(url, headers=headers)).json()
    res = await client.post(f"{url}/start", headers=headers,
                            json={"accept_disclosure": True, "disclosure_version": detail["disclosure"]["version"]})
    assert res.status_code == 200, res.text
    for i, q in enumerate(res.json()["questions"]):
        text = (answers or {}).get(q["id"], f"I wrote Python services and SQL reports (answer {i}).")
        assert (await client.put(f"{url}/answers/{q['id']}", json={"text": text}, headers=headers)).status_code == 200
    return res.json()


# ── invitations (REQ-013, SC-005) ────────────────────────────────────────────

async def test_interviews_start_only_after_an_hr_invitation(client, db, shortlisted, fake_gemini, auth_headers):
    headers = auth_headers(shortlisted["candidate"])
    assert (await client.get("/api/interviews/", headers=headers)).json() == []
    assert (await client.post("/api/interviews/1/start", headers=headers,
                              json={"accept_disclosure": True, "disclosure_version": "x"})).status_code == 404
    assert (await db.execute(select(InterviewSession))).scalars().all() == []
    assert fake_gemini.requests == []   # nothing was sent anywhere


async def test_only_shortlisted_candidates_can_be_invited(client, shortlisted, fake_gemini, auth_headers):
    hr = auth_headers(shortlisted["hr"])
    await client.delete(f"{shortlisted['base']}/shortlist", headers=hr)       # back to "shared"
    res = await client.post(shortlisted["interview_url"], headers=hr)
    assert res.status_code == 409
    await client.post(f"{shortlisted['base']}/shortlist", headers=hr)
    assert (await client.post(shortlisted["interview_url"], headers=hr)).status_code == 201
    assert (await client.post(shortlisted["interview_url"], headers=hr)).status_code == 409   # already invited
    # the shortlist can no longer be undone once an invitation exists
    assert (await client.delete(f"{shortlisted['base']}/shortlist", headers=hr)).status_code == 409


async def test_inviting_requires_gemini(client, shortlisted, auth_headers):
    res = await client.post(shortlisted["interview_url"], headers=auth_headers(shortlisted["hr"]))
    assert res.status_code == 503
    detail = (await client.get(shortlisted["base"], headers=auth_headers(shortlisted["hr"]))).json()
    assert detail["interviews_available"] is False and detail["status"] == "shortlisted"


async def test_cancelling_an_unstarted_invitation(client, db, invited, auth_headers):
    s = await invited()
    hr = auth_headers(s["hr"])
    res = await client.delete(s["interview_url"], headers=hr)
    assert res.status_code == 200 and res.json()["status"] == "cancelled"
    assert await status_of(db, s["share"]["id"]) == "shortlisted"
    assert (await client.get("/api/interviews/", headers=auth_headers(s["candidate"]))).json() == []
    assert (await client.get(s["interview_url"], headers=hr)).json() is None
    # invite again, start, then cancelling is refused
    s = await invited()
    await start_and_answer(client, s, auth_headers(s["candidate"]))
    assert (await client.delete(s["interview_url"], headers=hr)).status_code == 409


# ── the interview (REQ-014–016, SC-005) ──────────────────────────────────────

async def test_full_interview_flow(client, db, invited, fake_gemini, auth_headers):
    s = await invited()
    cid = s["share"]["id"]
    headers = auth_headers(s["candidate"])
    assert await status_of(db, cid) == "interview_invited"

    mine = (await client.get("/api/interviews/", headers=headers)).json()
    assert [(m["id"], m["status"], m["company"], m["available"]) for m in mine] == [
        (s["session_id"], "invited", "Acme Corp", True)]
    url = f"/api/interviews/{s['session_id']}"
    detail = (await client.get(url, headers=headers)).json()
    assert detail["questions"] == [] and any("Acme Corp" in p for p in detail["disclosure"]["points"])
    assert any("Google Gemini" in p for p in detail["disclosure"]["points"])

    version = detail["disclosure"]["version"]
    assert (await client.post(f"{url}/start", headers=headers,
                              json={"accept_disclosure": False, "disclosure_version": version})).status_code == 400
    assert (await client.post(f"{url}/start", headers=headers,
                              json={"accept_disclosure": True, "disclosure_version": "old"})).status_code == 409
    res = await client.post(f"{url}/start", headers=headers,
                            json={"accept_disclosure": True, "disclosure_version": version})
    assert res.status_code == 200
    questions = res.json()["questions"]
    assert len(questions) == 6 and set(questions[0]) == {"id", "text"}    # criteria stay with reviewers
    assert await status_of(db, cid) == "interview_in_progress"

    await client.put(f"{url}/answers/q1", json={"text": "Only one answer"}, headers=headers)
    res = await client.post(f"{url}/finish", headers=headers)
    assert res.status_code == 400 and "q2" in res.json()["detail"]["missing"]

    await start_and_answer(client, s, headers)   # start again is idempotent; answers all questions
    res = await client.post(f"{url}/finish", headers=headers)
    assert res.status_code == 200 and res.json()["status"] == "completed"
    assert "evaluation" not in res.json() and "findings" not in res.text
    assert await status_of(db, cid) == "decision_pending"
    assert (await client.put(f"{url}/answers/q1", json={"text": "late edit"}, headers=headers)).status_code == 409

    review = (await client.get(s["interview_url"], headers=auth_headers(s["owner"]))).json()
    assert review["status"] == "completed" and len(review["questions"]) == 6
    assert review["questions"][0]["criterion"] and review["questions"][0]["answer"]
    ev = review["evaluation"]
    assert ev["status"] == "ok" and ev["model"] == "gemini-test" and ev["can_retry"] is False
    assert [f["question_ids"] for f in ev["findings"]] == [["q1", "q3"], ["q2"]]

    hr = auth_headers(s["hr"])
    res = await client.post(f"{s['interview_url']}/review", headers=hr)
    assert res.status_code == 200 and res.json()["reviewed_by"]["email"] == s["hr"].email
    assert (await client.post(f"{s['interview_url']}/review", headers=hr)).status_code == 409

    actions = (await db.execute(select(AuditLog.action).where(AuditLog.organization_id == s["org"]["id"])
                                .order_by(AuditLog.id))).scalars().all()
    assert [a for a in actions if a.startswith("interview.")] == [
        "interview.invited", "interview.started", "interview.completed", "interview.reviewed"]
    log = (await client.get(f"/api/orgs/{s['org']['id']}/audit-logs", headers=auth_headers(s["owner"]))).json()
    for entry in log["items"]:
        if entry["action"] in ("interview.started", "interview.completed"):
            assert entry["actor"] == "candidate" and entry["user_email"] is None


async def test_gemini_receives_only_job_context_and_redacted_answers(client, invited, fake_gemini, auth_headers):
    """REQ-014: no name, contact details or resume content ever leaves the server."""
    s = await invited()
    leaky = {"q1": "I'm Dana Candidate, reach me at dana.candidate@example.com or +1 555 0100. Dana did the SQL.",
             "q2": "My other number is +44 20 7946 0958 and https://linkedin.com/in/dana-c"}
    await start_and_answer(client, s, auth_headers(s["candidate"]), leaky)
    await client.post(f"/api/interviews/{s['session_id']}/finish", headers=auth_headers(s["candidate"]))

    question_call, evaluation_call = fake_gemini.requests
    for call in (question_call, evaluation_call):
        assert call["headers"]["x-goog-api-key"] == "test-gemini-key"
        assert "test-gemini-key" not in call["url"] and call["url"].endswith("/models/gemini-test:generateContent")
        for secret in ("Dana", "dana.candidate", "555 0100", "7946", "linkedin.com", "Widgets", "Built billing",
                       s["candidate"].email, "Acme Corp"):
            assert secret.lower() not in call["raw"].lower(), secret
    # question generation sends exactly the job context: no candidate field of any kind
    job_sent = json.loads(question_call["body"]["contents"][0]["parts"][0]["text"].split("Job (JSON):\n")[1])
    assert job_sent == {"title": "Backend Engineer", "description": "Build and run our APIs.", "other_requirements": "",
                        "required_skills": ["Python", "SQL"], "preferred_skills": ["FastAPI"],
                        "minimum_years_experience": 3}
    sent = json.loads(evaluation_call["body"]["contents"][0]["parts"][0]["text"].split("Interview (JSON):\n")[1])
    assert sent[0]["answer"] == "I'm [redacted], reach me at [redacted] or [redacted]. [redacted] did the SQL."
    assert sent[1]["answer"] == "My other number is [number] and [link]"


def test_redaction_rules():
    terms = interviews.redaction_terms({"full_name": "Will Hunt", "email": "w@x.io"}, extra=["W. Hunt"])
    assert interviews.redact("Will Hunt here. I will lead; we hunt bugs, Will said. W. Hunt; w@x.io, b@c.org; "
                             "2019 - 2021.", terms) == \
        "[redacted] here. I will lead; we hunt bugs, [redacted] said. [redacted]; [redacted], [email]; 2019 - 2021."


# ── failures never count against the candidate (edge case) ───────────────────

async def test_question_generation_failure_leaves_the_invitation_open(client, db, invited, fake_gemini,
                                                                      auth_headers):
    s = await invited()
    headers = auth_headers(s["candidate"])
    url = f"/api/interviews/{s['session_id']}"
    body = {"accept_disclosure": True, "disclosure_version": interviews.DISCLOSURE_VERSION}
    fake_gemini.queue = [httpx.Response(503), {"questions": [{"text": "Too few", "criterion": "x"}]},
                         httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]})]
    assert (await client.post(f"{url}/start", json=body, headers=headers)).status_code == 503
    assert (await client.post(f"{url}/start", json=body, headers=headers)).status_code == 502
    assert (await client.post(f"{url}/start", json=body, headers=headers)).status_code == 502
    assert (await client.get(url, headers=headers)).json()["status"] == "invited"
    assert await status_of(db, s["share"]["id"]) == "interview_invited"
    assert (await client.post(f"{url}/start", json=body, headers=headers)).status_code == 200


async def test_evaluation_failure_is_recorded_and_retryable(client, db, invited, fake_gemini, auth_headers):
    s = await invited()
    await start_and_answer(client, s, auth_headers(s["candidate"]))
    fake_gemini.queue = [httpx.Response(500)]
    res = await client.post(f"/api/interviews/{s['session_id']}/finish", headers=auth_headers(s["candidate"]))
    assert res.status_code == 200 and res.json()["status"] == "completed"     # the submission stands
    assert await status_of(db, s["share"]["id"]) == "interview_completed"

    review = (await client.get(s["interview_url"], headers=auth_headers(s["hr"]))).json()
    assert review["evaluation"]["status"] == "failed" and review["evaluation"]["can_retry"] is True
    assert review["questions"][0]["answer"]                    # answers are reviewable without AI feedback

    retry = f"{s['interview_url']}/evaluation/retry"
    await client.post(f"/api/orgs/{s['org']['id']}/jobs/{s['job']['id']}/assignments",
                      json={"user_id": s["manager"].id}, headers=auth_headers(s["hr"]))
    assert (await client.post(retry, headers=auth_headers(s["manager"]))).status_code == 403
    res = await client.post(retry, headers=auth_headers(s["hr"]))
    assert res.status_code == 200 and res.json()["evaluation"]["status"] == "ok"
    assert res.json()["evaluation"]["attempts"] == 2
    assert await status_of(db, s["share"]["id"]) == "decision_pending"
    assert (await client.post(retry, headers=auth_headers(s["hr"]))).status_code == 409


async def test_hr_can_review_answers_when_ai_feedback_failed(client, db, invited, fake_gemini, auth_headers):
    s = await invited()
    await start_and_answer(client, s, auth_headers(s["candidate"]))
    fake_gemini.queue = [{"summary": "", "findings": []}]     # unusable
    await client.post(f"/api/interviews/{s['session_id']}/finish", headers=auth_headers(s["candidate"]))
    assert await status_of(db, s["share"]["id"]) == "interview_completed"
    res = await client.post(f"{s['interview_url']}/review", headers=auth_headers(s["hr"]))
    assert res.status_code == 200
    assert await status_of(db, s["share"]["id"]) == "decision_pending"


# ── human control (REQ-017, SC-006) ──────────────────────────────────────────

async def test_ai_output_cannot_make_decisions(client, db, invited, fake_gemini, auth_headers):
    s = await invited()
    await start_and_answer(client, s, auth_headers(s["candidate"]))
    fake_gemini.queue = [{
        "summary": "Weak candidate.", "recommendation": "reject", "decision": "rejected", "status": "hired",
        "findings": [{"criterion": "Python", "rating": "limited", "explanation": "Thin answers.",
                      "question_ids": ["q1"], "status": "rejected"},
                     {"criterion": "Made up", "rating": "strong", "explanation": "Cites nothing real.",
                      "question_ids": ["q99"]},
                     {"criterion": "Bad rating", "rating": "reject", "explanation": "x", "question_ids": ["q2"]}],
    }]
    await client.post(f"/api/interviews/{s['session_id']}/finish", headers=auth_headers(s["candidate"]))
    assert await status_of(db, s["share"]["id"]) == "decision_pending"   # awaiting people, nothing more
    ev = (await client.get(s["interview_url"], headers=auth_headers(s["hr"]))).json()["evaluation"]
    assert ev["findings"] == [{"criterion": "Python", "rating": "limited", "explanation": "Thin answers.",
                               "question_ids": ["q1"]}]
    assert "reject" not in json.dumps(ev).lower() and "hire" not in json.dumps(ev).lower()


def test_the_ai_path_can_only_move_a_candidacy_to_decision_pending():
    """Static guard for SC-006: the only status the interview service writes is decision_pending,
    and the pipeline has no AI-reachable rejection or hire state."""
    source = inspect.getsource(interviews)
    assert set(re.findall(r"set_status\(\s*\w+,\s*CandidacyStatus\.(\w+)", source)) == {"DECISION_PENDING"}
    assert not re.search(r"\.status\s*=\s*CandidacyStatus", source)
    statuses = {v for k, v in vars(CandidacyStatus).items() if k.isupper()}
    assert not statuses & {"rejected", "hired", "offer", "declined"}


# ── access (REQ-003, REQ-004, REQ-016, SC-007) ───────────────────────────────

async def test_interview_access_follows_job_scope(client, invited, make_user, make_org, auth_headers, create_job):
    s = await invited()
    url, hr, manager = s["interview_url"], auth_headers(s["hr"]), auth_headers(s["manager"])
    assert (await client.get(url, headers=manager)).status_code == 404            # not assigned
    await client.post(f"/api/orgs/{s['org']['id']}/jobs/{s['job']['id']}/assignments",
                      json={"user_id": s["manager"].id}, headers=hr)
    assert (await client.get(url, headers=manager)).status_code == 200            # assigned: may review
    assert (await client.post(f"{url}/review", headers=manager)).status_code == 403
    assert (await client.delete(url, headers=manager)).status_code == 403
    await client.delete(f"/api/orgs/{s['org']['id']}/jobs/{s['job']['id']}/assignments/{s['manager'].id}",
                        headers=hr)
    assert (await client.get(url, headers=manager)).status_code == 404            # unassigned again

    owner_b = await make_user()
    org_b = await make_org(owner_b, "Org B")
    job_b = await create_job(org_b["id"], owner_b, publish=True)
    for outsider in (owner_b, await make_user(role=UserRole.SUPER_ADMIN), await make_user(role=UserRole.ADMIN)):
        assert (await client.get(url, headers=auth_headers(outsider))).status_code == 404
    cid = s["share"]["id"]
    assert (await client.get(f"{candidates_url(org_b['id'], job_b['id'], cid)}/interview",
                             headers=auth_headers(owner_b))).status_code == 404
    stranger = auth_headers(await make_user())
    assert (await client.get(f"/api/interviews/{s['session_id']}", headers=stranger)).status_code == 404
    assert (await client.post(f"/api/interviews/{s['session_id']}/start", headers=stranger,
                              json={"accept_disclosure": True,
                                    "disclosure_version": interviews.DISCLOSURE_VERSION})).status_code == 404


async def test_withdrawing_hides_the_interview_and_a_new_share_starts_fresh(client, db, invited, auth_headers):
    s = await invited()
    candidate = auth_headers(s["candidate"])
    await start_and_answer(client, s, candidate)
    await client.post(f"/api/interviews/{s['session_id']}/finish", headers=candidate)

    await client.post(f"/api/sharing/{s['share']['id']}/withdraw", headers=candidate)
    hr = auth_headers(s["hr"])
    assert (await client.get(s["interview_url"], headers=hr)).status_code == 404
    assert (await client.get("/api/interviews/", headers=candidate)).json() == []
    assert (await client.get(f"/api/interviews/{s['session_id']}", headers=candidate)).status_code == 404

    resume_id = (await db.execute(select(Resume.id).where(Resume.user_id == s["candidate"].id))).scalar_one()
    await client.post("/api/sharing/", json={"job_id": s["job"]["id"], "resume_id": resume_id}, headers=candidate)
    assert (await client.get(s["interview_url"], headers=hr)).json() is None       # old answers stay hidden
    await client.post(f"{s['base']}/shortlist", headers=hr)
    fresh = await client.post(s["interview_url"], headers=hr)
    assert fresh.status_code == 201 and fresh.json()["questions"] == [] and fresh.json()["evaluation"] is None
    assert fresh.json()["id"] == s["session_id"]
    assert await status_of(db, s["share"]["id"]) == CandidacyStatus.INTERVIEW_INVITED
