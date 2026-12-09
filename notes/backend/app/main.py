import re
import asyncio
import math
import hashlib
import json
import os
from pathlib import Path
import time

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

from . import ai, board_file, clientlog, cloudflare_ocr, db, files, forms, goodnotes_export, media, ocr_text, shape_learning, sofia_sync, spellcheck
from .auth import get_current_person, get_current_person_ws, require_admin
from .version import get_version_info, inject_build
from .ws_manager import ConnectionManager, color_for

FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"
BUILD_TS = str(int(time.time()))
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip()

app = FastAPI(title="sofianotes")
manager = ConnectionManager()


class NoCacheStaticMiddleware(BaseHTTPMiddleware):
    """Erzwingt Revalidierung bei jedem Laden, damit ein neuer Deploy nicht
    durch den Cloudflare-Edge-Cache oder den Browser-Cache verdeckt wird
    (App-Code aendert sich bei jedem Push, ein alter Stand waere ein Bug)."""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        fresh = request.url.path in ("/app.js", "/style.css", "/updates.js", "/version.json", "/", "/index.html")
        if request.url.path in ("/service-worker.js", "/version.json"):
            response.headers["Cache-Control"] = "no-store"
        elif (
            request.query_params.get("v")
            and not fresh
            and not request.url.path.startswith("/api/")
            and request.url.path not in ("/", "/index.html")
        ):
            # versionierte Dateien (style.css?v=BUILD ...) aendern sich nie -> darf lange im Cache bleiben
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif request.url.path == "/" or not request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


app.add_middleware(NoCacheStaticMiddleware)
# Text komprimiert ausliefern (app.js ~500 KB -> ~120 KB)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.on_event("startup")
async def on_startup() -> None:
    await db.init()
    await shape_learning.init()
    if ADMIN_EMAIL:
        await db.ensure_admin(ADMIN_EMAIL)
    if sofia_sync.enabled():
        # Personen + Faecher laufend aus Sofia uebernehmen (internes Netz)
        import asyncio

        app.state.sofia_task = asyncio.create_task(sofia_sync.run_forever())


@app.get("/api/health")
async def health() -> dict[str, bool]:
    return {"ok": True}


@app.post("/api/log")
async def client_log(request: Request, me: dict = Depends(get_current_person)) -> dict:
    """Fehlermeldung vom Geraet (wann, was, wo, welche Version, letzte Bedienschritte)."""
    body = await _json_body(request)
    ok = clientlog.add(me["id"], me.get("name") or me["id"], body if isinstance(body, dict) else {})
    return {"ok": ok}


@app.get("/api/admin/log")
async def admin_log(limit: int = 100, _: dict = Depends(require_admin)) -> dict:
    return {"entries": clientlog.recent(max(1, min(500, limit)))}


@app.get("/api/version")
async def app_version() -> dict:
    return get_version_info(BUILD_TS)


