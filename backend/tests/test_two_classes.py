"""Zwei Klassen nebeneinander (A und B sind Admin ihrer Klasse): alles getrennt, nur der Essensplan ist fuer alle gleich.

Echte App + echte (temporaere) SQLite-Datenbank, Anmeldung ueber den Cloudflare-Header.
Run: python -m unittest backend.tests.test_two_classes
"""
import asyncio
import os
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="sofia-2klassen-")
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + os.path.join(_TMP, "t.db")
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "uploads")
os.environ.pop("DEV_EMAIL", None)

from fastapi.testclient import TestClient  # noqa: E402

from backend.config import settings  # noqa: E402
from backend.database import AsyncSessionLocal, init_db  # noqa: E402
from backend.main import app  # noqa: E402
from backend.models.class_group import ClassGroup  # noqa: E402
from backend.models.user import User, UserRole  # noqa: E402

A = "a@test.de"
A2 = "a2@test.de"
B = "b@test.de"


def H(email):
    return {"Cf-Access-Authenticated-User-Email": email}


async def _seed():
    await init_db()
    async with AsyncSessionLocal() as db:
        ka = ClassGroup(name="Klasse A")
        kb = ClassGroup(name="Klasse B")
        db.add_all([ka, kb])
        await db.flush()
        db.add_all([
            User(email=A, display_name="A", role=UserRole.admin, class_id=ka.id),
            User(email=A2, display_name="A2", role=UserRole.student, class_id=ka.id),
            User(email=B, display_name="B", role=UserRole.admin, class_id=kb.id),
        ])
        await db.commit()


class TwoClasses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        settings.dev_email = None
        asyncio.get_event_loop_policy().new_event_loop().run_until_complete(_seed())
        cls.c = TestClient(app)  # ohne "with": keine Hintergrund-Jobs (Moodle, Erinnerungen)

    def test_homework_events_subjects_separated(self):
        c = self.c
        sa = c.post("/api/v1/subjects/", json={"name": "Mathe A"}, headers=H(A))
        self.assertEqual(sa.status_code, 200, sa.text)
        sid = sa.json()["id"]
        hw = c.post("/api/v1/homework/", json={"subject_id": sid, "description": "S. 12", "due_date": "2026-12-20"}, headers=H(A))
        self.assertEqual(hw.status_code, 200, hw.text)
        hid = hw.json()["id"]
        ev = c.post("/api/v1/calendar/", json={"title": "Mathe-Arbeit", "date": "2026-12-18", "event_type": "exam"}, headers=H(A))
        self.assertEqual(ev.status_code, 200, ev.text)
        eid = ev.json()["id"]

        # Mitschueler sieht alles
        self.assertIn(hid, [x["id"] for x in c.get("/api/v1/homework/", headers=H(A2)).json()])
        self.assertIn(eid, [x["id"] for x in c.get("/api/v1/calendar/", headers=H(A2)).json()])
        self.assertIn(sid, [x["id"] for x in c.get("/api/v1/subjects/", headers=H(A2)).json()])

        # andere Klasse sieht nichts davon ...
        self.assertNotIn(hid, [x["id"] for x in c.get("/api/v1/homework/", headers=H(B)).json()])
        self.assertNotIn(eid, [x["id"] for x in c.get("/api/v1/calendar/", headers=H(B)).json()])
        self.assertNotIn(sid, [x["id"] for x in c.get("/api/v1/subjects/", headers=H(B)).json()])
        # ... und darf nichts aendern oder loeschen
        self.assertIn(c.get(f"/api/v1/homework/{hid}", headers=H(B)).status_code, (403, 404))
        self.assertIn(c.put(f"/api/v1/homework/{hid}", json={"description": "x"}, headers=H(B)).status_code, (403, 404))
        self.assertIn(c.delete(f"/api/v1/homework/{hid}", headers=H(B)).status_code, (403, 404))
        self.assertIn(c.put(f"/api/v1/calendar/{eid}", json={"title": "x", "date": "2026-12-18"}, headers=H(B)).status_code, (403, 404))
        self.assertIn(c.delete(f"/api/v1/calendar/{eid}", headers=H(B)).status_code, (403, 404))
        self.assertIn(c.put(f"/api/v1/subjects/{sid}", json={"name": "x"}, headers=H(B)).status_code, (403, 404))
        self.assertIn(c.delete(f"/api/v1/subjects/{sid}", headers=H(B)).status_code, (403, 404))

        # eigene Sachen von B bleiben bei B
        sb = c.post("/api/v1/subjects/", json={"name": "Deutsch B"}, headers=H(B)).json()["id"]
        hb = c.post("/api/v1/homework/", json={"subject_id": sb, "description": "Gedicht", "due_date": "2026-12-21"}, headers=H(B)).json()["id"]
        self.assertNotIn(hb, [x["id"] for x in c.get("/api/v1/homework/", headers=H(A)).json()])

    def test_homework_with_foreign_subject_rejected(self):
        """Hausaufgabe mit einem Fach der anderen Klasse anlegen geht nicht."""
        c = self.c
        sa = c.post("/api/v1/subjects/", json={"name": "Physik A"}, headers=H(A)).json()["id"]
        r = c.post("/api/v1/homework/", json={"subject_id": sa, "description": "fremd", "due_date": "2026-12-20"}, headers=H(B))
        self.assertIn(r.status_code, (400, 403, 404), r.text)

    def test_mealplan_shared(self):
        c = self.c
        ra = c.get("/api/v1/mealplan/current", headers=H(A))
        rb = c.get("/api/v1/mealplan/current", headers=H(B))
        self.assertEqual(ra.status_code, rb.status_code)
        self.assertEqual(ra.json(), rb.json())


if __name__ == "__main__":
    unittest.main()
