import hmac

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.api.deps import get_db, get_current_user
from app.core.config import settings
from app.core.rate_limit import login_limiter
from app.core.security import verify_password, get_password_hash, create_access_token
from app.models.user import User, UserProfile
from app.models.automation import AutomationSettings
from app.schemas.auth import Token, UserRegister, UserLogin, UserResponse, AccountDelete
from app.services.audit_service import audit_service

router = APIRouter(prefix="/auth", tags=["Authentication"])


def _client_ip(request: Request) -> str:
    # Behind Railway/other proxies the first X-Forwarded-For entry is the client.
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _invite_ok(code: str) -> bool:
    code = (code or "").strip()
    if not code:
        return False
    # Bytes, because compare_digest raises TypeError on non-ASCII strings.
    return any(
        hmac.compare_digest(code.encode("utf-8"), valid.encode("utf-8"))
        for valid in settings.invite_codes
    )


@router.post("/register", response_model=Token)
async def register_user(user_in: UserRegister, db: AsyncSession = Depends(get_db)):
    if not settings.ALLOW_PUBLIC_SIGNUP and not _invite_ok(user_in.invite_code or ""):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sign-up is invite-only. Enter a valid invite code.",
        )
    if len(user_in.password or "") < settings.PASSWORD_MIN_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Password must be at least {settings.PASSWORD_MIN_LENGTH} characters.",
        )

    email = user_in.email.lower().strip()
    existing = await db.execute(select(User).where(User.email == email))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email already exists"
        )

    user = User(
        email=email,
        hashed_password=get_password_hash(user_in.password),
        is_active=True,
        is_admin=email in settings.admin_emails,
    )
    db.add(user)
    await db.flush()

    profile = UserProfile(
        user_id=user.id,
        full_name=user_in.full_name or email.split("@")[0],
    )
    db.add(profile)
    db.add(AutomationSettings(user_id=user.id))

    await db.commit()
    await db.refresh(user)
    await db.refresh(profile)

    await audit_service.log_event(
        db=db,
        event_type="USER_REGISTERED",
        user_id=user.id,
        entity_type="USER",
        entity_id=user.id,
        details={"email": user.email}
    )

    access_token = create_access_token(subject=user.id)
    return Token(
        access_token=access_token,
        token_type="bearer",
        user_id=user.id,
        email=user.email,
        full_name=profile.full_name
    )


@router.post("/login", response_model=Token)
async def login_user(user_in: UserLogin, request: Request, db: AsyncSession = Depends(get_db)):
    email = user_in.email.lower().strip()
    key = f"{email}|{_client_ip(request)}"
    window = settings.LOGIN_LOCKOUT_SECONDS
    if login_limiter.is_blocked(key, settings.LOGIN_MAX_FAILED_ATTEMPTS, window):
        wait = login_limiter.seconds_until_free(key, window)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed sign-in attempts. Try again in {max(1, wait // 60)} minute(s).",
            headers={"Retry-After": str(wait)},
        )

    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()

    if not user or not verify_password(user_in.password, user.hashed_password):
        login_limiter.hit(key, window)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(status_code=400, detail="Account is disabled")

    login_limiter.reset(key)

    prof_res = await db.execute(select(UserProfile).where(UserProfile.user_id == user.id))
    profile = prof_res.scalar_one_or_none()
    full_name = profile.full_name if profile else ""

    await audit_service.log_event(
        db=db,
        event_type="USER_LOGGED_IN",
        user_id=user.id,
        entity_type="USER",
        entity_id=user.id
    )

    access_token = create_access_token(subject=user.id)
    return Token(
        access_token=access_token,
        token_type="bearer",
        user_id=user.id,
        email=user.email,
        full_name=full_name
    )


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(current_user: User = Depends(get_current_user)):
    return current_user


@router.get("/signup-config")
async def signup_config():
    """Tells the sign-up page whether an invite code is needed."""
    return {"invite_required": not settings.ALLOW_PUBLIC_SIGNUP}


@router.delete("/me")
async def delete_account(
    body: AccountDelete,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Permanently delete the signed-in user's account and all of their data.

    Resumes (stored in the database), profile, skills, matches, applications,
    notifications, settings and audit rows are removed by cascade.
    """
    if not verify_password(body.password, current_user.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Password is incorrect")

    user_id = current_user.id
    # Remove any legacy on-disk resume files first.
    import os
    from app.models.resume import Resume
    paths = (await db.execute(select(Resume.file_path).where(Resume.user_id == user_id))).scalars().all()
    for path in paths:
        if path and not path.startswith("db://") and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass
    from app.services.account_service import delete_user_data
    await delete_user_data(db, user_id)
    return {"deleted": True}
