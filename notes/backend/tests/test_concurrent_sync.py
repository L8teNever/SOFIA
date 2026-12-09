"""Mehrere Geraete aendern gleichzeitig dieselben Striche: am Ende muessen alle Geraete und die
Datenbank denselben Stand haben.

Das Geraet verhaelt sich wie die App (frontend/app.js, pendingLocal): solange eine eigene Aenderung
an einem Strich noch nicht bestaetigt ist, wird eine fremde Aenderung an diesem Strich ignoriert -
der Server haelt pro Blatt eine feste Reihenfolge ein (Verteilen, Speichern, Bestaetigen zusammen),
deshalb ist die fremde dann die aeltere.
"""
import asyncio
import json
import random
import socket
import tempfile
import unittest
from pathlib import Path

import uvicorn
import websockets

from app import db
from app.auth import ACCESS_EMAIL_HEADER
from app.main import app


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def device(port, name, email, board, ids, rnd, n):
    url = f"ws://127.0.0.1:{port}/ws?board={board}"
    async with websockets.connect(url, additional_headers={ACCESS_EMAIL_HEADER: email}) as ws:
        local, pending, seq = {}, {}, 0
        while True:  # Anwesenheit anderer kann vor dem init kommen
            init = json.loads(await ws.recv())
            if init["type"] == "init":
                break
        for s in init["strokes"]:
            local[s["id"]] = s
        sent = asyncio.Event()

        async def reader():
            while True:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0))
                except asyncio.TimeoutError:
                    if sent.is_set() and not pending:
                        return
                    continue
                if m.get("type") == "ack":
                    pending.pop(m["seq"], None)
                elif m.get("type") == "stroke_move":
                    sid = m["stroke"]["id"]
                    if sid not in pending.values():
                        local[sid] = m["stroke"]
                elif m.get("type") == "erase":
                    for sid in m["strokeIds"]:
                        if sid not in pending.values():
                            local.pop(sid, None)

        task = asyncio.create_task(reader())
        for i in range(n):
            sid = rnd.choice(ids)
            seq += 1
            pending[seq] = sid
            if rnd.random() < 0.15:
                local.pop(sid, None)
                await ws.send(json.dumps({"type": "erase", "strokeIds": [sid], "seq": seq}))
            else:
                st = {"id": sid, "tool": "pen", "color": f"{name}-{i}", "size": 2, "points": [{"x": i, "y": i, "p": 1}]}
                local[sid] = st
                await ws.send(json.dumps({"type": "stroke_move", "stroke": st, "seq": seq}))
            await asyncio.sleep(rnd.random() * 0.004)
        sent.set()
        await task
        return {k: v["color"] for k, v in local.items()}


class ConcurrentSyncTests(unittest.TestCase):
    def test_devices_converge(self):
        async def scenario(seed):
            tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
            db.use_database(str(Path(tmp.name) / "t.db"))
            db._lock = asyncio.Lock()
            pid = {}
            for p in ("a", "b", "c"):
                pid[p] = (await db.create_person(p.upper()))["id"]
                await db.add_person_email(pid[p], f"{p}@x.de")
            board = await db.create_board(pid["a"], "Blatt", None)
            bid = board["id"] if isinstance(board, dict) else board
            for p in ("b", "c"):
                await db.share_board(pid["a"], bid, pid[p], "edit")
            port = free_port()
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
            serving = asyncio.create_task(server.serve())
            while not server.started:
                await asyncio.sleep(0.02)
            try:
                rnd = random.Random(seed)
                ids = ["S1", "S2", "S3"]
                res = await asyncio.gather(
                    *(device(port, n, f"{n}@x.de", bid, ids, random.Random(rnd.random()), 30) for n in ("a", "b", "c"))
                )
                rows = {s["id"]: s["color"] for s in await db.load_all(bid)}
            finally:
                server.should_exit = True
                await serving
                tmp.cleanup()
            return res, rows

        for seed in (1, 2, 3):
            res, rows = asyncio.run(scenario(seed))
            for r in res:
                self.assertEqual(r, rows, f"Seed {seed}: Geraet weicht von der Datenbank ab")


if __name__ == "__main__":
    unittest.main()
