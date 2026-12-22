import os
import shutil
import uuid
from typing import List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from app.api.deps import get_db, get_current_user
from app.core.config import settings
from app.core.logging_config import logger
from app.models.user import User, UserProfile
from app.models.resume import Resume, ResumeVersion, Skill
from app.models.job import Job
from app.schemas.resume import (
    ResumeResponse, ResumeVersionResponse, ResumeOptimizationRequest,
    ResumeOptimizationResponse, OptimizedBullet
)
from app.services.resume_parser import resume_parser
from app.ai.client import ai_client
from app.ai.prompts import RESUME_OPTIMIZATION_SYSTEM_PROMPT
from app.services.audit_service import audit_service
import json

router = APIRouter(prefix="/resume", tags=["Resume Management"])

@router.post("/upload", response_model=ResumeResponse)
async def upload_resume(
    file: UploadFile = File(...),
    set_primary: bool = Form(True),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Validate extension
    filename = os.path.basename(file.filename or "resume.pdf")[:200]
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ("pdf", "docx", "txt"):
        raise HTTPException(status_code=400, detail="Only PDF, DOCX and TXT files are supported")

    # Read at most the size limit (+1 byte to detect oversize files).
    data = await file.read(settings.MAX_RESUME_BYTES + 1)
    if len(data) > settings.MAX_RESUME_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Resume is larger than {settings.MAX_RESUME_BYTES // (1024 * 1024)} MB",
        )
    if not data:
        raise HTTPException(status_code=400, detail="The file is empty")
    # Check the contents match the extension, so a renamed file can't slip in.
    if ext == "pdf" and not data.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="This file is not a valid PDF")
    if ext == "docx" and not data.startswith(b"PK"):
        raise HTTPException(status_code=400, detail="This file is not a valid DOCX")

    content_types = {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "txt": "text/plain",
    }

    # Extract raw text from a short-lived temp copy; the file itself is stored
    # in the database, not on the server's disk.
    import tempfile
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}") as tmp:
            tmp.write(data)
            tmp_path = tmp.name
        raw_text = resume_parser.extract_text_from_file(file_path=tmp_path, file_type=ext)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to extract text from file: {e}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
    file_path = f"db://resume/{uuid.uuid4().hex}"

    # AI structured parsing
    parsed_data = await resume_parser.parse_resume_content(raw_text=raw_text)

    # If set_primary is true, mark existing user resumes as non-primary
    if set_primary:
        await db.execute(
            update(Resume).where(Resume.user_id == current_user.id).values(is_primary=False)
        )

    resume = Resume(
        user_id=current_user.id,
        original_filename=filename,
        file_type=ext.upper(),
        file_path=file_path,
        file_data=data,
        content_type=content_types[ext],
        raw_text=raw_text,
        parsed_json=parsed_data.model_dump(),
        parsed_summary=parsed_data.summary or raw_text[:350],
        is_primary=set_primary
    )
    db.add(resume)
    await db.flush()

    # Add skills the user does not have yet. Compared in Python, so "%" or "_"
    # in a name is not a wildcard and a skill listed twice is added once.
    known_res = await db.execute(select(Skill.name).where(Skill.user_id == current_user.id))
    known_skills = {name.strip().lower() for name in known_res.scalars().all()}
    for skill_name in parsed_data.skills:
        skill_clean = skill_name.strip()
        if not skill_clean:
            continue
        if skill_clean.lower() not in known_skills:
            known_skills.add(skill_clean.lower())
            new_skill = Skill(
                user_id=current_user.id,
                name=skill_clean,
                category="ML_AI" if any(kw in skill_clean.lower() for kw in ["ai", "llm", "ml", "gpt", "rag", "torch", "learning"]) else "TECHNICAL",
                proficiency=4,
                years_experience=2.0,
                is_primary=True
            )
            db.add(new_skill)

    # Update profile summary/bio if blank
    prof_res = await db.execute(select(UserProfile).where(UserProfile.user_id == current_user.id))
    profile = prof_res.scalar_one_or_none()
    if profile:
        if parsed_data.full_name and not profile.full_name:
            profile.full_name = parsed_data.full_name
        if parsed_data.phone and not profile.phone:
            profile.phone = parsed_data.phone
        if parsed_data.summary and not profile.bio:
            profile.bio = parsed_data.summary

    await db.commit()
    await db.refresh(resume)

    await audit_service.log_event(
        db=db,
        event_type="RESUME_UPLOADED",
        user_id=current_user.id,
        entity_type="RESUME",
        entity_id=resume.id,
        details={"filename": filename, "skills_count": len(parsed_data.skills)}
    )

    return resume

