"""Speiseplan automatisch aus Moodle holen.

Die Mensa stellt den Plan als PDF in Moodle ein (ein Eintrag "Speiseplan - NN"
mit einer PDF pro Woche, z. B. "49-2026_Mensa.pdf"). Ist das bei einer Klasse
eingeschaltet, sucht Sofia nach jedem Moodle-Abruf die PDF fuer die passende
Woche (Mo-Fr: diese Woche, Sa/So: naechste Woche), macht aus Seite 1 ein Bild
und schickt es durch dieselbe KI-Erkennung wie ein hochgeladenes Foto.

Nichts wird doppelt geholt: Steht fuer die Woche schon ein Plan in Sofia (auch
ein von Hand hochgeladener oder korrigierter), passiert nichts. Welche Dateien
schon verarbeitet wurden, steht in data/mealplan_moodle.json.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from sqlalchemy import select

from backend.config import settings
from backend.database import AsyncSessionLocal
from backend.models.class_group import ClassGroup
from backend.models.meal_plan import MealPlan, MealPlanDay
from backend.models.user import User, UserRole
from backend.services import moodle_service as ms

logger = logging.getLogger(__name__)

STATE_FILE = os.path.join(ms.CACHE_DIR, "mealplan_moodle.json")
SITE_COURSE = 1          # allgemeiner Moodle-Bereich ("Moodle der SbJ")
MAX_ATTEMPTS = 3         # so oft pro Datei versuchen, wenn die KI scheitert
RENDER_SCALE = 2.4       # A4 quer (842 pt) -> ~2020 px, passt unter die 2048 px der KI
AUTO_HOURS = range(7, 21)  # automatisch nur tagsueber holen (der Import schickt allen eine Push)

_lock = asyncio.Lock()   # Hintergrund-Lauf und "Jetzt holen" nie gleichzeitig


# ---- Woche bestimmen ----
def target_week(today: date) -> tuple[int, int]:
    """(Jahr, KW), fuer die ein Plan gebraucht wird: Mo-Fr diese, Sa/So die naechste Woche."""
    if today.weekday() >= 5:
        today = today + timedelta(days=7 - today.weekday())
    iso = today.isocalendar()
    return iso[0], iso[1]


def week_dates(year: int, week: int) -> tuple[str, str]:
    """Montag und Freitag der Kalenderwoche als ISO-Datum."""
    monday = date.fromisocalendar(year, week, 1)
    return monday.isoformat(), (monday + timedelta(days=4)).isoformat()


_WEEK_YEAR = re.compile(r"(?<!\d)(\d{1,2})\s*[-_. ]\s*(20\d{2})(?!\d)")
_KW = re.compile(r"kw\s*[-_.]?\s*(\d{1,2})(?!\d)", re.I)
_YEAR = re.compile(r"(?<!\d)(20\d{2})(?!\d)")


def week_from_filename(name: str, fallback_year: int | None = None) -> tuple[int, int] | None:
    """"49-2026_Mensa.pdf" -> (2026, 49). Auch "KW49_2026.pdf" / "Speiseplan KW 49.pdf"."""
    base = os.path.basename(name or "")
    m = _WEEK_YEAR.search(base)
    if m and 1 <= int(m.group(1)) <= 53:
        return int(m.group(2)), int(m.group(1))
    m = _KW.search(base)
    if m and 1 <= int(m.group(1)) <= 53:
        y = _YEAR.search(base)
        year = int(y.group(1)) if y else fallback_year
        if year:
            return year, int(m.group(1))
    return None


def cmid_from_url(url: str | None) -> int | None:
    """Moodle-Link .../mod/resource/view.php?id=31730 -> 31730."""
    if not url:
        return None
    try:
        q = parse_qs(urlparse(url.strip()).query)
        return int(q["id"][0])
    except (KeyError, ValueError, IndexError):
        return int(url) if str(url).strip().isdigit() else None


# ---- Zustand ----
def load_state() -> dict[str, Any]:
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("files", {})
                return data
    except (OSError, ValueError):
        pass
    return {"files": {}}


def _save_state(state: dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except OSError:
        logger.warning("Speiseplan-Moodle-Status konnte nicht gespeichert werden", exc_info=True)


def _set_last(state: dict[str, Any], class_id: int, ok: bool, message: str) -> None:
    state["last"] = {"class_id": class_id, "ok": ok, "message": message, "time": int(time.time())}
    _save_state(state)


# ---- PDF -> Bild ----
def pdf_first_page_jpeg(pdf: bytes) -> bytes:
    """Seite 1 (normaler Plan; Seite 2 sind die Sonder-Menues) als JPEG."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf)
    try:
        if len(doc) < 1:
            raise ValueError("PDF ist leer")
        img = doc[0].render(scale=RENDER_SCALE).to_pil().convert("RGB")
    finally:
        doc.close()
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=88, optimize=True)
    return out.getvalue()


