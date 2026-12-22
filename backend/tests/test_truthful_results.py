"""Nothing invented, and nothing reported as done that was not done."""
import smtplib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import app.services.application_executor as executor_module
import app.services.notification_service as notification_module
from app.ai.client import AIClient, AIUnavailableError, ai_client
from app.core.config import Settings
from app.models.application import Application, ApplicationStatus, ExecutionAttempt
from app.models.job import Job, JobMatch, JobStatus, RunStatus, SchedulerRun
from app.models.notification import OutboundEmail
from app.models.resume import Resume, Skill
from app.models.user import User, UserProfile
from app.services.application_executor import ApplicationExecutor
from app.services.automation_pipeline import AutomationPipeline


# ------------------------------------------------------------------ AI fallbacks
@pytest.mark.asyncio
async def test_ai_client_raises_instead_of_returning_placeholder_text():
    with pytest.raises(AIUnavailableError):
        await AIClient().generate_chat_completion("system", "user")


@pytest.mark.asyncio
async def test_ai_client_calls_gemini_with_the_prompts():
    seen = {}

    class Models:
        def generate_content(self, **kwargs):
            seen.update(kwargs)
            return type("R", (), {"text": "a real answer"})()

    client = AIClient()
    client._gemini_client = type("G", (), {"models": Models()})()
    assert await client.generate_chat_completion("sys", "usr") == "a real answer"
    assert seen["contents"] == "usr"
    assert seen["config"]["system_instruction"] == "sys"


@pytest.mark.asyncio
async def test_cover_letter_without_ai_uses_only_profile_facts():
    from app.ai.cover_letter import cover_letter_generator
    args = dict(candidate_name="Ada Lovelace", candidate_summary="", job_title="Engineer",
                company="Acme", job_description="d")
    letter = await cover_letter_generator.generate(candidate_skills=["Rust"], **args)
    assert "Ada Lovelace" in letter and "Acme" in letter and "Rust" in letter
    assert "Processed successfully" not in letter
    assert "skills" not in await cover_letter_generator.generate(candidate_skills=[], **args)


@pytest.mark.asyncio
async def test_resume_without_ai_is_still_parsed():
    from app.services.resume_parser import resume_parser
    parsed = await resume_parser.parse_resume_content(
        "Ada Lovelace\nada@example.com\nSkills: Python, Docker, FastAPI")
    assert "python" in [s.lower() for s in parsed.skills]


@pytest.mark.asyncio
async def test_application_email_template_has_no_invented_experience():
    from app.ai.decision_engine import gemini_provider
    mail = await gemini_provider.generate_application_email(
        candidate_name="Ada", candidate_email="ada@example.com", candidate_skills=[],
        candidate_bio="", company="Acme", role="Engineer")
    for body in (mail.body_text, mail.body_html):
        assert "experience in" not in body and "skills include" not in body
        assert "resume" in body.lower()


@pytest.mark.asyncio
async def test_optimize_and_answer_report_ai_outage(client, auth_headers, db_session, test_user):
    job = Job(title="Engineer", company="Acme", description="d", description_hash="opt1")
    resume = Resume(user_id=test_user.id, original_filename="cv.pdf", file_type="PDF",
                    file_path="db://resume/x", raw_text="text")
    db_session.add_all([job, resume])
    await db_session.flush()
    application = Application(user_id=test_user.id, job_id=job.id)
    db_session.add(application)
    await db_session.commit()

    res = await client.post("/api/v1/resume/optimize", headers=auth_headers,
                            json={"resume_id": resume.id, "job_id": job.id})
    assert res.status_code == 503
    res = await client.post(f"/api/v1/applications/{application.id}/answer", headers=auth_headers,
                            json={"question_text": "Why us?"})
    assert res.status_code == 503


