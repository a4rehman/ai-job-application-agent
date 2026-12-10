"""Job discovery from public ATS job-board APIs: Greenhouse, Lever, Ashby.

These are the official, unauthenticated read endpoints that companies publish
for their own careers pages, so polling them is both stable (structured JSON,
no HTML scraping) and within the platforms' intended use.

    Greenhouse  GET https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true
    Lever       GET https://api.lever.co/v0/postings/{company}?mode=json
    Ashby       GET https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true

Which companies to follow is configured with comma-separated settings
(GREENHOUSE_BOARDS, LEVER_COMPANIES, ASHBY_BOARDS). Optional
ATS_TITLE_KEYWORDS / ATS_EXCLUDE_KEYWORDS filter postings by title, which
matters because a single large company can list hundreds of openings.

Each company is fetched independently: an unknown slug or a 5xx from one
company is logged and skipped so it never discards the others.
"""
import html
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings
from app.core.logging_config import logger
from app.job_sources.base import JobSource, NormalizedJob

_USER_AGENT = "JobAgent/1.0 (+personal job search; respects robots and rate limits)"

_TECH_KEYWORDS = [
    "Python", "FastAPI", "Django", "Flask", "Machine Learning", "Deep Learning", "LLM",
    "LangChain", "PyTorch", "TensorFlow", "Pandas", "SQL", "PostgreSQL", "Docker",
    "Kubernetes", "AWS", "GCP", "Azure", "RAG", "TypeScript", "JavaScript", "React",
    "Node.js", "Golang", "Rust", "Java", "Kotlin", "Spark", "Airflow", "Terraform",
]


def split_csv(value: str) -> List[str]:
    return [p.strip() for p in (value or "").split(",") if p.strip()]


def html_to_text(raw: str) -> str:
    """Greenhouse double-escapes HTML (``&lt;p&gt;``); unescape twice, strip tags."""
    text = html.unescape(html.unescape(raw or ""))
    text = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def extract_skills(text: str) -> List[str]:
    return [kw for kw in _TECH_KEYWORDS if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", text, re.IGNORECASE)]


def extract_experience_years(text: str) -> float:
    for pat in (
        r"(\d+)\s*\+\s*years?",
        r"(\d+)\s*(?:to|-|–)\s*\d+\s*years?",
        r"minimum of\s+(\d+)\s*years?",
        r"at least\s+(\d+)\s*years?",
        r"(\d+)\s*years? of (?:professional |relevant |industry )?experience",
    ):
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            val = float(m.group(1))
            if val <= 30:
                return val
    return 0.0


def company_from_slug(slug: str) -> str:
    """Lever/Ashby only expose the board slug; make it readable ("acme-labs" -> "Acme Labs")."""
    return " ".join(w.capitalize() for w in re.split(r"[-_]+", slug or "") if w) or slug


_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY", "C$": "CAD", "A$": "AUD"}


def parse_salary_summary(summary: str):
    """Parse a published pay range like "$211.4K – $290.6K • Offers Equity".

    Returns (min, max, currency) or (None, None, None). Hourly or ambiguous
    text is not converted to an annual figure: it returns nothing instead.
    """
    text = (summary or "").strip()
    if not text or re.search(r"/\s*(hr|hour)|per hour|hourly", text, re.IGNORECASE):
        return None, None, None
    m = re.search(
        r"(C\$|A\$|[$€£₹¥]|\b[A-Z]{3}\s?)?\s*([\d.,]+)\s*([kKmM])?\s*[–\-—to]+\s*(?:C\$|A\$|[$€£₹¥]|[A-Z]{3}\s?)?\s*([\d.,]+)\s*([kKmM])?",
        text,
    )
    if not m:
        return None, None, None

    def amount(num: str, suffix: str) -> float:
        val = float(num.replace(",", ""))
        mult = {"k": 1_000, "m": 1_000_000}.get((suffix or "").lower(), 1)
        return val * mult

    try:
        lo = amount(m.group(2), m.group(3) or m.group(5))
        hi = amount(m.group(4), m.group(5) or m.group(3))
    except ValueError:
        return None, None, None
    sym = (m.group(1) or "").strip()
    currency = _CURRENCY_SYMBOLS.get(sym, sym if re.fullmatch(r"[A-Z]{3}", sym) else "USD")
    if lo > hi:
        lo, hi = hi, lo
    return lo, hi, currency


def title_passes_filter(title: str, include: List[str], exclude: List[str]) -> bool:
    t = (title or "").lower()
    if exclude and any(x.lower() in t for x in exclude):
        return False
    if include and not any(k.lower() in t for k in include):
        return False
    return True


def _remote_type(workplace: str, location: str, is_remote: Optional[bool] = None) -> str:
    w = (workplace or "").lower().replace("-", "").replace("_", "")
    loc = (location or "").lower()
    if "hybrid" in w:
        return "HYBRID"
    if is_remote or "remote" in w or "remote" in loc:
        return "REMOTE"
    if "onsite" in w or "inoffice" in w:
        return "ONSITE"
    return "ONSITE" if loc else "REMOTE"


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).replace(tzinfo=None)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError, OSError):
        return None