_RANGE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(20\d{2})?\s*(?:bis|-|–)\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(20\d{2})")


def week_from_stamp(text: str, fallback_year: int | None = None) -> tuple[int, int] | None:
    """Wochenstempel aus dem PDF-Text: "Speiseplan vom 30.11. bis 06.12.2026" (bevorzugt) oder "KW 49"."""
    text = text or ""
    m = _RANGE.search(text)
    if m:
        d1, m1, y1, _d2, m2, y2 = m.groups()
        y_end = int(y2)
        y_start = int(y1) if y1 else (y_end - 1 if int(m1) > int(m2) else y_end)
        try:
            iso = date(y_start, int(m1), int(d1)).isocalendar()
            return iso[0], iso[1]
        except ValueError:
            pass
    m = _KW.search(text)
    if m and 1 <= int(m.group(1)) <= 53:
        y = _YEAR.search(text)
        year = int(y.group(1)) if y else fallback_year
        if year:
            return year, int(m.group(1))
    return None


def pdf_week_stamp(pdf: bytes, fallback_year: int | None = None) -> tuple[int, int] | None:
    """Liest den Wochenstempel von Seite 1; None, wenn kein Text/Stempel drin ist."""
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf)
        try:
            text = doc[0].get_textpage().get_text_bounded() if len(doc) else ""
        finally:
            doc.close()
    except Exception:  # noqa: BLE001
        logger.info("Speiseplan-PDF: Text nicht lesbar", exc_info=True)
        return None
    return week_from_stamp(text[:2000], fallback_year)


# ---- Moodle ----
async def _find_pdfs(client: httpx.AsyncClient, base: str, token: str, url: str | None) -> list[dict[str, Any]]:
    """Alle PDFs aus Speiseplan-Eintraegen im Kurs des Links (sonst allgemeiner Bereich)."""
    cmid = cmid_from_url(url)
    course = SITE_COURSE
    if cmid:
        try:
            cm = await ms.call(client, base, token, "core_course_get_course_module", cmid=cmid)
            course = int(cm["cm"]["course"])
        except (ms.MoodleError, KeyError, TypeError, ValueError):
            # Eintrag gibt's nicht mehr (z. B. durch "Speiseplan - 50" ersetzt): im allgemeinen Bereich suchen
            logger.info("Speiseplan-Eintrag %s nicht gefunden, suche im allgemeinen Bereich", cmid)
    res = await ms.call(client, base, token, "mod_resource_get_resources_by_courses", **{"courseids[0]": course})
    pdfs = []
    for r in res.get("resources") or []:
        if "speiseplan" not in (r.get("name") or "").lower() and r.get("coursemodule") != cmid:
            continue
        for f in r.get("contentfiles") or []:
            name = f.get("filename") or ""
            if f.get("fileurl") and (name.lower().endswith(".pdf") or f.get("mimetype") == "application/pdf"):
                pdfs.append({
                    "name": name,
                    "url": f["fileurl"],
                    "size": int(f.get("filesize") or 0),
                    "time": int(f.get("timemodified") or 0),
                })
    return pdfs


async def _download(client: httpx.AsyncClient, url: str, token: str) -> bytes:
    if "/webservice/pluginfile.php" not in url:
        url = url.replace("/pluginfile.php", "/webservice/pluginfile.php", 1)
    sep = "&" if "?" in url else "?"
    try:
        r = await client.get(f"{url}{sep}token={token}")
    except httpx.HTTPError as exc:
        raise ms.MoodleError("PDF nicht abrufbar (Zeitüberschreitung/Verbindung)") from exc
    if r.status_code != 200 or not r.content.startswith(b"%PDF"):
        raise ms.MoodleError(f"PDF nicht abrufbar ({r.status_code})")
    return r.content


async def _week_has_plan(year: int, week: int) -> bool:
    mon, fri = week_dates(year, week)
    async with AsyncSessionLocal() as db:
        hit = (await db.execute(
            select(MealPlanDay.id).where(MealPlanDay.date >= mon, MealPlanDay.date <= fri).limit(1)
        )).scalar_one_or_none()
    return hit is not None


