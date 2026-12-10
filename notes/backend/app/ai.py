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
    "Du bist die KI in Sofia Notes, dem digitalen Heft eines Schuelers (Name, Datum, Heft/Blatt, Seite, "
    "Hausaufgabe und erkannter Text stehen jeweils im Block [Kontext] - nutze das, sag aber nicht jedes Mal, was da steht).\n"
    "Er markiert Stellen (Handschrift, gedruckten Text, Bilder, Aufgaben) oder zeigt dir die offene Seite und fragt dazu.\n"
    "Regeln:\n"
    "- Antworte auf Deutsch, locker und per Du, ohne Floskeln. Sprich ihn hoechstens mal mit Vornamen an.\n"
    "- Fasse dich kurz: nur so lang wie noetig, kein Vorgeplaenkel.\n"
    "- Beziehe dich auf das Bild und den Kontext (Fach, Aufgabenstellung). Gehoert die Seite zu einer Hausaufgabe, denk an deren Aufgabenstellung.\n"
    "- Sollst du Text schreiben oder verbessern, gib nur den Text aus, ohne Erklaerung drumherum.\n"
    "- Rechnungen: zeige den Rechenweg kurz in einzelnen Schritten.\n"
    "- Bist du dir nicht sicher, sag das statt zu raten.\n"
    "- Kein Markdown mit # oder **.\n"
    "- Mathe (Formeln, Hochzahlen, Brueche, Wurzeln, Indizes, griechische Buchstaben) immer als LaTeX: im Satz $...$, "
    "eigene Formelzeilen $$...$$ (z. B. $x^2$, $\\frac{a}{b}$, $\\sqrt{x}$). Der Chat zeigt das als echte Formel an."
)

# Gemeinsame Regeln fuer selbst gefundene Luecken (Fill und Chat)
_NEU_RULES = (
    "- 'neu': Luecken, die NICHT in der Feldliste stehen, die du aber selbst auf dem Bild siehst und die eindeutig "
    "ausgefuellt werden sollen: leere Schreiblinien, Unterstriche ___, leere Kaestchen/Tabellenzellen, freie Stelle nach "
    "einer Frage, nach 'Name:' oder nach '='. Lage als box [ymin, xmin, ymax, xmax] in 0-1000 des Bildes (Skala am Rand), "
    "die Box umfasst nur die freie Stelle, bei einer Linie die Flaeche direkt ueber der Linie. Wenn moeglich 'nach' = die "
    "gedruckten Woerter direkt links davor (z. B. 'Name:' oder '3 + 4 ='). 'art' = 'text' oder 'check'.\n"
    "- Auf einer freien/leeren Heftseite ohne solche Luecken: 'neu' bleibt leer. Nichts auf gedruckten Text legen.\n"
)

FILL_SYSTEM = (
    "Du fuellst fuer einen Schueler ein Arbeitsblatt in seinem digitalen Heft aus.\n"
    "Du bekommst das Bild der Seite (erkannte leere Felder pink umrandet und nummeriert, am Rand eine Skala 0-1000), "
    "eine Liste der erkannten Felder und einen [Kontext] (Fach, Aufgabenstellung, erkannter Text).\n"
    "Antworte NUR mit JSON in genau dieser Form:\n"
    '{"fills": [{"field": 0, "text": "..."}], "neu": [{"box": [ymin, xmin, ymax, xmax], "nach": "Woerter davor", "art": "text", "text": "..."}], "note": "kurzer Hinweis oder leer"}\n'
    "Regeln:\n"
    "- 'fills': nur Felder aus der Liste, zu denen du die Antwort wirklich kennst. Lieber weniger.\n"
    + _NEU_RULES
    + "- Felder/Stellen, in denen schon etwas steht, nicht nochmal ausfuellen.\n"
    "- Antworten auf Deutsch und kurz: sie muessen in die Zeile passen.\n"
    "- Ankreuzfelder: 'x' als Text, wenn angekreuzt werden soll.\n"
    "- Keine Erklaerung drumherum, kein Markdown.\n"
    "- Mathe im Feldtext ohne LaTeX, mit normalen Zeichen: x², ½, √(2), ·, ≤."
)


