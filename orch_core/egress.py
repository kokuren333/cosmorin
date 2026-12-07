# SPDX-License-Identifier: Apache-2.0
"""Body-free egress accounting, screening, and retention."""

from datetime import datetime
from hashlib import sha256
from ipaddress import IPv4Address, ip_network
import logging
import re
from time import time
import unicodedata
from uuid import uuid4
from zoneinfo import ZoneInfo

from .router.guard import require_execution
from .schema import encode, parse_json

TOKYO = ZoneInfo("Asia/Tokyo")
LOG = logging.getLogger(__name__)
HIDDEN_TYPES = ("egress_payload", "reasoning")
CONVERSATION_PARTS = {"query", "review_target", "context_brief"}
REVIEW_EXCLUDED = tuple(map(ip_network, ("127.0.0.0/8", "0.0.0.0/32", "10.0.0.0/8",
                                         "172.16.0.0/12", "192.168.0.0/16", "192.0.2.0/24",
                                         "198.51.100.0/24", "203.0.113.0/24")))
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS egress_log (
        id TEXT PRIMARY KEY, ts REAL NOT NULL, origin TEXT NOT NULL CHECK(origin IN ('delegation','workflow')),
        chat_id TEXT, turn_id TEXT, run_id TEXT, node_id TEXT, attempt INTEGER,
        tool TEXT, kind TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
        reason TEXT NOT NULL CHECK(reason IN ('explicit_at','workflow_node','escalation','auto_router')),
        chat_mode TEXT, payload_sha TEXT NOT NULL, payload_chars INTEGER NOT NULL, payload_bytes INTEGER NOT NULL,
        parts_json TEXT NOT NULL, screening_json TEXT NOT NULL, approval_id TEXT,
        outcome TEXT NOT NULL CHECK(outcome IN ('sent','refused','failed','cancelled')), usage_json TEXT,
        UNIQUE(run_id,node_id,attempt))""",
    "CREATE INDEX IF NOT EXISTS egress_log_ts ON egress_log(ts)",
    "CREATE INDEX IF NOT EXISTS egress_log_chat ON egress_log(chat_id)",
    "CREATE INDEX IF NOT EXISTS egress_log_run ON egress_log(run_id)",
    """CREATE TABLE IF NOT EXISTS egress_daily (
        day TEXT NOT NULL, provider TEXT NOT NULL, origin TEXT NOT NULL CHECK(origin IN ('delegation','workflow')),
        calls INTEGER NOT NULL DEFAULT 0, refused INTEGER NOT NULL DEFAULT 0,
        in_tok INTEGER NOT NULL DEFAULT 0, out_tok INTEGER NOT NULL DEFAULT 0, cached_tok INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(day,provider,origin))""",
)


def sha(value):
    return sha256(value.encode("utf-8")).hexdigest()


def payload_metadata(prompt):
    return {"payload_sha": sha(prompt), "payload_chars": len(prompt), "payload_bytes": len(prompt.encode("utf-8"))}


def part_metadata(parts):
    return [{key: value for key, value in part.items() if key not in {"text", "label"}} |
            {"chars": len(part["text"]), "sha": sha(part["text"])} for part in parts]


def day(now):
    return datetime.fromtimestamp(now, TOKYO).date().isoformat()


def provider(kind):
    return "anthropic" if kind == "claude-write" else "openai"


def daily_calls(db, now, *, reservations=False):
    sent = db.execute("""SELECT COALESCE(SUM(calls),0) FROM egress_daily
                         WHERE day=? AND origin='delegation'""", (day(now),)).fetchone()[0]
    if reservations:
        sent += db.execute("""SELECT COUNT(*) FROM runs r WHERE origin_kind='delegation'
                              AND (r.finished_at IS NULL OR EXISTS
                                   (SELECT 1 FROM usage u WHERE u.run_id=r.id AND u.outcome IS NULL))
                              AND NOT EXISTS (SELECT 1 FROM egress_log l
                                  WHERE l.run_id=r.id AND l.outcome IN ('sent','failed'))""").fetchone()[0]
    return sent


def migrate(db):
    from . import registry

    for statement in SCHEMA:
        db.execute(statement)
    columns = {row["name"] for row in db.execute("PRAGMA table_info(run_attempt_trace)")}
    if "egress_json" not in columns:
        db.execute("ALTER TABLE run_attempt_trace ADD COLUMN egress_json TEXT")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(runs)")}
    for name in ("chat_turn_id", "egress_payload_sha", "exec_mode_at_start"):
        if name not in columns:
            db.execute(f"ALTER TABLE runs ADD COLUMN {name} TEXT")
    db.execute("UPDATE runs SET origin_kind='workflow' WHERE origin_kind IS NULL OR origin_kind IN ('api','chat','cli')")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(chat_turns)")}
    for name in ("delegation_tool", "delegate_run_id"):
        if name not in columns:
            db.execute(f"ALTER TABLE chat_turns ADD COLUMN {name} TEXT")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(artifact_records)")}
    if "approval_id" not in columns:
        db.execute("ALTER TABLE artifact_records ADD COLUMN approval_id TEXT")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(workflows)")}
    if "class" not in columns:
        db.execute("""ALTER TABLE workflows ADD COLUMN class TEXT NOT NULL DEFAULT 'user'
                      CHECK(class IN ('user','platform'))""")
    if db.execute("INSERT OR IGNORE INTO phase2_migrations VALUES ('p02_egress')").rowcount:
        db.execute("DROP INDEX policy_approvals_target")
        db.execute("ALTER TABLE policy_approvals RENAME TO policy_approvals_legacy")
        db.execute(registry.APPROVAL_SCHEMA)
        db.execute("INSERT INTO policy_approvals SELECT * FROM policy_approvals_legacy")
        db.execute("DROP TABLE policy_approvals_legacy")
        db.execute(registry.SCHEMA[-1])
        now = datetime.now(TOKYO)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        db.execute("""INSERT INTO egress_daily(day,provider,origin,calls,in_tok,out_tok,cached_tok)
                      SELECT ?,CASE WHEN kind='claude-write' THEN 'anthropic' ELSE 'openai' END,'delegation',
                      SUM(calls),COALESCE(SUM(in_tok),0),COALESCE(SUM(out_tok),0),COALESCE(SUM(cached_tok),0)
                      FROM usage WHERE origin='chat' AND ts>=? GROUP BY 2""",
                   (now.date().isoformat(), start))


def log(db, *, meta, kind, model, outcome, origin, reason, chat_id=None, turn_id=None, run_id=None,
        node_id=None, attempt=None, tool=None, chat_mode=None, parts=(), screening=(), approval_id=None,
        usage=None, destination=None):
    require_execution()
    identity, now = f"eg_{uuid4().hex}", time()
    destination = destination or provider(kind)
    inserted = db.execute("""INSERT INTO egress_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                             ON CONFLICT(run_id,node_id,attempt) DO NOTHING""",
                          (identity, now, origin, chat_id, turn_id, run_id, node_id, attempt, tool,
                           kind, destination, model or "", reason, chat_mode, meta["payload_sha"],
                           meta["payload_chars"], meta["payload_bytes"], encode(list(parts)),
                           encode(list(screening)), approval_id, outcome, encode(usage) if usage is not None else None))
    if not inserted.rowcount:
        return None
    if outcome != "cancelled":
        counters = usage or {}
        db.execute("""INSERT INTO egress_daily VALUES (?,?,?,?,?,?,?,?)
                      ON CONFLICT(day,provider,origin) DO UPDATE SET calls=calls+excluded.calls,
                      refused=refused+excluded.refused,in_tok=in_tok+excluded.in_tok,
                      out_tok=out_tok+excluded.out_tok,cached_tok=cached_tok+excluded.cached_tok""",
                   (day(now), destination, origin, (counters.get("calls", 1) or 0) if outcome != "refused" else 0,
                    int(outcome == "refused"), *(counters.get(key) or 0 for key in ("in_tok", "out_tok", "cached_tok"))))
    return identity


def delete_parent(db, config, column, identity):
    if getattr(config, "egress_keep", False):
        columns = {"chat_id": "chat_id=NULL,turn_id=NULL", "run_id": "run_id=NULL,node_id=NULL,attempt=NULL"}
        db.execute(f"UPDATE egress_log SET {columns[column]} WHERE {column}=?", (identity,))
    else:
        db.execute(f"DELETE FROM egress_log WHERE {column}=?", (identity,))


def parent_archived(row):
    return False


def prune(db, config, now):
    cutoff = now - getattr(config, "egress_retention_days", 90) * 86400
    db.executemany("DELETE FROM egress_log WHERE id=?", [
        (row["id"],) for row in db.execute("SELECT * FROM egress_log WHERE ts<?", (cutoff,))
        if not parent_archived(row)
    ])
    today = datetime.fromtimestamp(now, TOKYO).date()
    month = today.year * 12 + today.month - 1 - 12
    db.execute("DELETE FROM egress_daily WHERE day<?", (f"{month // 12:04}-{month % 12 + 1:02}-01",))


def view(row):
    entry = dict(row)
    for key in ("parts", "screening", "usage"):
        value = entry.pop(f"{key}_json")
        entry[key] = parse_json(value) if value is not None else None
    return entry


def personal_terms(path):
    terms = []
    if path is None or not path.exists():
        return ()
    ignored = 0
    for line, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        term = unicodedata.normalize("NFKC", raw).strip()
        if not term or term.startswith("#"):
            continue
        if len(term) < (3 if term.isascii() else 2):
            LOG.warning("personal_terms_short line=%d", line)
            continue
        if len(terms) == 500:
            ignored += 1
            continue
        pattern = re.escape(term)
        if term.isascii():
            pattern = rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])"
        terms.append(re.compile(pattern, re.IGNORECASE | re.ASCII if term.isascii() else 0))
    if ignored:
        LOG.warning("personal_terms_limit ignored=%d", ignored)
    return tuple(terms)


def normalized_with_offsets(text):
    # Normalize combining sequences together and map expansions to source offsets.
    chunks, offsets = [], []
    start = 0
    while start < len(text):
        end = start + 1
        while end < len(text) and (unicodedata.combining(text[end]) or text[end] in "ﾞﾟ"):
            end += 1
        chunk = unicodedata.normalize("NFKC", text[start:end])
        chunks.append(chunk)
        offsets.extend([(start, end)] * len(chunk))
        start = end
    return "".join(chunks), offsets


def my_number_valid(text):
    digits = re.sub(r"[^0-9]", "", text)
    if len(digits) != 12:
        return False
    total = sum(int(n) * (index % 6 + 2) for index, n in enumerate(reversed(digits[:-1])))
    remainder = total % 11
    return int(digits[-1]) == (0 if remainder <= 1 else 11 - remainder)


def review_matches(config, text):
    normalized, offsets = normalized_with_offsets(text)
    patterns = (*getattr(config, "egress_review", ()),
                *(("personal_terms", pattern) for pattern in getattr(config, "personal_terms", ())))
    results = []
    for rule, pattern in patterns:
        for match in pattern.finditer(normalized):
            if not match[0]:
                continue
            if rule == "my_number_like" and not my_number_valid(match[0]):
                continue
            if rule == "ip_address":
                if re.search(r"(?:v|version[ \t]*)$", normalized[max(0, match.start() - 32):match.start()], re.I):
                    continue
                try:
                    address = IPv4Address(match[0])
                except ValueError:
                    continue
                if any(address in network for network in REVIEW_EXCLUDED):
                    continue
            results.append({"rule": rule, "start": offsets[match.start()][0], "end": offsets[match.end()-1][1]})
    return sorted(results, key=lambda hit: (hit["start"], hit["end"], hit["rule"]))