@router.get("/{resume_id}/file")
async def download_resume_file(
    resume_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Download one of your own resume files."""
    from fastapi.responses import Response
    from sqlalchemy.orm import undefer
    res = await db.execute(
        select(Resume).options(undefer(Resume.file_data))
        .where(Resume.id == resume_id, Resume.user_id == current_user.id)
    )
    resume = res.scalar_one_or_none()
    if not resume or not resume.file_data:
        raise HTTPException(status_code=404, detail="Resume file not found")
    safe_name = "".join(c for c in resume.original_filename if c.isalnum() or c in "._- ") or "resume"
    return Response(
        content=resume.file_data,
        media_type=resume.content_type or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@router.get("", response_model=List[ResumeResponse])
async def list_resumes(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Resume).where(Resume.user_id == current_user.id).order_by(Resume.is_primary.desc(), Resume.created_at.desc())
    )
    return result.scalars().all()

@router.get("/primary", response_model=ResumeResponse)
async def get_primary_resume(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Resume).where(Resume.user_id == current_user.id, Resume.is_primary == True)
        .order_by(Resume.created_at.desc()).limit(1)
    )
    resume = result.scalars().first()
    if not resume:
        # Fetch the latest one
        fallback = await db.execute(
            select(Resume).where(Resume.user_id == current_user.id).order_by(Resume.created_at.desc()).limit(1)
        )
        resume = fallback.scalars().first()

    if not resume:
        raise HTTPException(status_code=404, detail="No resume found. Please upload a resume first.")
    return resume

@router.post("/{resume_id}/set-primary")
async def set_primary_resume(
    resume_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Resume).where(Resume.id == resume_id, Resume.user_id == current_user.id)
    )
    resume = result.scalar_one_or_none()
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    await db.execute(
        update(Resume).where(Resume.user_id == current_user.id).values(is_primary=False)
    )
    resume.is_primary = True
    await db.commit()
    return {"message": "Primary resume updated successfully", "resume_id": resume_id}

@router.post("/optimize", response_model=ResumeOptimizationResponse)
async def optimize_resume_for_job(
    request: ResumeOptimizationRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # Fetch resume
    res_query = await db.execute(
        select(Resume).where(Resume.id == request.resume_id, Resume.user_id == current_user.id)
    )
    resume = res_query.scalar_one_or_none()
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    # Fetch job
    job_query = await db.execute(select(Job).where(Job.id == request.job_id))
    job = job_query.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    user_prompt = (
        f"Job Title: {job.title}\n"
        f"Company: {job.company}\n"
        f"Job Requirements: {', '.join(job.requirements or [])}\n"
        f"Candidate Raw Resume:\n{resume.raw_text[:6000]}"
    )

    try:
        raw_response = await ai_client.generate_chat_completion(
            system_prompt=RESUME_OPTIMIZATION_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.2,
            response_format_json=True
        )
        data = json.loads(raw_response)
        bullets = [OptimizedBullet(**b) for b in data.get("optimized_bullets", [])]
        headline = data.get("suggested_headline") or job.title
        keywords = data.get("keyword_alignment", job.skills or [])
    except Exception as e:
        # Never fill in bullets here: made-up experience would end up on a resume.
        logger.warning(f"Resume optimization failed: {e}")
        raise HTTPException(
            status_code=503,
            detail="The AI service is not available right now, so the resume was not changed. Try again later.",
        )

    # Save as ResumeVersion
    version = ResumeVersion(
        resume_id=resume.id,
        version_name=f"Tailored for {job.company} - {job.title}",
        target_role=job.title,
        tailored_content_json={"headline": headline, "keywords": keywords},
        optimized_bullets=[b.model_dump() for b in bullets]
    )
    db.add(version)
    await db.commit()

    return ResumeOptimizationResponse(
        job_id=job.id,
        job_title=job.title,
        company=job.company,
        suggested_headline=headline,
        optimized_bullets=bullets,
        keyword_alignment=keywords
    )
