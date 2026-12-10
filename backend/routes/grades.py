from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from backend.database import get_db
from backend.auth import get_current_user
from backend.models.grade import Grade
from backend.models.subject_weighting import SubjectWeighting
from backend.models.user import User
from backend.schemas import GradeOut, GradeCreate, SubjectWeightingOut, SubjectWeightingCreate
from backend.services.audit_service import log_audit
from datetime import datetime, timezone
from typing import List
import re
import uuid

router = APIRouter(prefix="/api/v1/grades", tags=["grades"])

@router.get("/", response_model=List[GradeOut])
async def list_grades(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    result = await db.execute(select(Grade).where(Grade.user_id == current_user.id).order_by(Grade.date.desc()))
    return result.scalars().all()

@router.post("/", response_model=GradeOut)
async def create_grade(request: Request, data: GradeCreate, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    grade = Grade(user_id=current_user.id, **data.model_dump())
    db.add(grade)
    await db.commit()
    await db.refresh(grade)

    await log_audit(
        db,
        action="grade.create",
        user=current_user,
        entity_type="grade",
        entity_id=grade.id,
        details={"subject_id": grade.subject_id, "value": grade.value, "label": grade.label, "weight_type": grade.weight_type},
        request=request,
    )

    return grade

@router.put("/{grade_id}", response_model=GradeOut)
async def update_grade(request: Request, grade_id: int, data: GradeCreate, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    result = await db.execute(select(Grade).where(Grade.id == grade_id, Grade.user_id == current_user.id))
    grade = result.scalar_one_or_none()
    if not grade:
        raise HTTPException(404)

    for field, value in data.model_dump().items():
        setattr(grade, field, value)
    await db.commit()
    await db.refresh(grade)

    await log_audit(
        db,
        action="grade.update",
        user=current_user,
        entity_type="grade",
        entity_id=grade.id,
        details={"subject_id": grade.subject_id, "value": grade.value, "label": grade.label, "weight_type": grade.weight_type},
        request=request,
    )

    return grade

@router.delete("/{grade_id}")
async def delete_grade(request: Request, grade_id: int, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    result = await db.execute(select(Grade).where(Grade.id == grade_id, Grade.user_id == current_user.id))
    grade = result.scalar_one_or_none()
    if not grade:
        raise HTTPException(404)
    val = grade.value
    sub_id = grade.subject_id
    await db.delete(grade)
    await db.commit()

    await log_audit(
        db,
        action="grade.delete",
        user=current_user,
        entity_type="grade",
        entity_id=grade_id,
        details={"subject_id": sub_id, "value": val},
        request=request,
    )

    return {"ok": True}

# --- Notengewichtung pro Fach für die Klasse (Subject Weightings) ---

@router.get("/weightings", response_model=List[SubjectWeightingOut])
async def list_weightings(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.class_id:
        return []
    result = await db.execute(
        select(SubjectWeighting).where(SubjectWeighting.class_id == current_user.class_id)
    )
    return result.scalars().all()

MAX_CATEGORIES = 10
_CAT_ID = re.compile(r"^c[0-9a-f]{8}$")


def _merge_categories(existing: list | None, incoming) -> list:
    """Neue Liste der eigenen Notenarten. Ids vergibt der Server; Arten, die im
    Request fehlen, werden nur archiviert (Noten von Mitschuelern verweisen darauf)."""
    old = {c.get("id"): dict(c) for c in (existing or []) if isinstance(c, dict) and c.get("id")}
    out, seen_names, seen_ids = [], set(), set()
    for c in incoming:
        name = (c.name or "").strip()
        if not (1 <= len(name) <= 30):
            raise HTTPException(400, "Name der Notenart: 1 bis 30 Zeichen")
        if c.part not in ("exam", "oral"):
            raise HTTPException(400, "Notenart muss schriftlich oder mündlich sein")
        if not (0.25 <= float(c.counts) <= 5):
            raise HTTPException(400, "Eine Notenart kann zusammen wie 0,25 bis 5 Noten zählen")
        cid = c.id if (c.id and _CAT_ID.match(c.id) and c.id in old) else "c" + uuid.uuid4().hex[:8]
        if cid in seen_ids:
            raise HTTPException(400, "Notenart doppelt")
        seen_ids.add(cid)
        archived = bool(c.archived)
        if not archived:
            key = name.lower()
            if key in seen_names or key in ("klassenarbeit", "kurztest", "mündlich", "muendlich"):
                raise HTTPException(400, f"Die Notenart „{name}“ gibt es schon")
            seen_names.add(key)
        out.append({"id": cid, "name": name, "part": c.part, "counts": round(float(c.counts), 2), "archived": archived})
    for cid, c in old.items():
        if cid not in seen_ids:
            c["archived"] = True
            out.append(c)
    if sum(1 for c in out if not c.get("archived")) > MAX_CATEGORIES:
        raise HTTPException(400, f"Höchstens {MAX_CATEGORIES} eigene Notenarten pro Fach")
    return out


@router.post("/weightings", response_model=SubjectWeightingOut)
async def set_weighting(request: Request, data: SubjectWeightingCreate, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.class_id:
        raise HTTPException(400, "Du bist keiner Klasse zugeordnet")

    result = await db.execute(
        select(SubjectWeighting).where(
            SubjectWeighting.class_id == current_user.class_id,
            SubjectWeighting.subject_id == data.subject_id
        )
    )
    sw = result.scalar_one_or_none()

    if sw is None:
        sw = SubjectWeighting(class_id=current_user.class_id, subject_id=data.subject_id, categories=[])
        db.add(sw)
    if data.categories is not None:
        # neue Liste zuweisen - JSON-Spalten merken Aenderungen an der alten Liste nicht
        sw.categories = _merge_categories(sw.categories, data.categories)

    sw.exam_weight = data.exam_weight
    sw.oral_weight = data.oral_weight
    sw.planned_exams = data.planned_exams
    sw.updated_by = current_user.id
    sw.updated_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(sw)

    await log_audit(
        db,
        action="grades.weighting_update",
        user=current_user,
        entity_type="subject_weighting",
        entity_id=sw.id,
        details={
            "subject_id": data.subject_id,
            "class_id": current_user.class_id,
            "exam_weight": data.exam_weight,
            "oral_weight": data.oral_weight,
            "planned_exams": data.planned_exams,
            "categories": [c["name"] for c in (sw.categories or []) if not c.get("archived")],
        },
        request=request,
    )

    return sw
