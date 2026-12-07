# SPDX-License-Identifier: Apache-2.0
"""Router persistence, retention, and body-free audit views."""

from dataclasses import asdict

from .. import egress
from ..schema import encode, parse_json
from .policy import within_auto_fire_limits

LABELS = ("needed", "not_needed", "wrong_capability", "wrong_scope", "unsure")
STATES = ("pending", "running", "done", "skipped", "failed")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS router_decisions (
        id TEXT PRIMARY KEY,
        turn_id TEXT NOT NULL UNIQUE REFERENCES chat_turns(id) ON DELETE CASCADE,
        phase TEXT NOT NULL CHECK(phase IN ('shadow','active')),
        state TEXT NOT NULL CHECK(state IN ('pending','running','done','skipped','failed')),
        origin TEXT NOT NULL DEFAULT 'user_turn' CHECK(origin='user_turn'),
        chat_mode TEXT NOT NULL CHECK(chat_mode IN ('auto','manual')),
        snapshot_json TEXT NOT NULL, input_sha TEXT NOT NULL,
        schema_version TEXT NOT NULL, prompt_version TEXT NOT NULL, prompt_sha TEXT NOT NULL,
        model TEXT NOT NULL, model_fingerprint TEXT NOT NULL,
        status TEXT CHECK(status IN ('ok','invalid_json','schema_invalid','incoherent','timeout',
                                     'unavailable','preempted','mode_secret','snapshot_changed')),
        proposal_json TEXT, decision TEXT, capability TEXT, necessity TEXT, intent TEXT,
        reason_codes_json TEXT, context_sufficient INTEGER, confidence REAL, policy_json TEXT,
        action TEXT NOT NULL DEFAULT 'none' CHECK(action IN ('none','record','denied','fire','withdrawn')),
        withdraw_reason TEXT, delegate_run_id TEXT, attempts INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL, started_at REAL, finished_at REAL,
        latency_ms INTEGER, in_tok INTEGER, out_tok INTEGER, cached_tok INTEGER,
        owner_label TEXT CHECK(owner_label IN ('needed','not_needed','wrong_capability','wrong_scope','unsure')),
        labeled_at REAL)""",
    """CREATE INDEX IF NOT EXISTS router_decisions_queue ON router_decisions(state,created_at)
       WHERE state IN ('pending','running')""",
    "CREATE INDEX IF NOT EXISTS router_decisions_created ON router_decisions(created_at)",
    """CREATE TABLE IF NOT EXISTS router_fire_log (
       id TEXT PRIMARY KEY, ts REAL NOT NULL, day TEXT NOT NULL, capability TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS router_fire_log_ts ON router_fire_log(ts)",
)


def migrate(db):
    for statement in SCHEMA:
        db.execute(statement)


def prune(db, now, settings):
    db.execute("""DELETE FROM router_decisions WHERE created_at<?
                  AND state IN ('done','skipped','failed')
                  AND turn_id IN (SELECT id FROM chat_turns WHERE finished_at IS NOT NULL)""",
               (now - settings.audit.retention_days * 86400,))
    db.execute("DELETE FROM router_fire_log WHERE ts<?", (now - 2 * 86400,))


def fire_counts(db, now):
    return db.execute("""SELECT COUNT(CASE WHEN ts>=? THEN 1 END), COUNT(CASE WHEN day=? THEN 1 END)
                         FROM router_fire_log""", (now - 3600, egress.day(now))).fetchone()


def concurrent_auto(db):
    return db.execute("""SELECT COUNT(*) FROM chat_turns t
                         JOIN runs r ON r.id=t.delegate_run_id
                         WHERE (t.finished_at IS NULL OR r.finished_at IS NULL)
                         AND json_extract(r.snapshot_json,'$.delegation.router') IS NOT NULL""").fetchone()[0]


def fire_allowed(db, now, config):
    limits = config.router.quota
    hour, day = fire_counts(db, now)
    return (not concurrent_auto(db) and within_auto_fire_limits(hour, day, limits.auto_per_hour, limits.auto_per_day)
            and egress.daily_calls(db, now, reservations=True) < config.chat_daily_calls - limits.manual_reserve)


def claim(db, identity, now):
    return db.execute("""UPDATE router_decisions SET state='running',started_at=?,attempts=attempts+1
                         WHERE id=? AND state='pending' RETURNING *""", (now, identity)).fetchone()


def finish(db, row, state, status, now, *, result=None, policy=None, action="none"):
    proposal = asdict(result.proposal) if result and result.proposal else {}
    db.execute("""UPDATE router_decisions SET state=?,status=?,finished_at=?,action=?,policy_json=?,
                  proposal_json=?,decision=?,capability=?,necessity=?,intent=?,reason_codes_json=?,
                  context_sufficient=?,confidence=?,latency_ms=?,in_tok=?,out_tok=?,cached_tok=?
                  WHERE id=? AND state='running'""",
               (state, status, now, action, encode(policy) if policy else None,
                encode(proposal) if proposal else None,
                *(proposal.get(key) for key in ("decision", "capability", "necessity", "intent")),
                encode(proposal["reason_codes"]) if proposal else None,
                proposal.get("context_sufficient"), proposal.get("confidence"),
                result.latency_ms if result else None,
                *(result.usage.get(key) if result else None for key in ("in_tok", "out_tok", "cached_tok")),
                row["id"]))


def view(row, *, include_reason=False):
    policy = parse_json(row["policy_json"] or "{}")
    fields = ("phase", "state", "status", "decision", "capability", "necessity", "intent",
              "action", "latency_ms", "prompt_version", "owner_label")
    view = {key: row[key] for key in fields}
    view.update(reason_codes=parse_json(row["reason_codes_json"] or "[]"),
                denied_by=policy.get("denied_by"), would_fire_phase2=policy.get("would_fire_phase2"))
    if include_reason:
        view["reason"] = parse_json(row["proposal_json"] or "{}").get("reason")
    return view


def trace_view(db, turn_id):
    row = db.execute("SELECT * FROM router_decisions WHERE turn_id=?", (turn_id,)).fetchone()
    return view(row, include_reason=True) if row else None


def decisions(db, since, *, state=None, would_fire=False, unlabeled=False, phase=None):
    return db.execute("""SELECT * FROM router_decisions WHERE created_at>=?
                         AND (? IS NULL OR state=?) AND (? IS NULL OR phase=?)
                         AND (NOT ? OR json_extract(policy_json,'$.would_fire')=1)
                         AND (NOT ? OR owner_label IS NULL) ORDER BY created_at DESC,id""",
                      (since, state, state, phase, phase, would_fire, unlabeled))


def report(rows):
    fired = [row for row in rows if row["would_fire_phase2"] is True]
    missed = [row for row in rows if row["would_fire_phase2"] is False and row["owner_label"] == "needed"]
    explicit = [row for row in rows if row["explicit_search"] and row["decision"] is not None]
    needed = sum(row["owner_label"] == "needed" for row in fired)
    matches = sum(row["decision"] == "delegate" and row["capability"] == "web_research" for row in explicit)
    return {"labeled": len(rows), "would_fire": len(fired), "needed_when_fired": needed,
            "precision": needed / len(fired) if fired else None, "missed": len(missed),
            "explicit_search": len(explicit), "explicit_matches": matches,
            "explicit_agreement": matches / len(explicit) if explicit else None}
