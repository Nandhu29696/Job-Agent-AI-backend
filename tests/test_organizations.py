"""
Phase 1 — organizations and membership (US1, REQ-001–004, REQ-021).

The isolation tests are the SC-001 gate: every organization endpoint must
deny users who are not active members of that organization.
"""
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.models.organization import OrganizationInvite, OrganizationMember, OrgRole
from app.models.system import AuditLog
from app.models.user import UserRole
from app.services import organizations as org_service


# ── helpers ──────────────────────────────────────────────────────────────────

@pytest.fixture
def sent_invites(monkeypatch):
    """Capture invitation emails instead of sending them; yields {email: token}."""
    sent: dict[str, str] = {}

    async def fake_send(to, org_name, role, inviter, url):
        sent[to] = parse_qs(urlparse(url).query)["token"][0]
        return True

    monkeypatch.setattr(org_service, "send_invite_email", fake_send)
    return sent


@pytest.fixture
def make_org(client, auth_headers):
    async def _make(owner, name="Acme Corp") -> dict:
        res = await client.post("/api/orgs/", json={"name": name}, headers=auth_headers(owner))
        assert res.status_code == 201, res.text
        return res.json()

    return _make


@pytest.fixture
def add_member(db):
    async def _add(org_id: int, user, role: str, is_active: bool = True) -> OrganizationMember:
        member = OrganizationMember(organization_id=org_id, user_id=user.id, role=role, is_active=is_active)
        db.add(member)
        await db.commit()
        return member

    return _add


def org_endpoints(org_id: int, member_id: int = 1, invite_id: int = 1) -> list[tuple[str, str, dict | None]]:
    """Every organization-scoped endpoint, with a valid-looking body."""
    return [
        ("GET", f"/api/orgs/{org_id}", None),
        ("PATCH", f"/api/orgs/{org_id}", {"name": "Hijacked"}),
        ("GET", f"/api/orgs/{org_id}/members", None),
        ("PATCH", f"/api/orgs/{org_id}/members/{member_id}", {"role": "hr"}),
        ("GET", f"/api/orgs/{org_id}/invites", None),
        ("POST", f"/api/orgs/{org_id}/invites", {"email": "someone@example.com", "role": "hr"}),
        ("DELETE", f"/api/orgs/{org_id}/invites/{invite_id}", None),
        ("GET", f"/api/orgs/{org_id}/audit-logs", None),
    ]


async def call(client, method, url, body, headers):
    return await client.request(method, url, json=body, headers=headers)


# ── creating organizations (REQ-001) ─────────────────────────────────────────

async def test_creator_becomes_owner(client, db, make_user, auth_headers, make_org):
    user = await make_user()
    org = await make_org(user)
    assert org["role"] == OrgRole.OWNER

    mine = (await client.get("/api/orgs/", headers=auth_headers(user))).json()
    assert [(o["id"], o["role"]) for o in mine] == [(org["id"], OrgRole.OWNER)]

    entry = (await db.execute(select(AuditLog).where(AuditLog.action == "org.created"))).scalar_one()
    assert entry.organization_id == org["id"] and entry.user_id == user.id


async def test_unverified_user_cannot_create_organization(client, make_user, auth_headers):
    user = await make_user(is_verified=False)
    res = await client.post("/api/orgs/", json={"name": "Acme"}, headers=auth_headers(user))
    assert res.status_code == 403


async def test_duplicate_names_get_distinct_slugs(make_user, make_org):
    a = await make_org(await make_user(), "Acme Corp")
    b = await make_org(await make_user(), "Acme Corp")
    assert a["slug"] == "acme-corp" and b["slug"] != a["slug"]


# ── isolation (REQ-004, REQ-021, SC-001) ─────────────────────────────────────

async def test_other_organizations_members_are_denied_everywhere(client, make_user, auth_headers, make_org):
    owner_a, owner_b = await make_user(), await make_user()
    org_a = await make_org(owner_a, "Org A")
    await make_org(owner_b, "Org B")

    for method, url, body in org_endpoints(org_a["id"]):
        res = await call(client, method, url, body, auth_headers(owner_b))
        assert res.status_code == 404, f"{method} {url} -> {res.status_code}"


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.SUPER_ADMIN])
async def test_global_admin_roles_get_no_organization_access(client, make_user, auth_headers, make_org, role):
    org = await make_org(await make_user())
    staff = await make_user(role=role)
    for method, url, body in org_endpoints(org["id"]):
        res = await call(client, method, url, body, auth_headers(staff))
        assert res.status_code == 404, f"{role}: {method} {url} -> {res.status_code}"


