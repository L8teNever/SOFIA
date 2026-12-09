"""WebSocket connection + presence management for the shared whiteboard."""
import asyncio
import itertools
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

# Distinct, readable colors used to identify each connected participant's
# live cursor/presence marker (independent of whatever pen color they draw
# with).
PRESENCE_PALETTE = [
    "#e6194b", "#3cb44b", "#4363d8", "#f58231",
    "#911eb4", "#42d4f4", "#f032e6", "#bfef45",
    "#fabed4", "#469990", "#dcbeff", "#9a6324",
]


@dataclass
class ClientState:
    id: str
    color: str
    websocket: WebSocket
    person_id: str | None = None
    board_id: str | None = None
    role: str = "edit"  # owner / edit / add / view
    watch: bool = False  # schaut nur zu (ueber "Freunde"), sitzt nicht selbst am Blatt
    device: str = ""  # Geraeteart fuer die Anzeige (iPad, Mac, ...)
    since: float = 0.0
    in_progress: dict[str, dict[str, Any]] = field(default_factory=dict)


def color_for(person_id: str | None) -> str | None:
    """Feste Farbe pro Person (gleich auf allen Geraeten und bei jedem Oeffnen)."""
    if not person_id:
        return None
    h = 0
    for ch in str(person_id):
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return PRESENCE_PALETTE[h % len(PRESENCE_PALETTE)]


SEND_TIMEOUT = 4.0  # Sekunden pro Geraet und Nachricht


class ConnectionManager:
    def __init__(self) -> None:
        self._clients: dict[WebSocket, ClientState] = {}
        self._color_cycle = itertools.cycle(PRESENCE_PALETTE)

    def connect(self, websocket: WebSocket) -> ClientState:
        state = ClientState(
            id=str(uuid.uuid4()), color=next(self._color_cycle), websocket=websocket, since=time.time()
        )
        self._clients[websocket] = state
        return state

    def disconnect(self, websocket: WebSocket) -> ClientState | None:
        return self._clients.pop(websocket, None)

    def clients_for(self, board_id: str, person_id: str | None = None) -> list[ClientState]:
        return [
            c for c in list(self._clients.values())
            if c.board_id == board_id and (person_id is None or c.person_id == person_id)
        ]

    def all_clients(self) -> list[ClientState]:
        return list(self._clients.values())

    def get(self, websocket: WebSocket) -> ClientState | None:
        return self._clients.get(websocket)

    async def broadcast(
        self,
        message: dict[str, Any],
        exclude: WebSocket | None = None,
        board_id: str | None = None,
    ) -> None:
        dead: list[WebSocket] = []
        for ws, state in list(self._clients.items()):
            if ws is exclude:
                continue
            if board_id and state.board_id != board_id:
                continue
            try:
                # ein haengendes Geraet (schlechtes WLAN) darf die anderen nicht aufhalten
                await asyncio.wait_for(ws.send_json(message), timeout=SEND_TIMEOUT)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.pop(ws, None)
            # Verbindung schliessen: das Geraet verbindet sich neu und holt den fehlenden Stand
            try:
                await asyncio.wait_for(ws.close(code=1011), timeout=1.0)
            except Exception:
                pass
