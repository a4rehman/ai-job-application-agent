"""Fill or submit approved applications on Greenhouse / Lever / Ashby from your own machine.

    # See which approved applications are waiting
    python -m app.workers.apply_approved --list

    # Open a visible browser, fill the form, and leave it open for you to
    # review, answer custom questions and click Submit yourself (nothing is
    # submitted by the tool). Press Enter in the terminal to close it.
    python -m app.workers.apply_approved --app-id 12 --preview

    # Let the tool click Submit (needs AUTO_SUBMIT_ENABLED=true, DRY_RUN=false,
    # and the application must be approved). Stops for anything it cannot
    # answer from your profile, and for CAPTCHAs.
    python -m app.workers.apply_approved --app-id 12 --submit
"""
import argparse
import asyncio
import sys

from sqlalchemy import select

from app.browser.ats_form_filler import ATSFormFiller, ApplicantData, detect_platform
from app.core.config import settings
from app.core.database import AsyncSessionLocal, init_db
from app.core.logging_config import logger
from app.models.application import Application, ApplicationStatus
from app.models.job import Job
from app.models.user import User, UserProfile
from app.services.application_executor import ApplicationExecutor, ATSBrowserApplicationExecutor


async def _list(db) -> int:
    res = await db.execute(
        select(Application, Job).join(Job, Job.id == Application.job_id).where(
            Application.status.in_([ApplicationStatus.APPROVED, ApplicationStatus.PENDING_APPROVAL,
                                    ApplicationStatus.REVIEW_REQUESTED])
        ).order_by(Application.id)
    )
    rows = res.all()
    if not rows:
        print("No applications waiting.")
    for app, job in rows:
        print(f"#{app.id:<5} {app.status:<17} {detect_platform(job.job_url) or '-':<11} "
              f"{job.title[:45]:<45} {job.company[:25]}")
    return 0


async def _preview(db, app: Application, job: Job, user: User, profile: UserProfile) -> int:
    from playwright.async_api import async_playwright

    data = ApplicantData.from_profile(
        profile, email=user.email,
        resume_path=await ATSBrowserApplicationExecutor._resume_path(db, user.id, app.resume_id),
        cover_letter=app.cover_letter_text or "",
    )
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        page = await (await browser.new_context(viewport={"width": 1280, "height": 900})).new_page()
        result = await ATSFormFiller().fill(page, job.job_url, data, submit=False,
                                            screenshot_name=f"app_{app.id}_preview")
        print("\n" + result.summary())
        if result.unfilled_required:
            print("Questions for you to answer in the browser:")
            for q in result.unfilled_required:
                print(f"  - {q}")
        print(f"Screenshot: {result.screenshot_path}")
        print("\nReview the form in the browser window. If you submit it yourself, run\n"
              f"  python -m app.workers.apply_approved --app-id {app.id} --mark-submitted\n"
              "Press Enter here to close the browser.")
        await asyncio.get_running_loop().run_in_executor(None, sys.stdin.readline)
        await browser.close()
    return 0


async def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--app-id", type=int)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="Fill in a visible browser; you submit.")
    mode.add_argument("--submit", action="store_true", help="Fill and submit (approved apps only).")
    mode.add_argument("--mark-submitted", action="store_true", help="Record that you submitted it yourself.")
    ap.add_argument("--headed", action="store_true", help="Show the browser during --submit.")
    args = ap.parse_args(argv)

    await init_db()
    async with AsyncSessionLocal() as db:
        if args.list or not args.app_id:
            return await _list(db)

        app = await db.get(Application, args.app_id)
        if not app:
            print(f"Application #{args.app_id} not found.")
            return 1
        job = await db.get(Job, app.job_id)
        user = await db.get(User, app.user_id)
        profile = (await db.execute(select(UserProfile).where(UserProfile.user_id == user.id))).scalars().first()
        if not profile:
            print("Complete your profile first.")
            return 1

        if args.mark_submitted:
            from datetime import datetime, timezone
            app.status = ApplicationStatus.APPLIED
            app.applied_at = app.submitted_at = datetime.now(timezone.utc)
            app.submission_method = "MANUAL_ASSISTED"
            await db.commit()
            print(f"Application #{app.id} marked as applied.")
            return 0

        if not detect_platform(job.job_url):
            print(f"{job.job_url} is not a Greenhouse, Lever or Ashby form; apply there manually.")
            return 1

        if args.preview or not args.submit:
            return await _preview(db, app, job, user, profile)

        if not app.is_user_approved or app.status != ApplicationStatus.APPROVED:
            print(f"Application #{app.id} is {app.status}; approve it in the dashboard first.")
            return 1
        if settings.DRY_RUN or not settings.AUTO_SUBMIT_ENABLED:
            print("Refusing to submit: set AUTO_SUBMIT_ENABLED=true and DRY_RUN=false in .env first.")
            return 1
        if args.headed:
            settings.BROWSER_HEADLESS = False
        out = await ApplicationExecutor.submit(db=db, user=user, job=job, application=app, dry_run=False)
        print(f"{out.get('status')}: {out.get('message')}")
        if out.get("screenshot"):
            print(f"Screenshot: {out['screenshot']}")
        return 0 if out.get("status") == ApplicationStatus.SUBMITTED else 2


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        logger.info("Interrupted.")
        sys.exit(130)
