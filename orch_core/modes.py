# SPDX-License-Identifier: Apache-2.0
"""Stored chat modes and the live execution policy."""

import sqlite3
import tomllib

from .schema import Invalid

MODES = ("auto", "manual", "secret")


def edition_floor(config):
    profile = getattr(config, "profile", None)
    return "manual" if profile is not None and profile.data["edition"] == "public" else "auto"


def floor(config):
    minimum = edition_floor(config)
    path = getattr(config, "policy_path", None)
    if path is None:
        return minimum
    try:
        with path.open("rb") as file:
            value = tomllib.load(file).get("chat_mode_floor", "auto")
            return max(minimum, value, key=MODES.index) if value in MODES else "secret"
    except (OSError, ValueError):
        return "secret"


def compat(value):
    return "secret" if value == "secret" else "normal"


def effective_chat_mode(config, chat, *, turn_mode=None):
    saved = chat["chat_mode"]
    if chat["secret_latched"]:
        return "secret"
    return max(floor(config), saved if turn_mode is None else turn_mode, key=MODES.index)


def secret_pinned(chat):
    return chat["chat_mode"] == "secret" or bool(chat["secret_latched"])


def exec_mode(config, chat, *, turn_mode=None):
    return compat(effective_chat_mode(config, chat, turn_mode=turn_mode))


def run_mode(run):
    return run["mode"]


def artifact_mode(run):
    return (run["exec_mode_at_start"] if "exec_mode_at_start" in run.keys() else None) or run_mode(run)


def exec_mode_of_run(config, db, run):
    if run_mode(run) == "secret" or floor(config) == "secret":
        return "secret"
    if run["chat_id"]:
        chat = db.execute("SELECT * FROM chats WHERE id=?", (run["chat_id"],)).fetchone()
        return "secret" if chat is None else exec_mode(config, chat)
    return "normal"


def request_mode(config, request):
    """Reopen the trusted state at the launch boundary in both processes."""
    if request.get("mode") != "normal" or floor(config) == "secret":
        return "secret"
    state = request.get("mode_db")
    if state is None:
        return "normal"
    try:
        from contextlib import closing
        from pathlib import Path

        uri = Path(state).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            if request["run_id"] is not None:
                run = db.execute("SELECT * FROM runs WHERE id=?", (request["run_id"],)).fetchone()
                return "secret" if run is None else exec_mode_of_run(config, db, run)
            chat = db.execute("SELECT * FROM chats WHERE id=?", (request["origin"]["chat_id"],)).fetchone()
            return "secret" if chat is None else exec_mode(config, chat)
    except (OSError, ValueError, sqlite3.Error, KeyError):
        return "secret"


def default_mode(config):
    return max(getattr(config, "ui_default_chat_mode", "manual"), floor(config), key=MODES.index)


def requested_mode(config, body):
    legacy = body.get("mode")
    explicit = body.get("chat_mode")
    if "mode" in body and legacy not in ("normal", "secret"):
        raise Invalid("mode must be normal or secret")
    if "chat_mode" in body and explicit not in MODES:
        raise Invalid("chat_mode must be auto, manual, or secret")
    if legacy == "normal":
        default = getattr(config, "ui_default_chat_mode", "manual")
        legacy = max("manual" if default == "secret" else default, edition_floor(config), key=MODES.index)
    if explicit is not None and legacy is not None and explicit != legacy:
        raise Invalid("mode and chat_mode disagree")
    return explicit or legacy or default_mode(config)


def insert(db, chat_id, mode, title, now):
    db.execute("""INSERT INTO chats(id,mode,title,created_at,updated_at,chat_mode)
                  VALUES (?,?,?,?,?,?)""", (chat_id, compat(mode), title, now, now, mode))


def patch(db, chat, value):
    if (secret_pinned(chat) or value == "secret") and value != chat["chat_mode"]:
        return "chat_mode_secret_immutable"
    db.execute("UPDATE chats SET chat_mode=?,mode=? WHERE id=?", (value, compat(value), chat["id"]))
    return None


def latch(db, chat, mode):
    if mode == "secret" and chat["chat_mode"] != "secret" and not chat["secret_latched"]:
        db.execute("UPDATE chats SET secret_latched=1 WHERE id=?", (chat["id"],))


def view(config, chat):
    return dict(chat) | {"effective_chat_mode": effective_chat_mode(config, chat)}


def migrate(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(chats)")}
    if "chat_mode" not in columns:
        db.execute("""ALTER TABLE chats ADD COLUMN chat_mode TEXT NOT NULL DEFAULT 'manual'
                      CHECK(chat_mode IN ('auto','manual','secret'))""")
        db.execute("UPDATE chats SET chat_mode='secret' WHERE mode='secret'")
    for name in ("secret_latched", "private_taint"):
        if name not in columns:
            db.execute(f"ALTER TABLE chats ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(chat_turns)")}
    if "chat_mode" not in columns:
        db.execute("ALTER TABLE chat_turns ADD COLUMN chat_mode TEXT NOT NULL DEFAULT 'manual'")
        db.execute("""UPDATE chat_turns SET chat_mode='secret'
                      WHERE EXISTS (SELECT 1 FROM chats c WHERE c.id=chat_turns.chat_id AND c.chat_mode='secret')""")
    if "ref_conf_max" not in columns:
        db.execute("""ALTER TABLE chat_turns ADD COLUMN ref_conf_max TEXT NOT NULL DEFAULT 'normal'
                      CHECK(ref_conf_max IN ('normal','private'))""")
        db.execute("""UPDATE chat_turns SET ref_conf_max='private' WHERE EXISTS (
                      SELECT 1 FROM chat_messages m, json_each(m.refs_json) r
                      JOIN artifact_records a ON a.id=json_extract(r.value,'$.id')
                         OR (json_extract(r.value,'$.type')='run' AND a.source_run_id=json_extract(r.value,'$.id'))
                      WHERE m.turn_id=chat_turns.id AND a.sensitivity='private')""")
        db.execute("""UPDATE chats SET private_taint=1 WHERE EXISTS
                      (SELECT 1 FROM chat_turns WHERE chat_id=chats.id AND ref_conf_max='private')""")