CHAT_SYSTEM = (
    SYSTEM.split("Regeln:")[0]
    + "Er kann auch Auftraege geben wie 'fuell Aufgabe 2 aus', 'schreib das in die Luecke', 'mach weiter' oder 'pruef das'. "
    "Dazu bekommst du ein Bild der sichtbaren Seite (erkannte leere Felder pink umrandet und nummeriert, Skala 0-1000 am Rand) "
    "und die Liste der erkannten Felder.\n"
    "Antworte IMMER nur mit JSON in genau dieser Form:\n"
    '{"antwort": "dein Text an ihn", "fills": [{"field": 0, "text": "..."}], "neu": [{"box": [ymin, xmin, ymax, xmax], "nach": "Woerter davor", "art": "text", "text": "..."}]}\n'
    "Regeln:\n"
    "- 'fills' und 'neu' nur, wenn er will, dass du etwas eintraegst/ausfuellst/weitermachst. Sonst beide leer.\n"
    "- 'fills': nur Felder aus der Liste, zu denen du die Antwort wirklich kennst. Felder, in denen schon etwas steht, nicht.\n"
    + _NEU_RULES
    + "- Feldtexte kurz, damit sie in die Zeile passen. Ankreuzfelder: 'x'.\n"
    "- Soll er pruefen/kontrollieren: sag in 'antwort' klar, was stimmt und was falsch ist (mit Nummer/Aufgabe).\n"
    "- 'antwort': Deutsch, locker per Du, kurz, ohne Floskeln, kein Markdown mit # oder **. Rechnungen mit kurzem Rechenweg.\n"
    "- Mathe in 'antwort' als LaTeX: im Satz $...$, eigene Formelzeilen $$...$$ (Backslashes im JSON verdoppeln). Der Chat zeigt das als echte Formel an.\n"
    "- Mathe in 'fills'/'neu' ohne LaTeX, mit normalen Zeichen: x², ½, √(2), ·.\n"
    "- Bist du dir nicht sicher, sag das statt zu raten.\n"
    "- Andere Seiten des Hefts: Im [Kontext] steht, welche Seite offen ist und wie viele es gibt. Brauchst du eine andere Seite, "
    "um gut zu antworten (er spricht z. B. von Seite 12, der Aufgabe von vorhin oder einer Seite davor), antworte NUR mit "
    "{\"antwort\": \"\", \"seiten\": [12]} (Seitennummern ab 1, hoechstens 2). Du bekommst sie dann als Bild und antwortest danach normal. "
    "'fills'/'neu' gelten immer nur fuer die offene Seite.\n"
    "- Aktionen (nur wenn er es will, sonst weglassen): \"aktionen\": [ ... ], laufen der Reihe nach; Seitennummern ab 1 und jeweils NACH den vorherigen Aktionen:\n"
    "  {\"tun\": \"schreiben\", \"text\": \"...\", Ziel} - Text als Textfeld aufs Blatt (z. B. deine Antwort oder einen Teil davon; ohne LaTeX, Zeichen wie x², ½, √).\n"
    "  {\"tun\": \"kopieren\" oder \"verschieben\", \"objekte\": [\"A\", \"C\"], Ziel} - Objekte aus der Liste 'Objekte' (im Bild blau mit Buchstaben). Kopieren ohne Ziel = direkt darunter.\n"
    "  {\"tun\": \"seite_neu\", \"nach\": 5, \"papier\": \"kariert|liniert|gepunktet|blanko\", \"anzahl\": 1} - neue Seite(n) hinter Seite 5 (0 = ganz vorne, ohne 'nach' hinter der offenen).\n"
    "  {\"tun\": \"board_neu\", \"nach\": 5} - neues unendliches Board als Seite hinter Seite 5.\n"
    "  {\"tun\": \"seite_verschieben\", \"seite\": 7, \"nach\": 2} - Seite 7 hinter Seite 2 stellen (0 = ganz nach vorne).\n"
    "  Ziel (genau eins): \"unter\": \"B\" | \"neben\": \"B\" (Objekt aus der Liste) | \"seite\": 5 (andere Heftseite) | \"pos\": [y, x] (linke obere Ecke in 0-1000; ohne 'seite' im Bild der offenen Seite, mit 'seite' auf jener Seite).\n"
    "  Will er etwas an Objekten machen und es gibt keine Objekt-Liste, antworte NUR mit {\"antwort\": \"\", \"objekte_noetig\": true}. Sag in 'antwort' kurz, was du gemacht hast."
)


