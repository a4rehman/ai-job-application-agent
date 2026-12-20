from typing import List, Optional
from datetime import datetime, timezone, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.job import Job, JobMatch, JobStatus
from app.models.user import User, UserProfile
from app.models.resume import Skill, Resume
from app.models.notification import NotificationLevel
from app.services.matching_engine import matching_engine
from app.services.notification_service import notification_service
from app.core.config import settings
from app.core.logging_config import logger


class MatchDecision:
    """Per-user match categories, stored on JobMatch.decision."""
    HIGH_MATCH = "HIGH_MATCH"
    HUMAN_REVIEW = "HUMAN_REVIEW"
    LOW_MATCH = "LOW_MATCH"
    FAILED = "FAILED"


def categorize(decision: str, score: float) -> str:
    """Same thresholds the single-user version applied to Job.status."""
    if decision == MatchDecision.HIGH_MATCH or score >= settings.HIGH_MATCH_THRESHOLD * 100:
        return MatchDecision.HIGH_MATCH
    if decision == MatchDecision.HUMAN_REVIEW or score >= settings.REVIEW_THRESHOLD * 100:
        return MatchDecision.HUMAN_REVIEW
    return MatchDecision.LOW_MATCH


# Jobs are only scored for a user while they are reasonably fresh.
ANALYSIS_WINDOW_DAYS = 30


class JobAnalyzerWorker:
    @staticmethod
    async def active_user_ids(db: AsyncSession) -> List[int]:
        """Active users with a profile that has a name (i.e. finished sign-up)."""
        res = await db.execute(
            select(User.id)
            .join(UserProfile, UserProfile.user_id == User.id)
            .where(User.is_active == True, UserProfile.full_name != "")  # noqa: E712
            .order_by(User.id)
        )
        return [r[0] for r in res.all()]

    @classmethod
    async def analyze_pending_jobs(
        cls, db: AsyncSession, limit: int = 20, user_id: Optional[int] = None
    ) -> int:
        """Score unanalyzed jobs for one user, or for every active user.

        Each user gets their own JobMatch row per job. Shared Job rows are never
        given a user's score or match status, so one user's results can't leak
        into what another user sees.
        """
        user_ids = [user_id] if user_id else await cls.active_user_ids(db)
        total = 0
        for uid in user_ids:
            try:
                total += await cls.analyze_for_user(db, uid, limit=limit)
            except Exception as e:  # one user's failure must not stop the rest
                logger.error(f"Analysis for user #{uid} failed: {e}", exc_info=True)
                await db.rollback()
        return total

    @staticmethod
    async def analyze_for_user(db: AsyncSession, user_id: int, limit: int = 20) -> int:
        user = await db.get(User, user_id)
        if not user or not user.is_active:
            return 0

        prof_res = await db.execute(select(UserProfile).where(UserProfile.user_id == user_id))
        profile = prof_res.scalar_one_or_none()
        if not profile:
            return 0

        skills_res = await db.execute(select(Skill).where(Skill.user_id == user_id))
        user_skills = [s.name for s in skills_res.scalars().all()]

        res_query = await db.execute(
            select(Resume).where(Resume.user_id == user_id, Resume.is_primary == True)  # noqa: E712
        )
        primary_resume = res_query.scalars().first()
        resume_summary = primary_resume.parsed_summary if primary_resume else profile.bio

        already = select(JobMatch.job_id).where(JobMatch.user_id == user_id)
        since = datetime.now(timezone.utc) - timedelta(days=ANALYSIS_WINDOW_DAYS)
        jobs_res = await db.execute(
            select(Job)
            .where(
                Job.id.notin_(already),
                Job.status != JobStatus.REJECTED,
                Job.discovered_at >= since,
            )
            .order_by(Job.discovered_at.desc())
            .limit(limit)
        )
        new_jobs = jobs_res.scalars().all()
        analyzed_count = 0

        for job in new_jobs:
            try:
                match_result = await matching_engine.match_job(
                    job=job,
                    profile=profile,
                    user_skills=user_skills,
                    resume_summary=resume_summary,
                )
                score = match_result["overall_score"]
                category = categorize(match_result.get("decision", MatchDecision.HUMAN_REVIEW), score)
                match_values = dict(
                    overall_score=score,
                    skills_score=match_result.get("skills_score", 0.0),
                    role_score=match_result.get("role_score", 0.0),
                    experience_score=match_result.get("experience_score", 0.0),
                    seniority_score=match_result.get("seniority_score", 0.0),
                    semantic_score=match_result.get("semantic_score", 0.0),
                    location_score=match_result.get("location_score", 0.0),
                    salary_score=match_result.get("salary_score", 0.0),
                    # Never assume confidence we did not measure.
                    confidence=match_result.get("confidence", 0.0),
                    matching_skills=match_result.get("matching_skills", []),
                    missing_skills=match_result.get("missing_skills", []),
                    concerns=match_result.get("concerns", []),
                    application_method=match_result.get("application_method", "unknown"),
                    decision=category,
                    requires_human_review=match_result.get("requires_human_review", True),
                    reasoning=match_result.get("reasoning", ""),
                    match_reasons=match_result.get("match_reasons", []),
                    recommendation=match_result.get("recommendation", "RECOMMENDED"),
                    analyzed_at=datetime.now(timezone.utc),
                )
            except Exception as e:
                logger.error(f"Failed to analyze job {job.id} ({job.title}) for user #{user_id}: {e}")
                # Record the failure for this user only, so the job isn't retried
                # every cycle and other users are unaffected.
                score = 0.0
                category = MatchDecision.FAILED
                match_values = dict(
                    overall_score=0.0, decision=MatchDecision.FAILED,
                    reasoning=f"Analysis failed: {e}"[:1000],
                    analyzed_at=datetime.now(timezone.utc),
                )
                match_result = {}

            existing_match = await db.execute(
                select(JobMatch).where(JobMatch.job_id == job.id, JobMatch.user_id == user_id)
            )
            job_match = existing_match.scalar_one_or_none()
            if job_match is None:
                db.add(JobMatch(job_id=job.id, user_id=user_id, **match_values))
            else:
                for key, val in match_values.items():
                    setattr(job_match, key, val)

            if category == MatchDecision.HIGH_MATCH:
                top_skills = ", ".join(match_result.get("matching_skills", [])[:4])
                await notification_service.create_notification(
                    db=db,
                    user_id=user_id,
                    title=f"🔥 High Match ({score}%): {job.title}",
                    message=f"New High Match Job Found!\nCompany: {job.company}\nRole: {job.title}\nMatch: {score}%\nKey Skills: {top_skills}",
                    level=NotificationLevel.HIGH_MATCH,
                    link=f"/jobs?id={job.id}",
                )
            if category != MatchDecision.FAILED:
                analyzed_count += 1

        await db.commit()
        logger.info(f"Analyzed {analyzed_count} jobs for user #{user_id}.")
        return analyzed_count


job_analyzer_worker = JobAnalyzerWorker()
