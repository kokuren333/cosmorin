# SPDX-License-Identifier: Apache-2.0
"""Queue local-only shadow inference and evaluate active decisions."""

from functools import partial
import logging
from threading import Lock
from time import time
from types import SimpleNamespace
from uuid import uuid4

from .. import egress, modes, observability, quota
from ..schema import encode, parse_json
from . import audit, context, policy, settings
from .classifier import Classification, classify, explicit_search_followup
from .guard import shadow_guard
from .prompt import ROUTER_PROMPT_VERSION, prompt_sha
from .types import SCHEMA_VERSION

LOG = logging.getLogger(__name__)


class InferenceSkipped(Exception):
    pass


class RouterService:
    def __init__(self, chat):
        self.config = chat.config
        self.provider = chat.brains.router
        self.store = chat.store
        self.executor = chat.executor
        self.stopping = lambda: chat.closed
        self.host = SimpleNamespace(config=chat.config, complete=chat.complete)
        self.subscription = None
        self.lock = Lock()
        self.draining = False
        self.shadow_job = None

    def mode(self):
        return settings.effective_mode(self.config, provider=self.provider)

    def insert_at_start(self, db, chat_id, turn_id, message_id, chat_mode, refs, explicit):
        if chat_mode == "secret":
            return
        mode, _ = self.mode()
        if mode == "off":
            return
        phase = ("active" if mode == "active" and chat_mode == "auto" and not explicit["tool"]
                 and explicit["search"] == "off" and not explicit["workflow"] else "shadow")
        now = time()
        snapshot = context.snapshot_from_turn(db, chat_id, turn_id, message_id, chat_mode, refs, explicit,
                                              egress.day(now))
        messages = context.build_from_turn(db, chat_id, snapshot, self.config.router.classifier)
        db.execute("""INSERT INTO router_decisions(id,turn_id,phase,state,chat_mode,snapshot_json,input_sha,
                      schema_version,prompt_version,prompt_sha,model,model_fingerprint,created_at)
                      VALUES (?,?,?,'pending',?,?,?,?,?,?,?,?,?)""",
                   (f"rd_{uuid4().hex}", turn_id, phase, chat_mode, encode(snapshot), context.input_sha(messages),
                    SCHEMA_VERSION, ROUTER_PROMPT_VERSION, prompt_sha(), self.provider.model,
                    settings.model_fingerprint(self.config, provider=self.provider), now))
        return phase == "active"

    def kick(self, *, pending_only=False):
        with self.lock:
            if self.draining or self.stopping():
                return
            if pending_only:
                with self.store.connection() as db:
                    if not db.execute("""SELECT 1 FROM router_decisions
                                         WHERE state='pending' AND phase='shadow' LIMIT 1""").fetchone():
                        return
            self.draining = True
            try:
                self.executor.submit(self.drain)
            except RuntimeError:
                self.draining = False
                if not self.stopping():
                    raise

    def preempt(self):
        with self.lock:
            if self.shadow_job is not None:
                self.shadow_job.cancel()

    def recover(self):
        with self.store.connection(write=True) as db:
            db.execute("""UPDATE router_decisions SET state='pending',started_at=NULL
                          WHERE phase='shadow' AND state='running'""")
            db.execute("""UPDATE router_decisions SET state='failed',status='unavailable',finished_at=?
                          WHERE phase='active' AND (state IN ('pending','running') OR
                                (state='done' AND action='none' AND json_extract(policy_json,'$.would_fire')=1))""", (time(),))
        self.prune()

    def prune(self):
        with self.store.connection(write=True) as db:
            audit.prune(db, time(), self.config.router)

    def next_shadow(self):
        from ..chat import TurnJob

        with self.lock:
            if self.stopping():
                return None, None
            with self.store.connection(write=True) as db:
                if (db.execute("SELECT 1 FROM chat_turns WHERE finished_at IS NULL LIMIT 1").fetchone()
                        or quota.active_calls(db, "local")):
                    return None, None
                candidate = db.execute("""SELECT id FROM router_decisions WHERE phase='shadow' AND state='pending'
                                          ORDER BY created_at,id LIMIT 1""").fetchone()
                if candidate is None:
                    return None, None
                row = audit.claim(db, candidate["id"], time())
            if row is None:
                return None, None
            self.shadow_job = TurnJob()
            return row, self.shadow_job

    def drain(self):
        try:
            while True:
                row, job = self.next_shadow()
                if row is None:
                    return
                try:
                    with shadow_guard():
                        self.run_shadow(row, job)
                except Exception:
                    LOG.exception("router_shadow_failed decision_id=%s", row["id"])
                    with self.store.connection(write=True) as db:
                        audit.finish(db, row, "failed", "unavailable", time(), action="record")
                finally:
                    with self.lock:
                        self.shadow_job = None
        finally:
            with self.lock:
                self.draining = False

    def checked_messages(self, db, row, chat, snapshot):
        if chat is None:
            return None, "snapshot_changed"
        if modes.effective_chat_mode(self.config, chat) == "secret":
            return None, "mode_secret"
        if row["prompt_sha"] != prompt_sha() or row["model_fingerprint"] != settings.model_fingerprint(
                self.config, provider=self.provider):
            return None, "snapshot_changed"
        messages = context.build_from_turn(db, chat["id"], snapshot, self.config.router.classifier)
        if not messages or context.input_sha(messages) != row["input_sha"]:
            return None, "snapshot_changed"
        return messages, None

    @staticmethod
    def chat_for_turn(db, turn_id):
        return db.execute("""SELECT c.* FROM chats c JOIN chat_turns t ON t.chat_id=c.id WHERE t.id=?""",
                          (turn_id,)).fetchone()

    def classify(self, row, job, messages):
        def authorize():
            with self.store.connection() as db:
                chat = self.chat_for_turn(db, row["turn_id"])
                if chat is None:
                    raise InferenceSkipped("snapshot_changed")
                if modes.effective_chat_mode(self.config, chat) == "secret":
                    raise InferenceSkipped("mode_secret")
                mode, _ = self.mode()
                if mode == "off" or row["phase"] == "active" and mode != "active":
                    raise InferenceSkipped("unavailable")

        host = SimpleNamespace(config=self.config, complete=partial(self.host.complete, authorize_request=authorize))
        try:
            return classify(host, job, messages, trace_turn=row["turn_id"],
                            user_input=parse_json(messages[-1]["content"])["user_input"])
        except InferenceSkipped as error:
            return Classification(str(error), flags={"skipped": True})

    def run_shadow(self, row, job):
        snapshot = parse_json(row["snapshot_json"])
        with self.store.connection() as db:
            chat = self.chat_for_turn(db, row["turn_id"])
            messages, skipped = self.checked_messages(db, row, chat, snapshot)
        result = self.classify(row, job, messages) if not skipped else None
        with self.store.connection(write=True) as db:
            chat = self.chat_for_turn(db, row["turn_id"])
            if chat is None:
                return
            if modes.effective_chat_mode(self.config, chat) == "secret":
                skipped = "mode_secret"
            if skipped or result.flags.get("skipped"):
                audit.finish(db, row, "skipped", skipped or result.status, time(), action="record")
            elif job.stop.is_set() or result.status == "preempted":
                if row["attempts"] >= self.config.router.shadow.max_attempts:
                    audit.finish(db, row, "failed", "preempted", time(), action="record")
                else:
                    db.execute("""UPDATE router_decisions SET state='pending',started_at=NULL
                                  WHERE id=? AND state='running'""", (row["id"],))
            else:
                turn = db.execute("SELECT * FROM chat_turns WHERE id=?", (row["turn_id"],)).fetchone()
                outcome = self.evaluate(db, result, chat, turn, snapshot, policy.SIMULATED_PHASE2)
                audit.finish(db, row, "done", result.status, time(), result=result,
                             policy=outcome, action="record")

    def evaluate(self, db, result, chat, turn, snapshot, profile):
        now = time()
        explicit = snapshot["explicit"]
        counts = {}
        if not profile.simulate:
            hour, day = audit.fire_counts(db, now)
            windows = self.subscription.view()["windows"] if self.subscription else {}
            counts = {"concurrent_auto": audit.concurrent_auto(db), "auto_calls_hour": hour,
                      "auto_calls_day": day, "daily_calls": egress.daily_calls(db, now, reservations=True),
                      "daily_limit": self.config.chat_daily_calls,
                      "codex_used_percent": windows.get("5h", {}).get("used_percent")}
        ctx = policy.Context(status=result.status, chat_mode=modes.effective_chat_mode(self.config, chat),
                             explicit_tool=explicit["tool"], explicit_search=explicit["search"],
                             explicit_workflow=explicit["workflow"], private_taint=bool(chat["private_taint"]),
                             ref_conf_max=turn["ref_conf_max"], delegate_run_id=turn["delegate_run_id"], **counts)
        outcome = policy.evaluate(result.proposal.for_policy() if result.proposal else None, ctx, profile)
        view = {"profile": "phase2_sim" if profile.simulate else "config", "checks": outcome.checks,
                "would_fire": outcome.would_fire, "denied_by": outcome.denied_by,
                "evidence_verified": result.flags.get("evidence_verified")}
        if profile.simulate:
            view["would_fire_phase2"] = outcome.would_fire
        if result.flags.get("explicit_search_followup"):
            view["explicit_search_followup"] = True
        return view

    def run_active(self, job, chat_id, turn_id):
        """Return (decision, duplicate) for the original user turn."""
        with self.store.connection(write=True) as db:
            original = db.execute("SELECT * FROM router_decisions WHERE phase='active' AND turn_id=?",
                                  (turn_id,)).fetchone()
            if original is None:
                return None, False
            row = audit.claim(db, original["id"], time())
            if row is None:
                return None, True
            snapshot = parse_json(row["snapshot_json"])
            chat = self.chat_for_turn(db, turn_id)
            messages, skipped = self.checked_messages(db, row, chat, snapshot)
            if skipped or self.mode()[0] != "active":
                audit.finish(db, row, "skipped", skipped or "unavailable", time())
                return None, False
            self.store.emit(db, "chat", turn_id, "phase", phase="routing")
            user_input = parse_json(messages[-1]["content"])["user_input"]
            result = explicit_search_followup(user_input)
            if result:
                previous = db.execute("""SELECT t.state,d.action,d.decision FROM chat_turns t
                                         LEFT JOIN router_decisions d ON d.turn_id=t.id
                                         WHERE t.chat_id=? AND t.id!=? ORDER BY t.rowid DESC LIMIT 1""",
                                      (chat_id, turn_id)).fetchone()
                if previous is None or tuple(previous) != ("succeeded", "denied", "direct"):
                    result = None
        if result is None:
            result = self.classify(row, job, messages)
        with self.store.connection(write=True) as db:
            turn = db.execute("SELECT * FROM chat_turns WHERE id=? AND chat_id=?", (turn_id, chat_id)).fetchone()
            chat = self.chat_for_turn(db, turn_id)
            if chat is None:
                return None, True
            if job.stop.is_set() or turn["finished_at"] is not None:
                audit.finish(db, row, "failed", "preempted", time())
                return None, True
            if modes.effective_chat_mode(self.config, chat) == "secret":
                audit.finish(db, row, "skipped", "mode_secret", time())
                return None, False
            if result.flags.get("skipped") or self.mode()[0] != "active":
                audit.finish(db, row, "skipped", result.status if result.flags.get("skipped") else "unavailable", time())
                return None, False
            outcome = self.evaluate(db, result, chat, turn, snapshot, policy.profile_from_config(self.config))
            proposal = result.proposal
            # Only the transaction that creates the run records an actual fire.
            action = "none" if result.status != "ok" or outcome["would_fire"] else "denied"
            audit.finish(db, row, "done", result.status, time(), result=result, policy=outcome, action=action)
            observability.decision(self.store, db, "chat", turn_id, "router", "router_decided",
                                   decision=proposal.decision if proposal else None,
                                   capability=proposal.capability if proposal else None,
                                   necessity=proposal.necessity if proposal else None,
                                   action="fire" if outcome["would_fire"] else action, denied_by=outcome["denied_by"])
            return ({"id": row["id"], "capability": proposal.capability,
                     "reason_codes": proposal.reason_codes} if outcome["would_fire"] else None), False
