"""Tests for the Greenhouse/Lever/Ashby form filler and its executor.

Browser tests serve a local fixture form at a fake Greenhouse URL through
Playwright request routing, so nothing touches the network.
"""
import contextlib
import os

import pytest
from sqlalchemy import select

from app.browser import ats_form_filler as aff
from app.browser.ats_form_filler import (
    ATSFormFiller, ApplicantData, FillResult, application_form_url, classify_field, detect_platform,
)
from app.models.application import Application, ApplicationEvent, ApplicationStatus
from app.models.job import Job, JobStatus
from app.models.user import User, UserProfile


# --------------------------------------------------------------------------- unit
@pytest.mark.parametrize("label,itype,expected", [
    ("First Name* | first_name", "text", "first_name"),
    ("Last Name | last_name", "text", "last_name"),
    ("Email | email", "text", "email"),
    ("Mobile", "text", "phone"),
    ("anything", "email", "email"),
    ("Full name ✱ | name", "text", "full_name"),
    ("Name | _systemfield_name", "text", "full_name"),
    ("Name of your university", "text", None),
    ("Hiring manager name", "text", None),
    ("LinkedIn Profile | urls[LinkedIn]", "text", "linkedin"),
    ("GitHub | urls[GitHub]", "text", "github"),
    ("Website | urls[Portfolio]", "text", "portfolio"),
    ("Resume/CV | resume", "file", "resume"),
    ("Cover Letter | cover_letter", "file", None),
    ("Will you require visa sponsorship?", "text", None),
    ("Expected salary", "text", None),
    ("Gender", "text", None),
    ("Why do you want to work here?", "text", None),
])
def test_classify_field(label, itype, expected):
    assert classify_field(label, itype) == expected