# ------------------------------------------------------------- email applications
@pytest.fixture
def live_smtp(monkeypatch):
    """Submission gates open, with a fake mail server that records messages."""
    for name, value in {
        "DRY_RUN": False, "AUTO_SUBMIT_ENABLED": True, "REQUIRE_HUMAN_APPROVAL": True,
        "SMTP_HOST": "mail.test", "SMTP_USER": "u", "SMTP_PASSWORD": "p", "SMTP_FROM": "app@mail.test",
    }.items():
        monkeypatch.setattr(executor_module.settings, name, value)
    sent = []

    class FakeSMTP:
        fail = False

        def __init__(self, *a, **k): pass
        def starttls(self): pass
        def login(self, *a): pass
        def quit(self): raise smtplib.SMTPServerDisconnected("already closed")

        def send_message(self, msg):
            if FakeSMTP.fail:
                raise smtplib.SMTPRecipientsRefused({})
            sent.append(msg)

    monkeypatch.setattr(notification_module.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent = sent
    return FakeSMTP


async def _email_application(db, user, with_resume=True):
    job = Job(title="Engineer", company="Acme", description="d", description_hash="mail1")
    db.add(job)
    await db.flush()
    if with_resume:
        db.add(Resume(user_id=user.id, original_filename="cv.pdf", file_type="PDF",
                      file_path="db://resume/x", file_data=b"%PDF-test"))
    application = Application(
        user_id=user.id, job_id=job.id, status=ApplicationStatus.APPROVED, is_user_approved=True,
        application_method="email", email_recipient="jobs@acme.test")
    db.add(application)
    await db.commit()
    return job, application


def _to_employer(smtp):
    return [m for m in smtp.sent if m["To"] == "jobs@acme.test"]


@pytest.mark.asyncio
async def test_email_application_attaches_resume(db_session, test_user, live_smtp):
    job, application = await _email_application(db_session, test_user)
    out = await ApplicationExecutor.submit(db_session, test_user, job, application, dry_run=False)
    assert out["status"] == application.status == ApplicationStatus.EMAIL_SENT
    (msg,) = _to_employer(live_smtp)
    (part,) = [p for p in msg.walk() if p.get_filename()]
    assert part.get_filename() == "cv.pdf"
    assert part.get_payload(decode=True) == b"%PDF-test"
    assert msg["Reply-To"] == test_user.email


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["refused", "no_smtp", "no_resume"])
async def test_unsent_email_is_never_reported_as_sent(db_session, test_user, live_smtp, monkeypatch, problem):
    if problem == "refused":
        live_smtp.fail = True
    if problem == "no_smtp":
        monkeypatch.setattr(executor_module.settings, "SMTP_HOST", "")
    job, application = await _email_application(db_session, test_user, with_resume=problem != "no_resume")
    out = await ApplicationExecutor.submit(db_session, test_user, job, application, dry_run=False)
    assert out["success"] is False
    assert application.status == ApplicationStatus.NEEDS_ACTION
    assert application.applied_at is None and application.failure_reason
    assert _to_employer(live_smtp) == []
    attempt = (await db_session.execute(select(ExecutionAttempt))).scalar_one()
    assert attempt.status == "FAILED"
    if problem == "no_resume":
        mails = (await db_session.execute(
            select(OutboundEmail).where(OutboundEmail.email_type == "APPLICATION"))).scalars().all()
        assert mails == []


@pytest.mark.asyncio
async def test_submission_lock_accepts_naive_datetimes(db_session, test_user):
    _, application = await _email_application(db_session, test_user)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    application.submission_lock_until = now + timedelta(minutes=5)
    assert await ApplicationExecutor.acquire_submission_lock(db_session, application) is False
    application.submission_lock_until = now - timedelta(minutes=5)
    assert await ApplicationExecutor.acquire_submission_lock(db_session, application) is True


# --------------------------------------------------------------------- run cycle
async def _runs(db):
    res = await db.execute(
        select(SchedulerRun).order_by(SchedulerRun.id).execution_options(populate_existing=True))
    return res.scalars().all()


@pytest.mark.asyncio
async def test_cycle_holds_the_lock_while_it_works(db_session, test_user, monkeypatch):
    nested = []

    async def work(self, db, uid, is_dry, mode):
        nested.append(await AutomationPipeline().run_cycle(db, user_id=uid, discover=False))
        return {}

    monkeypatch.setattr(AutomationPipeline, "_run_for_user", work)
    out = await AutomationPipeline().run_cycle(db_session, discover=False)
    assert nested == [{"status": RunStatus.SKIPPED, "reason": "duplicate_run"}]
    assert out["status"] == RunStatus.SUCCESS
    assert [r.status for r in await _runs(db_session)] == [RunStatus.SUCCESS]


@pytest.mark.asyncio
async def test_worker_that_claimed_second_steps_back(db_session):
    first = SchedulerRun(run_id="RUN-A", status=RunStatus.RUNNING)
    second = SchedulerRun(run_id="RUN-B", status=RunStatus.RUNNING)
    db_session.add(first)
    await db_session.flush()
    db_session.add(second)
    await db_session.commit()
    pipeline = AutomationPipeline()
    assert await pipeline.acquire_lock(db_session, before_id=first.id) is True
    assert await pipeline.acquire_lock(db_session, before_id=second.id) is False


