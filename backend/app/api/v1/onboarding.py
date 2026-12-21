"""Step-by-step getting-started guide for each signed-in user.

Progress is worked out from the user's own data every time, so it never
drifts: a step is done once the thing it asks for exists.
"""
from fastapi import APIRouter, Depends
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, get_current_user
from app.models.user import User, UserProfile
from app.models.resume import Resume
from app.models.job import JobMatch
from app.models.application import Application, ApplicationStatus
from app.models.audit import AuditLog
from app.schemas.onboarding import OnboardingStatusResponse, OnboardingStep

router = APIRouter(prefix="/onboarding", tags=["Onboarding"])

# Statuses that mean the user said "yes, send this one" (or it was sent).
APPROVED_OR_SENT = {
    ApplicationStatus.APPROVED, ApplicationStatus.READY_TO_SUBMIT,
    ApplicationStatus.SUBMISSION_STARTED, ApplicationStatus.SUBMITTING,
    ApplicationStatus.SUBMITTED, ApplicationStatus.VERIFIED,
    ApplicationStatus.APPLIED, ApplicationStatus.EMAIL_SENT,
    ApplicationStatus.INTERVIEW, ApplicationStatus.OFFER,
}


async def _count(db: AsyncSession, stmt) -> int:
    return (await db.execute(stmt)).scalar() or 0


@router.get("/status", response_model=OnboardingStatusResponse)
async def get_onboarding_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    uid = current_user.id
    profile = (
        await db.execute(select(UserProfile).where(UserProfile.user_id == uid))
    ).scalar_one_or_none()

    has_resume = await _count(
        db, select(func.count(Resume.id)).where(Resume.user_id == uid)
    ) > 0
    has_basics = bool(
        profile and (profile.full_name or "").strip() and (profile.current_title or "").strip()
    )
    has_targets = bool(profile and [r for r in (profile.target_roles or []) if str(r).strip()])
    has_matches = await _count(
        db, select(func.count(JobMatch.id)).where(JobMatch.user_id == uid)
    ) > 0
    ran_matching = has_matches or await _count(
        db,
        select(func.count(AuditLog.id)).where(
            AuditLog.user_id == uid, AuditLog.event_type == "MANUAL_RUN_TRIGGERED"
        ),
    ) > 0
    has_application = await _count(
        db, select(func.count(Application.id)).where(Application.user_id == uid)
    ) > 0
    has_approved = await _count(
        db,
        select(func.count(Application.id)).where(
            Application.user_id == uid,
            (Application.is_user_approved.is_(True))
            | (Application.status.in_(APPROVED_OR_SENT)),
        ),
    ) > 0

    steps = [
        OnboardingStep(
            id="resume", tab="profile", done=has_resume,
            title="Upload your resume",
            hint="Apna CV (PDF ya DOCX) upload karein. AI is se aapki skills nikalta hai.",
            action="Go to Profile & Resume",
        ),
        OnboardingStep(
            id="profile", tab="profile", done=has_basics,
            title="Fill in your name and current job title",
            hint="Profile mein apna naam aur abhi ka job title likhein, phir Save dabayein.",
            action="Go to Profile & Resume",
        ),
        OnboardingStep(
            id="preferences", tab="profile", done=has_targets,
            title="Choose the jobs you want",
            hint="Target roles (jaise 'Data Analyst'), location aur remote/onsite chunein.",
            action="Go to Profile & Resume",
        ),
        OnboardingStep(
            id="find_jobs", tab="automation", done=ran_matching,
            title="Find matching jobs",
            hint="Automation page par 'Trigger Instant Scan' (ya upar 'Scan Jobs Now') dabayein. AI naye jobs ko aapke profile se match karega.",
            action="Go to Automation",
        ),
        OnboardingStep(
            id="prepare", tab="jobs", done=has_application,
            title="Pick a job and prepare an application",
            hint="Jobs Discovery mein achi match wali job chunein aur 'Prepare Application' dabayein.",
            action="Go to Jobs Discovery",
        ),
        OnboardingStep(
            id="apply", tab="applications", done=has_approved,
            title="Review and approve your application",
            hint="Applications mein cover letter check karein, theek ho to 'Approve Changes' dabayein. Apply karne ke baad 'Mark as Submitted' karein.",
            action="Go to Applications",
        ),
    ]

    completed = sum(1 for s in steps if s.done)
    next_step = next((s.id for s in steps if not s.done), None)
    return OnboardingStatusResponse(
        steps=steps,
        completed=completed,
        total=len(steps),
        next_step=next_step,
        is_complete=next_step is None,
    )