def test_platform_detection_and_form_urls():
    assert detect_platform("https://job-boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert detect_platform("https://acme.com/careers?gh_jid=1") == "greenhouse"
    assert detect_platform("https://jobs.lever.co/acme/abc") == "lever"
    assert detect_platform("https://jobs.ashbyhq.com/acme/z") == "ashby"
    assert detect_platform("https://example.com/jobs/1") is None
    assert application_form_url("https://job-boards.greenhouse.io/acme/jobs/9") == \
        "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=9"
    assert application_form_url("https://jobs.lever.co/acme/abc") == "https://jobs.lever.co/acme/abc/apply"
    assert application_form_url("https://jobs.ashbyhq.com/acme/z") == "https://jobs.ashbyhq.com/acme/z/application"


def test_applicant_from_profile_splits_name():
    prof = UserProfile(full_name="Ada  Lovelace King", city="London", country="UK", phone="1")
    d = ApplicantData.from_profile(prof, email="a@example.com")
    assert (d.first_name, d.last_name, d.location) == ("Ada", "Lovelace King", "London, UK")


# ------------------------------------------------------------------ browser tests
FORM = """<!doctype html><html><body>
<form id="f" onsubmit="event.preventDefault(); window.__submitted = true;
  document.body.innerHTML = '<h1>Thank you for applying! Your application has been received.</h1>';">
  <label for="first_name">First Name *</label><input id="first_name" name="first_name" required>
  <label for="last_name">Last Name *</label><input id="last_name" name="last_name" required>
  <label for="email">Email *</label><input id="email" name="email" type="email" required>
  <label for="phone">Phone</label><input id="phone" name="phone" type="tel">
  <label for="resume">Resume/CV</label><input id="resume" name="resume" type="file">
  <label for="q1">LinkedIn Profile</label><input id="q1" name="question_1">
  %EXTRA%
  <button type="submit">Submit application</button>
</form></body></html>"""

QUESTION = '<label for="q2">Why do you want to work here? *</label><textarea id="q2" name="question_2" required></textarea>'
CAPTCHA = '<iframe title="recaptcha challenge expires in two minutes" src="about:blank" style="width:300px;height:300px"></iframe>'
URL = "https://job-boards.greenhouse.io/acme/jobs/123"


@contextlib.asynccontextmanager
async def _page(html: str):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright not installed")
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except Exception as e:  # browser binaries missing
            pytest.skip(f"chromium unavailable: {e}")
        page = await browser.new_page()
        await page.route("https://job-boards.greenhouse.io/**",
                         lambda route: route.fulfill(status=200, content_type="text/html", body=html))
        try:
            yield page
        finally:
            await browser.close()


@pytest.fixture
def applicant(tmp_path, monkeypatch):
    monkeypatch.setattr(aff.settings, "SCREENSHOTS_DIR", str(tmp_path / "shots"))
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4\n%%EOF\n")
    return ApplicantData(first_name="Ada", last_name="Lovelace", email="ada@example.com",
                         phone="+1 555 0100", linkedin="https://linkedin.com/in/ada",
                         resume_path=str(resume))


@pytest.mark.asyncio
async def test_fill_only_never_submits(applicant):
    async with _page(FORM.replace("%EXTRA%", "")) as page:
        r = await ATSFormFiller(20).fill(page, URL, applicant, submit=False)
        assert await page.evaluate("window.__submitted === true") is False
        assert await page.input_value("#first_name") == "Ada"
        assert await page.input_value("#email") == "ada@example.com"
        assert await page.input_value("#q1") == "https://linkedin.com/in/ada"
    assert r.resume_uploaded
    assert {"first_name", "last_name", "email", "phone", "linkedin"} <= set(r.filled)
    assert r.ready_to_submit and not r.submitted
    assert os.path.isfile(r.screenshot_path)


@pytest.mark.asyncio
async def test_unanswered_required_question_blocks_submit(applicant):
    async with _page(FORM.replace("%EXTRA%", QUESTION)) as page:
        r = await ATSFormFiller(20).fill(page, URL, applicant, submit=True)
        assert await page.evaluate("window.__submitted === true") is False
    assert not r.submitted
    assert any("Why do you want to work here" in q for q in r.unfilled_required)


@pytest.mark.asyncio
async def test_captcha_blocks_submit(applicant):
    async with _page(FORM.replace("%EXTRA%", CAPTCHA)) as page:
        r = await ATSFormFiller(20).fill(page, URL, applicant, submit=True)
        assert await page.evaluate("window.__submitted === true") is False
    assert r.captcha_detected and not r.submitted


@pytest.mark.asyncio
async def test_complete_form_submits_and_confirms(applicant):
    async with _page(FORM.replace("%EXTRA%", "")) as page:
        r = await ATSFormFiller(20).fill(page, URL, applicant, submit=True)
    assert r.submitted and r.confirmed and not r.error


@pytest.mark.asyncio
async def test_redirect_off_platform_is_refused(applicant):
    html = '<script>location.replace("https://example.com/careers")</script>'
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright not installed")
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except Exception as e:
            pytest.skip(f"chromium unavailable: {e}")
        page = await browser.new_page()
        await page.route("https://job-boards.greenhouse.io/**",
                         lambda r: r.fulfill(status=200, content_type="text/html", body=html))
        await page.route("https://example.com/**", lambda r: r.fulfill(
            status=200, content_type="text/html",
            body='<form><label for="e">Newsletter email</label><input id="e" type="email"></form>'))
        r = await ATSFormFiller(20).fill(page, URL, applicant, submit=True)
        await browser.close()
    assert "Redirected off greenhouse" in r.error
    assert not r.filled and not r.submitted


# ----------------------------------------------------------------- executor tests
async def _approved_app(db, approved=True):
    user = User(email="ats@example.com", hashed_password="x", is_active=True)
    db.add(user)
    await db.flush()
    db.add(UserProfile(user_id=user.id, full_name="Ada Lovelace"))
    job = Job(source_name="Greenhouse Boards", title="Engineer", company="Acme", description="d",
              description_hash="ats1", job_url=URL, status=JobStatus.PENDING_APPROVAL)
    db.add(job)
    await db.flush()
    app = Application(user_id=user.id, job_id=job.id,
                      status=ApplicationStatus.APPROVED if approved else ApplicationStatus.PENDING_APPROVAL,
                      is_user_approved=approved)
    db.add(app)
    await db.commit()
    return user, job, app


def _fake_filler(monkeypatch, result: FillResult, calls: list):
    @contextlib.asynccontextmanager
    async def fake_browser(headless=True):
        yield object()

    class FakeFiller:
        async def fill(self, page, url, data, submit=False, screenshot_name=""):
            calls.append(submit)
            result.submitted = result.submitted and submit
            return result

    monkeypatch.setattr("app.browser.playwright_manager.open_isolated_browser", fake_browser)
    monkeypatch.setattr(aff, "ATSFormFiller", FakeFiller)


@pytest.fixture
def live_gates(monkeypatch):
    import app.services.application_executor as ex
    monkeypatch.setattr(ex.settings, "DRY_RUN", False)
    monkeypatch.setattr(ex.settings, "AUTO_SUBMIT_ENABLED", True)
    monkeypatch.setattr(ex.settings, "REQUIRE_HUMAN_APPROVAL", True)


@pytest.mark.asyncio
async def test_confirmed_submission_marks_submitted(db_session, monkeypatch, live_gates):
    from app.services.application_executor import ApplicationExecutor
    user, job, app = await _approved_app(db_session)
    calls = []
    _fake_filler(monkeypatch, FillResult(platform="greenhouse", url=URL, submitted=True, confirmed=True,
                                         filled={"email": "Email"}), calls)

    out = await ApplicationExecutor.submit(db_session, user, job, app, dry_run=False)

    assert calls == [True]
    assert out["status"] == ApplicationStatus.SUBMITTED
    # The shared job row is untouched; the user's progress is on the application.
    await db_session.refresh(job)
    assert job.status == JobStatus.PENDING_APPROVAL
    assert app.submitted_at is not None


@pytest.mark.asyncio
async def test_unconfirmed_submission_is_needs_action_not_submitted(db_session, monkeypatch, live_gates):
    from app.services.application_executor import ApplicationExecutor
    user, job, app = await _approved_app(db_session)
    _fake_filler(monkeypatch, FillResult(platform="greenhouse", url=URL, submitted=True, confirmed=False), [])

    out = await ApplicationExecutor.submit(db_session, user, job, app, dry_run=False)

    assert out["status"] == ApplicationStatus.NEEDS_ACTION
    assert "no confirmation" in app.failure_reason
    # NEEDS_ACTION is terminal, so a later cycle can never double-apply.
    again = await ApplicationExecutor.submit(db_session, user, job, app, dry_run=False)
    assert again["success"] is False


@pytest.mark.asyncio
async def test_custom_questions_leave_needs_action(db_session, monkeypatch, live_gates):
    from app.services.application_executor import ApplicationExecutor
    user, job, app = await _approved_app(db_session)
    _fake_filler(monkeypatch, FillResult(platform="greenhouse", url=URL,
                                         unfilled_required=["Why do you want to work here?"]), [])

    out = await ApplicationExecutor.submit(db_session, user, job, app, dry_run=False)

    assert out["status"] == ApplicationStatus.NEEDS_ACTION
    assert "Why do you want to work here" in app.failure_reason
    events = (await db_session.execute(select(ApplicationEvent))).scalars().all()
    assert any(e.event_type == "ATS_APPLICATION_NEEDS_ACTION" for e in events)


@pytest.mark.asyncio
async def test_unapproved_application_never_opens_browser(db_session, monkeypatch, live_gates):
    from app.services.application_executor import ApplicationExecutor
    user, job, app = await _approved_app(db_session, approved=False)
    calls = []
    _fake_filler(monkeypatch, FillResult(platform="greenhouse", url=URL, submitted=True, confirmed=True), calls)

    out = await ApplicationExecutor.submit(db_session, user, job, app, dry_run=False)

    assert calls == []
    assert out["status"] == "WOULD_SUBMIT_ATS"


@pytest.mark.asyncio
async def test_browser_failure_keeps_approved_for_retry(db_session, monkeypatch, live_gates):
    from app.services.application_executor import ApplicationExecutor
    user, job, app = await _approved_app(db_session)

    @contextlib.asynccontextmanager
    async def broken(headless=True):
        raise RuntimeError("Executable doesn't exist")
        yield  # pragma: no cover

    monkeypatch.setattr("app.browser.playwright_manager.open_isolated_browser", broken)

    out = await ApplicationExecutor.submit(db_session, user, job, app, dry_run=False)

    assert out["success"] is False
    assert app.status == ApplicationStatus.APPROVED
    assert app.retry_count == 1