@app.get("/version.json")
async def version_json() -> Response:
    return Response(
        content=json.dumps(get_version_info(BUILD_TS)),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def _index_html() -> HTMLResponse:
    raw = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(inject_build(raw, BUILD_TS))


@app.get("/")
async def index_root() -> HTMLResponse:
    return _index_html()


@app.get("/index.html")
async def index_file() -> HTMLResponse:
    return _index_html()


@app.get("/manifest.json")
async def web_manifest() -> Response:
    raw = (FRONTEND_DIR / "manifest.json").read_text(encoding="utf-8")
    return Response(
        content=inject_build(raw, BUILD_TS),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/service-worker.js")
async def service_worker() -> Response:
    raw = (FRONTEND_DIR / "service-worker.js").read_text(encoding="utf-8")
    return Response(
        content=inject_build(raw, BUILD_TS),
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/recognize")
async def recognize_status() -> dict:
    budget = cloudflare_ocr.DAILY_NEURON_BUDGET
    snap = await db.ocr_snapshot()
    remaining = max(0.0, budget - float(snap.get("used") or 0))
    return {
        "enabled": cloudflare_ocr.configured(),
        "model": cloudflare_ocr.model_name() if cloudflare_ocr.configured() else None,
        "dailyNeurons": budget,
        "usedNeurons": round(float(snap.get("used") or 0), 1),
        "remainingNeurons": round(remaining, 1),
        "calls": int(snap.get("calls") or 0),
    }


@app.post("/api/recognize")
async def recognize_ink(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="json required") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    if not cloudflare_ocr.configured():
        return {"ok": False, "error": "not_configured"}
    budget = cloudflare_ocr.DAILY_NEURON_BUDGET
    estimate = cloudflare_ocr.DEFAULT_CALL_NEURONS
    reserved = await db.ocr_reserve(estimate, budget)
    if reserved is None:
        snap = await db.ocr_snapshot()
        return {
            "ok": False,
            "error": "quota",
            "remainingNeurons": 0,
            "usedNeurons": round(float(snap.get("used") or 0), 1),
            "dailyNeurons": budget,
        }
    image = body.get("image") or ""
    prefer = body.get("preferDigits", True)
    result = await cloudflare_ocr.transcribe(image, prefer_digits=bool(prefer))
    if result.get("error") == "bad_image":
        await db.ocr_adjust(-estimate)
        raise HTTPException(status_code=400, detail="image data URI required")
    if result.get("error") == "too_large":
        await db.ocr_adjust(-estimate)
        raise HTTPException(status_code=413, detail="image too large")
    err = str(result.get("error") or "")
    if err in ("http_429", "http_402") or result.get("error") == "quota":
        await db.ocr_fill(budget)
        result = {**result, "error": "quota", "remainingNeurons": 0, "dailyNeurons": budget}
        return result
    actual = float(result.get("neurons") or estimate)
    if abs(actual - estimate) > 0.5:
        await db.ocr_adjust(actual - estimate)
    snap = await db.ocr_snapshot()
    result["usedNeurons"] = round(float(snap.get("used") or 0), 1)
    result["remainingNeurons"] = round(max(0.0, budget - float(snap.get("used") or 0)), 1)
    result["dailyNeurons"] = budget
    return result


@app.post("/api/spell")
async def spell_ink(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="json required") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    text = str(body.get("text") or "")
    return {
        "ok": True,
        "misspelled": spellcheck.misspelled(text),
        "suggestions": spellcheck.suggestions(text),
    }


@app.get("/api/shape-params")
async def shape_params(_person: dict = Depends(get_current_person)) -> dict:
    return await shape_learning.snapshot()


@app.post("/api/shape-feedback")
async def shape_feedback(request: Request, _person: dict = Depends(get_current_person)) -> dict:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="JSON erwartet")
    result = await shape_learning.add(body if isinstance(body, dict) else {})
    if result is None:
        raise HTTPException(status_code=400, detail="Unbekannte Meldung")
    state, changed = result
    if changed:
        # neue Werte sofort an alle offenen Geraete (alle Blaetter)
        await manager.broadcast({"type": "shape_params", **state})
    return state


@app.get("/api/people")
async def list_people(person: dict = Depends(get_current_person)) -> dict:
    """Personen zum Teilen usw.: nur die eigene Klasse (Verwaltung aller Personen: /api/admin/...)."""
    cls = await db.person_class(person["id"])
    return {"people": await db.people(cls) if cls is not None else await db.people()}


@app.get("/api/sofia/now")
async def sofia_now(person: dict = Depends(get_current_person)) -> dict:
    """Aktuelles/naechstes Fach laut Sofia-Stundenplan - fuer das Hervorheben des Ordners."""
    return await sofia_sync.current_lesson(person["id"])


@app.get("/api/sofia/timetable")
async def sofia_timetable(person: dict = Depends(get_current_person)) -> dict:
    """Stundenplan der Klasse dieser Person (diese und naechste Woche, mit Ausfaellen)."""
    return await sofia_sync.timetable(person["id"])


@app.get("/api/sofia/chat-me")
async def sofia_chat_me(person: dict = Depends(get_current_person)) -> dict:
    return await sofia_sync.chat_me(person["id"])


@app.get("/api/sofia/chat/{path:path}/file")
async def sofia_chat_file(path: str, person: dict = Depends(get_current_person)) -> Response:
    got = await sofia_sync.chat_file(person["id"], path + "/file")
    if got is None:
        raise HTTPException(status_code=404, detail="Datei nicht gefunden")
    data, ctype = got
    return Response(content=data, media_type=ctype, headers={"Cache-Control": "private, max-age=86400"})


@app.post("/api/sofia/chat-upload/{conv_id}")
async def sofia_chat_upload(conv_id: int, request: Request, name: str = "datei", person: dict = Depends(get_current_person)) -> Response:
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="leer")
    if len(data) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Datei zu groß (max. 50 MB)")
    ctype = request.headers.get("content-type") or "application/octet-stream"
    status, body = await sofia_sync.chat_upload(person["id"], conv_id, name, ctype, data)
    return JSONResponse(content=body, status_code=status)


@app.api_route("/api/sofia/chat/{path:path}", methods=["GET", "POST"])
async def sofia_chat(path: str, request: Request, person: dict = Depends(get_current_person)) -> Response:
    """Sofia-Chats: erlaubte Aufrufe als die angemeldete Person weiterreichen."""
    payload = await _json_body(request) if request.method == "POST" else None
    status, body = await sofia_sync.chat_call(person["id"], request.method, path, request.url.query, payload)
    return JSONResponse(content=body, status_code=status)


@app.get("/api/sofia/status")
async def sofia_status(_: dict = Depends(get_current_person)) -> dict:
    return {"enabled": sofia_sync.enabled(), **sofia_sync.state}


@app.get("/api/sofia/homework")
async def sofia_homework(person: dict = Depends(get_current_person)) -> dict:
    return await sofia_sync.homework_list(person["id"])


@app.get("/api/sofia/homework/{hw_id}")
async def sofia_homework_one(hw_id: int, person: dict = Depends(get_current_person)) -> dict:
    hw = await sofia_sync.homework_get(person["id"], hw_id)
    if hw is None:
        raise HTTPException(status_code=404, detail="Hausaufgabe nicht gefunden")
    return hw


@app.get("/api/sofia/homework/{hw_id}/solutions")
async def sofia_homework_solutions(hw_id: int, person: dict = Depends(get_current_person)) -> dict:
    sols = await sofia_sync.homework_solutions(person["id"], hw_id)
    if sols is None:
        raise HTTPException(status_code=502, detail="Sofia nicht erreichbar")
    return {"solutions": sols}


@app.post("/api/sofia/homework/{hw_id}/check")
async def sofia_homework_check(hw_id: int, person: dict = Depends(get_current_person)) -> dict:
    res = await sofia_sync.homework_toggle(person["id"], hw_id)
    if res is None:
        raise HTTPException(status_code=502, detail="Sofia nicht erreichbar")
    return res


@app.post("/api/sofia/homework/{hw_id}/board")
async def sofia_homework_board(hw_id: int, person: dict = Depends(get_current_person)) -> dict:
    """Blatt zur Hausaufgabe oeffnen (bzw. beim ersten Mal im Fach-Ordner anlegen)."""
    hw = await sofia_sync.homework_get(person["id"], hw_id)
    if hw is None:
        raise HTTPException(status_code=404, detail="Hausaufgabe nicht gefunden")
    text = " ".join(hw["description"].split())
    short = text[:40].rstrip() + ("…" if len(text) > 40 else "")
    title = (hw["subject"] + " – " if hw["subject"] else "") + (short or "Hausaufgabe")
    res = await db.homework_board(person["id"], hw_id, title, hw.get("folderId"))
    return {"ok": True, "boardId": res["id"], "created": res["created"], "title": title}


@app.get("/api/sofia/file")
async def sofia_file(u: str, _: dict = Depends(get_current_person)) -> Response:
    got = await sofia_sync.fetch_file(u)
    if got is None:
        raise HTTPException(status_code=404, detail="Datei nicht gefunden")
    data, ctype = got
    return Response(content=data, media_type=ctype, headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/sofia/moodle")
async def sofia_moodle(person: dict = Depends(get_current_person)) -> dict:
    """Kurse, Abschnitte und Dateien aus dem Moodle der eigenen Klasse (ueber Sofia)."""
    return await sofia_sync.moodle(person["id"])


@app.get("/api/sofia/moodle-file")
async def sofia_moodle_file(u: str, person: dict = Depends(get_current_person)) -> Response:
    got = await sofia_sync.moodle_file(person["id"], u)
    if got is None:
        raise HTTPException(status_code=404, detail="Datei nicht gefunden")
    data, ctype = got
    return Response(content=data, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/boards/recent")
async def boards_recent(person: dict = Depends(get_current_person)) -> dict:
    return {"boards": await db.recent_boards(person["id"])}


@app.post("/api/sofia/homework/{hw_id}/link")
async def sofia_homework_link(hw_id: int, request: Request, person: dict = Depends(get_current_person)) -> dict:
    """Vorhandenes eigenes Blatt dieser Hausaufgabe zuordnen."""
    body = await _json_body(request)
    board_id = str(body.get("boardId") or "")
    if not await db.link_homework_board(person["id"], hw_id, board_id):
        raise HTTPException(status_code=404, detail="Blatt nicht gefunden")
    board = await db.get_board(board_id)
    return {"ok": True, "boardId": board_id, "title": board["title"] if board else ""}


@app.get("/api/boards/{board_id}/solution")
async def board_solution(board_id: str, person: dict = Depends(get_current_person)) -> dict:
    board = await db.get_board(board_id)
    if not board or not await db.can_access(person["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    mode = (await db.person_settings(board["ownerId"]))["solutionMode"]
    return {
        "mode": mode,
        "solutionId": board.get("sofiaSolutionId"),
        "syncedAt": board.get("solutionSyncedAt"),
        "error": board.get("solutionError"),
        "pending": sofia_sync.solution_pending(board_id),
        "owner": board.get("ownerId") == person["id"],
    }


@app.get("/api/boards/{board_id}/hw-regions")
async def board_hw_regions(board_id: str, person: dict = Depends(get_current_person)) -> dict:
    board = await db.get_board(board_id)
    if not board or not await db.can_access(person["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    return {"linked": board.get("sofiaHomeworkId"), **board.get("hwRegions", {})}


@app.put("/api/boards/{board_id}/hw-regions")
async def board_hw_regions_set(board_id: str, request: Request, person: dict = Depends(get_current_person)) -> dict:
    """Welche Hausaufgaben zum Blatt gehoeren und wo auf dem Blatt ihre Loesung steht."""
    board = await db.get_board(board_id)
    if not board or board.get("ownerId") != person["id"]:
        raise HTTPException(status_code=404, detail="not found")
    data = db.clean_hw_regions(await _json_body(request), board.get("hwRegions") or {})
    await db.set_hw_regions(board_id, data)
    _board_changed(board_id)  # Markierung geaendert -> Loesung in Sofia aktualisieren (Modus automatisch)
    return {"ok": True, "linked": board.get("sofiaHomeworkId"), **data}


@app.post("/api/boards/{board_id}/solution")
async def board_solution_set(board_id: str, request: Request, person: dict = Depends(get_current_person)) -> dict:
    """upload=true laedt das Blatt jetzt als Loesung hoch (Modus 'Knopf' oder 'automatisch');
    remove=true nimmt die geteilte Loesung in Sofia wieder weg."""
    board = await db.get_board(board_id)
    has_hw = board and (board.get("sofiaHomeworkId") or (board.get("hwRegions") or {}).get("assigned"))
    if not board or board.get("ownerId") != person["id"] or not has_hw:
        raise HTTPException(status_code=404, detail="not found")
    body = await _json_body(request)
    if body.get("remove"):
        await sofia_sync.remove_solution(board_id)
        return {"ok": True}
    if body.get("upload"):
        return await sofia_sync.upload_solution(board_id, manual=True)
    return {"ok": True}


@app.post("/api/sofia/sync")
async def sofia_sync_now(_: dict = Depends(require_admin)) -> dict:
    return await sofia_sync.sync_once(force=True)


@app.get("/api/me/prefs")
async def my_prefs(person: dict = Depends(get_current_person)) -> dict:
    """Geraete-Einstellungen (Stift, Farben, Leisten, Zoom ...) fuer alle Geraete des Kontos."""
    return await db.person_prefs(person["id"])


@app.put("/api/me/prefs")
async def set_my_prefs(request: Request, person: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    prefs = body.get("prefs")
    if not isinstance(prefs, dict) or len(json.dumps(prefs)) > 200_000:
        raise HTTPException(status_code=400, detail="bad prefs")
    prefs = {str(k)[:80]: v for k, v in prefs.items() if isinstance(v, str)}
    if body.get("merge"):
        # zusammenfuehren: Einstellungen anderer Geraete bleiben, nur ausdruecklich geloeschte fallen weg
        current = (await db.person_prefs(person["id"])).get("prefs") or {}
        merged = {**current, **prefs}
        for k in body.get("removed") or []:
            merged.pop(str(k), None)
        prefs = merged
    res = await db.set_person_prefs(person["id"], prefs)
    if prefs.get(WATCH_PREF) == "0":
        await _kick_watchers_of(person["id"])
    return res


@app.get("/api/me/settings")
async def my_settings(person: dict = Depends(get_current_person)) -> dict:
    return await db.person_settings(person["id"])


@app.patch("/api/me/settings")
async def set_my_settings(request: Request, person: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    return await db.set_person_settings(person["id"], body.get("solutionMode"), body.get("defaultPaper"))


@app.get("/api/me")
async def me(person: dict = Depends(get_current_person)) -> dict:
    return person


@app.get("/api/library")
async def get_library(folder: str | None = None, me: dict = Depends(get_current_person)) -> dict:
    data = await db.library(me["id"], folder or None)
    if data is None:
        raise HTTPException(status_code=400, detail="unknown person")
    return data


@app.post("/api/boards")
async def create_board(request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    title = str(body.get("title") or "Unbenannte Skizze")
    folder = body.get("folderId") or None
    board = await db.create_board(me["id"], title, folder, body.get("id") or None)
    if board is None:
        raise HTTPException(status_code=400, detail="unknown person")
    nb = db.clean_notebook(body.get("notebook")) if body.get("notebook") else None
    if nb and not board.get("notebook"):
        await db.set_board_notebook(board["id"], nb)
        board = await db.get_board(board["id"])
    return {"ok": True, "board": board}


@app.patch("/api/boards/{board_id}")
async def patch_board(board_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    role = await db.board_role(me["id"], board_id)
    if role == "view" or (role == "add" and ("refs" in body or "paper" in body)):
        raise HTTPException(status_code=403, detail="read only")
    if "notebook" in body:
        # Seiten des Notizbuchs (Anordnung, Vorlage, Hintergrund pro Seite)
        nb = db.clean_notebook(body.get("notebook"))
        if not nb or not await db.can_access(me["id"], board_id):
            raise HTTPException(status_code=400, detail="bad notebook")
        # einmal mittig, immer mittig: ein Fenster mit altem Stand darf das nicht zuruecksetzen
        stored = await db.get_board(board_id)
        if stored and (stored.get("notebook") or {}).get("centered"):
            nb["centered"] = True
        if role == "add":
            # nur dazuschreiben: Seiten anhaengen ja, vorhandene entfernen nein
            old = await db.get_board(board_id)
            old_ids = [pg.get("id") for pg in ((old or {}).get("notebook") or {}).get("pages", [])]
            new_ids = {pg.get("id") for pg in nb.get("pages", [])}
            if any(pid and pid not in new_ids for pid in old_ids):
                raise HTTPException(status_code=403, detail="read only")
        before = await db.get_board(board_id)
        await db.set_board_notebook(board_id, nb)
        await manager.broadcast({"type": "board_notebook", "notebook": nb}, board_id=board_id)
        # neue Seite direkt hinter einer markierten Loesungs-Seite gehoert zur selben Aufgabe
        await _extend_hw_regions(board_id, before, nb)
        _board_changed(board_id)
        if "title" not in body and "paper" not in body and "refs" not in body:
            return {"ok": True, "notebook": nb}
    if "refs" in body:
        # eigene Bilder im Material-Fenster (Buchseite, Foto der Aufgabe ...)
        raw = body.get("refs")
        if not isinstance(raw, list) or not await db.can_access(me["id"], board_id):
            raise HTTPException(status_code=400, detail="bad refs")
        refs = []
        for r in raw[:80]:
            if not isinstance(r, dict):
                continue
            if r.get("mediaId"):
                refs.append({"mediaId": str(r["mediaId"])[:80], "name": str(r.get("name") or "Bild")[:160]})
            elif r.get("fileId") and files.valid_id(str(r["fileId"])):
                refs.append({"fileId": str(r["fileId"]), "name": files.clean_name(str(r.get("name") or "Datei")), "mime": str(r.get("mime") or "")[:120]})
        await db.set_board_refs(board_id, refs)
        await manager.broadcast({"type": "board_refs", "refs": refs}, board_id=board_id)
        if "title" not in body and "paper" not in body:
            return {"ok": True, "refs": refs}
    if "paper" in body:
        # Papier gilt fuers ganze Blatt, darf jede Person mit Zugriff aendern
        if not await db.can_access(me["id"], board_id) or not await db.set_board_paper(board_id, str(body.get("paper") or "")):
            raise HTTPException(status_code=400, detail="bad paper")
        await manager.broadcast({"type": "board_paper", "paper": body.get("paper")}, board_id=board_id)
        if "title" not in body:
            return {"ok": True, "board": await db.get_board(board_id)}
    title = str(body.get("title") or "")
    board = await db.rename_board(me["id"], board_id, title)
    if board is None:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True, "board": board}


@app.delete("/api/boards/{board_id}")
async def remove_board(board_id: str, me: dict = Depends(get_current_person)) -> dict:
    ok = await db.delete_board(me["id"], board_id)
    if not ok:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True}


@app.post("/api/boards/{board_id}/share")
async def share_board(board_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    with_person = str(body.get("withPersonId") or "")
    role = body.get("role")
    board = await db.share_board(me["id"], board_id, with_person, str(role) if role else None)
    if board is None:
        raise HTTPException(status_code=400, detail="cannot share")
    # offene Fenster der Person bekommen die neue Rolle sofort
    new_role = (board.get("shareRoles") or {}).get(with_person, "edit")
    for c in manager.clients_for(board_id, with_person):
        c.role = new_role
        try:
            await c.websocket.send_json({"type": "role", "role": new_role})
        except Exception:
            pass
    await manager.broadcast({"type": "board_shares", "sharedWith": board.get("sharedWith"), "shareRoles": board.get("shareRoles")}, board_id=board_id)
    return {"ok": True, "board": board}


@app.delete("/api/boards/{board_id}/share/{with_person}")
async def unshare_board(board_id: str, with_person: str, me: dict = Depends(get_current_person)) -> dict:
    ok = await db.unshare_board(me["id"], board_id, with_person)
    if not ok:
        raise HTTPException(status_code=404, detail="not found")
    # Zugriff weg: offene Fenster der Person schliessen (zurueck in die Bibliothek)
    for c in manager.clients_for(board_id, with_person):
        try:
            await c.websocket.close(code=4403)
        except Exception:
            pass
    board = await db.get_board(board_id)
    if board:
        await manager.broadcast({"type": "board_shares", "sharedWith": board.get("sharedWith"), "shareRoles": board.get("shareRoles")}, board_id=board_id)
    return {"ok": True}


@app.get("/api/boards/{board_id}/presence")
async def board_presence(board_id: str, me: dict = Depends(get_current_person)) -> dict:
    """Wer das Blatt gerade offen hat."""
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    seen: list[str] = []
    for c in manager.clients_for(board_id):
        if c.person_id and c.person_id not in seen:
            seen.append(c.person_id)
    return {"people": seen}


@app.get("/api/folder-colors")
async def folder_colors() -> dict:
    return {"colors": list(db.FOLDER_COLORS)}


@app.post("/api/folders")
async def create_folder(request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    name = str(body.get("name") or "Ordner")
    parent = body.get("parentId") or None
    color = body.get("color") or None
    folder = await db.create_folder(me["id"], name, parent, body.get("id") or None, color)
    if folder is None:
        raise HTTPException(status_code=400, detail="unknown person")
    return {"ok": True, "folder": folder}


@app.patch("/api/folders/{folder_id}")
async def patch_folder(folder_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    if "parentId" in body:
        parent = body.get("parentId") or None
        ok = await db.move_folder(me["id"], folder_id, parent)
        if not ok:
            raise HTTPException(status_code=400, detail="cannot move")
    if "paper" in body:
        paper = body.get("paper") or None
        if not await db.set_folder_paper(me["id"], folder_id, paper):
            raise HTTPException(status_code=400, detail="bad paper")
    if "name" in body or "color" in body:
        name = str(body["name"]) if "name" in body else None
        folder = await db.rename_folder(me["id"], folder_id, name, body.get("color") or None)
        if folder is None:
            raise HTTPException(status_code=404, detail="not found")
        return {"ok": True, "folder": folder}
    return {"ok": True}


@app.delete("/api/folders/{folder_id}")
async def remove_folder(folder_id: str, me: dict = Depends(get_current_person)) -> dict:
    ok = await db.delete_folder(me["id"], folder_id)
    if not ok:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True}


@app.post("/api/placements")
async def place_board(request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    board_id = str(body.get("boardId") or "")
    folder = body.get("folderId") or None
    ok = await db.place_board(me["id"], board_id, folder)
    if not ok:
        raise HTTPException(status_code=400, detail="cannot move")
    return {"ok": True}


@app.post("/api/boards/{board_id}/star")
async def star_board(board_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    ok = await db.star_board(me["id"], board_id, bool(body.get("starred")))
    if not ok:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True}


@app.post("/api/folders/{folder_id}/star")
async def star_folder(folder_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    ok = await db.star_folder(me["id"], folder_id, bool(body.get("starred")))
    if not ok:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True}


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="json required") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    return body


@app.post("/api/media")
async def upload_media(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="json required") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="json object required")
    data = body.get("image") or body.get("data") or ""
    want_id = body.get("id")
    try:
        saved = media.save_data_uri(str(data), str(want_id) if want_id else None)
    except ValueError as exc:
        code = str(exc)
        if code == "too_large":
            raise HTTPException(status_code=413, detail="image too large") from exc
        raise HTTPException(status_code=400, detail="jpeg data URI required") from exc
    return {"ok": True, "id": saved["id"], "bytes": saved["bytes"]}


@app.post("/api/files")
async def upload_file(request: Request, me: dict = Depends(get_current_person)) -> dict:
    """Datei fuers Material-Fenster (Body = Dateiinhalt, ?name=...)."""
    data = await request.body()
    try:
        meta = files.save(data, request.query_params.get("name") or "Datei", request.headers.get("content-type") or "", request.query_params.get("id") or None)
    except ValueError as exc:
        code = {"too_large": 413, "exists": 409}.get(str(exc), 400)
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    return {"ok": True, **meta}


@app.get("/api/files/{file_id}")
async def get_file(file_id: str, me: dict = Depends(get_current_person)) -> Response:
    hit = files.load(file_id)
    if hit is None:
        raise HTTPException(status_code=404, detail="not found")
    blob, meta = hit
    from urllib.parse import quote

    return Response(
        content=blob,
        media_type=meta.get("mime") or "application/octet-stream",
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(meta.get('name') or 'Datei')}",
            "Cache-Control": "private, max-age=31536000, immutable",
        },
    )


@app.post("/api/convert-image")
async def convert_image(request: Request, me: dict = Depends(get_current_person)) -> Response:
    """Bild, das der Browser nicht selbst lesen kann (z.B. HEIC am PC), als JPEG zurueck."""
    data = await request.body()
    try:
        jpg = await asyncio.get_event_loop().run_in_executor(None, media.convert_to_jpeg, data)
    except ValueError as exc:
        raise HTTPException(status_code=413 if str(exc) == "too_large" else 415, detail=str(exc)) from exc
    return Response(content=jpg, media_type="image/jpeg")


@app.put("/api/media/{media_id}")
async def upload_media_raw(media_id: str, request: Request) -> dict:
    """Bild als rohes JPEG (Body) - spart Base64 und JSON."""
    data = await request.body()
    try:
        saved = media.save_bytes(data, media_id)
    except ValueError as exc:
        code = 413 if str(exc) == "too_large" else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    return {"ok": True, "id": saved["id"], "bytes": saved["bytes"]}


@app.post("/api/media-missing")
async def media_missing(request: Request, me: dict = Depends(get_current_person)) -> dict:
    """Welche dieser Bild-IDs hat der Server (noch) nicht? Die Geraete laden sie dann nach."""
    body = await _json_body(request)
    ids = [str(i) for i in (body.get("ids") or [])][:500]
    return {"missing": [i for i in ids if media.valid_id(i) and not media.path_for(i).is_file()]}


@app.get("/api/media-library")
async def get_media_library(me: dict = Depends(get_current_person)) -> dict:
    """Zuletzt eingefuegte Bilder aller Personen, neueste zuerst (nur solche, deren Datei noch da ist)."""
    items = [it for it in await db.media_library_list(40) if media.path_for(it["id"]).is_file()]
    return {"items": items[:24]}


@app.post("/api/media-library")
async def add_media_library(request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    media_id = str(body.get("id") or "")
    if not media.valid_id(media_id):
        raise HTTPException(status_code=400, detail="bad id")
    name = str(body.get("name") or "Bild")[:120]
    try:
        w = max(1, min(20000, int(body.get("w") or 0)))
        h = max(1, min(20000, int(body.get("h") or 0)))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="bad size") from exc
    await db.media_library_add(media_id, me["id"], name, w, h)
    return {"ok": True}


# Formularfelder: immer nur eine Erkennung gleichzeitig (CPU), Ergebnis bleibt beim Bild
_forms_sem = asyncio.Semaphore(1)


@app.get("/api/media/{media_id}/fields")
async def get_media_fields(media_id: str, force: int = 0, me: dict = Depends(get_current_person)) -> dict:
    """Ausfuellbare Felder (Text, Ankreuzen, Unterschrift) auf einem Arbeitsblatt-Bild."""
    if not media.valid_id(media_id):
        raise HTTPException(status_code=400, detail="bad id")
    if not forms.available():
        return {"ok": False, "fields": [], "reason": "unavailable"}
    async with _forms_sem:
        try:
            fields = await asyncio.get_event_loop().run_in_executor(None, forms.fields_for, media_id, bool(force))
        except Exception:  # noqa: BLE001
            return {"ok": False, "fields": [], "reason": "error"}
    if fields is None:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True, "fields": fields}


# ---- KI im Heft: Fragen zu einer markierten Stelle (Gemini, Schluessel bleibt hier) ----
_ai_sem = asyncio.Semaphore(2)


@app.get("/api/ai/status")
async def ai_status(me: dict = Depends(get_current_person)) -> dict:
    return {"ok": True, "configured": ai.configured(), "defaultModel": ai.DEFAULT_MODEL}


@app.get("/api/ai/models")
async def ai_models(me: dict = Depends(get_current_person)) -> dict:
    return {"ok": True, "models": await ai.models(with_ida=bool(me.get("isAdmin"))), "defaultModel": ai.DEFAULT_MODEL}


@app.post("/api/ai/ask")
async def ai_ask(request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    turns = body.get("turns")
    if not isinstance(turns, list) or not turns:
        raise HTTPException(status_code=400, detail="turns required")
    async with _ai_sem:
        res = await ai.ask(
            turns, body.get("model"), bool(body.get("json")), str(body.get("mode") or ""), allow_ida=bool(me.get("isAdmin"))
        )
    if not res.get("ok"):
        ai.log.info("KI-Anfrage fehlgeschlagen: %s %s", res.get("error"), str(res.get("detail"))[:200])
    return res


# Gedruckter Text (Tesseract): eigene Warteschlange, damit er nicht hinter den Feldern wartet
_text_sem = asyncio.Semaphore(1)


@app.get("/api/media/{media_id}/text")
async def get_media_text(media_id: str, force: int = 0, me: dict = Depends(get_current_person)) -> dict:
    """Textzeilen mit Woertern (0..1 im Bild) - fuer den Textmarker, der auf Text einrastet."""
    if not media.valid_id(media_id):
        raise HTTPException(status_code=400, detail="bad id")
    if not ocr_text.available():
        return {"ok": False, "lines": [], "reason": "unavailable"}
    async with _text_sem:
        try:
            lines = await asyncio.get_event_loop().run_in_executor(None, ocr_text.text_for, media_id, bool(force))
        except Exception:  # noqa: BLE001
            return {"ok": False, "lines": [], "reason": "error"}
    if lines is None:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True, "lines": lines}


@app.get("/api/media/{media_id}")
async def get_media(media_id: str) -> Response:
    blob = media.load_bytes(media_id)
    if blob is None:
        raise HTTPException(status_code=404, detail="not found")
    return Response(
        content=blob,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/api/boards/{board_id}/history")
async def board_history(board_id: str, me: dict = Depends(get_current_person)) -> dict:
    """Versionsverlauf: Abschnitte (wer, wann, wie viel) - neueste zuerst."""
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    return await db.history_groups(board_id)


@app.get("/api/boards/{board_id}/history/view")
async def board_history_view(board_id: str, upto: int, start: int = 0, me: dict = Depends(get_current_person)) -> dict:
    """Stand des Blatts nach Eintrag `upto`, dazu was im Abschnitt start..upto geaendert wurde."""
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    return await db.history_view(board_id, start or upto, upto)


@app.get("/api/boards/{board_id}/authors")
async def board_authors(board_id: str, me: dict = Depends(get_current_person)) -> dict:
    """Wer hat welchen Strich zuletzt geaendert (fuer die farbige Markierung)."""
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    board = await db.get_board(board_id)
    return {"authors": await db.stroke_authors(board_id), "owner": board.get("ownerId") if board else None}


@app.post("/api/boards/{board_id}/history/restore")
async def board_history_restore(board_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    if await db.board_role(me["id"], board_id) not in ("owner", "edit"):
        raise HTTPException(status_code=403, detail="read only")
    body = await _json_body(request)
    try:
        upto = int(body.get("upto"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="upto required") from exc
    res = await db.restore_version(board_id, upto, me["id"])
    # alle offenen Fenster laden das Blatt neu
    await manager.broadcast({"type": "board_reload"}, board_id=board_id)
    return {"ok": True, **res}


@app.get("/api/boards/{board_id}/snapshot")
async def board_snapshot(board_id: str, me: dict = Depends(get_current_person)) -> dict:
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    await db.center_notebook(board_id)
    board = await db.get_board(board_id)
    strokes = await db.load_all(board_id)
    return {"ok": True, "board": board, "strokes": strokes}


@app.post("/api/boards/{board_id}/strokes")
async def upsert_stroke(board_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    stroke = body.get("stroke")
    if not isinstance(stroke, dict) or not stroke.get("id"):
        raise HTTPException(status_code=400, detail="stroke required")
    role = await db.board_role(me["id"], board_id) or "edit"
    if not await _writable_ids(role, me["id"], [str(stroke["id"])]):
        raise HTTPException(status_code=403, detail="read only")
    allowed = await db.filter_owner_protected(board_id, me["id"], [str(stroke["id"])])
    if not allowed:
        return {"ok": True, "skipped": True}
    # Nachzuegler aus der Outbox: aelter als der Stand hier -> nicht ueberschreiben.
    # Ein Geraet hatte tagelang alte Lagen gespeichert und hat damit neuere Striche verschoben.
    ts = body.get("ts")
    if isinstance(ts, (int, float)) and ts > 0:
        last = await db.stroke_last_change(str(stroke["id"]))
        if last is not None and last > ts / 1000.0 + 1.0:
            return {"ok": True, "skipped": True, "stale": True}
    stroke["board_id"] = board_id
    await db.insert_stroke(stroke, me["id"])
    return {"ok": True}


@app.post("/api/boards/{board_id}/erase")
async def erase_board_strokes(board_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    body = await _json_body(request)
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    stroke_ids = [s for s in body.get("strokeIds", []) if s]
    role = await db.board_role(me["id"], board_id) or "edit"
    stroke_ids = await _writable_ids(role, me["id"], stroke_ids)
    stroke_ids = await db.filter_owner_protected(board_id, me["id"], stroke_ids)
    # veraltetes Loeschen aus der Outbox: Striche, die danach noch geaendert wurden, bleiben
    ts = body.get("ts")
    if isinstance(ts, (int, float)) and ts > 0 and stroke_ids:
        keep = []
        for sid in stroke_ids:
            last = await db.stroke_last_change(str(sid))
            if last is None or last <= ts / 1000.0 + 1.0:
                keep.append(sid)
        stroke_ids = keep
    if stroke_ids:
        await db.delete_strokes(stroke_ids, me["id"])
    return {"ok": True}


@app.get("/api/boards/{board_id}/export.sofianotes")
async def export_board_file(board_id: str, me: dict = Depends(get_current_person)) -> Response:
    """Ganzes Blatt als .sofianotes-Datei (zum Sichern, Weitergeben, wieder Importieren)."""
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    board = await db.get_board(board_id)
    strokes = await db.load_all(board_id)
    data = board_file.build(board, strokes)
    title = (board.get("title") or "Blatt").strip()
    safe = "".join(c if c.isalnum() or c in " -_()" else "_" for c in title).strip() or "Blatt"
    from urllib.parse import quote

    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename=\"blatt.sofianotes\"; filename*=UTF-8''{quote(safe)}.sofianotes"},
    )


@app.post("/api/import.sofianotes")
async def import_board_file(request: Request, me: dict = Depends(get_current_person)) -> dict:
    """Legt aus einer .sofianotes-Datei ein neues Blatt an (Body = Dateiinhalt)."""
    folder = request.query_params.get("folder") or None
    data = await request.body()
    try:
        parsed = board_file.parse(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _create_from_parsed(me["id"], parsed, folder)


async def _create_from_parsed(person_id: str, parsed: dict, folder: str | None) -> dict:
    """Neues Blatt aus einer gelesenen .sofianotes-Datei (Import oder Senden an jemanden)."""
    board = await db.create_board(person_id, parsed["title"], folder, None)
    if board is None:
        raise HTTPException(status_code=400, detail="unknown person")
    me = {"id": person_id}
    bid = board["id"]
    await db.set_board_paper(bid, parsed["paper"])
    nb = db.clean_notebook(parsed.get("notebook")) if parsed.get("notebook") else None
    if nb:
        await db.set_board_notebook(bid, nb)
    if parsed["refs"]:
        await db.set_board_refs(bid, parsed["refs"])
    if parsed["strokes"]:
        await db.insert_strokes(bid, parsed["strokes"])
    # War das Blatt einer Sofia-Hausaufgabe zugeordnet und sieht dieses Konto die Aufgabe
    # auch, wird die Zuordnung mit uebernommen - aber nur, wenn es dafuer noch kein Blatt gibt.
    homework = None
    hw_id = parsed.get("sofiaHomeworkId")
    if hw_id and sofia_sync.enabled():
        if hw_id in await db.homework_boards(me["id"]):
            homework = "exists"
        elif await sofia_sync.homework_get(me["id"], hw_id):
            await db.link_homework_board(me["id"], hw_id, bid)
            homework = "linked"
        else:
            homework = "no_access"
    return {"ok": True, "board": await db.get_board(bid), "strokes": len(parsed["strokes"]), "homework": homework}


def _safe_filename(title: str) -> str:
    return "".join(c if c.isalnum() or c in " -_()" else "_" for c in (title or "Blatt")).strip() or "Blatt"


@app.post("/api/boards/{board_id}/send")
async def send_board(board_id: str, request: Request, me: dict = Depends(get_current_person)) -> dict:
    """Blatt an andere Personen schicken - als eigene Kopie (sofianotes) oder als PDF.
    Keine Zusammenarbeit: Aenderungen danach bleiben getrennt."""
    if not await db.can_access(me["id"], board_id):
        raise HTTPException(status_code=404, detail="not found")
    body = await _json_body(request)
    fmt = body.get("format")
    known = {p["id"] for p in await db.people()}
    to = [str(t) for t in (body.get("to") or []) if str(t) in known and str(t) != me["id"]]
    if fmt not in ("pdf", "sofianotes") or not to:
        raise HTTPException(status_code=400, detail="format und Empfänger nötig")
    board = await db.get_board(board_id)
    strokes = await db.load_all(board_id)
    title = board.get("title") or "Blatt"
    if fmt == "pdf":
        pdf = goodnotes_export.build_board_pdf(board, strokes)
        for pid in to:
            meta = files.save(pdf, _safe_filename(title) + ".pdf", "application/pdf")
            await db.inbox_add(pid, me["id"], "pdf", title, file_id=meta["id"])
    else:
        data = board_file.build(board, strokes)
        for pid in to:
            parsed = board_file.parse(data)
            res = await _create_from_parsed(pid, parsed, None)
            await db.inbox_add(pid, me["id"], "board", title, board_id=res["board"]["id"])
    return {"ok": True, "sent": len(to)}


@app.get("/api/inbox")
async def get_inbox(me: dict = Depends(get_current_person)) -> dict:
    return await db.inbox_list(me["id"])


@app.post("/api/inbox/seen")
async def inbox_seen(me: dict = Depends(get_current_person)) -> dict:
    await db.inbox_seen(me["id"])
    return {"ok": True}


@app.delete("/api/inbox/{item_id}")
async def inbox_remove(item_id: int, me: dict = Depends(get_current_person)) -> dict:
    if not await db.inbox_remove(me["id"], item_id):
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True}


@app.get("/api/export.goodnotes")
async def download_goodnotes(board: str) -> FileResponse:
    if not await db.get_board(board):
        raise HTTPException(status_code=404, detail="not found")
    goodnotes_export.write_exports(await db.load_all(board))
    return FileResponse(
        goodnotes_export.GOODNOTES_PATH,
        media_type="application/octet-stream",
        filename="sofianotes.goodnotes",
    )


@app.get("/api/export.pdf")
async def download_pdf(
    board: str,
    pages: str = "",
    show: str = "",
    bg: int = 1,
    area: str = "",
    bp: str = "",
    me: dict = Depends(get_current_person),
) -> Response:
    if not await db.can_access(me["id"], board):
        raise HTTPException(status_code=404, detail="not found")
    b = await db.get_board(board)
    # pages=id1,id2: nur diese Notizbuch-Seiten (in der Seiten-Leiste ausgewaehlt)
    only = {p for p in (x.strip() for x in pages.split(",")) if p} or None
    # show=ink,marker,text,images: nur diese Arten; bg=0: ohne Vorlage/Linien/Kaestchen
    kinds = {k for k in (x.strip() for x in show.split(",")) if k in goodnotes_export.EXPORT_KINDS} if show else None
    # area=x0,y0,x1,y1: nur dieser Ausschnitt (bp: in dieser Board-Seite)
    box = None
    if area:
        try:
            vals = [float(v) for v in area.split(",")]
        except ValueError:
            raise HTTPException(status_code=400, detail="bad area") from None
        if len(vals) != 4 or not all(math.isfinite(v) for v in vals):
            raise HTTPException(status_code=400, detail="bad area")
        box = (vals[0], vals[1], vals[2], vals[3])
    pdf = goodnotes_export.build_board_pdf(b, await db.load_all(board), only, kinds, bool(bg), box, bp or None)
    from urllib.parse import quote

    name = _safe_filename(b.get("title") or "Blatt")
    nb_pages = ((b.get("notebook") or {}).get("pages") or []) if b else []
    if box:
        name += " - Ausschnitt"
    elif only and nb_pages:
        nums = [str(i + 1) for i, pg in enumerate(nb_pages) if str(pg.get("id")) in only]
        if nums:
            name += (" - Seite " if len(nums) == 1 else " - Seiten ") + ", ".join(nums[:12]) + (" ..." if len(nums) > 12 else "")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=\"blatt.pdf\"; filename*=UTF-8''{quote(name)}.pdf"},
    )


# Nacharbeiten nach Aenderungen (Export-Datei, Sofia-Loesung) gesammelt und verzoegert -
# nicht nach jedem einzelnen Strich, damit die Verbindung frei fuer neue Striche bleibt.
_after_change: dict[str, asyncio.Task] = {}


def _board_changed(board_id: str) -> None:
    t = _after_change.get(board_id)
    if t and not t.done():
        return

    async def later() -> None:
        await asyncio.sleep(1.5)
        _after_change.pop(board_id, None)
        try:
            await goodnotes_export.schedule_write(lambda: db.load_all(board_id))
            if sofia_sync.enabled():
                b = await db.get_board(board_id)
                if b and (b.get("sofiaHomeworkId") or (b.get("hwRegions") or {}).get("assigned")):
                    owner_settings = await db.person_settings(b["ownerId"])
                    if owner_settings["solutionMode"] == "auto":
                        sofia_sync.schedule_solution(board_id)
        except Exception:  # noqa: BLE001 - Nacharbeit darf die Verbindung nie stoeren
            pass

    _after_change[board_id] = asyncio.get_event_loop().create_task(later())


async def _extend_hw_regions(board_id: str, before: dict | None, nb: dict) -> None:
    regs = (before or {}).get("hwRegions") or {}
    if not regs.get("regions"):
        return
    old_ids = {pg.get("id") for pg in ((before or {}).get("notebook") or {}).get("pages", [])}
    pages = [pg.get("id") for pg in nb.get("pages", []) if not pg.get("boardOf")]
    changed = False
    regions = {k: list(v) for k, v in regs["regions"].items()}
    for i, pid in enumerate(pages):
        if not pid or pid in old_ids or i == 0:
            continue
        prev = pages[i - 1]
        for lst in regions.values():
            if any(r.get("kind") == "page" and r.get("pageId") == prev for r in lst) and not any(r.get("pageId") == pid for r in lst):
                lst.append({"kind": "page", "pageId": pid, "label": f"Seite {i + 1}"})
                changed = True
    if changed:
        await db.set_hw_regions(board_id, {**regs, "regions": regions})
        await manager.broadcast({"type": "hw_regions", "hwRegions": {**regs, "regions": regions}}, board_id=board_id)


async def _writable_ids(role: str, person: str, ids: list[str]) -> list[str]:
    """Welche Striche diese Person aendern/loeschen darf (nach Freigabe-Rolle)."""
    if role in ("owner", "edit"):
        return ids
    if role != "add":
        return []
    owners = await db.stroke_owners(ids)
    # neue Striche (noch nicht da) und eigene ja, fremde nein
    return [i for i in ids if i not in owners or owners[i] == person]


# ---- Freunde: wer ist online, in welchem Dokument, zuschauen ----------------
# Online = eine offene Verbindung zu einem Blatt oder ein Lebenszeichen der App in den letzten 75 s.
# Wer "Andere duerfen mir zuschauen" ausschaltet, zeigt nur "online" (kein Dokument, kein Zuschauen).
WATCH_PREF = "sofianotes-allow-watch"
ONLINE_SECONDS = 75
_last_seen: dict[str, float] = {}


async def _allows_watch(person_id: str) -> bool:
    prefs = (await db.person_prefs(person_id)).get("prefs") or {}
    return prefs.get(WATCH_PREF) != "0"


async def _may_watch(person_id: str, board_id: str) -> bool:
    """Zuschauen geht, solange jemand anderes das Blatt offen hat und es erlaubt."""
    hosts = {c.person_id for c in manager.clients_for(board_id) if not c.watch and c.person_id and c.person_id != person_id}
    for host in hosts:
        if await _allows_watch(host):
            return True
    return False


@app.post("/api/me/ping")
async def me_ping(me: dict = Depends(get_current_person)) -> dict:
    _last_seen[me["id"]] = time.time()
    return {"ok": True}


@app.get("/api/friends")
async def friends(me: dict = Depends(get_current_person)) -> dict:
    now = time.time()
    clients = [c for c in manager.all_clients() if not c.watch and c.person_id]
    out = []
    for p in await db.people():
        pid = p["id"]
        if pid == me["id"]:
            continue
        mine = [c for c in clients if c.person_id == pid]
        online = bool(mine) or now - _last_seen.get(pid, 0) < ONLINE_SECONDS
        doc = None
        allow = await _allows_watch(pid)
        if mine and allow:
            latest = max(mine, key=lambda c: c.since)
            board = await db.get_board(latest.board_id) if latest.board_id else None
            if board:
                doc = {"id": board["id"], "title": board.get("title") or "Unbenannte Skizze", "notebook": bool(board.get("notebook"))}
        out.append({"id": pid, "name": p.get("name") or "", "color": p.get("color"), "online": online, "doc": doc})
    out.sort(key=lambda f: (not f["online"], f["doc"] is None, (f["name"] or "").lower()))
    return {"people": out, "allowWatch": await _allows_watch(me["id"])}


@app.post("/api/boards/{board_id}/copy")
async def copy_board(board_id: str, me: dict = Depends(get_current_person)) -> dict:
    """Eigene Kopie eines Blatts (auch beim Zuschauen) - landet oben in der eigenen Bibliothek."""
    watching = any(c.watch for c in manager.clients_for(board_id, me["id"]))
    if not (watching or await db.can_access(me["id"], board_id)):
        raise HTTPException(status_code=404, detail="not found")
    board = await db.get_board(board_id)
    if not board:
        raise HTTPException(status_code=404, detail="not found")
    strokes = await db.load_all(board_id)
    parsed = board_file.parse(board_file.build(board, strokes))
    parsed["title"] = ("Kopie – " + (board.get("title") or "Blatt"))[:200]
    parsed["sofiaHomeworkId"] = None
    return await _create_from_parsed(me["id"], parsed, None)


async def _kick_watchers_of(person_id: str) -> None:
    """Zuschauen wurde ausgeschaltet: Zuschauer ohne eigenen Zugriff verlassen die Blaetter."""
    boards = {c.board_id for c in manager.all_clients() if c.person_id == person_id and not c.watch}
    for c in manager.all_clients():
        if c.watch and c.board_id in boards and not await _may_watch(c.person_id, c.board_id):
            if await db.can_access(c.person_id, c.board_id):
                continue
            try:
                await c.websocket.close(code=4403)
            except Exception:
                pass


# was "auf anderem Geraet zeigen" darf: nur Dateien aus Sofia (ueber Notes) und aus Notes selbst
_SHOW_URL = re.compile(r"^/api/(sofia/file\?u=%2Fuploads%2F|media/|files/)[^\s]*$")


# Eine feste Reihenfolge pro Blatt: Verteilen an die anderen, Speichern und Bestaetigung passieren
# fuer jede Aenderung zusammen. Sonst koennen zwei gleichzeitige Aenderungen am selben Strich bei den
# Geraeten in anderer Reihenfolge ankommen als in der Datenbank (jeder sieht dann etwas anderes).
_room_locks: dict[str, asyncio.Lock] = {}


def _room_lock(board_id: str) -> asyncio.Lock:
    lock = _room_locks.get(board_id)
    if lock is None:
        lock = _room_locks[board_id] = asyncio.Lock()
    return lock


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    board_id = websocket.query_params.get("board") or ""
    me = await get_current_person_ws(websocket)
    # Erst annehmen, dann mit eigenem Code schliessen: wird schon der Handshake
    # abgelehnt, sieht der Browser nur 1006 und versucht es endlos weiter.
    if me is None:
        await websocket.accept()
        await websocket.close(code=4401)
        return
    person = me["id"]
    # Zuschauen (Freunde): nur ansehen, auch ohne Freigabe - solange der andere es erlaubt
    watch = websocket.query_params.get("watch") == "1"
    allowed = await db.can_access(person, board_id) or (watch and await _may_watch(person, board_id))
    if not allowed:
        await websocket.accept()
        await websocket.close(code=4403)
        return
    await websocket.accept()
    client = manager.connect(websocket)
    client.person_id = person
    client.board_id = board_id
    client.watch = watch
    client.device = (websocket.query_params.get("dev") or "")[:20]
    client.color = (await db.person_color(person)) or color_for(person) or client.color
    client.role = "view" if watch else ((await db.board_role(person, board_id)) or "edit")

    # alte Notizbuecher einmalig auf mittige Seiten umstellen (Striche wandern mit);
    # andere offene Fenster laden dann neu, damit niemand mit alten Positionen weiterschreibt
    if await db.center_notebook(board_id):
        await manager.broadcast({"type": "board_reload"}, exclude=websocket, board_id=board_id)
    # Stand vor dem Laden lesen: kommt dazwischen etwas dazu, ist der gemerkte Stand hoechstens
    # zu alt (naechstes Mal wird alles geschickt) - nie zu neu
    # unter der Blatt-Sperre: keine Aenderung kann zwischen Laden und Senden rutschen
    async with _room_lock(board_id):
        rev = await db.board_srev(board_id)
        try:
            have_rev = int(websocket.query_params.get("rev") or -1)
        except ValueError:
            have_rev = -1
        unchanged = have_rev == rev
        strokes = [] if unchanged else await db.load_all(board_id)
        board = await db.get_board(board_id)
        await websocket.send_json(
            {
                "type": "init",
                "clientId": client.id,
                "color": client.color,
                "personId": person,
                "role": client.role,
                "board": board,
                "strokes": strokes,
                "rev": rev,
                "unchanged": unchanged,
            }
        )
    await manager.broadcast(
        {"type": "presence_join", "id": client.id, "color": client.color},
        exclude=websocket,
        board_id=board_id,
    )
    if watch:
        await manager.broadcast(
            {"type": "watch_join", "id": client.id, "person": person, "name": me.get("name") or ""},
            exclude=websocket,
            board_id=board_id,
        )

    try:
        while True:
            msg = await websocket.receive_json()
            msg_type = msg.get("type")
            persist_changed = False
            room = client.board_id
            # Nur ansehen: nichts aendern (Cursor ist ok)
            if client.role == "view" and msg_type in ("stroke_start", "stroke_points", "stroke_end", "stroke_replace", "stroke_move", "erase", "text_live"):
                if msg_type in ("stroke_end", "stroke_move", "erase"):
                    await websocket.send_json({"type": "board_reload"})
                continue

            if msg_type == "ping":
                # Herzschlag: das Geraet merkt so eine haengende Verbindung und baut sie neu auf
                await websocket.send_json({"type": "pong"})
                continue

            if msg_type == "cursor":
                await manager.broadcast(
                    {
                        "type": "cursor",
                        "id": client.id,
                        "color": client.color,
                        "person": client.person_id,
                        "x": msg.get("x"),
                        "y": msg.get("y"),
                        "tool": msg.get("tool"),
                        "size": msg.get("size"),
                        # offene Board-Seite (Notizbuch) - zum Hinspringen und richtigen Anzeigen
                        "bp": msg.get("bp") if isinstance(msg.get("bp"), str) else None,
                    },
                    exclude=websocket,
                    board_id=room,
                )

            elif msg_type == "devices":
                # Zweites Geraet: wer sitzt am selben Blatt, und wo sind meine anderen Geraete?
                found = []
                for other in manager.all_clients():
                    if other.websocket is websocket or other.watch or not other.person_id:
                        continue
                    here = other.board_id == room
                    if not here and other.person_id != person:
                        continue
                    found.append({"id": other.id, "person": other.person_id, "device": other.device, "here": here, "mine": other.person_id == person})
                await websocket.send_json({"type": "devices", "list": found})

            elif msg_type == "device_open":
                # ein Blatt auf einem anderen Geraet gross oeffnen (eigenes Geraet oder jemand am selben Blatt)
                target_id = msg.get("target")
                open_id = str(msg.get("board") or "")
                target = next((c for c in manager.all_clients() if c.id == target_id), None)
                if target is None or not open_id or not (target.board_id == room or target.person_id == person):
                    await websocket.send_json({"type": "device_open_failed", "reason": "gone"})
                    continue
                if not await db.can_access(person, open_id) or not await db.can_access(target.person_id, open_id):
                    await websocket.send_json({"type": "device_open_failed", "reason": "access"})
                    continue
                try:
                    await target.websocket.send_json(
                        {
                            "type": "device_open",
                            "from": client.id,
                            "person": person,
                            "board": open_id,
                            "title": str(msg.get("title") or "")[:120],
                            # Heft: diese Seite dort aufschlagen (enter = Board-Seite gleich oeffnen)
                            "page": str(msg.get("page") or "")[:64],
                            "enter": bool(msg.get("enter")),
                        }
                    )
                except Exception:
                    await websocket.send_json({"type": "device_open_failed", "reason": "gone"})
                    continue
                await websocket.send_json({"type": "device_open_sent", "target": target_id})

            elif msg_type == "device_show":
                # Aufgabe, Material oder eine Datei (z. B. eine Loesung) auf einem anderen Geraet gross zeigen
                target_id = msg.get("target")
                target = next((c for c in manager.all_clients() if c.id == target_id), None)
                if target is None or not (target.board_id == room or target.person_id == person):
                    await websocket.send_json({"type": "device_open_failed", "reason": "gone"})
                    continue
                raw_items = msg.get("items") if isinstance(msg.get("items"), list) else [msg]
                items = []
                for it in raw_items[:40]:
                    if not isinstance(it, dict):
                        continue
                    url = str(it.get("url") or "")
                    if not _SHOW_URL.match(url):
                        continue
                    items.append({"url": url, "kind": "pdf" if it.get("kind") == "pdf" else "image", "name": str(it.get("name") or "")[:160]})
                text = str(msg.get("text") or "")[:4000]
                if not items and not text:
                    await websocket.send_json({"type": "device_open_failed", "reason": "url"})
                    continue
                try:
                    await target.websocket.send_json(
                        {
                            "type": "device_show",
                            "from": client.id,
                            "person": person,
                            "title": str(msg.get("title") or msg.get("name") or "")[:160],
                            "text": text,
                            "items": items,
                        }
                    )
                except Exception:
                    await websocket.send_json({"type": "device_open_failed", "reason": "gone"})
                    continue
                await websocket.send_json({"type": "device_open_sent", "target": target_id})

            elif msg_type == "text_live":
                # Text, der gerade getippt wird: nur weiterreichen, nicht speichern
                # (gespeichert wird wie bisher per stroke_move, wenn das Feld geschlossen wird)
                payload = {"type": "text_live", "id": client.id, "color": client.color, "person": client.person_id, "editId": msg.get("editId")}
                for key in ("stroke", "cell", "caret", "done", "prev", "sync"):
                    if key in msg:
                        payload[key] = msg[key]
                await manager.broadcast(payload, exclude=websocket, board_id=room)

            elif msg_type == "stroke_start":
                stroke_id = msg.get("strokeId")
                if not stroke_id:
                    continue
                entry = {
                    "id": stroke_id,
                    "tool": msg.get("tool", "pen"),
                    "color": msg.get("color", "#000000"),
                    "size": msg.get("size", 4),
                    "points": list(msg.get("points", [])),
                    "board_id": room,
                }
                if isinstance(msg.get("extra"), dict):
                    entry["extra"] = msg.get("extra")
                client.in_progress[stroke_id] = entry
                start_msg = {
                    "type": "stroke_start",
                    "id": client.id,
                    "strokeId": stroke_id,
                    "tool": entry["tool"],
                    "color": entry["color"],
                    "size": entry["size"],
                    "points": entry["points"],
                    "author": person,
                }
                # extra traegt u. a. boardPage: ohne sie zeigen die anderen den Strich im Heft
                # statt auf dem Board (Board-Seiten haben eigene Koordinaten)
                if "extra" in entry:
                    start_msg["extra"] = entry["extra"]
                await manager.broadcast(start_msg, exclude=websocket, board_id=room)

            elif msg_type == "stroke_points":
                stroke_id = msg.get("strokeId")
                entry = client.in_progress.get(stroke_id)
                new_points = msg.get("points", [])
                if entry is not None:
                    entry["points"].extend(new_points)
                await manager.broadcast(
                    {
                        "type": "stroke_points",
                        "id": client.id,
                        "strokeId": stroke_id,
                        "points": new_points,
                    },
                    exclude=websocket,
                    board_id=room,
                )

            elif msg_type == "stroke_end":
                stroke_id = msg.get("strokeId")
                if client.role == "add" and stroke_id and not await _writable_ids("add", person, [stroke_id]):
                    client.in_progress.pop(stroke_id, None)
                    await websocket.send_json({"type": "board_reload"})
                    continue
                entry = client.in_progress.pop(stroke_id, None)
                seq = msg.get("seq")
                extra = msg.get("extra")
                if entry is not None and extra is not None:
                    entry["extra"] = extra
                # erst an die anderen Geraete, dann in die Datenbank (schnellere Live-Anzeige) -
                # zusammen unter der Blatt-Sperre, damit alle dieselbe Reihenfolge sehen
                end_msg = {"type": "stroke_end", "id": client.id, "strokeId": stroke_id}
                end_extra = extra if isinstance(extra, dict) else (entry.get("extra") if entry is not None else None)
                if isinstance(end_extra, dict):
                    end_msg["extra"] = end_extra
                async with _room_lock(room):
                    await manager.broadcast(end_msg, exclude=websocket, board_id=room)
                    if entry is not None and len(entry["points"]) >= 1:
                        entry["board_id"] = room
                        rb, ra = await db.insert_stroke(entry, person)
                        persist_changed = True
                        if seq is not None:
                            await websocket.send_json({"type": "ack", "seq": seq, "rb": rb, "ra": ra})
                    elif seq is not None:
                        # Anfang des Strichs fehlt (Verbindung war weg): Geraet schickt ihn ganz
                        await websocket.send_json({"type": "ack", "seq": seq, "missing": True})

            elif msg_type == "stroke_replace":
                stroke_id = msg.get("strokeId")
                entry = client.in_progress.get(stroke_id)
                new_points = msg.get("points", [])
                extra = msg.get("extra")
                if entry is not None:
                    entry["points"] = new_points
                    if extra is not None:
                        entry["extra"] = extra
                payload = {
                    "type": "stroke_replace",
                    "id": client.id,
                    "strokeId": stroke_id,
                    "points": new_points,
                }
                if extra is not None:
                    payload["extra"] = extra
                await manager.broadcast(payload, exclude=websocket, board_id=room)

            elif msg_type == "stroke_move":
                stroke = msg.get("stroke")
                seq = msg.get("seq")
                if stroke and stroke.get("id") and client.role == "add" and not await _writable_ids("add", person, [stroke["id"]]):
                    if seq is not None:
                        await websocket.send_json({"type": "ack", "seq": seq, "rejected": True})
                    await websocket.send_json({"type": "board_reload"})
                    continue
                if stroke and stroke.get("id"):
                    stroke["board_id"] = room
                    async with _room_lock(room):
                        await manager.broadcast(
                            {"type": "stroke_move", "id": client.id, "stroke": stroke},
                            exclude=websocket,
                            board_id=room,
                        )
                        rb, ra = await db.insert_stroke(stroke, person)
                        persist_changed = True
                        if seq is not None:
                            await websocket.send_json({"type": "ack", "seq": seq, "rb": rb, "ra": ra})

            elif msg_type == "stroke_abort":
                stroke_id = msg.get("strokeId")
                client.in_progress.pop(stroke_id, None)
                await manager.broadcast(
                    {"type": "stroke_abort", "id": client.id, "strokeId": stroke_id},
                    exclude=websocket,
                    board_id=room,
                )

            elif msg_type == "erase":
                stroke_ids = [s for s in msg.get("strokeIds", []) if s]
                seq = msg.get("seq")
                allowed = await _writable_ids(client.role, person, stroke_ids)
                if len(allowed) != len(stroke_ids):
                    if seq is not None:
                        await websocket.send_json({"type": "ack", "seq": seq, "rejected": True})
                        seq = None
                    await websocket.send_json({"type": "board_reload"})
                stroke_ids = allowed
                if stroke_ids:
                    async with _room_lock(room):
                        await manager.broadcast(
                            {"type": "erase", "id": client.id, "strokeIds": stroke_ids},
                            exclude=websocket,
                            board_id=room,
                        )
                        rb, ra = await db.delete_strokes(stroke_ids, person, room)
                        persist_changed = True
                        if seq is not None:
                            await websocket.send_json({"type": "ack", "seq": seq, "rb": rb, "ra": ra})
                elif seq is not None:
                    await websocket.send_json({"type": "ack", "seq": seq})

            if persist_changed:
                _board_changed(room)

    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)
        # Blatt verlassen: anstehende Loesung gleich hochladen statt zu warten
        if sofia_sync.solution_pending(board_id):
            sofia_sync.schedule_solution(board_id, delay=3)
        await manager.broadcast({"type": "presence_leave", "id": client.id}, board_id=board_id)
        if client.watch:
            await manager.broadcast({"type": "watch_leave", "id": client.id, "person": person, "name": me.get("name") or ""}, board_id=board_id)


# Experimentell: Handschrift-Modell fuer die Erkennung direkt auf dem Geraet (zu gross fuers Repo,
# liegt deshalb in data/models; fehlt es, antwortet der Pfad mit 404 und die App laesst den Schalter aus)
LOCAL_OCR_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "models" / "trocr-de-small"


@app.get("/api/local-ocr-model")
async def local_ocr_model_info() -> dict:
    """Ob das Modell da ist und welche Fassung: aendert sich eine Datei, aendert sich die Kennung,
    und die Geraete laden es beim naechsten Start neu."""
    base = LOCAL_OCR_DIR
    if not (base / "config.json").is_file():
        return {"available": False}
    files = sorted(p for p in base.rglob("*") if p.is_file())
    total = 0
    sig = []
    for p in files:
        st = p.stat()
        total += st.st_size
        sig.append(f"{p.relative_to(base)}:{st.st_size}:{int(st.st_mtime)}")
    version = hashlib.sha1("|".join(sig).encode()).hexdigest()[:12]
    return {"available": True, "version": version, "bytes": total}


@app.get("/models/trocr-de-small/{file_path:path}")
async def local_ocr_model(file_path: str) -> Response:
    base = LOCAL_OCR_DIR.resolve()
    target = (base / file_path).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(target, headers={"Cache-Control": "public, max-age=604800"})


app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
