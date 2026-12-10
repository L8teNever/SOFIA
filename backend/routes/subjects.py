from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_
from backend.database import get_db
from backend.auth import get_current_user, require_admin
from backend.models.subject import Subject
from backend.models.user import User
from backend.schemas import SubjectOut, SubjectCreate, SubjectUpdate
from typing import List

router = APIRouter(prefix="/api/v1/subjects", tags=["subjects"])


async def check_subject_in_class(db: AsyncSession, subject_id, user: User) -> None:
    """Hausaufgaben/Termine duerfen nur Faecher der eigenen Klasse (oder allgemeine) nutzen."""
    if subject_id is None:
        return
    subject = (await db.execute(select(Subject).where(Subject.id == subject_id))).scalar_one_or_none()
    if not subject or (subject.class_id is not None and subject.class_id != user.class_id):
        raise HTTPException(400, "Dieses Fach gibt es in deiner Klasse nicht")

@router.get("/", response_model=List[SubjectOut])
async def list_subjects(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    if current_user.role == "super_admin":
        result = await db.execute(select(Subject).order_by(Subject.name))
        return result.scalars().all()
    result = await db.execute(
        select(Subject).where(
            or_(
                Subject.class_id == current_user.class_id,
                Subject.is_global == True,
                Subject.class_id.is_(None)
            )
        ).order_by(Subject.name)
    )
    return result.scalars().all()

@router.post("/", response_model=SubjectOut)
async def create_subject(data: SubjectCreate, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_admin)):
    is_global = data.is_global or (current_user.role == "super_admin" and not current_user.class_id)
    class_id = None if is_global else current_user.class_id
    subject = Subject(
        name=data.name,
        short_name=data.short_name,
        color=data.color,
        class_id=class_id,
        is_global=is_global,
    )
    db.add(subject)
    await db.commit()
    await db.refresh(subject)
    return subject

@router.put("/{subject_id}", response_model=SubjectOut)
async def update_subject(subject_id: int, data: SubjectUpdate, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_admin)):
    result = await db.execute(select(Subject).where(Subject.id == subject_id))
    subject = result.scalar_one_or_none()
    if not subject:
        raise HTTPException(404)
    if not subject.is_global and subject.class_id != current_user.class_id:
        raise HTTPException(403)
    if data.name is not None and data.name.strip():
        subject.name = data.name.strip()
    if data.short_name is not None:
        subject.short_name = data.short_name.strip() or None
    if data.color is not None:
        subject.color = data.color
    await db.commit()
    await db.refresh(subject)
    return subject

@router.delete("/{subject_id}")
async def delete_subject(subject_id: int, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_admin)):
    result = await db.execute(select(Subject).where(Subject.id == subject_id))
    subject = result.scalar_one_or_none()
    if not subject:
        raise HTTPException(404)
    if not subject.is_global and subject.class_id != current_user.class_id:
        raise HTTPException(403)
    await db.delete(subject)
    await db.commit()
    return {"ok": True}