@pytest.mark.asyncio
async def test_user_runs_only_block_that_user(db_session, test_user, monkeypatch):
    other = User(email="other@example.com", hashed_password="x", is_active=True)
    db_session.add(other)
    await db_session.flush()
    db_session.add_all([
        UserProfile(user_id=other.id, full_name="Other"),
        SchedulerRun(run_id="RUN-OWN", status=RunStatus.RUNNING, created_by=test_user.id),
    ])
    await db_session.commit()
    worked = []

    async def work(self, db, uid, is_dry, mode):
        worked.append(uid)
        return {}

    async def active(db):
        return [test_user.id, other.id]

    monkeypatch.setattr(AutomationPipeline, "_run_for_user", work)
    monkeypatch.setattr("app.services.automation_pipeline.job_analyzer_worker.active_user_ids", active)
    assert (await AutomationPipeline().run_cycle(
        db_session, user_id=test_user.id, discover=False))["status"] == RunStatus.SKIPPED
    await AutomationPipeline().run_cycle(db_session, user_id=other.id, discover=False)
    await AutomationPipeline().run_cycle(db_session, discover=False)
    assert worked == [other.id, other.id]


@pytest.mark.asyncio
async def test_counts_do_not_carry_over_between_runs(db_session, test_user, monkeypatch):
    async def work(self, db, uid, is_dry, mode):
        return {"jobs_analyzed": 3, "failures": 1}

    monkeypatch.setattr(AutomationPipeline, "_run_for_user", work)
    shared = AutomationPipeline()
    for _ in range(2):
        out = await shared.run_cycle(db_session, user_id=test_user.id, discover=False)
        assert (out["metrics"]["jobs_analyzed"], out["metrics"]["failures"]) == (3, 1)


@pytest.mark.asyncio
async def test_run_that_cannot_start_releases_the_lock(db_session, client, auth_headers, test_user):
    profile = (await db_session.execute(select(UserProfile))).scalar_one()
    profile.full_name = ""
    await db_session.commit()
    res = await client.post("/api/v1/automation/run-now", headers=auth_headers)
    assert res.json()["status"] == RunStatus.INCOMPLETE
    assert "full name" in res.json()["message"]
    assert [r.status for r in await _runs(db_session)] == [RunStatus.INCOMPLETE]
    assert (await client.get("/api/v1/automation/health", headers=auth_headers)).json()["lock_held"] is False
    db_session.add(SchedulerRun(run_id="RUN-NOW", status=RunStatus.RUNNING))
    await db_session.commit()
    assert (await client.get("/api/v1/automation/health", headers=auth_headers)).json()["lock_held"] is True


# --------------------------------------------------------------------------- API
@pytest.mark.asyncio
async def test_application_status_rules(client, auth_headers, db_session, test_user):
    job = Job(title="Engineer", company="Acme", description="d", description_hash="st1")
    db_session.add(job)
    await db_session.flush()
    application = Application(user_id=test_user.id, job_id=job.id,
                              status=ApplicationStatus.APPROVED, is_user_approved=True)
    db_session.add(application)
    await db_session.commit()
    url = f"/api/v1/applications/{application.id}"

    res = await client.post(f"{url}/approve", headers=auth_headers, json={"approved": False})
    assert res.json()["status"] == "SAVED" and res.json()["is_user_approved"] is False
    # The web app sends only the edited text: no id and no "approved" flag.
    res = await client.post(f"{url}/approve", headers=auth_headers, json={"edited_cover_letter": "Hi"})
    assert res.json()["status"] == "APPROVED" and res.json()["cover_letter_text"] == "Hi"
    assert (await client.patch(f"{url}/status", headers=auth_headers, json={"status": "nope"})).status_code == 400
    assert (await client.put(url, headers=auth_headers, json={"status": "nope"})).status_code == 400
    res = await client.patch(f"{url}/status", headers=auth_headers, json={"status": "email_sent"})
    assert res.json()["status"] == "EMAIL_SENT"
    res = await client.post(f"{url}/approve", headers=auth_headers, json={"approved": False})
    assert res.status_code == 409

    kpis = (await client.get("/api/v1/analytics/kpis", headers=auth_headers)).json()
    assert kpis["applications_submitted"] == 1
    with pytest.raises(ValueError):
        await ApplicationExecutor.reject_application(db_session, application.id, test_user.id)
    same = await ApplicationExecutor.approve_application(db_session, application.id, test_user.id)
    assert same.status == ApplicationStatus.EMAIL_SENT


