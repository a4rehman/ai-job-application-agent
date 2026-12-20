"""Tests for multi-location dedup, Ashby salary parsing and the shortlist CSV export."""
import pytest

from app.job_sources.ats_boards import AshbyBoardSource, parse_salary_summary
from app.job_sources.base import JobSource, NormalizedJob, locations_compatible
from app.models.job import Job, JobMatch, JobStatus
from app.workers.export_shortlist import build_rows, safe_cell
from app.workers.job_monitor_worker import job_monitor_worker


class _Src(JobSource):
    def __init__(self, jobs):
        super().__init__(name="Loc", source_type="API")
        self._jobs = jobs

    async def fetch_jobs(self, limit=25):
        return self._jobs

    async def normalize_job(self, raw):
        return NormalizedJob(source_name=self.name, **raw)


def _raw(loc, url):
    return dict(title="Backend Engineer", company="Palantir", location=loc, job_url=url,
                description="Same text for every city.")


@pytest.mark.asyncio
async def test_same_role_in_two_cities_is_two_openings(db_session, monkeypatch):
    src = _Src([_raw("London", "https://jobs.lever.co/p/1"), _raw("New York, NY", "https://jobs.lever.co/p/2"),
                _raw("London", "https://jobs.lever.co/p/1?utm=x")])
    monkeypatch.setattr("app.workers.job_monitor_worker.get_all_active_sources", lambda: [src])

    result = await job_monitor_worker.poll_all_sources(db=db_session)

    assert result["new_jobs_added"] == 2
    assert result["duplicates_skipped"] == 1


def test_generic_location_still_matches_specific():
    assert locations_compatible("Remote", "London")
    assert locations_compatible("", "Berlin")
    assert not locations_compatible("London", "Berlin")


@pytest.mark.parametrize("text,expected", [
    ("$211.4K – $290.6K • Offers Equity", (211400.0, 290600.0, "USD")),
    ("€60,000 - €80,000", (60000.0, 80000.0, "EUR")),
    ("$45 - $60 / hr", (None, None, None)),
    ("Offers Equity", (None, None, None)),
])
def test_parse_salary_summary(text, expected):
    assert parse_salary_summary(text) == expected


@pytest.mark.asyncio
async def test_ashby_salary_is_captured():
    src = AshbyBoardSource(companies=["ramp"], include_keywords=[], exclude_keywords=[])
    job = await src.normalize_job({
        "_company_slug": "ramp", "id": "x", "title": "Engineer", "descriptionPlain": "d",
        "compensation": {"compensationTierSummary": "£50K – £70K"},
    })
    assert (job.salary_min, job.salary_max, job.currency) == (50000.0, 70000.0, "GBP")


def test_safe_cell_blocks_formulas():
    assert safe_cell("=HYPERLINK(\"x\")") == "'=HYPERLINK(\"x\")"
    assert safe_cell("@SUM(A1)") == "'@SUM(A1)"
    assert safe_cell("Normal") == "Normal"


def test_rows_rank_shortlist_before_needs_review():
    def job(i, score, status=JobStatus.HIGH_MATCH):
        j = Job(id=i, title=f"T{i}", company="C", location="Remote", remote_type="REMOTE",
                description="d", description_hash=str(i), job_url=f"https://x/{i}",
                source_name="S", match_score=score, status=status, currency="USD")
        return j

    def match(i, decision="HIGH_MATCH", concerns=None, score=0):
        # The score lives on the user's own match, not the shared job row.
        return JobMatch(job_id=i, user_id=1, decision=decision, concerns=concerns or [],
                        hard_requirements_failed=[], matching_skills=["Python"], missing_skills=["Go"],
                        overall_score=score, skills_score=80, role_score=70, experience_score=60,
                        seniority_score=50, location_score=100, salary_score=0, reasoning="r")

    pairs = [
        (job(1, 0), match(1, concerns=["Requires US work authorization"], score=95)),
        (job(2, 0), match(2, score=80)),
        (job(3, 0), match(3, score=90)),
    ]
    rows = build_rows(pairs, {2: "APPROVED"})
    assert [(r[1], r[3]) for r in rows] == [
        ("Shortlist", "T3"), ("Shortlist", "T2"), ("Needs review", "T1")]
    assert rows[1][14] == "APPROVED"
    assert "Not published" in rows[0]
