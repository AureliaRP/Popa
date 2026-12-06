import json
import sqlite3
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from telegram_api import COMMENTS, QUESTION, post_parts

ROOT = Path(__file__).resolve().parent
DEFAULTS = {
    "enabled": True,
    "confirm": True,
    "times": ["15:00", "20:00"],
    "days": list(range(7)),
    "zone": "Europe/Moscow",
    "lead": 30,
    "grace": 10,
    "collapse": True,
    "link": "https://t.me/AureliaAOH2",
    "prompt": QUESTION,
    "comments": COMMENTS,
}


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY,
                seed TEXT UNIQUE,
                hook TEXT NOT NULL, story TEXT NOT NULL, tags TEXT NOT NULL,
                photo TEXT NOT NULL, source TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'draft',
                position INTEGER NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS slots (
                slot TEXT PRIMARY KEY, outcome TEXT NOT NULL, post_id INTEGER REFERENCES posts(id)
            );
            CREATE TABLE IF NOT EXISTS reminders (slot TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL REFERENCES posts(id),
                slot TEXT UNIQUE REFERENCES slots(slot), chat TEXT NOT NULL,
                previous_state TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'sending',
                photo_id INTEGER, message_id INTEGER, error TEXT NOT NULL DEFAULT ''
            );
        """)

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, key, value):
        self.db.execute(
            "INSERT INTO kv VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def save(self, key, value):
        with self.db:
            self.set(key, value)

    def settings(self):
        return DEFAULTS | self.get("settings", {})

    def change_setting(self, key, value):
        with self.transaction():
            settings = self.settings()
            if settings[key] == value:
                return
            settings[key] = value
            if key in {"link", "collapse", "prompt", "comments"}:
                for post in self.db.execute("SELECT * FROM posts WHERE state IN ('draft','approved','archived')"):
                    post_parts(post, settings, "check")
                self.db.execute(
                    "UPDATE posts SET state=CASE WHEN state='approved' THEN 'draft' ELSE state END,"
                    " revision=revision+1 WHERE state IN ('draft','approved','archived')"
                )
            self.set("settings", settings)

    def position(self, first=False):
        if first:
            sql = "SELECT COALESCE(MIN(position),0)-1 FROM posts"
        else:
            sql = "SELECT COALESCE(MAX(position),0)+1 FROM posts"
        return self.db.execute(sql).fetchone()[0]

    def insert(self, post, seed=None):
        position = self.position()
        return self.db.execute(
            "INSERT INTO posts(seed,hook,story,tags,photo,source,position) VALUES (?,?,?,?,?,?,?)",
            (seed, post["hook"], post["story"], post["tags"], post["photo"], post["source"], position),
        ).lastrowid

    def seed(self, path=ROOT / "facts.json"):
        with self.transaction():
            settings = self.settings()
            for post in json.loads(path.read_text(encoding="utf-8")):
                current = self.db.execute("SELECT * FROM posts WHERE seed=?", (post["key"],)).fetchone()
                if current is None:
                    post_parts(post, settings, "check")
                    self.insert(post, post["key"])
                    continue
                previous = post.get("replaces_story_sha256")
                if not previous or current["state"] != "draft":
                    continue
                if any(current[key] != post[key] for key in ("hook", "tags", "photo", "source")):
                    continue
                if sha256(current["story"].encode("utf-8")).hexdigest() != previous:
                    continue
                post_parts(post, settings, "check")
                self.db.execute(
                    "UPDATE posts SET story=?, revision=revision+1 WHERE id=?",
                    (post["story"], current["id"]),
                )

    def find(self, post_id):
        return self.db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()

    def queued(self, states, *, limit=1, offset=0):
        placeholders = ",".join("?" for _ in states)
        return self.db.execute(
            f"SELECT * FROM posts WHERE state IN ({placeholders}) ORDER BY position,id LIMIT ? OFFSET ?",
            (*states, limit, offset),
        ).fetchall()

    def counts(self):
        return dict(self.db.execute("SELECT state, COUNT(*) FROM posts GROUP BY state").fetchall())

    def has_slot(self, key):
        return self.db.execute("SELECT 1 FROM slots WHERE slot=?", (key,)).fetchone()

    def remember_slot(self, key, outcome, post_id=None):
        self.db.execute("INSERT INTO slots VALUES (?,?,?)", (key, outcome, post_id))

    def pending(self):
        return self.db.execute(
            "SELECT * FROM deliveries WHERE status IN ('sending','unknown') ORDER BY id LIMIT 1"
        ).fetchone()

    def claim(self, post, chat, slot=None):
        if slot is not None:
            self.remember_slot(slot, "sending", post["id"])
        delivery_id = self.db.execute(
            "INSERT INTO deliveries(post_id,slot,chat,previous_state) VALUES (?,?,?,?)",
            (post["id"], slot, chat, post["state"]),
        ).lastrowid
        self.db.execute("UPDATE posts SET state='sending', revision=revision+1 WHERE id=?", (post["id"],))
        return delivery_id

    def delivery(self, delivery_id):
        return self.db.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()

    def complete(self, delivery, status, *, message_id=None, error=""):
        self.db.execute(
            "UPDATE deliveries SET status=?, message_id=?, error=? WHERE id=?",
            (status, message_id or delivery["message_id"], error, delivery["id"]),
        )
        state = {"sent": "sent", "unknown": "uncertain", "failed": delivery["previous_state"]}[status]
        self.db.execute("UPDATE posts SET state=? WHERE id=?", (state, delivery["post_id"]))
        if delivery["slot"]:
            self.db.execute("UPDATE slots SET outcome=? WHERE slot=?", (status, delivery["slot"]))