async def test_removed_member_loses_access_immediately(client, make_user, auth_headers, make_org, add_member):
    owner, hr = await make_user(), await make_user()
    org = await make_org(owner)
    member = await add_member(org["id"], hr, OrgRole.HR)
    headers = auth_headers(hr)  # same token before and after removal
    assert (await client.get(f"/api/orgs/{org['id']}/members", headers=headers)).status_code == 200

    res = await client.patch(f"/api/orgs/{org['id']}/members/{member.id}", json={"is_active": False},
                             headers=auth_headers(owner))
    assert res.status_code == 200
    assert (await client.get(f"/api/orgs/{org['id']}", headers=headers)).status_code == 404
    assert org["id"] not in [o["id"] for o in (await client.get("/api/orgs/", headers=headers)).json()]


async def test_unauthenticated_requests_are_rejected(client, make_user, make_org):
    org = await make_org(await make_user())
    for method, url, body in org_endpoints(org["id"]):
        assert (await call(client, method, url, body, {})).status_code == 401


# ── roles inside an organization (REQ-002) ───────────────────────────────────

async def test_manager_can_view_organization_but_not_manage_it(client, make_user, auth_headers, make_org,
                                                               add_member):
    org = await make_org(await make_user())
    manager = await make_user()
    await add_member(org["id"], manager, OrgRole.MANAGER)
    headers = auth_headers(manager)

    assert (await client.get(f"/api/orgs/{org['id']}", headers=headers)).json()["role"] == OrgRole.MANAGER
    for method, url, body in org_endpoints(org["id"])[1:]:
        res = await call(client, method, url, body, headers)
        assert res.status_code == 403, f"{method} {url} -> {res.status_code}"


async def test_only_owner_can_rename(client, make_user, auth_headers, make_org, add_member):
    owner, hr = await make_user(), await make_user()
    org = await make_org(owner)
    await add_member(org["id"], hr, OrgRole.HR)
    url = f"/api/orgs/{org['id']}"
    assert (await client.patch(url, json={"name": "New"}, headers=auth_headers(hr))).status_code == 403
    res = await client.patch(url, json={"name": "New Name"}, headers=auth_headers(owner))
    assert res.status_code == 200 and res.json()["name"] == "New Name"


async def test_hr_cannot_manage_owners(client, db, make_user, auth_headers, make_org, add_member):
    owner, hr, manager = await make_user(), await make_user(), await make_user()
    org = await make_org(owner)
    await add_member(org["id"], hr, OrgRole.HR)
    manager_row = await add_member(org["id"], manager, OrgRole.MANAGER)
    owner_row = (await db.execute(select(OrganizationMember).where(
        OrganizationMember.user_id == owner.id))).scalar_one()
    base = f"/api/orgs/{org['id']}/members"

    assert (await client.patch(f"{base}/{owner_row.id}", json={"is_active": False},
                               headers=auth_headers(hr))).status_code == 403
    assert (await client.patch(f"{base}/{manager_row.id}", json={"role": "owner"},
                               headers=auth_headers(hr))).status_code == 403
    res = await client.patch(f"{base}/{manager_row.id}", json={"role": "hr"}, headers=auth_headers(hr))
    assert res.status_code == 200 and res.json()["role"] == OrgRole.HR


async def test_owner_can_promote_to_owner(client, make_user, auth_headers, make_org, add_member):
    owner, hr = await make_user(), await make_user()
    org = await make_org(owner)
    row = await add_member(org["id"], hr, OrgRole.HR)
    res = await client.patch(f"/api/orgs/{org['id']}/members/{row.id}", json={"role": "owner"},
                             headers=auth_headers(owner))
    assert res.status_code == 200 and res.json()["role"] == OrgRole.OWNER


async def test_members_cannot_change_their_own_membership(client, db, make_user, auth_headers, make_org):
    owner = await make_user()
    org = await make_org(owner)
    own_row = (await db.execute(select(OrganizationMember).where(
        OrganizationMember.user_id == owner.id))).scalar_one()
    res = await client.patch(f"/api/orgs/{org['id']}/members/{own_row.id}", json={"role": "hr"},
                             headers=auth_headers(owner))
    assert res.status_code == 400


async def test_member_ids_from_another_organization_are_not_found(client, db, make_user, auth_headers, make_org):
    owner_a, owner_b = await make_user(), await make_user()
    org_a = await make_org(owner_a, "Org A")
    await make_org(owner_b, "Org B")
    b_row = (await db.execute(select(OrganizationMember).where(
        OrganizationMember.user_id == owner_b.id))).scalar_one()
    res = await client.patch(f"/api/orgs/{org_a['id']}/members/{b_row.id}", json={"is_active": False},
                             headers=auth_headers(owner_a))
    assert res.status_code == 404


