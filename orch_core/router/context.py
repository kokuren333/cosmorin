# SPDX-License-Identifier: Apache-2.0
"""Bounded classifier context assembled from evaluation cases and stored turns."""

from hashlib import sha256

from ..schema import encode
from .prompt import ROUTER_SYSTEM_PROMPT

HISTORY_LIMITS = {"user": 1200, "assistant": 600}


def snapshot(case, today):
    prior = case.get("prior_turn_delegation")
    return {
        "v": 1,
        "today": today,
        "chat_mode": case["mode"],
        "refs": [{"type": ref["type"], "label": ref["label"]} for ref in case.get("attachments", ())
                 if ref["type"] != "tool"],
        "prior_delegation": {key: prior[key] for key in ("tool", "state")} if prior else None,
        "explicit": {"tool": None, "search": "off", "workflow": False},
    }


def snapshot_from_turn(db, chat_id, turn_id, message_id, mode, refs, explicit, today):
    user = db.execute("SELECT rowid FROM chat_messages WHERE id=?", (message_id,)).fetchone()
    prior = db.execute("""SELECT t.delegation_tool AS tool,r.state FROM chat_turns t
                          LEFT JOIN runs r ON r.id=t.delegate_run_id
                          WHERE t.chat_id=? AND t.id!=? ORDER BY t.rowid DESC LIMIT 1""",
                       (chat_id, turn_id)).fetchone()
    return {
        "v": 1, "user_message_id": message_id, "user_rowid": user["rowid"], "today": today,
        "chat_mode": mode, "refs": [{"type": ref["type"], "label": ref["label"]} for ref in refs
                                    if ref["type"] != "tool"],
        "prior_delegation": dict(prior) if prior and prior["tool"] and prior["state"] else None,
        "explicit": explicit,
    }


def build_from_turn(db, chat_id, snapshot, settings):
    user = db.execute("""SELECT content FROM chat_messages WHERE chat_id=? AND id=? AND rowid=?
                         AND role='user' AND superseded_by IS NULL""",
                      (chat_id, snapshot["user_message_id"], snapshot["user_rowid"])).fetchone()
    if user is None:
        return None
    history = db.execute("""SELECT role,content FROM chat_messages
                            WHERE chat_id=? AND rowid<? AND role IN ('user','assistant')
                            AND superseded_by IS NULL ORDER BY rowid DESC LIMIT ?""",
                         (chat_id, snapshot["user_rowid"], settings.history_messages)).fetchall()
    return build({"user_input": user["content"], "history": [dict(row) for row in reversed(history)]}, snapshot, settings)


def clip(text, limit, *, tail=0):
    if len(text) <= limit:
        return text
    if not limit:
        return ""
    tail = min(tail, limit - 1)
    return text[:limit - tail - 1] + "…" + (text[-tail:] if tail else "")


def build(source, snapshot, settings):
    history = [
        {"role": row["role"], "content": clip(row["content"], HISTORY_LIMITS[row["role"]])}
        for row in source.get("history", ())
        if row["role"] in HISTORY_LIMITS and not row.get("superseded_by") and not row.get("delegation_result")
    ][-settings.history_messages:]
    user_input = clip(source["user_input"], min(4000, settings.max_context_chars),
                      tail=min(999, settings.max_context_chars // 4))
    attachments = list(snapshot["refs"])
    user_chars = len(user_input)
    attachment_chars = sum(len(ref["type"]) + len(ref["label"]) for ref in attachments)
    history_chars = sum(len(row["content"]) for row in history)
    while history and user_chars + attachment_chars + history_chars > settings.max_context_chars:
        history_chars -= len(history.pop(0)["content"])
    while attachments and user_chars + attachment_chars > settings.max_context_chars:
        ref = attachments.pop()
        attachment_chars -= len(ref["type"]) + len(ref["label"])
    data = {
        "today": snapshot["today"],
        "chat_mode": snapshot["chat_mode"],
        "history": history,
        "attachments": attachments,
        "prior_turn_delegation": snapshot["prior_delegation"],
        "user_input": user_input,
    }
    return [{"role": "system", "content": ROUTER_SYSTEM_PROMPT}, {"role": "user", "content": encode(data)}]


def input_sha(messages):
    return sha256(encode(messages).encode("utf-8")).hexdigest()