async def _uploader_id(class_id: int) -> int | None:
    """Wem der Plan zugeordnet wird: erster Super-Admin, sonst Admin der Klasse, sonst irgendwer."""
    async with AsyncSessionLocal() as db:
        for cond in (User.role == UserRole.super_admin,
                     (User.role == UserRole.admin) & (User.class_id == class_id),
                     User.id.isnot(None)):
            uid = (await db.execute(select(User.id).where(cond).order_by(User.id).limit(1))).scalar_one_or_none()
            if uid:
                return uid
    return None


async def _replace_week(year: int, week: int, keep_id: int) -> int:
    """Nach dem Ueberschreiben: aeltere Plaene mit Tagen in dieser Woche samt Bild loeschen."""
    mon, fri = week_dates(year, week)
    removed = 0
    async with AsyncSessionLocal() as db:
        ids = set((await db.execute(
            select(MealPlanDay.plan_id).where(MealPlanDay.date >= mon, MealPlanDay.date <= fri, MealPlanDay.plan_id != keep_id)
        )).scalars().all())
        for plan in (await db.execute(select(MealPlan).where(MealPlan.id.in_(ids)))).scalars().all() if ids else []:
            if plan.image_url:
                path = os.path.join(settings.upload_dir, "mealplan", os.path.basename(plan.image_url))
                try:
                    os.remove(path)
                except OSError:
                    pass
            await db.delete(plan)
            removed += 1
        await db.commit()
    return removed


async def check_class(class_id: int, today: date | None = None, force: bool = False) -> dict[str, Any]:
    """Holt bei Bedarf den Plan der passenden Woche. Gibt {ok, message, imported} zurueck.

    force=True (Knopf "Ueberschreiben" im Admin-Bereich): holt den Plan auch dann neu, wenn
    fuer die Woche schon einer da ist oder die Datei schon verarbeitet wurde, und ersetzt
    den alten Plan erst, wenn die KI-Erkennung geklappt hat."""
    async with _lock:
        return await _check_class(class_id, today, force)