@pytest.mark.asyncio
async def test_requests_the_web_app_sends(client, admin_headers, db_session):
    """Bodies exactly as frontend/src sends them; these used to fail with 422."""
    res = await client.post("/api/v1/jobs/manual", headers=admin_headers, json={
        "title": "Engineer", "company": "Acme", "location": "Remote", "remote_type": "REMOTE",
        "employment_type": "CONTRACT", "job_url": "", "description": "Build things", "skills": ["Rust"]})
    assert res.status_code == 201, res.text
    assert res.json()["skills"] == ["Rust"] and res.json()["employment_type"] == "CONTRACT"
    res = await client.post(f"/api/v1/applications/prepare/{res.json()['id']}", headers=admin_headers, json={})
    assert res.status_code == 200, res.text
    url = f"/api/v1/applications/{res.json()['id']}"
    res = await client.post(f"{url}/approve", headers=admin_headers, json={"edited_cover_letter": "Hi"})
    assert res.json()["is_user_approved"] is True
    assert (await client.get("/api/v1/analytics/funnel", headers=admin_headers)).json()["approved"] == 1
    res = await client.patch(f"{url}/status", headers=admin_headers, json={"status": "PENDING_APPROVAL"})
    assert res.json()["is_user_approved"] is False


@pytest.mark.asyncio
async def test_duplicate_rows_do_not_crash(client, admin_headers, db_session, test_user):
    for i in range(2):
        db_session.add(Resume(user_id=test_user.id, original_filename=f"{i}.pdf", file_type="PDF",
                              file_path=f"db://resume/{i}", is_primary=False))
        db_session.add(Job(title="Engineer", company="Acme", location="Remote",
                           description=f"d{i}", description_hash=f"dup{i}"))
    await db_session.commit()
    assert (await client.get("/api/v1/resume/primary", headers=admin_headers)).status_code == 200
    body = {"title": "Engineer", "company": "Acme", "description": "another text", "location": "Remote"}
    assert (await client.post("/api/v1/jobs/manual", headers=admin_headers, json=body)).status_code == 409

    csv = "title,company,description,location\nNew 100%,Beta,Build things,Remote\nNew 100%,Beta,Build things,Remote\n"
    res = await client.post("/api/v1/jobs/import-csv", headers=admin_headers,
                            files={"file": ("jobs.csv", csv, "text/csv")})
    assert (res.json()["new_jobs_added"], res.json()["duplicates_skipped"]) == (1, 1), res.json()


@pytest.mark.asyncio
async def test_resume_upload_adds_each_skill_once(client, auth_headers, db_session, test_user, monkeypatch):
    from app.api.v1 import resume as resume_api
    from app.schemas.resume import ParsedResumeData

    async def parse(raw_text):
        return ParsedResumeData(skills=["Go", "go", "C_"])

    monkeypatch.setattr(resume_api.resume_parser, "parse_resume_content", parse)
    db_session.add(Skill(user_id=test_user.id, name="C#"))
    await db_session.commit()
    res = await client.post("/api/v1/resume/upload", headers=auth_headers,
                            files={"file": ("cv.txt", b"some resume text", "text/plain")})
    assert res.status_code == 200, res.text
    names = (await db_session.execute(select(Skill.name))).scalars().all()
    assert sorted(names) == ["C#", "C_", "Go"]


@pytest.mark.asyncio
async def test_health_reports_a_database_outage(client, monkeypatch):
    async def down():
        return False

    monkeypatch.setattr("app.main.ping_database", down)
    assert (await client.get("/health")).json()["database"] == "unreachable"
    assert (await client.get("/ready")).status_code == 503


def test_invite_code_with_accents_is_rejected_not_a_crash(monkeypatch):
    from app.api.v1 import auth
    monkeypatch.setattr(auth.settings, "SIGNUP_INVITE_CODES", "welcome")
    assert auth._invite_ok("wélcome") is False
    assert auth._invite_ok("welcome") is True


def test_blank_smtp_port_uses_the_default(monkeypatch):
    monkeypatch.setenv("SMTP_PORT", "")
    assert Settings(_env_file=None).SMTP_PORT == 587


def test_scheduler_module_imports():
    import app.workers.scheduler  # noqa: F401
