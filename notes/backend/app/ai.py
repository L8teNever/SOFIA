"""KI im Heft: Fragen zu einer markierten Stelle beantworten, Blaetter ausfuellen.

Zwei Quellen: Gemini (eigener Schluessel) und - nur fuer Admins - die Modelle der IDA-Accounts
(Claude, Antigravity) ueber IDA (IDA_URL + NOTES_IDA_TOKEN, /api/v1/ext/notes). IDA-Modelle
tragen hier das Praefix "ida:".

Der Schluessel bleibt hier auf dem Server (GEMINI_API_KEY) und geht nie an den Browser.
Bild und Text der Markierung kommen vom Geraet, die Antwort geht zurueck. Ohne httpx -
das Notes-Venv hat es nicht - also urllib in einem Thread, wie in cloudflare_ocr.py.
Bei 429/503 wird kurz gewartet und zuletzt das Ersatzmodell versucht (wie in Sofias
gemini_client.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger("sofianotes.ai")

API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-2.5-flash"
FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "").strip()
BASE = "https://generativelanguage.googleapis.com/v1beta"
TIMEOUT_SEC = 150  # Modelle mit Denkschritten brauchen bei Bildern auch mal 30-60 s
MAX_IMAGE_CHARS = 8_000_000  # ~6 MB Bild als data-URI
MAX_TEXT_CHARS = 30_000
RETRY_STATUS = (429, 500, 502, 503, 504)
MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
IDA_PREFIX = "ida:"
IDA_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")
IDA_URL = os.environ.get("IDA_URL", "").strip().rstrip("/")
IDA_TOKEN = os.environ.get("NOTES_IDA_TOKEN", "").strip()
IDA_TIMEOUT_SEC = 240  # Claude ueber die CLI startet langsamer als Gemini direkt

_models_cache: dict[str, Any] = {"at": 0.0, "list": []}
_ida_cache: dict[str, Any] = {"at": 0.0, "list": []}


def configured() -> bool:
    return bool(API_KEY) or ida_configured()


def ida_configured() -> bool:
    return bool(IDA_URL and IDA_TOKEN)


def is_ida(model: str | None) -> bool:
    return str(model or "").startswith(IDA_PREFIX)


def _ida_request(path: str, body: dict | None = None, timeout: float = 15) -> dict:
    req = urllib.request.Request(
        f"{IDA_URL}/api/v1/ext/notes/{path}",
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {IDA_TOKEN}"},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _ida_models_sync() -> list[dict[str, str]]:
    now = time.time()
    if _ida_cache["list"] and now - _ida_cache["at"] < 600:
        return _ida_cache["list"]
    try:
        data = _ida_request("models")
    except Exception as err:  # noqa: BLE001
        log.info("IDA-Modelle nicht abrufbar: %s", err)
        return _ida_cache["list"] or []
    out = []
    for m in data.get("models") or []:
        mid = str(m.get("id") or "")
        if mid and IDA_MODEL_RE.match(mid):
            out.append({"id": IDA_PREFIX + mid, "label": str(m.get("label") or mid) + " (IDA)", "group": "IDA"})
    _ida_cache.update({"at": now, "list": out})
    return out


def _request(path: str, body: dict | None = None, method: str = "GET") -> dict:
    url = f"{BASE}/{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "x-goog-api-key": API_KEY},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _models_sync() -> list[dict[str, str]]:
    now = time.time()
    if _models_cache["list"] and now - _models_cache["at"] < 3600:
        return _models_cache["list"]
    out: list[dict[str, str]] = []
    try:
        data = _request("models?pageSize=200")
    except Exception as err:  # noqa: BLE001
        log.warning("Modell-Liste nicht abrufbar: %s", err)
        return _models_cache["list"] or []
    for m in data.get("models") or []:
        name = str(m.get("name") or "").split("/")[-1]
        if not name or "generateContent" not in (m.get("supportedGenerationMethods") or []):
            continue
        # Alte Spezialmodelle (Einbettungen, Bildgenerierung) gehoeren nicht in die Liste
        if any(w in name for w in ("embedding", "aqa", "imagen", "veo", "tts", "native-audio", "image")):
            continue
        out.append({"id": name, "label": str(m.get("displayName") or name)})
    # nur die Gemini-Modelle anbieten (Forschungs-/Agenten-Modelle passen hier nicht)
    gem = [m for m in out if m["id"].startswith("gemini")]
    out = gem or out
    out.sort(key=lambda x: x["id"])
    _models_cache.update({"at": now, "list": out})
    return out


async def models(with_ida: bool = False) -> list[dict[str, str]]:
    loop = asyncio.get_event_loop()
    out: list[dict[str, str]] = []
    if API_KEY:
        out += [{**m, "group": "Gemini"} for m in await loop.run_in_executor(None, _models_sync)]
    if with_ida and ida_configured():
        out += await loop.run_in_executor(None, _ida_models_sync)
    return out


def _valid_model(model: str | None) -> str:
    m = (model or "").strip()
    return m if m and MODEL_RE.match(m) else DEFAULT_MODEL


def _ida_ask_sync(turns: list[dict[str, Any]], model: str, want_json: bool, system: str) -> dict:
    sent = []
    image_done = False
    # IDA nimmt ein Bild pro Anfrage: das neueste (aktuelle Seite bzw. die Markierung)
    for t in reversed(turns[-12:]):
        turn = {"role": "model" if t.get("role") == "model" else "user", "text": str(t.get("text") or "")[:MAX_TEXT_CHARS]}
        img = t.get("image")
        if not image_done and isinstance(img, str) and img.startswith("data:image/") and len(img) <= MAX_IMAGE_CHARS:
            turn["image"] = img
            image_done = True
        if turn["text"] or turn.get("image"):
            sent.append(turn)
    sent.reverse()
    if not sent:
        return {"ok": False, "error": "empty_prompt"}
    sys_text = system
    if want_json:
        sys_text += "\nAntworte ausschliesslich mit dem JSON-Objekt, ohne Codeblock und ohne Text davor oder danach."
    try:
        data = _ida_request("ask", {"model": model[len(IDA_PREFIX):], "system": sys_text, "turns": sent}, IDA_TIMEOUT_SEC)
    except urllib.error.HTTPError as err:
        return {"ok": False, "error": "api", "detail": f"IDA {err.code}", "status": err.code}
    except Exception as err:  # noqa: BLE001
        return {"ok": False, "error": "network", "detail": "IDA nicht erreichbar: " + str(err)[:150]}
    if not data.get("ok"):
        err = str(data.get("error") or "api")
        why = {"limit": "Limit der IDA-Accounts erreicht", "no_account": "kein angemeldeter IDA-Account fuer dieses Modell",
               "unknown_model": "IDA kennt das Modell nicht"}.get(err, str(data.get("detail") or err))
        return {"ok": False, "error": "api", "detail": why, "status": 429 if err == "limit" else None}
    return {"ok": True, "text": str(data.get("text") or "").strip(), "model": model}


SYSTEM = (
    "Du hilfst Simon, einem Schueler am Berufskolleg Technik, direkt in seinem digitalen Heft.\n"
    "Er markiert eine Stelle (Handschrift, gedruckten Text, ein Bild oder eine Aufgabe) und fragt dazu.\n"
    "Regeln:\n"
    "- Antworte auf Deutsch, locker und per Du, ohne Floskeln.\n"
    "- Fasse dich kurz: nur so lang wie noetig, kein Vorgeplaenkel.\n"
    "- Das Bild zeigt die markierte Stelle. Beziehe dich darauf.\n"
    "- Sollst du Text schreiben oder verbessern, gib nur den Text aus, ohne Erklaerung drumherum.\n"
    "- Rechnungen: zeige den Rechenweg kurz in einzelnen Schritten.\n"
    "- Bist du dir nicht sicher, sag das statt zu raten.\n"
    "- Kein Markdown mit # oder **.\n"
    + "- Mathe (Formeln, Hochzahlen, Brueche, Wurzeln, Indizes, griechische Buchstaben) immer als LaTeX: im Satz $...$, "
    "eigene Formelzeilen $$...$$ (z. B. $x^2$, $\\frac{a}{b}$, $\\sqrt{x}$). Der Chat zeigt das als echte Formel an."
)


FILL_SYSTEM = (
    "Du fuellst fuer einen Schueler ein Arbeitsblatt in seinem digitalen Heft aus.\n"
    "Du bekommst das Bild der Seite (leere Felder pink umrandet und nummeriert) und eine Liste der Felder mit Nummer und Lage.\n"
    "Antworte NUR mit JSON in genau dieser Form:\n"
    '{"fills": [{"field": 0, "text": "..."}], "note": "kurzer Hinweis oder leer"}\n'
    "Regeln:\n"
    "- Nur Felder ausfuellen, zu denen du die Antwort wirklich kennst. Lieber weniger.\n"
    "- Felder, in denen schon etwas steht, nicht nochmal ausfuellen.\n"
    "- Antworten auf Deutsch und kurz: sie muessen in die Zeile passen.\n"
    "- Ankreuzfelder: 'x' als Text, wenn angekreuzt werden soll.\n"
    "- Keine Erklaerung drumherum, kein Markdown.\n"
    "- Mathe im Feldtext ohne LaTeX, mit normalen Zeichen: x², ½, √(2), ·, ≤."
)


CHAT_SYSTEM = (
    SYSTEM.split("Regeln:")[0]
    + "Er kann auch Auftraege geben wie 'fuell Aufgabe 2 aus', 'mach weiter' oder 'pruef das'. Dann bekommst du ein Bild der Seite:\n"
    "leere Felder sind pink umrandet und nummeriert, die Liste der Felder steht im Text.\n"
    "Antworte IMMER nur mit JSON in genau dieser Form:\n"
    '{"antwort": "dein Text an Simon", "fills": [{"field": 0, "text": "..."}]}\n'
    "Regeln:\n"
    "- 'fills' nur, wenn Simon will, dass du etwas eintraegst/ausfuellst/weitermachst - und nur Felder aus der Liste. Sonst leere Liste.\n"
    "- Nur Felder ausfuellen, zu denen du die Antwort wirklich kennst. Felder, in denen schon etwas steht, nicht.\n"
    "- Feldtexte kurz, damit sie in die Zeile passen. Ankreuzfelder: 'x'.\n"
    "- Soll er pruefen/kontrollieren: sag in 'antwort' klar, was stimmt und was falsch ist (mit Nummer/Aufgabe).\n"
    "- 'antwort': Deutsch, locker per Du, kurz, ohne Floskeln, kein Markdown mit # oder **. Rechnungen mit kurzem Rechenweg.\n"
    "- Mathe in 'antwort' als LaTeX: im Satz $...$, eigene Formelzeilen $$...$$ (Backslashes im JSON verdoppeln). Der Chat zeigt das als echte Formel an.\n"
    "- Mathe in 'fills' ohne LaTeX, mit normalen Zeichen: x², ½, √(2), ·.\n"
    "- Bist du dir nicht sicher, sag das statt zu raten."
)


def _parts_for(turn: dict[str, Any]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    img = turn.get("image")
    if isinstance(img, str) and img.startswith("data:image/") and len(img) <= MAX_IMAGE_CHARS:
        head, _, b64 = img.partition(",")
        mime = head[5:].split(";")[0] or "image/jpeg"
        if b64:
            parts.append({"inline_data": {"mime_type": mime, "data": b64}})
    text = str(turn.get("text") or "")[:MAX_TEXT_CHARS]
    if text:
        parts.append({"text": text})
    return parts


def _ask_sync(contents: list[dict[str, Any]], model: str, want_json: bool = False, system: str | None = None) -> dict:
    cfg: dict[str, Any] = {"temperature": 0.4, "maxOutputTokens": 4096}
    if want_json:
        cfg["temperature"] = 0.2
        cfg["maxOutputTokens"] = 8192
        cfg["responseMimeType"] = "application/json"
    body = {
        "systemInstruction": {"parts": [{"text": system or (FILL_SYSTEM if want_json else SYSTEM)}]},
        "contents": contents,
        "generationConfig": cfg,
    }
    tries = [model] + ([FALLBACK_MODEL] if FALLBACK_MODEL and FALLBACK_MODEL != model else [])
    last_err = "unknown"
    for mi, m in enumerate(tries):
        for attempt in range(3):
            try:
                data = _request(f"models/{m}:generateContent", body, "POST")
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", "replace")[:400]
                last_err = f"{err.code}: {detail}"
                if err.code in RETRY_STATUS and attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if err.code in RETRY_STATUS and mi < len(tries) - 1:
                    break  # naechstes Modell
                return {"ok": False, "error": "api", "detail": last_err, "status": err.code}
            except Exception as err:  # noqa: BLE001
                last_err = str(err)[:200]
                if attempt < 2:
                    time.sleep(1.0)
                    continue
                return {"ok": False, "error": "network", "detail": last_err}
            cand = (data.get("candidates") or [{}])[0]
            text = "".join(p.get("text") or "" for p in (cand.get("content") or {}).get("parts") or [])
            if not text.strip():
                reason = cand.get("finishReason") or (data.get("promptFeedback") or {}).get("blockReason")
                return {"ok": False, "error": "empty", "detail": str(reason or "")}
            return {"ok": True, "text": text.strip(), "model": m}
    return {"ok": False, "error": "api", "detail": last_err}


async def ask(turns: list[dict[str, Any]], model: str | None = None, want_json: bool = False, mode: str = "", allow_ida: bool = False) -> dict:
    """turns: [{role: 'user'|'model', text, image?}] - neuester Eintrag zuletzt.
    mode "chat": die Antwort ist JSON {antwort, fills} - die KI kann im Gespraech Felder ausfuellen."""
    system = CHAT_SYSTEM if mode == "chat" else (FILL_SYSTEM if want_json else SYSTEM)
    want_json = want_json or mode == "chat"
    loop = asyncio.get_event_loop()
    if is_ida(model):
        if not allow_ida:
            return {"ok": False, "error": "forbidden", "detail": "IDA-Modelle nur fuer Admins"}
        if not ida_configured():
            return {"ok": False, "error": "not_configured"}
        m = str(model)
        if not IDA_MODEL_RE.match(m[len(IDA_PREFIX):]):
            return {"ok": False, "error": "bad_model"}
        return await loop.run_in_executor(None, _ida_ask_sync, turns, m, want_json, system)
    if not API_KEY:
        return {"ok": False, "error": "not_configured"}
    contents = []
    for t in turns[-12:]:
        parts = _parts_for(t)
        if not parts:
            continue
        contents.append({"role": "model" if t.get("role") == "model" else "user", "parts": parts})
    if not contents:
        return {"ok": False, "error": "empty_prompt"}
    return await loop.run_in_executor(None, _ask_sync, contents, _valid_model(model), want_json, system)