async def _check_class(class_id: int, today: date | None, force: bool = False) -> dict[str, Any]:
    from backend.routes import mealplan as mp  # spaet importieren (Routen importieren Services)

    state = load_state()
    year, week = target_week(today or date.today())

    if not force and await _week_has_plan(year, week):
        msg = f"KW {week} ist schon in Sofia"
        _set_last(state, class_id, True, msg)
        return {"ok": True, "message": msg, "imported": False}

    mp._mark_stale_processing()
    if mp.upload_status.get("status") == "processing":
        return {"ok": True, "message": "Es wird gerade schon ein Speiseplan erkannt", "imported": False}

    async with AsyncSessionLocal() as db:
        cls = (await db.execute(select(ClassGroup).where(ClassGroup.id == class_id))).scalar_one_or_none()
    if not cls or not ms.credentials(cls):
        msg = "Moodle ist für diese Klasse nicht eingerichtet"
        _set_last(state, class_id, False, msg)
        return {"ok": False, "message": msg, "imported": False}

    try:
        base, token = await ms.file_token(class_id)
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            try:
                pdfs = await _find_pdfs(client, base, token, cls.moodle_mealplan_url)
            except ms.MoodleError:
                # Token abgelaufen: einmal neu anmelden
                ms._tokens.pop(class_id, None)
                base, token = await ms.file_token(class_id)
                pdfs = await _find_pdfs(client, base, token, cls.moodle_mealplan_url)

            # Erst die PDFs, deren Name zur Woche passt, dann der Rest (Name ohne/mit falscher Woche).
            # Entscheidend ist der Wochenstempel im PDF selbst ("KW 49", "vom 30.11. bis 06.12.2026").
            by_name = [p for p in pdfs if week_from_filename(p["name"], year) == (year, week)]
            others = [p for p in pdfs if p not in by_name]
            pdf = raw_pdf = key = None
            for cand in sorted(by_name, key=lambda p: -p["time"]) + sorted(others, key=lambda p: -p["time"]):
                ckey = f"{cand['name']}|{cand['time']}|{cand['size']}"
                seen = state["files"].get(ckey) or {}
                if seen.get("stamp") and tuple(seen["stamp"]) != (year, week):
                    continue  # schon mal geprueft: andere Woche
                if seen.get("done") and not force:
                    msg = f"{cand['name']} wurde schon verarbeitet"
                    _set_last(state, class_id, True, msg)
                    return {"ok": True, "message": msg, "imported": False}
                if seen.get("attempts", 0) >= MAX_ATTEMPTS and not force:
                    msg = f"{cand['name']}: KI-Erkennung {MAX_ATTEMPTS}× fehlgeschlagen – bitte von Hand hochladen"
                    _set_last(state, class_id, False, msg)
                    return {"ok": False, "message": msg, "imported": False}
                data = await _download(client, cand["url"], token)
                stamp = pdf_week_stamp(data, year)
                if stamp:
                    state["files"].setdefault(ckey, {})["stamp"] = list(stamp)
                if stamp == (year, week) or (stamp is None and cand in by_name):
                    pdf, raw_pdf, key = cand, data, ckey
                    break
                if stamp and cand in by_name:
                    logger.warning("Speiseplan %s: Name sagt KW %s, PDF sagt KW %s/%s", cand["name"], week, stamp[1], stamp[0])
            _save_state(state)
            if not pdf:
                msg = f"Noch keine PDF für KW {week} in Moodle" + (f" ({len(pdfs)} andere gefunden)" if pdfs else "")
                _set_last(state, class_id, True, msg)
                return {"ok": True, "message": msg, "imported": False}
    except ms.MoodleError as exc:
        msg = f"Moodle: {exc}"
        _set_last(state, class_id, False, msg)
        return {"ok": False, "message": msg, "imported": False}

    try:
        image = pdf_first_page_jpeg(raw_pdf)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Speiseplan-PDF %s nicht lesbar", pdf["name"], exc_info=True)
        state["files"][key] = {"attempts": MAX_ATTEMPTS, "error": str(exc)}
        msg = f"{pdf['name']} ließ sich nicht öffnen"
        _set_last(state, class_id, False, msg)
        return {"ok": False, "message": msg, "imported": False}

    uid = await _uploader_id(class_id)
    if not uid:
        msg = "Kein Nutzer vorhanden, dem der Plan zugeordnet werden kann"
        _set_last(state, class_id, False, msg)
        return {"ok": False, "message": msg, "imported": False}

    plan_dir = os.path.join(settings.upload_dir, "mealplan")
    os.makedirs(plan_dir, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.jpg"
    with open(os.path.join(plan_dir, filename), "wb") as fh:
        fh.write(image)

    mp.upload_status.update({
        "status": "processing",
        "message": "KI liest den Speiseplan aus Moodle…",
        "started_at": datetime.now().isoformat(),
        "error": None,
        "plan_id": None,
        "filename": filename,
        "content_type": "image/jpeg",
        "user_id": uid,
    })
    mp._save_status()
    logger.info("Speiseplan aus Moodle: %s (KW %s/%s) wird erkannt", pdf["name"], week, year)
    await mp._process_meal_plan_background(image, "image/jpeg", filename, uid)

    state = load_state()
    entry = state["files"].get(key) or {"attempts": 0}
    entry["attempts"] = entry.get("attempts", 0) + 1
    if mp.upload_status.get("status") == "ready":
        entry["done"] = True
        entry["plan_id"] = mp.upload_status.get("plan_id")
        state["files"][key] = entry
        removed = await _replace_week(year, week, entry["plan_id"]) if force and entry["plan_id"] else 0
        msg = f"KW {week}: {pdf['name']} übernommen" + (" (alter Plan ersetzt)" if removed else "")
        _set_last(state, class_id, True, msg)
        return {"ok": True, "message": msg, "imported": True}
    entry["error"] = mp.upload_status.get("error")
    state["files"][key] = entry
    msg = f"KI-Erkennung fehlgeschlagen: {entry['error'] or 'unbekannt'}"
    _set_last(state, class_id, False, msg)
    return {"ok": False, "message": msg, "imported": False}


async def run_enabled(class_ids: list[int] | None = None) -> None:
    """Fuer den Hintergrund-Lauf: die erste Klasse mit eingeschaltetem Speiseplan-Abruf.
    Der Speiseplan gilt fuer alle - eine Klasse reicht."""
    async with AsyncSessionLocal() as db:
        q = select(ClassGroup.id).where(ClassGroup.moodle_mealplan.is_(True)).order_by(ClassGroup.id)
        ids = [i for i in (await db.execute(q)).scalars().all() if class_ids is None or i in class_ids]
    if not ids or datetime.now().hour not in AUTO_HOURS:
        return
    try:
        res = await check_class(ids[0])
        logger.info("Speiseplan aus Moodle: %s", res["message"])
    except Exception:  # noqa: BLE001
        logger.warning("Speiseplan aus Moodle fehlgeschlagen", exc_info=True)
