import asyncio
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, func, or_
from app.core.database import AsyncSessionLocal
from app.core.config import settings
from app.core.logging_config import logger
from app.models.job import Job, JobMatch, JobStatus, SchedulerRun, RunStatus
from app.models.user import User, UserProfile
from app.models.application import Application, ApplicationStatus
from app.models.automation import AutomationSettings
from app.models.notification import NotificationLevel
from app.services.notification_service import notification_service, NotificationEvent
from app.services.audit_service import audit_service
from app.job_sources import get_all_active_sources
from app.workers.job_monitor_worker import job_monitor_worker
from app.workers.job_analyzer_worker import job_analyzer_worker, MatchDecision
from app.services.application_executor import ApplicationExecutor
from app.services.application_service import ApplicationService


class AutomationPipeline:
    """
    Orchestrates the full automation cycle with run locking, explainable matching,
    and multi-mode execution (SAFE_MODE, ASSISTED_MODE, AUTHORIZED_AUTO_MODE).
    """

    def __init__(self):
        self.run_id = ""
        self.metrics = {
            "jobs_discovered": 0,
            "jobs_new": 0,
            "jobs_duplicate": 0,
            "jobs_analyzed": 0,
            "high_matches": 0,
            "human_reviews": 0,
            "low_matches": 0,
            "applications_prepared": 0,
            "applications_submitted": 0,
            "email_applications": 0,
            "failures": 0,
            "notifications_sent": 0,
        }

    @staticmethod
    def _run_age(run: SchedulerRun, now: datetime) -> float:
        """Seconds since the run started. SQLite returns naive UTC datetimes."""
        started = run.started_at
        if started is None:
            return 0.0
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return (now - started).total_seconds()

    async def acquire_lock(
        self, db: AsyncSession, user_id: Optional[int] = None, before_id: Optional[int] = None
    ) -> bool:
        """True when no conflicting cycle is running.

        A run for everyone conflicts with another run for everyone. One user's
        run conflicts with a run for everyone and with that user's own. (A run
        for everyone skips users who are mid-run; see ``run_cycle``.)
        ``before_id`` limits the check to runs that claimed the lock earlier.
        """
        lock_timeout = settings.SCHEDULER_LOCK_TIMEOUT_SECONDS
        now = datetime.now(timezone.utc)

        query = select(SchedulerRun).where(SchedulerRun.status == RunStatus.RUNNING)
        if user_id is None:
            query = query.where(SchedulerRun.created_by.is_(None))
        else:
            query = query.where(
                or_(SchedulerRun.created_by.is_(None), SchedulerRun.created_by == user_id)
            )
        if before_id is not None:
            query = query.where(SchedulerRun.id < before_id)
        running_runs = (await db.execute(query)).scalars().all()

        blocked = False
        for run in running_runs:
            age = self._run_age(run, now)
            if age < lock_timeout:
                logger.info(f"Another automation cycle is active (run={run.run_id}, age={age:.0f}s). Exiting.")
                blocked = True
            else:
                logger.warning(f"Stale lock {run.run_id} detected ({age:.0f}s old). Marking failed.")
                run.status = RunStatus.FAILED
                run.error_message = "Stale lock recovered (timeout exceeded)"
                run.finished_at = now

        if blocked:
            return False

        await db.flush()
        return True

    async def _claim_run(
        self, db: AsyncSession, user_id: Optional[int], started_at: datetime
    ) -> bool:
        """Take the run lock: a committed RUNNING row that other workers can see.

        Two workers can both find the lock free and insert. The row with the
        lower id wins and the other one steps back.
        """
        if not await self.acquire_lock(db, user_id):
            return False
        run = SchedulerRun(
            run_id=self.run_id, status=RunStatus.RUNNING,
            started_at=started_at, created_by=user_id,
        )
        db.add(run)
        await db.commit()
        if await self.acquire_lock(db, user_id, before_id=run.id):
            return True
        await self._finish_without_work(db, RunStatus.SKIPPED, "duplicate_run")
        return False

    async def _finish_without_work(self, db: AsyncSession, status: str, reason: str):
        """Close this cycle's row when it ends before doing any work."""
        await db.execute(
            update(SchedulerRun)
            .where(SchedulerRun.run_id == self.run_id)
            .values(status=status, error_message=reason, finished_at=datetime.now(timezone.utc))
        )
        await db.commit()

    async def _user_run_active(self, db: AsyncSession, user_id: int) -> bool:
        """True when this user's own run is in progress in another worker."""
        res = await db.execute(
            select(SchedulerRun).where(
                SchedulerRun.status == RunStatus.RUNNING,
                SchedulerRun.created_by == user_id,
                SchedulerRun.run_id != self.run_id,
            )
        )
        now = datetime.now(timezone.utc)
        return any(
            self._run_age(r, now) < settings.SCHEDULER_LOCK_TIMEOUT_SECONDS
            for r in res.scalars().all()
        )

    async def run_cycle(
        self,
        db: AsyncSession,
        user_id: Optional[int] = None,
        dry_run: Optional[bool] = None,
        mode: Optional[str] = None,
        discover: bool = True,
    ) -> Dict[str, Any]:
        """Execute one automation cycle.

        Each cycle runs on its own instance: the shared ``automation_pipeline``
        serves many requests, and counters kept on it added up across runs and
        mixed one user's numbers into another's.
        """
        return await type(self)()._run_cycle(db, user_id, dry_run, mode, discover)

    async def _run_cycle(
        self,
        db: AsyncSession,
        user_id: Optional[int],
        dry_run: Optional[bool],
        mode: Optional[str],
        discover: bool,
    ) -> Dict[str, Any]:
        """The cycle itself.

        Discovery is shared: new jobs are fetched once per cycle. Matching,
        preparation and submission then run separately for each active user
        (or only ``user_id`` when given), each within that user's own limits.
        One user's failure is logged and the cycle moves on to the next user.
        """
        is_dry = settings.DRY_RUN if dry_run is None else dry_run
        auto_mode = mode or settings.AUTOMATION_MODE or "SAFE_MODE"

        self.run_id = f"RUN-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        started_at = datetime.now(timezone.utc)

        logger.info("=" * 60)
        logger.info(f"AUTOMATION CYCLE START — Run ID: {self.run_id}")
        logger.info(f"Mode: {auto_mode} | Dry Run: {is_dry} | User: {user_id or 'all'}")

        try:
            # Phase 1: Acquire lock
            lock_acquired = await self._claim_run(db, user_id, started_at)
            if not lock_acquired:
                logger.info("Another automation cycle is already running. Skipping duplicate run.")
                return {"status": RunStatus.SKIPPED, "reason": "duplicate_run"}

            # Phase 2: Decide whose applications this cycle works on
            if user_id:
                user = await db.get(User, user_id)
                if not user or not user.is_active:
                    logger.warning("No active user found.")
                    await self._finish_without_work(db, RunStatus.INCOMPLETE, "no_user")
                    return {"status": RunStatus.INCOMPLETE, "reason": "no_user"}
                prof_res = await db.execute(select(UserProfile).where(UserProfile.user_id == user_id))
                profile = prof_res.scalar_one_or_none()
                if not profile or not profile.full_name:
                    logger.warning("User profile incomplete.")
                    await self._finish_without_work(db, RunStatus.INCOMPLETE, "profile_incomplete")
                    return {"status": RunStatus.INCOMPLETE, "reason": "profile_incomplete"}
                user_ids = [user_id]
            else:
                user_ids = await job_analyzer_worker.active_user_ids(db)
                if not user_ids:
                    logger.warning("No active user found.")
                    await self._finish_without_work(db, RunStatus.INCOMPLETE, "no_user")
                    return {"status": RunStatus.INCOMPLETE, "reason": "no_user"}

            # Phase 3: Shared job discovery & deduplication (once per cycle)
            if discover:
                monitor_result = await job_monitor_worker.poll_all_sources(db=db)
                # The monitor reports total_discovered (not total_fetched); reading
                # the wrong key silently recorded 0 discovered jobs.
                self.metrics["jobs_discovered"] = monitor_result.get(
                    "total_discovered", monitor_result.get("total_fetched", 0)
                )
                self.metrics["jobs_new"] = monitor_result.get("new_jobs_added", 0)
                self.metrics["jobs_duplicate"] = monitor_result.get("duplicates_skipped", 0)

            # Phases 4-6, once per user
            self.metrics["users_processed"] = 0
            self.metrics["users_failed"] = 0
            for uid in user_ids:
                try:
                    if user_id is None and await self._user_run_active(db, uid):
                        logger.info(f"User #{uid} has their own run in progress; skipping.")
                        continue
                    user_metrics = await self._run_for_user(db, uid, is_dry, auto_mode)
                    for key, val in user_metrics.items():
                        self.metrics[key] = self.metrics.get(key, 0) + val
                    self.metrics["users_processed"] += 1
                    if user_id is None and (user_metrics.get("high_matches_new") or user_metrics.get("applications_prepared")):
                        await notification_service.notify_cycle_completed(
                            db=db, user_id=uid, run_id=self.run_id, summary=user_metrics,
                        )
                except Exception as user_err:
                    logger.error(f"Cycle for user #{uid} failed: {user_err}", exc_info=True)
                    self.metrics["failures"] += 1
                    self.metrics["users_failed"] += 1
                    await db.rollback()

            await db.commit()

            # Phase 7: Record scheduler run & send summary alert
            finished_at = datetime.now(timezone.utc)
            run_status = await self._record_scheduler_run(
                db=db,
                user_id=user_id,
                started_at=started_at,
                finished_at=finished_at,
            )

            if user_id is not None:
                # Count only notifications that were genuinely delivered, never
                # an assumed number.
                delivery: Dict[str, bool] = {}
                await notification_service.notify_cycle_completed(
                    db=db, user_id=user_id, run_id=self.run_id, summary=self.metrics,
                    delivery_sink=delivery,
                )
                if delivery.get("email") or delivery.get("telegram"):
                    self.metrics["notifications_sent"] += 1

            logger.info(f"AUTOMATION CYCLE COMPLETED — Run ID: {self.run_id}")
            logger.info("=" * 60)

            return {
                "run_id": self.run_id,
                "status": run_status,
                "metrics": self.metrics,
            }

        except Exception as e:
            logger.error(
                f"Automation cycle failed with unhandled exception: {e}",
                exc_info=True,
            )
            await db.rollback()
            self.metrics["failures"] += 1
            finished_at = datetime.now(timezone.utc)
            await self._record_scheduler_run(
                db=db,
                user_id=user_id,
                started_at=started_at,
                finished_at=finished_at,
                error=str(e),
            )
            await db.commit()
            return {
                "run_id": self.run_id,
                "status": RunStatus.FAILED,
                "error": str(e),
                "metrics": self.metrics,
            }

    async def _run_for_user(
        self, db: AsyncSession, user_id: int, is_dry: bool, auto_mode: str
    ) -> Dict[str, int]:
        """Match, prepare and (if allowed) submit for one user."""
        m = {
            "jobs_analyzed": 0, "high_matches": 0, "high_matches_new": 0,
            "human_reviews": 0, "low_matches": 0, "applications_prepared": 0,
            "applications_submitted": 0, "email_applications": 0, "failures": 0,
        }
        user = await db.get(User, user_id)
        if not user or not user.is_active:
            return m

        # Per-user settings: a paused user is skipped entirely.
        auto_res = await db.execute(select(AutomationSettings).where(AutomationSettings.user_id == user_id))
        auto_settings = auto_res.scalar_one_or_none()
        if auto_settings is not None and auto_settings.is_scheduler_enabled is False:
            logger.info(f"User #{user_id} has automation paused; skipping.")
            return m
        # A user's own settings can only make things stricter than the
        # operator's global limits, never looser.
        max_per_run = settings.MAX_APPLICATIONS_PER_RUN
        max_per_day = settings.MAX_APPLICATIONS_PER_DAY
        if auto_settings is not None:
            if auto_settings.max_applications_per_run:
                max_per_run = min(max_per_run, int(auto_settings.max_applications_per_run))
            if auto_settings.max_daily_applications:
                max_per_day = min(max_per_day, int(auto_settings.max_daily_applications))
            if auto_settings.automation_mode in ("SAFE_MODE", "ASSISTED_MODE") or auto_settings.require_human_approval:
                auto_mode = "SAFE_MODE" if auto_settings.automation_mode == "SAFE_MODE" else "ASSISTED_MODE"

        # Phase 4: score new jobs against this user's profile
        before = await db.scalar(
            select(func.count(JobMatch.id)).where(
                JobMatch.user_id == user_id, JobMatch.decision == MatchDecision.HIGH_MATCH
            )
        ) or 0
        m["jobs_analyzed"] = await job_analyzer_worker.analyze_for_user(db, user_id)

        # Phase 5: this user's match buckets
        async def count(decision: str) -> int:
            return await db.scalar(
                select(func.count(JobMatch.id)).where(
                    JobMatch.user_id == user_id, JobMatch.decision == decision
                )
            ) or 0
        m["high_matches"] = await count(MatchDecision.HIGH_MATCH)
        m["high_matches_new"] = max(0, m["high_matches"] - before)
        m["human_reviews"] = await count(MatchDecision.HUMAN_REVIEW)
        m["low_matches"] = await count(MatchDecision.LOW_MATCH)

        # Phase 6: prepare applications for this user's high matches that
        # don't have an application yet, best score first.
        has_app = select(Application.job_id).where(Application.user_id == user_id)
        hm_res = await db.execute(
            select(JobMatch.job_id, JobMatch.overall_score)
            .where(
                JobMatch.user_id == user_id,
                JobMatch.decision == MatchDecision.HIGH_MATCH,
                JobMatch.job_id.notin_(has_app),
            )
            .order_by(JobMatch.overall_score.desc())
        )
        candidates = [(r[0], r[1]) for r in hm_res.all()]

        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        for job_id, score in candidates:
            if m["applications_prepared"] >= max_per_run:
                logger.info(f"User #{user_id}: reached max applications per run ({max_per_run}).")
                break
            daily_count = await db.scalar(
                select(func.count(Application.id)).where(
                    Application.user_id == user_id,
                    Application.created_at >= today_start,
                )
            )
            if (daily_count or 0) >= max_per_day:
                logger.info(f"User #{user_id}: reached daily application limit ({max_per_day}).")
                break

            try:
                job = await db.get(Job, job_id)
                if job is None or job.status == JobStatus.REJECTED:
                    continue

                app = await ApplicationExecutor.prepare(db=db, user=user, job_id=job_id)
                if app.status in ApplicationService.LOCKED_STATES:
                    logger.info(f"Job #{job_id} already has application #{app.id} ({app.status}); skipping.")
                    continue
                m["applications_prepared"] += 1

                if auto_mode in ("SAFE_MODE", "ASSISTED_MODE") or is_dry:
                    app.status = ApplicationStatus.REVIEW_REQUESTED
                    await notification_service.notify_human_review_required(
                        db=db, user_id=user_id, company=job.company,
                        role=job.title, app_id=app.id, score=score,
                    )
                elif auto_mode == "AUTHORIZED_AUTO_MODE":
                    sub_res = await ApplicationExecutor.submit(
                        db=db, user=user, job=job, application=app, dry_run=False
                    )
                    if sub_res.get("status") in (ApplicationStatus.SUBMITTED, ApplicationStatus.EMAIL_SENT):
                        m["applications_submitted"] += 1
                        if sub_res.get("status") == ApplicationStatus.EMAIL_SENT:
                            m["email_applications"] += 1
                    elif sub_res.get("status") == ApplicationStatus.FAILED:
                        m["failures"] += 1
                await db.commit()
            except Exception as prep_err:
                logger.error(
                    f"Error preparing application for Job #{job_id} (user #{user_id}): {prep_err}",
                    exc_info=True,
                )
                m["failures"] += 1
                await db.rollback()
                # Re-load the user so later iterations do not touch an
                # expired instance.
                user = await db.get(User, user_id)

        # Phase 6b: dispatch applications this user already approved. Only with
        # the master switch on and not in dry run; submit() re-checks both.
        if not is_dry and settings.AUTO_SUBMIT_ENABLED:
            d_sub, d_email, d_fail = await self._dispatch_approved(db, user_id)
            m["applications_submitted"] += d_sub
            m["email_applications"] += d_email
            m["failures"] += d_fail

        await db.commit()
        return m

    async def _dispatch_approved(self, db: AsyncSession, user_id: int):
        """Submit human-approved applications, one at a time, failure-isolated."""
        res = await db.execute(
            select(Application.id).where(
                Application.user_id == user_id,
                Application.status == ApplicationStatus.APPROVED,
                Application.is_user_approved == True,  # noqa: E712
            ).order_by(Application.approved_at).limit(settings.MAX_APPLICATIONS_PER_RUN)
        )
        app_ids = [r[0] for r in res.all()]
        submitted = emailed = failed = 0
        for app_id in app_ids:
            try:
                app = await db.get(Application, app_id)
                user = await db.get(User, user_id)
                job = await db.get(Job, app.job_id) if app else None
                if not app or not job or not user:
                    continue
                out = await ApplicationExecutor.submit(db=db, user=user, job=job, application=app, dry_run=False)
                status = out.get("status")
                logger.info(f"Dispatch app #{app_id}: {status} - {out.get('message', '')}")
                if status in (ApplicationStatus.SUBMITTED, ApplicationStatus.EMAIL_SENT):
                    submitted += 1
                    emailed += status == ApplicationStatus.EMAIL_SENT
                elif status in (ApplicationStatus.FAILED,) or not out.get("success", True):
                    failed += 1
            except Exception as e:
                logger.error(f"Dispatch of application #{app_id} failed: {e}", exc_info=True)
                failed += 1
                await db.rollback()
        return submitted, emailed, failed

    async def _record_scheduler_run(
        self,
        db: AsyncSession,
        user_id: Optional[int],
        started_at: datetime,
        finished_at: datetime,
        error: str = "",
        **metric_overrides: int,
    ) -> str:
        """Insert or update the SchedulerRun row for this run_id (idempotent)."""
        metrics = {**self.metrics, **metric_overrides}

        # Derive a truthful terminal state (Phase 5). A cycle where some work
        # succeeded and some failed is PARTIAL_SUCCESS, never a plain "success".
        status = RunStatus.from_outcome(
            prepared=metrics["applications_prepared"],
            submitted=metrics["applications_submitted"],
            failures=metrics["failures"],
        )
        if error:
            status = RunStatus.PARTIAL_SUCCESS if metrics["failures"] > 1 else RunStatus.FAILED

        values = dict(
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            jobs_discovered=metrics["jobs_discovered"],
            jobs_new=metrics["jobs_new"],
            jobs_duplicate=metrics["jobs_duplicate"],
            jobs_analyzed=metrics["jobs_analyzed"],
            high_matches=metrics["high_matches"],
            human_reviews=metrics["human_reviews"],
            low_matches=metrics["low_matches"],
            applications_prepared=metrics["applications_prepared"],
            applications_submitted=metrics["applications_submitted"],
            email_applications=metrics["email_applications"],
            failures=metrics["failures"],
            notifications_sent=metrics["notifications_sent"],
            error_message=error,
            created_by=user_id,
        )

        existing = await db.execute(
            select(SchedulerRun).where(SchedulerRun.run_id == self.run_id)
        )
        run = existing.scalar_one_or_none()
        if run is None:
            run = SchedulerRun(run_id=self.run_id, **values)
            db.add(run)
        else:
            # Same run_id => update in place; never create a duplicate row.
            for key, val in values.items():
                setattr(run, key, val)

        await db.commit()
        return status


automation_pipeline = AutomationPipeline()