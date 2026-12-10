"""Export analysed jobs as a ranked shortlist CSV you can open in Excel or Google Sheets.

    python -m app.workers.export_shortlist                 # writes exports/<timestamp>/shortlist.csv
    python -m app.workers.export_shortlist --min-score 60 --out my.csv

Rows are grouped "Shortlist" (high match, no open concerns) then "Needs review"
(a hard requirement failed, or the analysis raised concerns), each sorted by
score. Every row carries the score breakdown, matched skills, gaps and the
original listing link, so you can check the reasoning before applying.
"""
import argparse
import asyncio
import csv
import os
import sys
from datetime import datetime
from typing import List, Optional

from sqlalchemy import select

from app.core.database import AsyncSessionLocal, init_db
from app.models.application import Application
from app.models.job import Job, JobMatch, JobStatus
from app.models.user import User

COLUMNS = [
    "Rank", "Review status", "Score", "Title", "Company", "Location", "Work arrangement",
    "Salary", "Posted", "Score breakdown", "Matched skills", "Gaps (not evidenced in resume)",
    "Concerns", "Reasoning", "Application status", "Listing URL", "Source",
]


def safe_cell(value) -> str:
    """Text for a CSV cell that spreadsheets will not execute as a formula.

    Job descriptions are third-party text; a value starting with = + - @ would
    otherwise run as a formula when the file is opened.
    """
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").strip()
    if text[:1] in ("=", "+", "-", "@", "\t"):
        text = "'" + text
    return text


def _salary(job: Job) -> str:
    if job.salary_min is None and job.salary_max is None:
        return "Not published"
    lo = f"{job.salary_min:,.0f}" if job.salary_min is not None else "?"
    hi = f"{job.salary_max:,.0f}" if job.salary_max is not None else "?"
    return f"{job.currency or ''} {lo} - {hi}".strip()


def review_status(match: Optional[JobMatch], job: Job) -> str:
    if match is None:
        return "Needs review"
    if (match.hard_requirements_failed or []) or (match.concerns or []):
        return "Needs review"
    if match.decision == "HIGH_MATCH" or job.status == JobStatus.HIGH_MATCH:
        return "Shortlist"
    return "Needs review"


def build_rows(pairs, app_status: dict) -> List[List[str]]:
    rows = []
    for job, match in pairs:
        score = job.match_score or (match.overall_score if match else 0.0) or 0.0
        breakdown = ""
        if match:
            breakdown = (f"skills {match.skills_score:.0f}, role {match.role_score:.0f}, "
                         f"experience {match.experience_score:.0f}, seniority {match.seniority_score:.0f}, "
                         f"location {match.location_score:.0f}, salary {match.salary_score:.0f}")
        concerns = list((match.hard_requirements_failed or []) if match else []) + list(
            (match.concerns or []) if match else [])
        rows.append({
            "status": review_status(match, job),
            "score": score,
            "cells": [
                f"{score:.0f}", job.title, job.company, job.location, job.remote_type, _salary(job),
                job.posted_date.strftime("%Y-%m-%d") if job.posted_date else "Not stated",
                breakdown, ", ".join((match.matching_skills or []) if match else []),
                ", ".join((match.missing_skills or []) if match else []),
                "; ".join(str(c) for c in concerns),
                (match.reasoning or "")[:600] if match else "",
                app_status.get(job.id, "Not started"), job.job_url, job.source_name,
            ],
        })
    rows.sort(key=lambda r: (r["status"] != "Shortlist", -r["score"]))
    return [[str(i), r["status"]] + [safe_cell(c) for c in r["cells"]] for i, r in enumerate(rows, 1)]


async def export(out_path: Optional[str], min_score: float, user_id: Optional[int]) -> str:
    await init_db()
    async with AsyncSessionLocal() as db:
        uq = select(User).where(User.is_active == True)  # noqa: E712
        if user_id:
            uq = uq.where(User.id == user_id)
        user = (await db.execute(uq.limit(1))).scalars().first()
        if not user:
            raise SystemExit("No active user found.")
        res = await db.execute(
            select(Job, JobMatch)
            .outerjoin(JobMatch, (JobMatch.job_id == Job.id) & (JobMatch.user_id == user.id))
            .where(Job.status.notin_([JobStatus.NEW, JobStatus.LOW_MATCH, JobStatus.REJECTED]))
            .where(Job.match_score >= min_score)
        )
        pairs = res.all()
        apps = await db.execute(select(Application.job_id, Application.status).where(Application.user_id == user.id))
        app_status = {jid: st for jid, st in apps.all()}

    rows = build_rows(pairs, app_status)
    if not out_path:
        out_path = os.path.join("exports", datetime.now().strftime("%Y-%m-%d-%H%M%S"), "shortlist.csv")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    # utf-8-sig so Excel shows non-ASCII names correctly.
    with open(out_path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh, quoting=csv.QUOTE_MINIMAL)
        w.writerow(COLUMNS)
        w.writerows(rows)
    shortlisted = sum(1 for r in rows if r[1] == "Shortlist")
    print(f"Wrote {len(rows)} jobs ({shortlisted} shortlist, {len(rows) - shortlisted} needs review) to {out_path}")
    return out_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", help="CSV path (default exports/<timestamp>/shortlist.csv)")
    ap.add_argument("--min-score", type=float, default=0.0)
    ap.add_argument("--user-id", type=int)
    args = ap.parse_args(argv)
    asyncio.run(export(args.out, args.min_score, args.user_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
