import asyncio
import unittest
from unittest import mock

from app import ai


class IdaModelTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            mock.patch.object(ai, "IDA_URL", "http://ida.test"),
            mock.patch.object(ai, "IDA_TOKEN", "tok"),
            mock.patch.object(ai, "API_KEY", "gem"),
        ]
        for p in self.patches:
            p.start()
        ai._ida_cache.update({"at": 0.0, "list": []})
        self.sent = []

        def fake(path, body=None, timeout=15):
            self.sent.append((path, body))
            if path == "models":
                return {"models": [{"id": "claude-haiku-5-5", "label": "Claude Haiku"}, {"id": "bad id!", "label": "x"}]}
            return {"ok": True, "text": '{"antwort": "ok", "fills": []}'}

        self.fake = mock.patch.object(ai, "_ida_request", side_effect=fake)
        self.fake.start()
        self.gem = mock.patch.object(ai, "_models_sync", return_value=[{"id": "gemini-2.5-flash", "label": "Gemini Flash"}])
        self.gem.start()

    def tearDown(self):
        for p in self.patches + [self.fake, self.gem]:
            p.stop()

    def test_models_only_admins_see_ida(self):
        plain = asyncio.run(ai.models(with_ida=False))
        self.assertEqual([m["id"] for m in plain], ["gemini-2.5-flash"])
        admin = asyncio.run(ai.models(with_ida=True))
        self.assertEqual([m["id"] for m in admin], ["gemini-2.5-flash", "ida:claude-haiku-5-5"])

    def test_ida_model_needs_admin(self):
        res = asyncio.run(ai.ask([{"role": "user", "text": "hi"}], "ida:claude-haiku-5-5"))
        self.assertEqual(res["error"], "forbidden")
        self.assertEqual(self.sent, [])

    def test_ida_chat_sends_one_image_and_json_rule(self):
        img = "data:image/jpeg;base64,AAAA"
        turns = [{"role": "user", "text": "was ist das", "image": img}, {"role": "model", "text": "x"}, {"role": "user", "text": "fuell 2 aus", "image": img}]
        res = asyncio.run(ai.ask(turns, "ida:claude-haiku-5-5", mode="chat", allow_ida=True))
        self.assertTrue(res["ok"])
        path, body = self.sent[-1]
        self.assertEqual(path, "ask")
        self.assertEqual(body["model"], "claude-haiku-5-5")
        self.assertEqual(sum(1 for t in body["turns"] if t.get("image")), 1)
        self.assertIn('"fills"', body["system"])
        self.assertIn("ausschliesslich mit dem JSON", body["system"])

    def test_ida_limit_is_readable(self):
        self.fake.stop()
        with mock.patch.object(ai, "_ida_request", return_value={"ok": False, "error": "limit"}):
            res = asyncio.run(ai.ask([{"text": "hi"}], "ida:claude-haiku-5-5", allow_ida=True))
        self.fake.start()
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], 429)


if __name__ == "__main__":
    unittest.main()
