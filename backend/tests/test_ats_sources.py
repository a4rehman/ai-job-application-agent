"""Offline tests for the Greenhouse / Lever / Ashby discovery sources."""
import httpx
import pytest

from app.job_sources import ats_boards
from app.job_sources.ats_boards import (
    AshbyBoardSource, GreenhouseBoardSource, LeverPostingsSource,
    html_to_text, title_passes_filter, company_from_slug,
)
from app.job_sources.base import normalize_url

GH = {
    "jobs": [
        {"id": 101, "title": "Senior Python Engineer", "company_name": "Acme",
         "location": {"name": "Remote - US"},
         "content": "&lt;p&gt;We need 5+ years of Python and AWS.&lt;/p&gt;",
         "first_published": "2026-11-06T10:32:55-05:00"},
        {"id": 102, "title": "Account Executive", "company_name": "Acme",
         "location": {"name": "NYC"}, "content": "sales"},
    ]
}
LEVER = [
    {"id": "abc", "text": "Backend Engineer", "hostedUrl": "https://jobs.lever.co/acme-labs/abc",
     "categories": {"location": "London", "commitment": "Contract"}, "workplaceType": "hybrid",
     "descriptionPlain": "Build APIs in Go and PostgreSQL.", "createdAt": 1786469891368,
     "lists": [{"text": "Requirements", "content": "<li>3+ years experience</li>"}]},
]
ASHBY = {"jobs": [
    {"id": "z1", "title": "ML Engineer", "location": "Berlin", "isRemote": True,
     "workplaceType": "Remote", "employmentType": "FullTime", "isListed": True,
     "descriptionPlain": "PyTorch, LLM work.", "jobUrl": "https://jobs.ashbyhq.com/ramp/z1",
     "publishedAt": "2026-04-07T17:12:35.753+00:00"},
    {"id": "z2", "title": "Hidden Engineer", "isListed": False, "descriptionPlain": "x"},
]}


def _mock_http(monkeypatch, routes):
    def handler(request: httpx.Request):
        for frag, (status, body) in routes.items():
            if frag in str(request.url):
                return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": "not found"})

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(ats_boards.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_greenhouse_fetch_filter_and_normalize(monkeypatch):
    _mock_http(monkeypatch, {"/boards/acme/jobs": (200, GH)})
    src = GreenhouseBoardSource(companies=["acme"], include_keywords=["engineer"], exclude_keywords=[])

    raw = await src.fetch_jobs(limit=10)
    assert [r["id"] for r in raw] == [101]

    job = await src.normalize_job(raw[0])
    assert job.company == "Acme"
    assert job.job_url == "https://job-boards.greenhouse.io/acme/jobs/101"
    assert job.external_job_id == "greenhouse:acme:101"
    assert job.remote_type == "REMOTE"
    assert job.experience_years_required == 5.0
    assert "Python" in job.skills and "AWS" in job.skills
    assert "<p>" not in job.description
    assert job.posted_date is not None and job.posted_date.tzinfo is None


@pytest.mark.asyncio
async def test_one_bad_board_does_not_drop_the_others(monkeypatch):
    _mock_http(monkeypatch, {"/boards/acme/jobs": (200, GH)})
    src = GreenhouseBoardSource(companies=["typo-board", "acme"], include_keywords=[], exclude_keywords=[])

    raw = await src.fetch_jobs(limit=10)

    assert len(raw) == 2
    assert "typo-board" in src.last_company_errors


@pytest.mark.asyncio
async def test_all_boards_failing_raises_for_health_tracking(monkeypatch):
    _mock_http(monkeypatch, {})
    src = GreenhouseBoardSource(companies=["nope"], include_keywords=[], exclude_keywords=[])
    with pytest.raises(RuntimeError):
        await src.fetch_jobs()


@pytest.mark.asyncio
async def test_lever_normalize(monkeypatch):
    _mock_http(monkeypatch, {"/postings/acme-labs": (200, LEVER)})
    src = LeverPostingsSource(companies=["acme-labs"], include_keywords=[], exclude_keywords=[])
    raw = await src.fetch_jobs()
    job = await src.normalize_job(raw[0])

    assert job.company == "Acme Labs"
    assert job.remote_type == "HYBRID"
    assert job.employment_type == "CONTRACT"
    assert job.experience_years_required == 3.0
    assert "PostgreSQL" in job.skills
    assert job.job_url == "https://jobs.lever.co/acme-labs/abc"


@pytest.mark.asyncio
async def test_ashby_skips_unlisted_and_normalizes(monkeypatch):
    _mock_http(monkeypatch, {"/job-board/ramp": (200, ASHBY)})
    src = AshbyBoardSource(companies=["ramp"], include_keywords=[], exclude_keywords=[])
    raw = await src.fetch_jobs()
    assert [r["id"] for r in raw] == ["z1"]

    job = await src.normalize_job(raw[0])
    assert job.remote_type == "REMOTE"
    assert job.external_job_id == "ashby:ramp:z1"
    assert {"PyTorch", "LLM"} <= set(job.skills)


@pytest.mark.asyncio
async def test_unconfigured_source_fetches_nothing():
    assert await LeverPostingsSource(companies=[]).fetch_jobs() == []


def test_helpers():
    assert html_to_text("&amp;lt;b&amp;gt;Hi&amp;lt;/b&amp;gt;") == "Hi"
    assert title_passes_filter("Senior ML Engineer", ["engineer"], ["intern"])
    assert not title_passes_filter("ML Engineer Intern", ["engineer"], ["intern"])
    assert not title_passes_filter("Recruiter", ["engineer"], [])
    assert company_from_slug("acme-labs") == "Acme Labs"


def test_normalize_url_keeps_identifying_params():
    a = normalize_url("https://stripe.com/jobs/search?gh_jid=1&utm_source=x")
    b = normalize_url("https://stripe.com/jobs/search?gh_jid=2")
    assert a == "https://stripe.com/jobs/search?gh_jid=1"
    assert a != b
