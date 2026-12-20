"""Multi-user isolation: accounts, per-user matches, resumes and deletion."""
import pytest
from httpx import AsyncClient
from sqlalchemy import select, func

from app.core.config import settings
from app.models.application import Application, ApplicationStatus
from app.models.job import Job, JobMatch, JobStatus
from app.models.resume import Resume
from app.models.user import User, UserProfile


async def _register(client: AsyncClient, email: str, name: str, **extra) -> dict:
    r = await client.post("/api/v1/auth/register", json={
        "email": email, "password": "LongEnough123!", "full_name": name, **extra,
    })
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _job(db, i: int) -> Job:
    job = Job(
        source_name="Test", title=f"Python Engineer {i}", company=f"Co{i}",
        description="Python FastAPI role", requirements=["Python"], skills=["Python"],
        description_hash=f"mu-{i}", job_url=f"https://example.com/{i}", status=JobStatus.NEW,
    )
    db.add(job)
    await db.flush()
    return job


# ---------------------------------------------------------------- sign-up
async def test_signup_requires_invite_when_closed(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PUBLIC_SIGNUP", False)
    monkeypatch.setattr(settings, "SIGNUP_INVITE_CODES", "friends-2027, beta")

    payload = {"email": "a@example.com", "password": "LongEnough123!", "full_name": "A"}
    r = await client.post("/api/v1/auth/register", json=payload)
    assert r.status_code == 403

    r = await client.post("/api/v1/auth/register", json={**payload, "invite_code": "wrong"})
    assert r.status_code == 403

    r = await client.post("/api/v1/auth/register", json={**payload, "invite_code": "beta"})
    assert r.status_code == 200

    cfg = await client.get("/api/v1/auth/signup-config")
    assert cfg.json() == {"invite_required": True}


async def test_short_password_rejected(client: AsyncClient):
    r = await client.post("/api/v1/auth/register", json={
        "email": "short@example.com", "password": "abc", "full_name": "S",
    })
    assert r.status_code == 400


async def test_admin_email_becomes_admin(client: AsyncClient, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "Boss@Example.com")
    await _register(client, "boss@example.com", "Boss")
    await _register(client, "worker@example.com", "Worker")
    users = {u.email: u.is_admin for u in (await db_session.execute(select(User))).scalars()}
    assert users == {"boss@example.com": True, "worker@example.com": False}


async def test_login_is_throttled_after_repeated_failures(client: AsyncClient, test_user, monkeypatch):
    monkeypatch.setattr(settings, "LOGIN_MAX_FAILED_ATTEMPTS", 3)
    for _ in range(3):
        r = await client.post("/api/v1/auth/login", json={"email": "testuser@example.com", "password": "nope"})
        assert r.status_code == 401
    # Even the right password is refused while locked out.
    r = await client.post("/api/v1/auth/login", json={"email": "testuser@example.com", "password": "Secret123!"})
    assert r.status_code == 429


# ---------------------------------------------------------------- shared-job writes
async def test_regular_users_cannot_change_shared_jobs(client: AsyncClient, auth_headers, db_session):
    job = await _job(db_session, 1)
    await db_session.commit()
    assert (await client.delete(f"/api/v1/jobs/{job.id}", headers=auth_headers)).status_code == 403
    assert (await client.patch(f"/api/v1/jobs/{job.id}/status", json={"status": "REJECTED"},
                               headers=auth_headers)).status_code == 403
    assert (await client.post("/api/v1/jobs/manual", json={
        "title": "x", "company": "y", "description": "z"}, headers=auth_headers)).status_code == 403


# ---------------------------------------------------------------- isolation
async def test_each_user_sees_only_their_own_scores_and_status(client: AsyncClient, db_session):
    alice = await _register(client, "alice@example.com", "Alice")
    bob = await _register(client, "bob@example.com", "Bob")
    users = {u.email: u.id for u in (await db_session.execute(select(User))).scalars()}

    job = await _job(db_session, 2)
    db_session.add(JobMatch(job_id=job.id, user_id=users["alice@example.com"],
                            overall_score=93.0, decision="HIGH_MATCH"))
    db_session.add(Application(user_id=users["alice@example.com"], job_id=job.id,
                               status=ApplicationStatus.SUBMITTED))
    await db_session.commit()

    a = (await client.get(f"/api/v1/jobs/{job.id}", headers=alice)).json()
    b = (await client.get(f"/api/v1/jobs/{job.id}", headers=bob)).json()
    assert (a["match_score"], a["status"]) == (93.0, "APPLIED")
    assert (b["match_score"], b["status"]) == (0.0, "NEW")
    assert b["match_details"] is None

    # Filters use the caller's own matches too.
    assert [j["id"] for j in (await client.get("/api/v1/jobs?min_score=90", headers=alice)).json()] == [job.id]
    assert (await client.get("/api/v1/jobs?min_score=90", headers=bob)).json() == []
    assert [j["id"] for j in (await client.get("/api/v1/jobs?status=NEW", headers=bob)).json()] == [job.id]

    # Bob can't read Alice's application.
    app_id = (await db_session.execute(select(Application.id))).scalar()
    assert (await client.get(f"/api/v1/applications/{app_id}", headers=bob)).status_code == 404
    assert (await client.get("/api/v1/applications", headers=bob)).json() == []


async def test_analyzer_scores_every_user_separately(db_session, monkeypatch):
    from app.workers.job_analyzer_worker import JobAnalyzerWorker
    from app.services import matching_engine as me

    for i, name in enumerate(["U1", "U2"], 1):
        u = User(email=f"u{i}@example.com", hashed_password="x", is_active=True)
        db_session.add(u)
        await db_session.flush()
        db_session.add(UserProfile(user_id=u.id, full_name=name))
    job = await _job(db_session, 3)
    await db_session.commit()

    async def fake_match(job, profile, user_skills, resume_summary=""):
        score = 95.0 if profile.full_name == "U1" else 20.0
        return {"overall_score": score, "decision": "HIGH_MATCH" if score > 90 else "LOW_MATCH"}
    monkeypatch.setattr(me.matching_engine, "match_job", fake_match)

    n = await JobAnalyzerWorker.analyze_pending_jobs(db_session)
    assert n == 2
    rows = {(m.user_id, m.decision) for m in (await db_session.execute(select(JobMatch))).scalars()}
    assert len(rows) == 2 and {d for _, d in rows} == {"HIGH_MATCH", "LOW_MATCH"}
    # The shared job row is unchanged.
    await db_session.refresh(job)
    assert job.status == JobStatus.NEW and (job.match_score or 0) == 0
    # A second pass finds nothing new for either user.
    assert await JobAnalyzerWorker.analyze_pending_jobs(db_session) == 0


async def test_cycle_continues_after_one_user_fails(db_session, monkeypatch):
    from app.services.automation_pipeline import AutomationPipeline

    for i in (1, 2):
        u = User(email=f"c{i}@example.com", hashed_password="x", is_active=True)
        db_session.add(u)
        await db_session.flush()
        db_session.add(UserProfile(user_id=u.id, full_name=f"C{i}"))
    await db_session.commit()
    ids = [u.id for u in (await db_session.execute(select(User).order_by(User.id))).scalars()]

    seen = []

    async def fake_run_for_user(self, db, uid, is_dry, mode):
        seen.append(uid)
        if uid == ids[0]:
            raise RuntimeError("boom")
        return {"applications_prepared": 1}

    monkeypatch.setattr(AutomationPipeline, "_run_for_user", fake_run_for_user)
    result = await AutomationPipeline().run_cycle(db_session, dry_run=True, discover=False)
    assert seen == ids
    assert result["metrics"]["users_failed"] == 1
    assert result["metrics"]["users_processed"] == 1
    assert result["metrics"]["applications_prepared"] == 1


# ---------------------------------------------------------------- resumes
async def test_resume_is_stored_in_database_and_private(client: AsyncClient, db_session):
    alice = await _register(client, "ra@example.com", "Ra")
    bob = await _register(client, "rb@example.com", "Rb")
    body = b"Jane Doe\nPython developer with FastAPI and SQL experience.\n"
    r = await client.post("/api/v1/resume/upload", headers=alice,
                          files={"file": ("cv.txt", body, "text/plain")})
    assert r.status_code == 200, r.text
    resume_id = r.json()["id"]

    stored = (await db_session.execute(select(Resume))).scalar_one()
    assert stored.file_path.startswith("db://")

    dl = await client.get(f"/api/v1/resume/{resume_id}/file", headers=alice)
    assert dl.status_code == 200 and dl.content == body
    assert (await client.get(f"/api/v1/resume/{resume_id}/file", headers=bob)).status_code == 404


async def test_resume_upload_checks_type_and_size(client: AsyncClient, auth_headers, monkeypatch):
    r = await client.post("/api/v1/resume/upload", headers=auth_headers,
                          files={"file": ("cv.pdf", b"not really a pdf", "application/pdf")})
    assert r.status_code == 400
    r = await client.post("/api/v1/resume/upload", headers=auth_headers,
                          files={"file": ("cv.exe", b"MZ", "application/octet-stream")})
    assert r.status_code == 400
    monkeypatch.setattr(settings, "MAX_RESUME_BYTES", 10)
    r = await client.post("/api/v1/resume/upload", headers=auth_headers,
                          files={"file": ("cv.txt", b"x" * 50, "text/plain")})
    assert r.status_code == 413


# ---------------------------------------------------------------- deletion
async def test_delete_account_removes_only_that_users_data(client: AsyncClient, db_session):
    alice = await _register(client, "da@example.com", "Da")
    await _register(client, "db@example.com", "Db")
    await client.post("/api/v1/resume/upload", headers=alice,
                      files={"file": ("cv.txt", b"Python person", "text/plain")})
    users = {u.email: u.id for u in (await db_session.execute(select(User))).scalars()}
    job = await _job(db_session, 4)
    for uid in users.values():
        db_session.add(JobMatch(job_id=job.id, user_id=uid, overall_score=50.0))
    await db_session.commit()

    bad = await client.request("DELETE", "/api/v1/auth/me", headers=alice, json={"password": "wrong"})
    assert bad.status_code == 401
    ok = await client.request("DELETE", "/api/v1/auth/me", headers=alice, json={"password": "LongEnough123!"})
    assert ok.status_code == 200

    db_session.expire_all()
    remaining = [u.email for u in (await db_session.execute(select(User))).scalars()]
    assert remaining == ["db@example.com"]
    assert await db_session.scalar(select(func.count(Resume.id))) == 0
    assert await db_session.scalar(select(func.count(JobMatch.id))) == 1
    assert await db_session.scalar(select(func.count(Job.id))) == 1
    # The deleted account's token no longer works.
    assert (await client.get("/api/v1/auth/me", headers=alice)).status_code == 401


# ---------------------------------------------------------------- secrets
def test_production_refuses_default_secrets(monkeypatch):
    from app.core.config import Settings
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("FERNET_KEY", raising=False)
    with pytest.raises(Exception) as exc:
        Settings(_env_file=None, ENVIRONMENT="production")
    assert "SECRET_KEY" in str(exc.value) and "FERNET_KEY" in str(exc.value)


def test_cors_origins_from_env_string(monkeypatch):
    from app.core.config import Settings

    monkeypatch.setenv("CORS_ORIGINS", "https://a.example, https://b.example")
    assert Settings().CORS_ORIGINS == ["https://a.example", "https://b.example"]
    monkeypatch.setenv("CORS_ORIGINS", '["https://c.example"]')
    assert Settings().CORS_ORIGINS == ["https://c.example"]