class _MultiCompanyATSSource(JobSource):
    """Base for ATS sources that poll one public board per configured company."""

    platform: str = ""
    companies_setting: str = ""

    def __init__(self, name: str, companies: Optional[List[str]] = None,
                 include_keywords: Optional[List[str]] = None,
                 exclude_keywords: Optional[List[str]] = None):
        super().__init__(name=name, source_type="ATS_API")
        self.rate_limit_rpm = 60
        self.supports_auto_submit = False  # submission goes through the browser filler
        self.requires_user_approval = True
        self.companies = companies if companies is not None else split_csv(
            getattr(settings, self.companies_setting, "")
        )
        self.include_keywords = include_keywords if include_keywords is not None else split_csv(
            getattr(settings, "ATS_TITLE_KEYWORDS", "")
        )
        self.exclude_keywords = exclude_keywords if exclude_keywords is not None else split_csv(
            getattr(settings, "ATS_EXCLUDE_KEYWORDS", "")
        )
        self.last_company_errors: Dict[str, str] = {}

    def board_url(self, company: str) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def extract_postings(self, payload: Any) -> List[Dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError

    def posting_title(self, raw: Dict[str, Any]) -> str:  # pragma: no cover
        raise NotImplementedError

    async def _get_json(self, client: httpx.AsyncClient, url: str) -> Any:
        async def _do():
            res = await client.get(url)
            res.raise_for_status()
            return res.json()
        return await self._retry(_do, f"{self.platform}_fetch")

    async def fetch_jobs(self, limit: int = 25) -> List[Dict[str, Any]]:
        """Fetch up to ``limit`` matching postings per company.

        Raises only when *every* configured company failed, so source health
        reflects a real outage rather than one mistyped slug.
        """
        if not self.companies:
            return []
        results: List[Dict[str, Any]] = []
        self.last_company_errors = {}
        async with httpx.AsyncClient(
            timeout=self.request_timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
        ) as client:
            for company in self.companies:
                try:
                    payload = await self._get_json(client, self.board_url(company))
                except Exception as e:  # isolated per company
                    # _retry already logged the classified error.
                    self.last_company_errors[company] = f"{type(e).__name__}: {e}"[:300]
                    logger.warning(f"[{self.name}] skipping board '{company}' this cycle")
                    continue
                kept = 0
                for raw in self.extract_postings(payload):
                    if kept >= limit:
                        break
                    if not title_passes_filter(self.posting_title(raw), self.include_keywords, self.exclude_keywords):
                        continue
                    raw = dict(raw)
                    raw["_company_slug"] = company
                    results.append(raw)
                    kept += 1
                logger.info(f"[{self.name}] {company}: {kept} matching postings")

        if self.last_company_errors and len(self.last_company_errors) == len(self.companies):
            raise RuntimeError(
                f"All {len(self.companies)} {self.platform} boards failed: "
                + "; ".join(f"{c}: {e}" for c, e in self.last_company_errors.items())
            )
        return results


class GreenhouseBoardSource(_MultiCompanyATSSource):
    platform = "greenhouse"
    companies_setting = "GREENHOUSE_BOARDS"

    def __init__(self, **kw):
        super().__init__(name="Greenhouse Boards", **kw)
        self.endpoint = "https://boards-api.greenhouse.io/v1/boards"

    def board_url(self, company: str) -> str:
        return f"{self.endpoint}/{company}/jobs?content=true"

    def extract_postings(self, payload):
        return (payload or {}).get("jobs", []) if isinstance(payload, dict) else []

    def posting_title(self, raw):
        return raw.get("title", "")

    async def normalize_job(self, raw: Dict[str, Any]) -> Optional[NormalizedJob]:
        try:
            slug = raw.get("_company_slug", "")
            job_id = str(raw.get("id", ""))
            if not job_id or not raw.get("title"):
                return None
            desc = html_to_text(raw.get("content", ""))
            location = ((raw.get("location") or {}).get("name") or "").strip()
            skills = extract_skills(desc)
            return NormalizedJob(
                title=raw["title"].strip(),
                company=(raw.get("company_name") or slug).strip() or slug,
                location=location or "Unspecified",
                remote_type=_remote_type("", location),
                description=desc or raw["title"],
                # Canonical hosted form; company-site absolute_url values are
                # often embeds that the form filler cannot drive reliably.
                job_url=f"https://job-boards.greenhouse.io/{slug}/jobs/{job_id}",
                external_job_id=f"greenhouse:{slug}:{job_id}",
                source_name=self.name,
                posted_date=_parse_iso(raw.get("first_published") or raw.get("updated_at")),
                skills=skills,
                requirements=skills[:5],
                preferred_skills=skills[5:],
                experience_years_required=extract_experience_years(desc),
            )
        except Exception as e:
            logger.error(f"Error normalizing Greenhouse job: {e}")
            return None


class LeverPostingsSource(_MultiCompanyATSSource):
    platform = "lever"
    companies_setting = "LEVER_COMPANIES"

    def __init__(self, **kw):
        super().__init__(name="Lever Postings", **kw)
        self.endpoint = "https://api.lever.co/v0/postings"

    def board_url(self, company: str) -> str:
        return f"{self.endpoint}/{company}?mode=json"

    def extract_postings(self, payload):
        return payload if isinstance(payload, list) else []

    def posting_title(self, raw):
        return raw.get("text", "")

    async def normalize_job(self, raw: Dict[str, Any]) -> Optional[NormalizedJob]:
        try:
            slug = raw.get("_company_slug", "")
            if not raw.get("id") or not raw.get("text"):
                return None
            parts = [raw.get("descriptionPlain") or html_to_text(raw.get("description", ""))]
            for section in raw.get("lists") or []:
                parts.append(f"{section.get('text', '')}\n{html_to_text(section.get('content', ''))}")
            parts.append(raw.get("additionalPlain") or "")
            desc = "\n\n".join(p.strip() for p in parts if p and p.strip())
            cats = raw.get("categories") or {}
            location = (cats.get("location") or "").strip()
            commitment = (cats.get("commitment") or "").lower()
            skills = extract_skills(desc)
            return NormalizedJob(
                title=raw["text"].strip(),
                company=company_from_slug(slug),
                location=location or "Unspecified",
                remote_type=_remote_type(raw.get("workplaceType", ""), location),
                employment_type="CONTRACT" if "contract" in commitment else (
                    "PART_TIME" if "part" in commitment else (
                        "INTERNSHIP" if "intern" in commitment else "FULL_TIME")),
                description=desc or raw["text"],
                job_url=raw.get("hostedUrl") or f"https://jobs.lever.co/{slug}/{raw['id']}",
                external_job_id=f"lever:{slug}:{raw['id']}",
                source_name=self.name,
                posted_date=_parse_iso(raw.get("createdAt")),
                skills=skills,
                requirements=skills[:5],
                preferred_skills=skills[5:],
                experience_years_required=extract_experience_years(desc),
            )
        except Exception as e:
            logger.error(f"Error normalizing Lever job: {e}")
            return None


class AshbyBoardSource(_MultiCompanyATSSource):
    platform = "ashby"
    companies_setting = "ASHBY_BOARDS"

    def __init__(self, **kw):
        super().__init__(name="Ashby Boards", **kw)
        self.endpoint = "https://api.ashbyhq.com/posting-api/job-board"

    def board_url(self, company: str) -> str:
        return f"{self.endpoint}/{company}?includeCompensation=true"

    def extract_postings(self, payload):
        jobs = (payload or {}).get("jobs", []) if isinstance(payload, dict) else []
        return [j for j in jobs if j.get("isListed", True)]

    def posting_title(self, raw):
        return raw.get("title", "")

    async def normalize_job(self, raw: Dict[str, Any]) -> Optional[NormalizedJob]:
        try:
            slug = raw.get("_company_slug", "")
            if not raw.get("id") or not (raw.get("title") or "").strip():
                return None
            desc = raw.get("descriptionPlain") or html_to_text(raw.get("descriptionHtml", ""))
            location = (raw.get("location") or "").strip()
            etype = (raw.get("employmentType") or "").lower()
            skills = extract_skills(desc)
            comp = raw.get("compensation") or {}
            sal_min, sal_max, currency = parse_salary_summary(
                comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary") or ""
            )
            return NormalizedJob(
                title=raw["title"].strip(),
                company=company_from_slug(slug),
                location=location or "Unspecified",
                remote_type=_remote_type(raw.get("workplaceType", ""), location, raw.get("isRemote")),
                employment_type="CONTRACT" if "contract" in etype else (
                    "PART_TIME" if "part" in etype else (
                        "INTERNSHIP" if "intern" in etype else "FULL_TIME")),
                description=desc or raw["title"],
                salary_min=sal_min,
                salary_max=sal_max,
                currency=currency or "USD",
                job_url=raw.get("jobUrl") or f"https://jobs.ashbyhq.com/{slug}/{raw['id']}",
                external_job_id=f"ashby:{slug}:{raw['id']}",
                source_name=self.name,
                posted_date=_parse_iso(raw.get("publishedAt")),
                skills=skills,
                requirements=skills[:5],
                preferred_skills=skills[5:],
                experience_years_required=extract_experience_years(desc),
            )
        except Exception as e:
            logger.error(f"Error normalizing Ashby job: {e}")
            return None


def get_ats_sources() -> List[JobSource]:
    """ATS sources with at least one company configured."""
    candidates = [GreenhouseBoardSource(), LeverPostingsSource(), AshbyBoardSource()]
    return [s for s in candidates if s.companies]


def get_all_ats_sources() -> List[JobSource]:
    """All ATS sources, configured or not (for config-row registration)."""
    return [GreenhouseBoardSource(), LeverPostingsSource(), AshbyBoardSource()]
