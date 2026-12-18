"""Baseline for the access rules every recruiting phase builds on."""
from app.models.resume import Resume
from app.models.user import UserRole


async def test_health(client):
    res = await client.get("/health")
    assert res.status_code == 200


async def test_me_requires_token(client):
    res = await client.get("/api/users/me")
    assert res.status_code == 401


async def test_me_returns_own_profile(client, make_user, auth_headers):
    user = await make_user()
    res = await client.get("/api/users/me", headers=auth_headers(user))
    assert res.status_code == 200
    assert res.json()["email"] == user.email


async def test_revoked_token_is_rejected(client, db, make_user, auth_headers):
    user = await make_user()
    headers = auth_headers(user)
    user.token_version += 1  # what logout / password change does
    await db.commit()
    res = await client.get("/api/users/me", headers=headers)
    assert res.status_code == 401


async def test_inactive_user_is_rejected(client, make_user, auth_headers):
    user = await make_user(is_active=False)
    res = await client.get("/api/users/me", headers=auth_headers(user))
    assert res.status_code == 401


async def test_employee_cannot_use_admin_endpoints(client, make_user, auth_headers):
    user = await make_user()
    res = await client.get("/api/admin/stats", headers=auth_headers(user))
    assert res.status_code == 403


async def test_admin_can_use_admin_endpoints(client, make_user, auth_headers):
    admin = await make_user(role=UserRole.ADMIN)
    res = await client.get("/api/admin/stats", headers=auth_headers(admin))
    assert res.status_code == 200


async def test_resume_is_visible_only_to_its_owner(client, db, make_user, auth_headers):
    owner = await make_user()
    other = await make_user()
    resume = Resume(user_id=owner.id, title="Mine", data={})
    db.add(resume)
    await db.commit()

    assert (await client.get(f"/api/resumes/{resume.id}", headers=auth_headers(owner))).status_code == 200
    assert (await client.get(f"/api/resumes/{resume.id}", headers=auth_headers(other))).status_code == 404