# IDA/Claude: Koordinaten schaetzen klappt dort unzuverlaessig - Claude waehlt nur Nummern aus der
# Liste (Felder + Luecken, die Notes selbst gefunden hat, jeweils mit Beschreibung in Worten).
_PICK_RULES = (
    "- Jede Nummer steht im Bild links in ihrem pink umrandeten Kasten (bei Ankreuzkaestchen links davor); in der Liste steht dazu in Worten, "
    "wo der Kasten ist (z. B. rechts von \"Name:\"). Ordne Nummer und Aufgabe ueber diese Beschreibung und das Bild zu.\n"
    "- Kaesten/Tabellenzellen, in denen schon etwas gedruckt steht (auch wenn es direkt links neben dem Kasten in "
    "derselben Zelle steht, z. B. 'rechts von \"2\"' in einer Tabelle), sind schon ausgefuellt - nicht nochmal.\n"
    "- Gib nur Nummern aus der Liste an, nie eigene Koordinaten. Passt keine Nummer, lass es weg und sag es in "
)
FILL_SYSTEM_IDA = (
    FILL_SYSTEM.split("Antworte NUR")[0]
    + "Antworte NUR mit JSON in genau dieser Form:\n"
    '{"fills": [{"field": 0, "text": "..."}], "note": "kurzer Hinweis oder leer"}\n'
    "Regeln:\n"
    + _PICK_RULES + "'note'.\n"
    "- Nur Felder ausfuellen, zu denen du die Antwort wirklich kennst. Lieber weniger.\n"
    "- Antworten auf Deutsch und kurz: sie muessen in den Kasten passen.\n"
    "- Ankreuzfelder: 'x' als Text, wenn angekreuzt werden soll.\n"
    "- Keine Erklaerung drumherum, kein Markdown.\n"
    "- Mathe im Feldtext ohne LaTeX, mit normalen Zeichen: x², ½, √(2), ·, ≤."
)
CHAT_SYSTEM_IDA = (
    CHAT_SYSTEM.split("Antworte IMMER")[0]
    + "Antworte IMMER nur mit JSON in genau dieser Form:\n"
    '{"antwort": "dein Text an ihn", "fills": [{"field": 0, "text": "..."}]}\n'
    "Regeln:\n"
    "- 'fills' nur, wenn er will, dass du etwas eintraegst/ausfuellst/weitermachst. Sonst leere Liste.\n"
    + _PICK_RULES + "'antwort'.\n"
    "- Nur Felder ausfuellen, zu denen du die Antwort wirklich kennst. Felder, in denen schon etwas steht, nicht.\n"
    "- Feldtexte kurz, damit sie in den Kasten passen. Ankreuzfelder: 'x'.\n"
    "- Soll er pruefen/kontrollieren: sag in 'antwort' klar, was stimmt und was falsch ist (mit Nummer/Aufgabe).\n"
    "- 'antwort': Deutsch, locker per Du, kurz, ohne Floskeln, kein Markdown mit # oder **. Rechnungen mit kurzem Rechenweg.\n"
    "- Mathe in 'antwort' als LaTeX: im Satz $...$, eigene Formelzeilen $$...$$ (Backslashes im JSON verdoppeln).\n"
    "- Mathe in 'fills' ohne LaTeX, mit normalen Zeichen: x², ½, √(2), ·.\n"
    "- Bist du dir nicht sicher, sag das statt zu raten.\n"
    "- Andere Seiten des Hefts: Im [Kontext] steht, welche Seite offen ist und wie viele es gibt. Brauchst du eine andere Seite "
    "(er spricht z. B. von Seite 12 oder einer Aufgabe von vorher), antworte NUR mit {\"antwort\": \"\", \"seiten\": [12]} "
    "(Seitennummern ab 1, hoechstens 2). Du bekommst sie dann als Bild. 'fills' gelten nur fuer die offene Seite.\n"
    "- Aktionen (nur wenn er es will, sonst weglassen): \"aktionen\": [ ... ], laufen der Reihe nach; Seitennummern ab 1 und jeweils NACH den vorherigen Aktionen:\n"
    "  {\"tun\": \"schreiben\", \"text\": \"...\", Ziel} - Text als Textfeld aufs Blatt (z. B. deine Antwort oder einen Teil davon; ohne LaTeX, Zeichen wie x², ½, √).\n"
    "  {\"tun\": \"kopieren\" oder \"verschieben\", \"objekte\": [\"A\", \"C\"], Ziel} - Objekte aus der Liste 'Objekte' (im Bild blau mit Buchstaben). Kopieren ohne Ziel = direkt darunter.\n"
    "  {\"tun\": \"seite_neu\", \"nach\": 5, \"papier\": \"kariert|liniert|gepunktet|blanko\", \"anzahl\": 1} - neue Seite(n) hinter Seite 5 (0 = ganz vorne, ohne 'nach' hinter der offenen).\n"
    "  {\"tun\": \"board_neu\", \"nach\": 5} - neues unendliches Board als Seite hinter Seite 5.\n"
    "  {\"tun\": \"seite_verschieben\", \"seite\": 7, \"nach\": 2} - Seite 7 hinter Seite 2 stellen (0 = ganz nach vorne).\n"
    "  Ziel (genau eins): \"unter\": \"B\" | \"neben\": \"B\" (Objekt aus der Liste) | \"seite\": 5 (andere Heftseite) | \"pos\": [y, x] (linke obere Ecke in 0-1000; ohne 'seite' im Bild der offenen Seite, mit 'seite' auf jener Seite).\n"
    "  Will er etwas an Objekten machen und es gibt keine Objekt-Liste, antworte NUR mit {\"antwort\": \"\", \"objekte_noetig\": true}. Sag in 'antwort' kurz, was du gemacht hast."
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
    tries = [model] + [x for x in (FALLBACK_MODEL, DEFAULT_MODEL) if x and x != model]
    tries = list(dict.fromkeys(tries))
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
                # ueberlastet oder (404) von Google abgeschaltet: naechstes Modell
                if (err.code in RETRY_STATUS or err.code == 404) and mi < len(tries) - 1:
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
    if is_ida(model):
        system = CHAT_SYSTEM_IDA if mode == "chat" else (FILL_SYSTEM_IDA if want_json else SYSTEM)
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