# ── invitations ──────────────────────────────────────────────────────────────

async def test_invite_and_accept(client, db, make_user, auth_headers, make_org, sent_invites):
    owner = await make_user()
    org = await make_org(owner)
    invitee = await make_user(email="new.hire@example.com")

    res = await client.post(f"/api/orgs/{org['id']}/invites", json={"email": "New.Hire@example.com", "role": "hr"},
                            headers=auth_headers(owner))
    assert res.status_code == 201 and res.json()["email_sent"] is True
    token = sent_invites["new.hire@example.com"]

    preview = await client.post("/api/orgs/invites/preview", json={"token": token}, headers=auth_headers(invitee))
    assert preview.json() == {"organization_name": org["name"], "role": "hr", "email": "new.hire@example.com",
                              "email_matches": True}

    accepted = await client.post("/api/orgs/invites/accept", json={"token": token}, headers=auth_headers(invitee))
    assert accepted.status_code == 200 and accepted.json()["role"] == OrgRole.HR
    assert (await client.get(f"/api/orgs/{org['id']}/members", headers=auth_headers(invitee))).status_code == 200

    # single use
    again = await client.post("/api/orgs/invites/accept", json={"token": token}, headers=auth_headers(invitee))
    assert again.status_code == 404

    stored = (await db.execute(select(OrganizationInvite))).scalar_one()
    assert token not in stored.token_hash  # only the hash is stored


async def test_invite_cannot_be_accepted_by_another_account(client, make_user, auth_headers, make_org,
                                                            sent_invites):
    owner = await make_user()
    org = await make_org(owner)
    await client.post(f"/api/orgs/{org['id']}/invites", json={"email": "invitee@example.com", "role": "manager"},
                      headers=auth_headers(owner))
    intruder = await make_user(email="intruder@example.com")
    res = await client.post("/api/orgs/invites/accept", json={"token": sent_invites["invitee@example.com"]},
                            headers=auth_headers(intruder))
    assert res.status_code == 403
    assert (await client.get(f"/api/orgs/{org['id']}", headers=auth_headers(intruder))).status_code == 404


async def test_expired_and_revoked_invites_are_rejected(client, db, make_user, auth_headers, make_org,
                                                        sent_invites):
    owner = await make_user()
    org = await make_org(owner)
    expired_user = await make_user(email="late@example.com")
    revoked_user = await make_user(email="revoked@example.com")
    for email in ("late@example.com", "revoked@example.com"):
        await client.post(f"/api/orgs/{org['id']}/invites", json={"email": email, "role": "hr"},
                          headers=auth_headers(owner))

    invites = {i.email: i for i in (await db.execute(select(OrganizationInvite))).scalars()}
    invites["late@example.com"].expires_at = datetime.utcnow() - timedelta(minutes=1)
    await db.commit()
    res = await client.delete(f"/api/orgs/{org['id']}/invites/{invites['revoked@example.com'].id}",
                              headers=auth_headers(owner))
    assert res.status_code == 204

    for user, email in ((expired_user, "late@example.com"), (revoked_user, "revoked@example.com")):
        res = await client.post("/api/orgs/invites/accept", json={"token": sent_invites[email]},
                                headers=auth_headers(user))
        assert res.status_code == 404, email


async def test_reinvite_replaces_the_previous_link(client, make_user, auth_headers, make_org, sent_invites):
    owner = await make_user()
    org = await make_org(owner)
    invitee = await make_user(email="twice@example.com")
    url = f"/api/orgs/{org['id']}/invites"
    await client.post(url, json={"email": "twice@example.com", "role": "hr"}, headers=auth_headers(owner))
    first = sent_invites["twice@example.com"]
    await client.post(url, json={"email": "twice@example.com", "role": "manager"}, headers=auth_headers(owner))
    second = sent_invites["twice@example.com"]

    assert (await client.post("/api/orgs/invites/accept", json={"token": first},
                              headers=auth_headers(invitee))).status_code == 404
    res = await client.post("/api/orgs/invites/accept", json={"token": second}, headers=auth_headers(invitee))
    assert res.json()["role"] == OrgRole.MANAGER
    assert len((await client.get(url, headers=auth_headers(owner))).json()) == 0


