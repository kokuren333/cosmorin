# SPDX-License-Identifier: Apache-2.0
"""Local-only debug records for chat answers and their retention."""

from time import monotonic, time

from . import artifacts
from .schema import encode, parse_json

SECONDS_PER_DAY = 86400
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS chat_reasoning (
        artifact_id TEXT PRIMARY KEY REFERENCES artifact_records(id) ON DELETE CASCADE,
        chars INTEGER NOT NULL, truncated INTEGER NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS chat_reasoning_turn ON artifact_records(source_turn_id)
       WHERE type='reasoning' AND source_kind='chat'""",
    """CREATE INDEX IF NOT EXISTS chat_reasoning_created ON artifact_records(created_at)
       WHERE type='reasoning' AND source_kind='chat'""",
)


def enabled(db, config):
    row = db.execute("SELECT value_json FROM settings WHERE key='capture_reasoning'").fetchone()
    # Seed the setting once. Future configuration changes leave the saved value in place.
    return parse_json(row["value_json"]) if row else config.capture_reasoning


def initialize(db, config):
    db.execute("INSERT OR IGNORE INTO settings VALUES ('capture_reasoning',?,?)",
               (encode(config.capture_reasoning), time()))


def update(db, value):
    db.execute("""INSERT INTO settings VALUES ('capture_reasoning',?,?)
                  ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at""",
               (encode(value), time()))


def settings(db, config):
    count, size = db.execute("""SELECT COUNT(*),COALESCE(SUM(bytes),0) FROM artifact_records
                               WHERE type='reasoning' AND source_kind='chat'""").fetchone()
    return {"capture_reasoning": enabled(db, config), "reasoning_count": count, "reasoning_bytes": size,
            "reasoning_retention_days": config.reasoning_retention_days}


class Capture:
    def __init__(self, max_chars):
        self.max_chars = max_chars
        self.parts = []
        self.chars = 0
        self.truncated = False
        self.reported = 0
        self.next_report = 0

    def add(self, text):
        remaining = self.max_chars - self.chars
        self.truncated |= len(text) > remaining
        if remaining and text:
            part = text[:remaining]
            self.parts.append(part)
            self.chars += len(part)

    def progress(self, emit, *, flush=False):
        now = monotonic()
        if self.chars != self.reported and (flush or now >= self.next_report):
            emit(chars=self.chars)
            self.reported = self.chars
            self.next_report = now + 0.25

    def save(self, store, db, chat_id, turn_id, mode, now):
        if not self.chars:
            return
        sha = store.put_artifact(db, "".join(self.parts).encode("utf-8"))
        item = artifacts.add_record(db, lineage=f"chat:{turn_id}:reasoning", kind="reasoning",
                                    media="text/plain", label="モデルの推論", sha=sha, source_kind="chat",
                                    mode=mode, classified="secret" if mode == "secret" else "private",
                                    created_at=now, chat=chat_id, turn=turn_id)
        db.execute("INSERT INTO chat_reasoning VALUES (?,?,?)", (item["id"], self.chars, int(self.truncated)))
        store.emit(db, "chat", turn_id, "artifact_created", artifact_id=item["id"], type="reasoning")


def trace(db, chat_id, turn_id):
    return [{"span": "answer", "art_id": row["id"], "chars": row["chars"], "truncated": bool(row["truncated"])}
            for row in db.execute("""SELECT a.id,r.chars,r.truncated FROM artifact_records a
                                     JOIN chat_reasoning r ON r.artifact_id=a.id
                                     WHERE a.source_chat_id=? AND a.source_turn_id=?
                                     AND a.type='reasoning' AND a.source_kind='chat' ORDER BY a.version""",
                                  (chat_id, turn_id))]


def delete_records(store, db, *, chat_id=None, before=None):
    where = "type='reasoning' AND source_kind='chat'"
    params = []
    if chat_id is not None:
        where += " AND source_chat_id=?"
        params.append(chat_id)
    if before is not None:
        where += " AND created_at<?"
        params.append(before)
    rows = db.execute(f"DELETE FROM artifact_records WHERE {where} RETURNING content_sha", params).fetchall()
    store.queue_unreferenced(db, {row["content_sha"] for row in rows})
    return len(rows)


def purge(store, *, before=None):
    with store.connection(write=True) as db:
        count = delete_records(store, db, before=before)
    store.unlink_deleted_artifacts()
    return count


def expire(store, config, *, now=None):
    if now is None:
        now = time()
    return purge(store, before=now - config.reasoning_retention_days * SECONDS_PER_DAY)
