import json
import tempfile
import unittest
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from bot import Bot, slot_times
from store import DEFAULTS, ROOT, Store
from telegram_api import DeliveryUnknown, post_parts


class TelegramDouble:
    def __init__(self):
        self.calls = []
        self.failure = None

    def call(self, method, **params):
        self.calls.append((method, params))
        if params.get("chat_id") == "@example" and self.failure:
            raise self.failure
        return {"message_id": len(self.calls)}

    @property
    def posts(self):
        return [(method, args) for method, args in self.calls if args.get("chat_id") == "@example"]


class PublicationTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.store = Store(Path(work.name) / "bot.sqlite3")
        self.addCleanup(self.store.db.close)
        self.store.seed()
        self.api = TelegramDouble()
        self.bot = Bot(self.api, self.store, 123, "@example")
        self.moment = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    def test_seed_has_60_unique_photo_posts_and_preserves_edits(self):
        seed = json.loads((ROOT / "facts.json").read_text())
        self.assertEqual(len(seed), 60)
        self.assertEqual(len({p["key"] for p in seed}), 60)
        self.assertEqual(len({p["hook"] for p in seed}), 60)
        for post in seed:
            self.assertEqual(len(post["story"].split("\n\n")), 3)
            parts = post_parts(post, DEFAULTS, "@example")
            self.assertEqual([method for method, _ in parts], ["sendPhoto"])
            caption = parts[0][1]["caption"]
            self.assertIn("<blockquote expandable>", caption)
            self.assertTrue(caption.endswith('<a href="https://t.me/AureliaAOH2">AURELIA</a>'))
        self.bot.callback("approve:1:1")
        self.store.seed()
        self.assertEqual(self.store.counts(), {"draft": 59, "approved": 1})
        self.assertEqual(self.store.find(1)["revision"], 2)

    def test_seed_refreshes_only_original_drafts(self):
        seed = json.loads((ROOT / "facts.json").read_text())[:4]
        previous = "Старая версия истории"
        for post in seed:
            post["replaces_story_sha256"] = sha256(previous.encode("utf-8")).hexdigest()
        with self.store.db:
            self.store.db.execute("UPDATE posts SET story=? WHERE id BETWEEN 1 AND 4", (previous,))
            self.store.db.execute("UPDATE posts SET state='approved' WHERE id=2")
            self.store.db.execute("UPDATE posts SET photo='saved-photo' WHERE id=3")
            self.store.db.execute("UPDATE posts SET story='Моя правка' WHERE id=4")
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "facts.json"
            path.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
            self.store.seed(path)
            self.store.seed(path)
        self.assertEqual(self.store.find(1)["story"], seed[0]["story"])
        self.assertEqual(self.store.find(1)["revision"], 2)
        self.assertEqual(self.store.find(2)["story"], previous)
        self.assertEqual(self.store.find(3)["story"], previous)
        self.assertEqual(self.store.find(4)["story"], "Моя правка")

    def test_authentication_applies_to_messages_and_callbacks(self):
        self.bot.update({"message": {"chat": {"id": 123, "type": "group"}, "from": {"id": 123}, "text": "/start"}})
        self.bot.update({"callback_query": {
            "id": "test", "data": "approve:1:1", "from": {"id": 456},
            "message": {"chat": {"id": 456, "type": "private"}},
        }})
        self.assertEqual(self.api.calls, [])
        self.assertFalse(self.store.get("started"))

    def test_moscow_slots_and_repeat_tick(self):
        slots = list(slot_times(self.moment, DEFAULTS))
        self.assertIn(self.moment, slots)
        self.assertIn(self.moment.replace(hour=17), slots)
        self.bot.callback("approve:2:1")
        self.bot.tick(self.moment)
        self.bot.callback("approve:3:1")
        self.bot.tick(self.moment)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.store.find(2)["state"], "sent")
        self.assertEqual(self.store.find(3)["state"], "approved")

    def test_edit_invalidates_confirmation(self):
        self.bot.callback("approve:1:1")
        self.bot.callback("edit:1:2:hook")
        self.bot.edit_input({"text": "Исправленный вопрос?"})
        self.assertEqual(self.store.find(1)["state"], "draft")
        self.assertEqual(self.store.find(1)["hook"], "Исправленный вопрос?")
        self.bot.tick(self.moment)
        self.assertEqual(self.api.posts, [])

    def test_unknown_delivery_blocks_repeated_publication(self):
        self.bot.callback("approve:1:1")
        self.api.failure = DeliveryUnknown("Нет ответа")
        self.bot.tick(self.moment)
        self.assertEqual(self.store.find(1)["state"], "uncertain")
        self.assertEqual(self.store.pending()["status"], "unknown")
        self.bot.callback("approve:2:1")
        self.bot.tick(self.moment.replace(hour=17))
        self.assertEqual(len(self.api.posts), 1)
        self.bot.callback("delivered:1")
        self.assertIsNone(self.store.pending())
        self.api.failure = None
        self.bot.tick(self.moment.replace(hour=17))
        self.assertEqual(self.store.find(2)["state"], "sent")

    def test_escaped_text_and_long_caption(self):
        post = dict(self.store.find(1))
        post.update(hook="Что значит __<секрет>__?", story="&" + " текст" * 250)
        parts = post_parts(post, DEFAULTS, "@example")
        self.assertEqual([method for method, _ in parts], ["sendPhoto", "sendMessage"])
        self.assertIn("<u>&lt;секрет&gt;</u>", parts[1][1]["text"])
        self.assertIn("&amp;", parts[1][1]["text"])


if __name__ == "__main__":
    unittest.main()