async def test_invite_rules(client, make_user, auth_headers, make_org, add_member, sent_invites):
    owner = await make_user(email="owner@example.com")
    org = await make_org(owner)
    url = f"/api/orgs/{org['id']}/invites"
    # owners are made by promotion, not invitation
    assert (await client.post(url, json={"email": "x@example.com", "role": "owner"},
                              headers=auth_headers(owner))).status_code == 422
    # existing members cannot be invited again
    assert (await client.post(url, json={"email": "OWNER@example.com", "role": "hr"},
                              headers=auth_headers(owner))).status_code == 409
    # HR may invite HR and managers (spec assumption)
    hr = await make_user()
    await add_member(org["id"], hr, OrgRole.HR)
    for role in ("hr", "manager"):
        res = await client.post(url, json={"email": f"{role}@example.com", "role": role}, headers=auth_headers(hr))
        assert res.status_code == 201


async def test_removed_member_can_rejoin_by_invitation(client, make_user, auth_headers, make_org, add_member,
                                                       sent_invites):
    owner = await make_user()
    org = await make_org(owner)
    former = await make_user(email="former@example.com")
    await add_member(org["id"], former, OrgRole.HR, is_active=False)
    await client.post(f"/api/orgs/{org['id']}/invites", json={"email": "former@example.com", "role": "manager"},
                      headers=auth_headers(owner))
    res = await client.post("/api/orgs/invites/accept", json={"token": sent_invites["former@example.com"]},
                            headers=auth_headers(former))
    assert res.status_code == 200 and res.json()["role"] == OrgRole.MANAGER


# ── platform administration ──────────────────────────────────────────────────

async def test_super_admin_can_deactivate_an_organization(client, make_user, auth_headers, make_org):
    owner = await make_user()
    org = await make_org(owner)
    super_admin = await make_user(role=UserRole.SUPER_ADMIN)

    listing = (await client.get("/api/admin/organizations", headers=auth_headers(super_admin))).json()
    assert listing["items"][0]["member_count"] == 1
    res = await client.patch(f"/api/admin/organizations/{org['id']}", json={"is_active": False},
                             headers=auth_headers(super_admin))
    assert res.status_code == 200

    blocked = await client.get(f"/api/orgs/{org['id']}", headers=auth_headers(owner))
    assert blocked.status_code == 403 and "deactivated" in blocked.json()["detail"]


async def test_plain_admin_cannot_manage_organizations(client, make_user, auth_headers, make_org):
    org = await make_org(await make_user())
    admin = await make_user(role=UserRole.ADMIN)
    assert (await client.get("/api/admin/organizations", headers=auth_headers(admin))).status_code == 403
    assert (await client.patch(f"/api/admin/organizations/{org['id']}", json={"is_active": False},
                               headers=auth_headers(admin))).status_code == 403


async def test_invites_to_deactivated_organizations_cannot_be_accepted(client, db, make_user, auth_headers,
                                                                       make_org, sent_invites):
    owner = await make_user()
    org = await make_org(owner)
    invitee = await make_user(email="blocked@example.com")
    await client.post(f"/api/orgs/{org['id']}/invites", json={"email": "blocked@example.com", "role": "hr"},
                      headers=auth_headers(owner))
    await client.patch(f"/api/admin/organizations/{org['id']}", json={"is_active": False},
                       headers=auth_headers(await make_user(role=UserRole.SUPER_ADMIN)))
    res = await client.post("/api/orgs/invites/accept", json={"token": sent_invites["blocked@example.com"]},
                            headers=auth_headers(invitee))
    assert res.status_code == 404


# ── audit (REQ-019) ──────────────────────────────────────────────────────────

async def test_audit_log_is_scoped_to_the_organization(client, make_user, auth_headers, make_org, add_member,
                                                       sent_invites):
    owner_a, owner_b = await make_user(), await make_user()
    org_a = await make_org(owner_a, "Org A")
    org_b = await make_org(owner_b, "Org B")
    await client.post(f"/api/orgs/{org_b['id']}/invites", json={"email": "b-hire@example.com", "role": "hr"},
                      headers=auth_headers(owner_b))

    log_a = (await client.get(f"/api/orgs/{org_a['id']}/audit-logs", headers=auth_headers(owner_a))).json()
    assert [i["action"] for i in log_a["items"]] == ["org.created"]
    log_b = (await client.get(f"/api/orgs/{org_b['id']}/audit-logs", headers=auth_headers(owner_b))).json()
    assert [i["action"] for i in log_b["items"]] == ["member.invited", "org.created"]
    assert all("ip" not in i for i in log_b["items"])
