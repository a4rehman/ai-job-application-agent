"""Regression tests for duplicate detection and duplicate-apply guards."""
import pytest
from sqlalchemy import select, func

from app.job_sources.base import JobSource, NormalizedJob
from app.job_sources.rss_feed import RSSJobSource
from app.models.application import Application, ApplicationStatus
from app.models.job import Job, JobStatus
from app.models.user import User, UserProfile
from app.services.application_service import application_service
from app.workers.job_monitor_worker import job_monitor_worker


class _ListSource(JobSource):
    def __init__(self, name, jobs):
        super().__init__(name=name, source_type="API")
        self._jobs = jobs

    async def fetch_jobs(self, limit: int = 25):
        return list(self._jobs)

    async def normalize_job(self, raw):
        return NormalizedJob(source_name=self.name, **raw)


def _raw(title, company, url, desc=None):
    return dict(
        title=title, company=company, job_url=url,
        description=desc or f"{title} at {company}: build things.",
    )


def _patch(monkeypatch, sources):
    monkeypatch.setattr(
        "app.workers.job_monitor_worker.get_all_active_sources", lambda: list(sources)
    )


def _job(**kw):
    base = dict(
        source_name="Seed", description="d", description_hash=kw.get("description_hash", "x"),
        job_url="", status=JobStatus.NEW,
    )
    base.update(kw)
    return Job(**base)


@pytest.mark.asyncio
async def test_posting_matching_several_rows_does_not_drop_batch(db_session, monkeypatch):
    # Two stored rows both match the incoming posting (one by URL, one by
    # title+company). scalar_one_or_none() used to raise MultipleResultsFound
    # and roll back every job from the source.
    db_session.add(_job(title="Backend Engineer", company="Acme", description_hash="a",
                        job_url="https://acme.io/jobs/1", normalized_url="https://acme.io/jobs/1"))
    db_session.add(_job(title="backend engineer", company="ACME", description_hash="b"))
    await db_session.commit()

    src = _ListSource("Multi", [
        _raw("Backend Engineer", "Acme", "https://acme.io/jobs/1"),
        _raw("Data Engineer", "Acme", "https://acme.io/jobs/2"),
    ])
    _patch(monkeypatch, [src])

    result = await job_monitor_worker.poll_all_sources(db=db_session)

    assert result["duplicates_skipped"] == 1
    assert result["new_jobs_added"] == 1


@pytest.mark.asyncio
async def test_title_with_wildcards_is_not_a_false_duplicate(db_session, monkeypatch):
    # ILIKE treated "%" as a wildcard, so "100% Remote Engineer" matched any
    # stored title like "100x Remote Engineer" at the same company.
    db_session.add(_job(title="100x Remote Engineer", company="Globex", description_hash="g"))
    await db_session.commit()

    src = _ListSource("Wild", [_raw("100% Remote Engineer", "Globex", "https://g.io/1")])
    _patch(monkeypatch, [src])

    result = await job_monitor_worker.poll_all_sources(db=db_session)
    assert result["new_jobs_added"] == 1
    assert result["duplicates_skipped"] == 0


@pytest.mark.asyncio
async def test_duplicate_within_one_batch_inserted_once(db_session, monkeypatch):
    same = _raw("ML Engineer", "Initech", "https://initech.io/careers/7?utm=a")
    again = _raw("ML Engineer", "Initech", "https://initech.io/careers/7?utm=b")
    src = _ListSource("Twice", [same, again])
    _patch(monkeypatch, [src])

    result = await job_monitor_worker.poll_all_sources(db=db_session)

    assert result["new_jobs_added"] == 1
    assert result["duplicates_skipped"] == 1
    count = await db_session.scalar(select(func.count(Job.id)))
    assert count == 1


async def _user_and_job(db, job_status=JobStatus.HIGH_MATCH):
    user = User(email="guard@example.com", hashed_password="x", is_active=True)
    db.add(user)
    await db.flush()
    db.add(UserProfile(user_id=user.id, full_name="Guard User", bio="Engineer"))
    job = _job(title="Platform Engineer", company="Hooli", description_hash="hooli",
               job_url="https://hooli.io/1", status=job_status)
    db.add(job)
    await db.commit()
    return user, job


@pytest.mark.asyncio
@pytest.mark.parametrize("locked", [
    ApplicationStatus.SUBMITTED, ApplicationStatus.EMAIL_SENT,
    ApplicationStatus.APPLIED, ApplicationStatus.APPROVED,
])
async def test_prepare_does_not_reopen_finished_application(db_session, locked):
    user, job = await _user_and_job(db_session)
    app = Application(user_id=user.id, job_id=job.id, status=locked, cover_letter_text="orig")
    db_session.add(app)
    await db_session.commit()

    again = await application_service.prepare_application(db=db_session, user=user, job_id=job.id)

    assert again.id == app.id
    assert again.status == locked
    assert again.cover_letter_text == "orig"


@pytest.mark.asyncio
async def test_approve_marks_approved_not_applied(db_session):
    user, job = await _user_and_job(db_session)
    app = await application_service.prepare_application(db=db_session, user=user, job_id=job.id)

    approved = await application_service.approve_application(
        db=db_session, application_id=app.id, user=user
    )

    assert approved.status == ApplicationStatus.APPROVED
    assert approved.is_user_approved is True
    assert approved.applied_at is None


@pytest.mark.asyncio
async def test_rss_normalize_bad_entry_returns_none():
    # rss_feed used `logger` without importing it, so any malformed entry
    # raised NameError instead of being skipped.
    src = RSSJobSource(name="Broken", feed_url="https://example.invalid/rss")
    assert await src.normalize_job({"title": None}) is None
