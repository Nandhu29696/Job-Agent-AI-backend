"""
Backend test harness: runs the FastAPI app in-process against a disposable
PostgreSQL database (see docker-compose.test.yml and docs/build.md).

Safety rules enforced here:
- The database name must end in "_test"; its schema is dropped and recreated
  at the start of every run. The default port (55432) is not the normal
  PostgreSQL port, so a developer database is never used by accident.
- Every external integration (SMTP, Razorpay, Google, Gemini, Ollama) is
  blanked out before the app is imported, so tests never send email, take
  payments or call an AI service, whatever backend/.env contains.

Fixtures:
- client       httpx AsyncClient bound to the app; each request gets its own
               session that commits on success, like production get_db.
- db           a separate AsyncSession for arranging and inspecting data.
               After an HTTP call changes a row, refresh it or use
               db.expire_all() before reading it here.
- make_user    async factory for verified, active users.
- auth_headers builds a Bearer header for a user.
- make_org     creates an organization through the API (caller becomes owner).
- add_member   adds a membership row directly.
- team         an organization with an owner, an HR member and a hiring manager.
- create_job   creates (and optionally publishes) an organization job through the API.
Tables are truncated after every test.
"""
import asyncio
import os
import re
import secrets
import uuid

import pytest

TEST_DB = {
    "host": os.getenv("TEST_DB_HOST", "127.0.0.1"),
    "port": os.getenv("TEST_DB_PORT", "55432"),
    "user": os.getenv("TEST_DB_USER", "postgres"),
    "password": os.getenv("TEST_DB_PASSWORD", "postgres"),
    "name": os.getenv("TEST_DB_NAME", "job_agent_test"),
}
if not re.fullmatch(r"[a-z0-9_]+_test", TEST_DB["name"]):
    raise RuntimeError("TEST_DB_NAME must be lowercase letters, digits or underscores and end in '_test'")

# Must happen before anything imports app.config (environment beats backend/.env).
os.environ.update({
    "APP_ENV": "test",
    "SECRET_KEY": secrets.token_urlsafe(48),
    "DB_TYPE": "postgresql",
    "DB_HOST": TEST_DB["host"],
    "DB_PORT": TEST_DB["port"],
    "DB_USER": TEST_DB["user"],
    "DB_PASSWORD": TEST_DB["password"],
    "DB_NAME": TEST_DB["name"],
    "SUPER_ADMIN_EMAIL": "",
    "EMAIL_HOST": "",
    "EMAIL_HOST_USER": "",
    "EMAIL_HOST_PASSWORD": "",
    "RAZORPAY_KEY_ID": "",
    "RAZORPAY_KEY_SECRET": "",
    "RAZORPAY_WEBHOOK_SECRET": "",
    "GMAIL_CLIENT_ID": "",
    "GMAIL_CLIENT_SECRET": "",
    "GEMINI_API_KEY": "",
    "GEMINI_MODEL": "",
    "RECRUITING_RETENTION_DAYS": "0",
    "SERPAPI_KEY": "",
    "OLLAMA_BASE_URL": "http://127.0.0.1:9",  # discard port: AI calls fail fast
})

import asyncpg  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.config import settings  # noqa: E402
from app.core import rate_limit  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.database import Base, get_db  # noqa: E402
from app.db.migrate import sync_schema  # noqa: E402
from app.main import app  # noqa: E402
from app.models.organization import OrganizationMember, OrgRole  # noqa: E402
from app.models.user import User, UserRole  # noqa: E402

if settings.db_name != TEST_DB["name"] or settings.db_port != int(TEST_DB["port"]):
    raise RuntimeError("Test database settings were not applied; refusing to run")

TEST_PASSWORD = "Test-passw0rd!"


async def _prepare_database() -> None:
    try:
        admin = await asyncpg.connect(host=TEST_DB["host"], port=int(TEST_DB["port"]), user=TEST_DB["user"],
                                      password=TEST_DB["password"], database="postgres", timeout=5)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.exit(
            f"Test database unreachable at {TEST_DB['host']}:{TEST_DB['port']} ({exc}). "
            "Start it with: docker compose -f docker-compose.test.yml up -d",
            returncode=1,
        )
    try:
        if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", TEST_DB["name"]):
            await admin.execute(f'CREATE DATABASE "{TEST_DB["name"]}"')
    finally:
        await admin.close()

    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
        await conn.run_sync(sync_schema)
    await engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def _database():
    asyncio.run(_prepare_database())


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    for limiter in vars(rate_limit).values():
        if isinstance(limiter, rate_limit.RateLimiter):
            limiter._hits.clear()


@pytest.fixture
async def engine():
    # NullPool: no connection outlives the test's event loop
    eng = create_async_engine(settings.database_url, poolclass=NullPool)
    yield eng
    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    async with eng.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    await eng.dispose()


@pytest.fixture
def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def db(session_factory):
    async with session_factory() as session:
        yield session


@pytest.fixture
async def client(session_factory):
    async def _get_db():
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = _get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def make_user(db):
    async def _make(role: str = UserRole.EMPLOYEE, email: str | None = None, **fields) -> User:
        user = User(
            email=email or f"user-{uuid.uuid4().hex[:10]}@example.com",
            hashed_password=hash_password(TEST_PASSWORD),
            full_name=fields.pop("full_name", "Test User"),
            role=role,
            is_active=fields.pop("is_active", True),
            is_verified=fields.pop("is_verified", True),
            **fields,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user

    return _make


@pytest.fixture
def auth_headers():
    def _headers(user: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(user.id, user.role, user.token_version)}"}

    return _headers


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
