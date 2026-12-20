"""Account-level operations that touch every table holding a user's data."""
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application import (
    Application,
    ApplicationAnswer,
    ApplicationEvent,
    ApplicationPackage,
    ApplicationReview,
    ExecutionAttempt,
)
from app.models.audit import AuditLog
from app.models.automation import AutomationSettings
from app.models.job import JobMatch, SchedulerRun
from app.models.notification import Notification, OutboundEmail
from app.models.resume import Resume, ResumeVersion, Skill
from app.models.user import User, UserProfile


async def delete_user_data(db: AsyncSession, user_id: int) -> None:
    """Hard-delete a user and everything that belongs to them.

    Deletes are explicit (not ORM/FK cascades) so the result is the same on
    SQLite, where foreign keys are not enforced by default, and on Postgres.
    Shared rows (jobs, sources) are kept; run history only loses the link.
    """
    app_ids = select(Application.id).where(Application.user_id == user_id).scalar_subquery()
    resume_ids = select(Resume.id).where(Resume.user_id == user_id).scalar_subquery()

    for model in (ApplicationPackage, ApplicationEvent, ExecutionAttempt, ApplicationAnswer):
        await db.execute(delete(model).where(model.application_id.in_(app_ids)))
    await db.execute(delete(ApplicationReview).where(ApplicationReview.user_id == user_id))
    await db.execute(
        delete(OutboundEmail).where(
            (OutboundEmail.user_id == user_id) | (OutboundEmail.application_id.in_(app_ids))
        )
    )
    await db.execute(delete(Application).where(Application.user_id == user_id))
    await db.execute(delete(JobMatch).where(JobMatch.user_id == user_id))
    await db.execute(delete(ResumeVersion).where(ResumeVersion.resume_id.in_(resume_ids)))
    for model in (Resume, Skill, Notification, AutomationSettings, UserProfile, AuditLog):
        await db.execute(delete(model).where(model.user_id == user_id))
    await db.execute(
        update(SchedulerRun).where(SchedulerRun.created_by == user_id).values(created_by=None)
    )
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()
