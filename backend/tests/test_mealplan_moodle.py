"""Speiseplan aus Moodle: Woche bestimmen, Dateinamen lesen, PDF -> Bild.

Run: python -m unittest backend.tests.test_mealplan_moodle
"""
import io
import unittest
from datetime import date

from PIL import Image

from backend.services import mealplan_moodle as mpm


class TargetWeekTest(unittest.TestCase):
    def test_weekday_uses_current_week(self):
        self.assertEqual(mpm.target_week(date(2026, 11, 30)), (2026, 49))  # Montag
        self.assertEqual(mpm.target_week(date(2026, 12, 4)), (2026, 49))   # Freitag

    def test_weekend_uses_next_week(self):
        self.assertEqual(mpm.target_week(date(2026, 12, 5)), (2026, 50))   # Samstag
        self.assertEqual(mpm.target_week(date(2026, 12, 6)), (2026, 50))   # Sonntag

    def test_year_boundary(self):
        # 02./03.01.2027 sind Sa/So -> KW 1 2027 beginnt am 04.01.
        self.assertEqual(mpm.target_week(date(2027, 1, 2)), (2027, 1))
        # 31.12.2026 (Do) gehoert zu KW 53 2026
        self.assertEqual(mpm.target_week(date(2026, 12, 31)), (2026, 53))

    def test_week_dates(self):
        self.assertEqual(mpm.week_dates(2026, 49), ("2026-11-30", "2026-12-04"))


class FilenameTest(unittest.TestCase):
    def test_moodle_names(self):
        self.assertEqual(mpm.week_from_filename("49-2026_Mensa.pdf"), (2026, 49))
        self.assertEqual(mpm.week_from_filename("01-2027_Mensa.pdf"), (2027, 1))
        self.assertEqual(mpm.week_from_filename("KW49_2026.pdf"), (2026, 49))

    def test_kw_without_year_uses_fallback(self):
        self.assertEqual(mpm.week_from_filename("Speiseplan KW 5.pdf", 2027), (2027, 5))
        self.assertIsNone(mpm.week_from_filename("Speiseplan KW 5.pdf"))

    def test_unknown(self):
        self.assertIsNone(mpm.week_from_filename("Mensa.pdf", 2026))
        self.assertIsNone(mpm.week_from_filename("99-2026_Mensa.pdf", 2026))

    def test_cmid_from_url(self):
        self.assertEqual(mpm.cmid_from_url("https://moodle.sbj.paulinenpflege.de/mod/resource/view.php?id=31730"), 31730)
        self.assertEqual(mpm.cmid_from_url("31730"), 31730)
        self.assertIsNone(mpm.cmid_from_url(""))
        self.assertIsNone(mpm.cmid_from_url("https://moodle.example/course/view.php"))


def _text_pdf(line: str) -> bytes:
    """Minimale PDF mit einer Textzeile (Helvetica), damit die Textebene gelesen werden kann."""
    stream = f"BT /F1 14 Tf 40 550 Td ({line}) Tj ET".encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 842 595] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for o in offs:
        out += b"%010d 00000 n \n" % o
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


class StampTest(unittest.TestCase):
    def test_date_range(self):
        self.assertEqual(mpm.week_from_stamp("Speiseplan vom 30.11. bis 06.12.2026\nKW 49 Montag"), (2026, 49))

    def test_range_over_new_year(self):
        self.assertEqual(mpm.week_from_stamp("Speiseplan vom 28.12. bis 03.01.2027"), (2026, 53))

    def test_kw_only(self):
        self.assertEqual(mpm.week_from_stamp("KW 50 Montag", 2026), (2026, 50))
        self.assertIsNone(mpm.week_from_stamp("Mittagessen", 2026))

    def test_stamp_from_pdf_text(self):
        pdf = _text_pdf("Speiseplan vom 07.12. bis 13.12.2026")
        self.assertEqual(mpm.pdf_week_stamp(pdf), (2026, 50))

    def test_pdf_without_text(self):
        buf = io.BytesIO()
        Image.new("RGB", (842, 595), "white").save(buf, format="PDF")
        self.assertIsNone(mpm.pdf_week_stamp(buf.getvalue(), 2026))


class PdfRenderTest(unittest.TestCase):
    def test_first_page_becomes_jpeg(self):
        pages = [Image.new("RGB", (842, 595), c) for c in ("white", "red")]
        buf = io.BytesIO()
        pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:], resolution=72)
        jpg = mpm.pdf_first_page_jpeg(buf.getvalue())
        img = Image.open(io.BytesIO(jpg))
        self.assertEqual(img.format, "JPEG")
        self.assertLessEqual(max(img.size), 2048)
        self.assertGreater(img.size[0], img.size[1])  # quer bleibt quer
        self.assertGreater(min(img.getpixel((10, 10))), 240)  # Seite 1 (weiss), nicht Seite 2 (rot)


if __name__ == "__main__":
    unittest.main()


class ReplaceWeekTest(unittest.IsolatedAsyncioTestCase):
    async def test_old_plans_of_week_are_removed(self):
        from sqlalchemy import select
        from backend.database import AsyncSessionLocal, init_db
        from backend.models.meal_plan import MealPlan, MealPlanDay
        from backend.models.user import User

        await init_db()
        async with AsyncSessionLocal() as db:
            u = User(email="mpm-test@example.com")
            db.add(u)
            await db.flush()
            old = MealPlan(image_url="", uploaded_by=u.id)
            new = MealPlan(image_url="", uploaded_by=u.id)
            other = MealPlan(image_url="", uploaded_by=u.id)
            db.add_all([old, new, other])
            await db.flush()
            db.add_all([
                MealPlanDay(plan_id=old.id, date="2026-12-07", meal="alt", edited=True),
                MealPlanDay(plan_id=new.id, date="2026-12-07", meal="neu"),
                MealPlanDay(plan_id=other.id, date="2026-12-14", meal="andere Woche"),
            ])
            await db.commit()
            ids = (old.id, new.id, other.id)

        removed = await mpm._replace_week(2026, 50, ids[1])
        self.assertEqual(removed, 1)
        async with AsyncSessionLocal() as db:
            left = set((await db.execute(select(MealPlan.id).where(MealPlan.id.in_(ids)))).scalars().all())
        self.assertEqual(left, {ids[1], ids[2]})
