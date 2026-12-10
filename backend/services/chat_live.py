"""Live-Kanal für den Chat (Server-Sent Events).

Solange der Chat auf einem Gerät sichtbar ist, hält die App genau eine
Verbindung zu /api/v1/chat/stream offen. Kommt etwas Neues, schickt der Server
nur ein kleines Ereignis ({type, conversation_id}); die App holt sich die
Daten dann selbst. Ist die App im Hintergrund, ist die Verbindung zu und
Benachrichtigungen laufen wie bisher über Web Push – das spart Akku, weil das
Handy nicht ständig nachfragt.

Läuft nur in einem Prozess (start.sh startet uvicorn mit einem Worker), darum
reicht ein einfaches Verzeichnis user_id -> Warteschlangen im Speicher.
"""
import asyncio
import json
from typing import Dict, Iterable, Set

_subs: Dict[int, Set[asyncio.Queue]] = {}


def subscribe(user_id: int) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _subs.setdefault(user_id, set()).add(q)
    return q


def unsubscribe(user_id: int, q: asyncio.Queue) -> None:
    qs = _subs.get(user_id)
    if not qs:
        return
    qs.discard(q)
    if not qs:
        _subs.pop(user_id, None)


def subscriber_count() -> int:
    return sum(len(v) for v in _subs.values())


def publish(user_ids: Iterable[int], event: dict) -> None:
    data = json.dumps(event, separators=(",", ":"))
    for uid in set(user_ids):
        for q in list(_subs.get(uid, ())):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                # Gerät hängt hinterher: Warteschlange leeren und nur „alles neu laden“ schicken
                while not q.empty():
                    q.get_nowait()
                q.put_nowait('{"type":"resync"}')
