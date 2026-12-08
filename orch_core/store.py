# SPDX-License-Identifier: Apache-2.0
"""SQLite state, append-only events, and content-addressed artifacts."""

from contextlib import contextmanager, nullcontext
import fcntl
from hashlib import sha256
from pathlib import Path
import os
import sqlite3
from tempfile import NamedTemporaryFile
from time import time
from uuid import uuid4

from . import artifacts, brain_usage, egress, gateway, modes, observability, reasoning, registry, subscriptions
from . import assets
from .adapter import is_cloud
from .router import audit as router_audit
from .router.guard import require_execution
from .production import BLOB_PREFIX, StorageUnavailable
from .schema import Invalid, encode, parse_json
from .template import Workflow, active_refs, apply_style_assets, digest

RUN_DONE = ("succeeded", "failed", "cancelled")
NODE_DONE = ("succeeded", "skipped", "failed", "blocked", "cancelled")
REUSABLE = ("succeeded", "skipped")

USAGE_SCHEMA = """CREATE TABLE IF NOT EXISTS usage (
    ts REAL NOT NULL, run_id TEXT, node_id TEXT, attempt INTEGER NOT NULL,
    pool TEXT, provider TEXT, kind TEXT NOT NULL, model TEXT, calls INTEGER NOT NULL,
    cloud INTEGER NOT NULL,
    reserved_tokens INTEGER NOT NULL DEFAULT 0, in_tok INTEGER, out_tok INTEGER,
    cached_tok INTEGER, wall_ms INTEGER, outcome TEXT, exit_code INTEGER,
    origin TEXT NOT NULL DEFAULT 'run' CHECK (origin IN ('run', 'chat')),
    chat_id TEXT, turn_id TEXT, call_id TEXT UNIQUE,
    CHECK ((origin='run' AND run_id IS NOT NULL AND node_id IS NOT NULL) OR
           (origin='chat' AND run_id IS NULL AND node_id IS NULL AND chat_id IS NOT NULL
            AND turn_id IS NOT NULL AND call_id IS NOT NULL)),
    FOREIGN KEY (run_id, node_id) REFERENCES nodes(run_id, node_id),
    PRIMARY KEY (run_id, node_id, attempt)
)"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, template_id TEXT NOT NULL, template_sha TEXT NOT NULL,
    template_json TEXT NOT NULL, inputs_json TEXT NOT NULL, mode TEXT NOT NULL
        CHECK (mode IN ('normal', 'secret')),
    state TEXT NOT NULL, parent_run_id TEXT REFERENCES runs(id), rerun_from TEXT,
    forced_json TEXT NOT NULL, idempotency_key TEXT UNIQUE, fake_json TEXT NOT NULL,
    created_at REAL NOT NULL, started_at REAL, finished_at REAL, error_class TEXT,
    active_since REAL, active_seconds REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS nodes (
    run_id TEXT NOT NULL REFERENCES runs(id), node_id TEXT NOT NULL, state TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0, kind TEXT, model TEXT, effort TEXT, pool TEXT,
    retries INTEGER NOT NULL DEFAULT 0, route INTEGER NOT NULL DEFAULT -1,
    pending_route INTEGER, retry_at REAL, cache_key TEXT, error_class TEXT, error_msg TEXT,
    started_at REAL, finished_at REAL, reused_from TEXT REFERENCES runs(id),
    PRIMARY KEY (run_id, node_id)
);
CREATE TABLE IF NOT EXISTS artifacts (
    sha TEXT PRIMARY KEY, path TEXT NOT NULL, bytes INTEGER NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS production_blob_copies (sha TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS pending_artifact_unlinks (sha TEXT PRIMARY KEY, path TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS node_outputs (
    run_id TEXT NOT NULL, node_id TEXT NOT NULL, name TEXT NOT NULL,
    artifact_sha TEXT NOT NULL REFERENCES artifacts(sha), type TEXT NOT NULL,
    FOREIGN KEY (run_id, node_id) REFERENCES nodes(run_id, node_id),
    PRIMARY KEY (run_id, node_id, name)
);
CREATE TABLE IF NOT EXISTS approvals (
    run_id TEXT NOT NULL, node_id TEXT NOT NULL, route INTEGER NOT NULL,
    decision TEXT NOT NULL, edited_json TEXT, note TEXT, ts REAL NOT NULL,
    FOREIGN KEY (run_id, node_id) REFERENCES nodes(run_id, node_id),
    PRIMARY KEY (run_id, node_id, route)
);
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK (mode IN ('normal', 'secret')),
    title TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_turns (
    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    search TEXT NOT NULL, state TEXT NOT NULL, idempotency_key TEXT,
    request_sha TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL,
    UNIQUE(chat_id, idempotency_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_chat_turn ON chat_turns(chat_id) WHERE finished_at IS NULL;
CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
    role TEXT NOT NULL, content TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_tool_calls (
    id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
    query TEXT NOT NULL, state TEXT NOT NULL, decision TEXT,
    error_class TEXT, findings_sha TEXT REFERENCES artifacts(sha),
    started_at REAL NOT NULL, finished_at REAL
);
CREATE TABLE IF NOT EXISTS runner_session (slot INTEGER PRIMARY KEY CHECK (slot = 1));
"""


EVENTS_SCHEMA = """CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT REFERENCES runs(id),
    scope TEXT NOT NULL, scope_id TEXT NOT NULL, ts REAL NOT NULL,
    type TEXT NOT NULL, payload_json TEXT NOT NULL
)"""


class IdempotencyConflict(Invalid):
    pass


class RunMissing(Invalid):
    pass


class RunDeleteConflict(Invalid):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


STATE_DB = "state.sqlite"


class Store:
    def __init__(self, root, production_storage=None, *, orch_assets=None):
        self.production_storage = production_storage
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db_path = self.root / STATE_DB
        if not self.db_path.exists():
            self.db_path.touch(mode=0o600)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL").close()
            db.executescript(SCHEMA)
        with self.connection(write=True) as db:
            events = [row["name"] for row in db.execute("PRAGMA table_info(events)")]
            if events and "scope" not in events:
                db.execute("ALTER TABLE events RENAME TO events_legacy")
            db.execute(EVENTS_SCHEMA)
            if events and "scope" not in events:
                db.execute("""INSERT INTO events(seq,run_id,scope,scope_id,ts,type,payload_json)
                              SELECT seq,run_id,'run',run_id,ts,type,payload_json FROM events_legacy""")
                db.execute("DROP TABLE events_legacy")
            db.execute("CREATE INDEX IF NOT EXISTS events_scope_seq ON events(scope,scope_id,seq)")
            db.execute("CREATE INDEX IF NOT EXISTS events_run_seq ON events(run_id,seq)")
            if "request_sha" not in {row["name"] for row in db.execute("PRAGMA table_info(runs)")}:
                db.execute("ALTER TABLE runs ADD COLUMN request_sha TEXT")
            columns = [row["name"] for row in db.execute("PRAGMA table_info(usage)")]
            if columns and "origin" not in columns:
                db.execute("ALTER TABLE usage RENAME TO usage_legacy")
            db.execute(USAGE_SCHEMA)
            if columns and "origin" not in columns:
                fields = ",".join(columns)
                db.execute(f"INSERT INTO usage ({fields}) SELECT {fields} FROM usage_legacy")
                db.execute("DROP TABLE usage_legacy")
            db.execute("CREATE INDEX IF NOT EXISTS usage_pool_ts ON usage(pool, ts)")
            self.migrate_phase2(db)
            gateway.migrate(db)
            artifacts.migrate_transfer(db)
            db.execute(subscriptions.SCHEMA)
            db.execute(brain_usage.SCHEMA)
            db.execute(assets.SCHEMA)
        if orch_assets is not None:
            with self.connection(write=True) as db:
                assets.ensure_bundled(self, db, orch_assets)
        self.unlink_deleted_artifacts()

    @staticmethod
    def migrate_phase2(db):
        columns = {row["name"] for row in db.execute("PRAGMA table_info(runs)")}
        for name, definition in {
            "workflow_version": "INTEGER", "definition_sha": "TEXT", "snapshot_json": "TEXT",
            "chat_id": "TEXT REFERENCES chats(id) ON DELETE SET NULL", "chat_anchor": "TEXT",
            "origin_kind": "TEXT NOT NULL DEFAULT 'workflow' CHECK(origin_kind IN ('workflow','delegation'))",
            "event_start_seq": "INTEGER", "rework_feedback": "TEXT",
        }.items():
            if name not in columns:
                db.execute(f"ALTER TABLE runs ADD COLUMN {name} {definition}")
        messages = {row["name"]: row for row in db.execute("PRAGMA table_info(chat_messages)")}
        if "refs_json" not in messages:
            db.execute("ALTER TABLE chat_messages RENAME TO chat_messages_legacy")
            db.execute("""CREATE TABLE chat_messages (
                id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                turn_id TEXT REFERENCES chat_turns(id) ON DELETE CASCADE, role TEXT NOT NULL,
                content TEXT NOT NULL, created_at REAL NOT NULL, refs_json TEXT NOT NULL DEFAULT '[]',
                launch INTEGER NOT NULL DEFAULT 0, idempotency_key TEXT, request_sha TEXT,
                UNIQUE(chat_id,idempotency_key))""")
            db.execute("""INSERT INTO chat_messages(id,chat_id,turn_id,role,content,created_at)
                          SELECT id,chat_id,turn_id,role,content,created_at FROM chat_messages_legacy""")
            db.execute("DROP TABLE chat_messages_legacy")
        turn_columns = {row["name"] for row in db.execute("PRAGMA table_info(chat_turns)")}
        if "event_start_seq" not in turn_columns:
            db.execute("ALTER TABLE chat_turns ADD COLUMN event_start_seq INTEGER")
        if "event_start_seq" not in columns:
            db.execute("""UPDATE runs SET event_start_seq=(SELECT MIN(seq) FROM events
                          WHERE scope='run' AND scope_id=runs.id)""")
        if "event_start_seq" not in turn_columns:
            db.execute("""UPDATE chat_turns SET event_start_seq=(SELECT MIN(seq) FROM events
                          WHERE scope='chat' AND scope_id=chat_turns.id)""")
        if "regenerates" not in turn_columns:
            db.execute("ALTER TABLE chat_turns ADD COLUMN regenerates TEXT REFERENCES chat_turns(id)")
        if "superseded_by" not in messages:
            db.execute("ALTER TABLE chat_messages ADD COLUMN superseded_by TEXT REFERENCES chat_turns(id)")
        Store.migrate_chat_search(db)
        db.execute("CREATE INDEX IF NOT EXISTS runs_chat ON runs(chat_id,created_at)")
        db.execute("CREATE INDEX IF NOT EXISTS runs_workflow ON runs(template_id,workflow_version)")
        db.execute("CREATE INDEX IF NOT EXISTS chat_messages_turn ON chat_messages(turn_id)")
        chat_columns = {row["name"] for row in db.execute("PRAGMA table_info(chats)")}
        if "provider_id" not in chat_columns:
            db.execute("ALTER TABLE chats ADD COLUMN provider_id TEXT")
        if "provider_id" not in turn_columns:
            db.execute("ALTER TABLE chat_turns ADD COLUMN provider_id TEXT NOT NULL DEFAULT 'local'")
        if "capture_reasoning" not in turn_columns:
            db.execute("ALTER TABLE chat_turns ADD COLUMN capture_reasoning INTEGER NOT NULL DEFAULT 0")
        for statement in (*registry.SCHEMA, *artifacts.SCHEMA, *reasoning.SCHEMA,
                          observability.SCHEMA, observability.CHAT_SCHEMA):
            db.execute(statement)
        if "internal" not in {row["name"] for row in db.execute("PRAGMA table_info(workflows)")}:
            db.execute("ALTER TABLE workflows ADD COLUMN internal INTEGER NOT NULL DEFAULT 0")
        spans = {row["name"] for row in db.execute("PRAGMA table_info(chat_local_spans)")}
        for column, kind in {"reasoning_tok": "INTEGER", "tokens_per_second": "REAL", "context_limit": "INTEGER",
                             "total_tok": "INTEGER", "provider_id": "TEXT NOT NULL DEFAULT 'local'",
                             "cloud": "INTEGER NOT NULL DEFAULT 0"}.items():
            if column not in spans:
                db.execute(f"ALTER TABLE chat_local_spans ADD COLUMN {column} {kind}")
        db.execute("CREATE INDEX IF NOT EXISTS chat_spans_turn ON chat_local_spans(turn_id)")
        artifacts.backfill(db)
        modes.migrate(db)
        egress.migrate(db)
        router_audit.migrate(db)

    @staticmethod
    def migrate_chat_search(db):
        exists = db.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_messages_fts'").fetchone()
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts USING fts5(
                      content, chat_id UNINDEXED, message_id UNINDEXED, tokenize='trigram')""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS chat_messages_fts_insert AFTER INSERT ON chat_messages
                      WHEN NEW.role IN ('user','assistant') AND NEW.superseded_by IS NULL BEGIN
                          INSERT INTO chat_messages_fts VALUES (NEW.content, NEW.chat_id, NEW.id);
                      END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS chat_messages_fts_delete AFTER DELETE ON chat_messages BEGIN
                          DELETE FROM chat_messages_fts WHERE message_id=OLD.id;
                      END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS chat_messages_fts_update
                      AFTER UPDATE OF content, superseded_by ON chat_messages BEGIN
                          DELETE FROM chat_messages_fts WHERE message_id=OLD.id;
                          INSERT INTO chat_messages_fts
                              SELECT NEW.content, NEW.chat_id, NEW.id
                              WHERE NEW.role IN ('user','assistant') AND NEW.superseded_by IS NULL;
                      END""")
        if not exists:
            db.execute("""INSERT INTO chat_messages_fts
                          SELECT content, chat_id, id FROM chat_messages
                          WHERE role IN ('user','assistant') AND superseded_by IS NULL""")

    @contextmanager
    def connection(self, *, write=False):
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if db.in_transaction:
                db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def scheduler_lock(self, *, observer=False):
        # An observer can recover abandoned state, but must not make a starting
        # worker mistake its brief recovery lock for another live scheduler.
        with ((self.root / "runner-startup.lock").open("ab") as startup,
              (self.root / "runner.lock").open("ab") as lock):
            fcntl.flock(startup, fcntl.LOCK_EX)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                acquired = False
            else:
                acquired = True
            if not observer:
                fcntl.flock(startup, fcntl.LOCK_UN)
            yield acquired

    @staticmethod
    def event(db, run_id, event_type, **payload):
        Store.emit(db, "run", run_id, event_type, run_id=run_id, **payload)

    @staticmethod
    def emit(db, scope, scope_id, event_type, *, run_id=None, **payload):
        if scope == "chat" and run_id is not None:
            payload["run_id"] = run_id
        cursor = db.execute("INSERT INTO events(run_id,scope,scope_id,ts,type,payload_json) VALUES (?,?,?,?,?,?)",
                   (run_id, scope, scope_id, time(), event_type, encode(payload)))
        if scope in ("run", "chat"):
            table = "runs" if scope == "run" else "chat_turns"
            db.execute(f"UPDATE {table} SET event_start_seq=? WHERE id=? AND event_start_seq IS NULL",
                       (cursor.lastrowid, scope_id))

    @staticmethod
    def run(db, run_id):
        row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise RunMissing(f"unknown run {run_id}")
        return row

    @staticmethod
    def node(db, run_id, node_id):
        row = db.execute("SELECT * FROM nodes WHERE run_id=? AND node_id=?", (run_id, node_id)).fetchone()
        if row is None:
            raise Invalid(f"unknown node {node_id} in {run_id}")
        return row

    @staticmethod
    def nodes(db, run_id):
        return {row["node_id"]: row for row in db.execute("SELECT * FROM nodes WHERE run_id=?", (run_id,))}

    def set_run(self, db, run_id, state, *, error=None, active=False):
        row = self.run(db, run_id)
        now = time()
        since = row["active_since"]
        seconds = row["active_seconds"]
        if not active and since is not None:
            seconds += max(0, now - since)
            since = None
        if active and since is None:
            since = now
        started = row["started_at"]
        if state == "running" and started is None:
            started = now
        if row["state"] != state or since != row["active_since"]:
            db.execute(
                """UPDATE runs SET state=?, error_class=?, started_at=?, finished_at=?,
                   active_since=?, active_seconds=? WHERE id=?""",
                (state, error, started, now if state in RUN_DONE else None, since, seconds, run_id),
            )
        if row["state"] != state:
            self.event(db, run_id, "run_state", state=state, error_class=error)
            if row["origin_kind"] == "delegation" and row["chat_turn_id"]:
                self.emit(db, "chat", row["chat_turn_id"], "delegation_state", run_id=run_id,
                          tool=parse_json(row["snapshot_json"])["delegation"]["tool"], state=state)

    def set_node(self, db, run_id, node_id, state, *, error=None, message=None):
        previous = self.node(db, run_id, node_id)["state"]
        db.execute(
            """UPDATE nodes SET state=?, error_class=?, error_msg=?, finished_at=?
               WHERE run_id=? AND node_id=?""",
            (state, error, message, time() if state in NODE_DONE else None, run_id, node_id),
        )
        self.event(db, run_id, "node_state", node_id=node_id, state=state, error_class=error)
        if state != previous and state in ("waiting_approval", "waiting_for_human", "escalation_wait"):
            self.event(db, run_id, "approval_requested", node_id=node_id,
                       kind="escalation" if state == "escalation_wait" else "node")

    def replay_run(self, key, request_sha, *, db=None):
        with (nullcontext(db) if db is not None else self.connection()) as db:
            existing = db.execute("SELECT id, request_sha FROM runs WHERE idempotency_key=?", (key,)).fetchone()
            if existing is None or existing["request_sha"] is None:
                return None
            if existing["request_sha"] != request_sha:
                raise IdempotencyConflict("idempotency key already belongs to a different run")
            return existing["id"]

    def create(self, workflow, values, mode, fake, *, key=None, request_sha=None, parent_id=None, from_node=None,
               config=None, version_row=None, snapshot=None, origin=None, origin_kind="workflow", db=None,
               chat_turn_id=None, egress_payload_sha=None, feedback=None):
        from . import workflow_brain

        require_execution()
        supplied = values
        frozen = snapshot if parent_id and workflow.configuration else None
        values = workflow.bind(values, mode, config=config, fake=fake is not None, frozen=frozen, preflight=True)
        if snapshot is None and config is not None:
            snapshot = registry.snapshot(config, workflow, values, mode, version_row)
        if snapshot is not None:
            version = snapshot["workflow"]["version"]
            definition_sha = snapshot["workflow"]["definition_sha"]
        else:
            version, definition_sha = None, None
        chat_id = origin["chat_id"] if origin else None
        anchor = origin.get("after_message_id") if origin else None
        forced = workflow.descendants_from(from_node) if from_node is not None else set()
        with (nullcontext(db) if db is not None else self.connection(write=True)) as db:
            chat = self.validate_origin(db, mode, chat_id, anchor, config=config)
            if origin_kind not in {"workflow", "delegation"}:
                raise Invalid("unknown run origin")
            if key is not None:
                existing = db.execute("SELECT * FROM runs WHERE idempotency_key=?", (key,)).fetchone()
                if existing is not None:
                    assigned = parse_json(existing["snapshot_json"] or "{}").get("chat_brain", {})
                    self.validate_artifact_inputs(db, workflow, values, mode, assigned)
                    expected = (workflow.sha, encode(values), mode, encode(fake), parent_id, from_node)
                    actual = tuple(existing[field] for field in
                                   ("template_sha", "inputs_json", "mode", "fake_json", "parent_run_id", "rerun_from"))
                    matches = (existing["request_sha"] == request_sha if request_sha is not None
                               and existing["request_sha"] is not None else actual == expected)
                    if not matches:
                        raise IdempotencyConflict("idempotency key already belongs to a different run")
                    return existing["id"]
            assignments = workflow_brain.resolve(
                config, workflow, values, chat if origin_kind == "workflow" else None, mode,
                existing=(snapshot or {}).get("chat_brain", {}) if parent_id else None,
                force=forced if feedback is not None else None, fake=fake is not None,
            )
            if assignments:
                snapshot["chat_brain"] = assignments
                snapshot["models"].update({name: {key: worker[key] for key in ("kind", "provider", "model", "effort")}
                                           for name, worker in assignments.items()})
            self.validate_artifact_inputs(db, workflow, values, mode, assignments)
            gateway.validate_run(db, workflow, values, mode)
            run_id = f"r_{uuid4().hex}"
            db.execute(
                """INSERT INTO runs(id,template_id,template_sha,template_json,inputs_json,mode,state,
                   created_at,fake_json,idempotency_key,parent_run_id,rerun_from,forced_json,request_sha,
                   workflow_version,definition_sha,snapshot_json,chat_id,chat_anchor,origin_kind,chat_turn_id,egress_payload_sha,rework_feedback)
                   VALUES (?,?,?,?,?,?,'queued',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, workflow.id, workflow.sha, encode(workflow.spec), encode(values),
                 mode, time(), encode(fake), key, parent_id, from_node, encode(sorted(forced)), request_sha,
                 version, definition_sha, encode(snapshot) if snapshot is not None else None, chat_id, anchor, origin_kind,
                 chat_turn_id, egress_payload_sha, feedback),
            )
            for name, node in workflow.nodes.items():
                selected = assignments.get(name)
                if selected is None:
                    selected = (workflow.selection(node, values) if workflow.enabled(node, values)
                                else {"kind": node["kind"], "model": node["params"].get("model")})
                db.execute(
                    "INSERT INTO nodes(run_id,node_id,state,kind,model,effort) VALUES (?,?,'pending',?,?,?)",
                    (run_id, name, selected["kind"], selected["model"],
                     selected.get("effort", node["params"].get("effort"))),
                )
            self.event(db, run_id, "run_state", state="queued", mode=mode, workflow_version=version)
            job_params = {value.removeprefix("$inputs.") for node in workflow.nodes.values() if node["kind"] == "job"
                          for value in node["params"].values() if isinstance(value, str) and value.startswith("$inputs.")}
            for name, definition in workflow.inputs.items():
                if (name not in supplied and name not in job_params and "default" in definition
                        and definition["type"] not in {"node_path", "object"}):
                    observability.decision(self, db, "run", run_id, "input", "input_defaulted",
                                           input=name, value=values[name])
            for name, node in workflow.nodes.items():
                worker_input = node["worker_input"]
                if worker_input and workflow.enabled(node, values):
                    selected = workflow.selection(node, values)
                    observability.decision(self, db, "run", run_id, "worker", "worker_selected", node_id=name,
                                           **selected, source="input" if worker_input in supplied else "default")
            if mode == "secret":
                for note in workflow.secret_notes(values):
                    observability.decision(self, db, "run", run_id, "policy", "escalation_disabled_secret",
                                           node_id=note.split(":", 1)[1])
        return run_id

    @staticmethod
    def validate_origin(db, mode, chat_id, anchor, *, config=None):
        if chat_id is None:
            return
        chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        if chat is None:
            raise registry.RegistryError(422, "chat_not_found")
        if modes.exec_mode(config, chat) != mode:
            status = 409 if modes.floor(config) == "secret" else 422
            raise registry.RegistryError(status, "mode_mismatch")
        if anchor is not None and not db.execute("SELECT 1 FROM chat_messages WHERE id=? AND chat_id=?",
                                                  (anchor, chat_id)).fetchone():
            raise registry.RegistryError(422, "chat_message_not_found")
        return chat

    def validate_artifact_inputs(self, db, workflow, values, mode, assignments=None):
        for name, definition in workflow.inputs.items():
            if definition["type"] != "artifact" or values[name] is None:
                continue
            entry = values[name]
            if entry.get("kind") == "artifact":
                # Gateway references are bound by capability input and lease policy.
                continue
            identity = entry.get("artifact_id")
            if identity:
                row = artifacts.record(db, identity)
            else:
                row = db.execute(
                    """SELECT * FROM artifact_records WHERE content_sha=? AND type=?
                       AND (source_kind IN ('run','approval_edit') OR lineage_id=?)
                       AND (sensitivity!='secret' OR ?='secret') ORDER BY
                       CASE sensitivity WHEN 'private' THEN 0 WHEN 'secret' THEN 1 ELSE 2 END, created_at,id LIMIT 1""",
                    (entry["sha256"], entry["type"], assets.BUNDLED, mode)).fetchone()
            if row is not None and row["type"] in egress.HIDDEN_TYPES:
                raise artifacts.ArtifactError("ref_type_not_allowed")
            if row is None or row["type"] != entry["type"]:
                raise Invalid(f"{name}: artifact is unavailable in {mode} mode")
            if row["sensitivity"] == "secret" and mode != "secret":
                raise artifacts.ArtifactError("ref_sensitivity")
            if row["sensitivity"] == "private":
                self.validate_private_path(workflow, values, name, assignments or {})
            workflow.validate_artifact(entry["type"], self.read_artifact(db, row["content_sha"]))
            values[name] = entry | {"sha256": row["content_sha"], "artifact_id": row["id"]}

    @staticmethod
    def validate_private_path(workflow, values, input_name, assignments):
        restricted = {f"$inputs.{input_name}"}
        for node in workflow.nodes.values():
            enabled = workflow.enabled(node, values)
            selected = (assignments.get(node["id"]) or workflow.selection(node, values)) if enabled else None
            kind = selected["kind"] if selected else None
            refs = set(active_refs(node, enabled, kind).values())
            if isinstance(node["when"], dict):
                refs.update(node["passthrough"].values())
                refs.add(node["when"]["artifact"])
            elif node.get("on_failure"):
                refs.update(node["passthrough"].values())
            if not restricted.intersection(refs):
                continue
            if enabled:
                kinds = {kind} | {route["worker"]["kind"] for route in node["escalate"]}
                if "worker_from" in node:
                    upstream = workflow.nodes[node["worker_from"]]
                    kinds.update(route["worker"]["kind"] for route in upstream["escalate"])
                if any(map(is_cloud, kinds)):
                    raise artifacts.ArtifactError("artifact_private_to_cloud")
            restricted.update(f"${node['id']}.{output}" for output in node["out"])

    def rerun(self, run_id, from_node, overrides, *, config=None):
        return self._rerun(run_id, from_node, overrides, config=config)[0]

    def rework(self, run_id, from_node, feedback, *, key=None, config=None):
        if feedback is None:
            feedback = ""
        if not isinstance(feedback, str):
            raise Invalid("feedback must be a string")
        return self._rerun(run_id, from_node, {}, feedback=feedback, key=key, config=config)

    def _rerun(self, run_id, from_node, overrides, *, config=None, feedback=None, key=None):
        with self.connection(write=True) as db:
            parent = self.run(db, run_id)
            if parent["origin_kind"] == "delegation":
                raise registry.RegistryError(409, "delegation_rerun_not_allowed")
            rework = feedback is not None
            request_sha = None
            if rework:
                if parent["state"] != "succeeded":
                    raise registry.RegistryError(409, "rework_requires_completed_run")
                request_sha = digest({"rework": run_id, "from_node": from_node, "feedback": feedback})
                if key and (previous := self.replay_run(key, request_sha, db=db)):
                    return previous, False
            elif parent["state"] not in (*RUN_DONE, "interrupted"):
                raise Invalid("rerun requires a finished or interrupted parent")
            error = registry.Registry.rerun_error(db, parent["template_id"], parent["workflow_version"])
            if error:
                raise error
            spec = parse_json(parent["template_json"])
            workflow = Workflow(apply_style_assets(spec, config) if config is not None and not rework else spec)
            if rework:
                if from_node not in workflow.nodes or not workflow.rework_state(
                    from_node, self.node(db, run_id, from_node)["state"]
                ):
                    raise Invalid("from_node must be a completed node that accepts feedback")
                if not feedback.strip() and not workflow.nodes[from_node].get("optional"):
                    raise Invalid("feedback must be a nonempty string")
            values = {key: value for key, value in parse_json(parent["inputs_json"]).items() if value is not None}
            if workflow.configuration:
                allowed = workflow.spec["revision"]["overridable_inputs"]
                if overrides.keys() - set(allowed):
                    raise Invalid("configuration, brain and research inputs are fixed for revisions")
                values = {key: value for key, value in values.items()
                          if not key.startswith("_configuration_") and not (values["configuration"] == "basic" and key == "writer")}
            values.update(overrides)
            snapshot = parse_json(parent["snapshot_json"] or "null")
            if snapshot is not None and config is not None and not rework:
                styles = registry.workflow_style(workflow, workflow.bind(values, modes.run_mode(parent), config=config, frozen=snapshot))
                if styles:
                    snapshot.update(style=styles, style_refreshed=True)
            origin = {"chat_id": parent["chat_id"], "after_message_id": parent["chat_anchor"]} if parent["chat_id"] else None
            if snapshot is not None and workflow.configuration:
                from .workflow_configurations import snapshot as configuration_snapshot

                bound = workflow.bind(values, modes.run_mode(parent), config=config, frozen=snapshot)
                snapshot.update(configuration_snapshot(workflow, bound))
            child = self.create(workflow, values, modes.run_mode(parent), parse_json(parent["fake_json"]),
                                parent_id=run_id, from_node=from_node, snapshot=snapshot, origin=origin, config=config,
                                origin_kind=parent["origin_kind"], feedback=feedback, key=key,
                                request_sha=request_sha, db=db)
            return child, True

    def list(self, *, state=None, mode=None, limit=None, chat_id=None, origin_kind="workflow"):
        with self.connection() as db:
            return [dict(row) | {"delegation": parse_json(row["delegation"] or "null")} for row in db.execute(
                """SELECT id,template_id,template_sha,mode,state,parent_run_id,rerun_from,chat_id,
                   template_id workflow_id,workflow_version,definition_sha,
                   json_extract(template_json,'$.title') title,chat_anchor,origin_kind,chat_turn_id,
                   json_extract(snapshot_json,'$.delegation') delegation,
                   created_at,started_at,finished_at,error_class,
                   CASE WHEN state IN ('waiting','waiting_for_human') THEN (
                       SELECT n.state FROM nodes AS n WHERE n.run_id=runs.id
                       AND n.state IN ('waiting_approval','waiting_for_human','escalation_wait','quota_wait')
                       ORDER BY n.state='quota_wait',n.node_id LIMIT 1
                   ) END AS wait_reason FROM runs
                   WHERE (? IS NULL OR state=?) AND (? IS NULL OR mode=?) AND (? IS NULL OR chat_id=?)
                   AND (?='all' OR COALESCE(origin_kind,'workflow')=?)
                   ORDER BY created_at DESC, id DESC LIMIT ?""",
                (state, state, mode, mode, chat_id, chat_id, origin_kind, origin_kind, -1 if limit is None else limit),
            )]

    def inspect(self, run_id, *, artifact_ids=False):
        with self.connection() as db:
            db.execute("BEGIN")
            run = dict(self.run(db, run_id))
            run.update(workflow_id=run["template_id"], title=parse_json(run["template_json"]).get("title", run["template_id"]),
                       snapshot=parse_json(run.pop("snapshot_json") or "null"),
                       origin={"kind": run["origin_kind"] or "workflow", "chat_id": run["chat_id"],
                               "after_message_id": run["chat_anchor"]})
            run["delegation"] = (run["snapshot"] or {}).get("delegation")
            run.pop("event_start_seq")
            run["inputs"] = parse_json(run.pop("inputs_json"))
            feedback = run.pop("rework_feedback")
            if feedback is not None:
                run["inputs"]["feedback"] = feedback
            for internal in ("template_json", "fake_json", "forced_json", "idempotency_key", "request_sha"):
                del run[internal]
            run["nodes"] = {name: dict(row) for name, row in self.nodes(db, run_id).items()}
            for name, node in run["nodes"].items():
                node["outputs"] = self.outputs(db, run_id, name, identities=artifact_ids)
            for table, order in (("usage", "ts"), ("approvals", "ts"), ("events", "seq")):
                run[table] = [dict(row) for row in db.execute(
                    f"SELECT * FROM {table} WHERE run_id=? ORDER BY {order}", (run_id,)
                )]
            run["last_seq"] = run["events"][-1]["seq"] if run["events"] else 0
        return run

    def recover(self, *, start=False):
        """Called only while holding the scheduler lock."""
        with self.connection(write=True) as db:
            crashed = db.execute("SELECT 1 FROM runner_session").fetchone() is not None
            states = ("running", "waiting") if crashed else ("running",)
            placeholders = ",".join("?" for _ in states)
            for run in db.execute(f"SELECT id FROM runs WHERE state IN ({placeholders})", states).fetchall():
                run_id = run["id"]
                rows = self.nodes(db, run_id).values()
                if any(row["kind"] == "job" for row in rows) and not any(
                    row["kind"] != "job" and row["state"] == "running" for row in rows
                ):
                    continue
                for row in rows:
                    if row["state"] == "running" and row["kind"] != "job":
                        db.execute("""UPDATE usage SET outcome='interrupted' WHERE outcome IS NULL
                                   AND run_id=? AND node_id=? AND attempt=?""",
                                   (run_id, row["node_id"], row["attempt"]))
                        self.set_node(db, run_id, row["node_id"], "interrupted", error="interrupted")
                self.set_run(db, run_id, "interrupted", error="interrupted")
            db.execute("UPDATE usage SET outcome='interrupted' WHERE origin='run' AND outcome IS NULL AND kind!='job'")
            db.execute("DELETE FROM runner_session")
            if start:
                db.execute("INSERT INTO runner_session VALUES (1)")

    def recover_if_idle(self):
        with self.scheduler_lock(observer=True) as acquired:
            if acquired:
                self.recover()

    def resume(self, run_id):
        with self.connection(write=True) as db:
            run = self.run(db, run_id)
            if run["origin_kind"] == "delegation":
                raise registry.RegistryError(409, "delegation_rerun_not_allowed")
            if run["state"] != "interrupted":
                raise Invalid("resume requires an interrupted run")
            for row in self.nodes(db, run_id).values():
                if row["state"] == "interrupted":
                    self.set_node(db, run_id, row["node_id"], "ready")
            self.set_run(db, run_id, "queued")

    def cancel(self, run_id, *, db=None):
        with (self.connection(write=True) if db is None else nullcontext(db)) as db:
            state = self.run(db, run_id)["state"]
            if state == "cancelled":
                return
            if state in RUN_DONE:
                raise Invalid(f"cannot cancel a {state} run")
            for row in self.nodes(db, run_id).values():
                if row["state"] not in NODE_DONE:
                    self.set_node(db, run_id, row["node_id"], "cancelled")
            gateway.request_cancel(self, db, run_id)
            self.set_run(db, run_id, "cancelled")
            blobs = db.execute("""DELETE FROM artifact_records WHERE source_run_id=? AND type='egress_payload'
                                  RETURNING content_sha""", (run_id,)).fetchall()
            frozen = parse_json(self.run(db, run_id)["snapshot_json"] or "{}").get("delegation", {})
            sealed = frozen.get("payload_blob_sha")
            self.queue_unreferenced(db, [row["content_sha"] for row in blobs] + ([sealed] if sealed else []))

    def delete_run(self, run_id, *, config=None):
        with self.connection(write=True) as db:
            self.delete_run_in(db, run_id, config=config)
        self.unlink_deleted_artifacts()

    def delete_run_in(self, db, run_id, *, config=None):
        run = self.run(db, run_id)
        if run["state"] not in RUN_DONE:
            raise RunDeleteConflict("run_not_terminal", "完了、失敗、取消済みのランを削除できます。先にランを停止してください。")
        if db.execute("SELECT 1 FROM usage WHERE run_id=? AND outcome IS NULL", (run_id,)).fetchone():
            raise RunDeleteConflict("run_still_stopping", "処理が停止してから、もう一度削除してください。")
        if db.execute("""SELECT 1 FROM runs WHERE parent_run_id=?
                         AND state NOT IN ('succeeded','failed','cancelled')""", (run_id,)).fetchone():
            raise RunDeleteConflict("run_has_active_reruns", "派生ランの完了を待つか、派生ランを先に停止してください。")

        blobs = gateway.delete_run_jobs(db, run_id)
        db.execute("DELETE FROM reused_outputs WHERE run_id=?", (run_id,))
        blobs.update(artifacts.remove_run_records(db, run_id))
        blobs.update(row[0] for row in db.execute("SELECT artifact_sha FROM node_outputs WHERE run_id=?", (run_id,)))
        db.execute("UPDATE runs SET parent_run_id=NULL WHERE parent_run_id=?", (run_id,))
        db.execute("UPDATE nodes SET reused_from=NULL WHERE reused_from=?", (run_id,))
        for table in ("node_outputs", "approvals", "run_attempt_trace", "usage", "events", "nodes"):
            db.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
        egress.delete_parent(db, config, "run_id", run_id)
        db.execute("DELETE FROM runs WHERE id=?", (run_id,))

        self.queue_unreferenced(db, blobs)

    @staticmethod
    def queue_unreferenced(db, blobs):
        for sha in blobs:
            row = db.execute("""DELETE FROM artifacts WHERE sha=?
                                AND NOT EXISTS (SELECT 1 FROM artifact_records WHERE content_sha=artifacts.sha)
                                AND NOT EXISTS (SELECT 1 FROM node_outputs WHERE artifact_sha=artifacts.sha)
                                AND NOT EXISTS (SELECT 1 FROM chat_tool_calls WHERE findings_sha=artifacts.sha)
                                AND NOT EXISTS (SELECT 1 FROM job_uploads WHERE sha=artifacts.sha)
                                RETURNING path""", (sha,)).fetchone()
            if row:
                db.execute("INSERT OR REPLACE INTO pending_artifact_unlinks VALUES (?,?)", (sha, row["path"]))

    def unlink_deleted_artifacts(self):
        # Commit the logical deletion first. An interrupted cleanup can resume at startup.
        # Hold the writer lock while unlinking so a replacement blob cannot race this sweep.
        with self.connection(write=True) as db:
            for row in db.execute("""SELECT p.*,a.sha AS live FROM pending_artifact_unlinks p
                                     LEFT JOIN artifacts a USING(sha)""").fetchall():
                if row["live"] is None:
                    try:
                        if row["path"].startswith(BLOB_PREFIX):
                            if self.production_storage is None:
                                continue
                            self.production_storage.unlink_blob(row["sha"])
                        else:
                            (self.root / row["path"]).unlink(missing_ok=True)
                            if db.execute("SELECT 1 FROM production_blob_copies WHERE sha=?", (row["sha"],)).fetchone():
                                if self.production_storage is None:
                                    continue
                                self.production_storage.unlink_blob(row["sha"])
                                db.execute("DELETE FROM production_blob_copies WHERE sha=?", (row["sha"],))
                    except (OSError, StorageUnavailable):
                        continue
                db.execute("DELETE FROM pending_artifact_unlinks WHERE sha=?", (row["sha"],))

    def put_artifact(self, db, body, *, production=False):
        sha = sha256(body).hexdigest()
        prior = db.execute("SELECT path FROM artifacts WHERE sha=?", (sha,)).fetchone()
        if production:
            if self.production_storage is None:
                raise StorageUnavailable("production_storage_unavailable")
            self.production_storage.put(sha, body)
            # Older control-plane blobs may share these bytes. Keep their
            # original storage assignment so their availability is unchanged.
            path = BLOB_PREFIX + sha if prior is None else prior["path"]
            db.execute("INSERT OR IGNORE INTO artifacts VALUES (?, ?, ?, ?)", (sha, path, len(body), time()))
            if not path.startswith(BLOB_PREFIX):
                db.execute("INSERT OR IGNORE INTO production_blob_copies VALUES (?)", (sha,))
            return sha
        if prior is not None and prior["path"].startswith(BLOB_PREFIX):
            return sha
        relative = Path("artifacts") / "sha256" / sha[:2] / sha
        destination = self.root / relative
        if not destination.exists():
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temp = NamedTemporaryFile(dir=destination.parent, delete=False)
            staging = Path(temp.name)
            try:
                with temp:
                    temp.write(body)
                    temp.flush()
                    os.fsync(temp.fileno())
                staging.replace(destination)
            finally:
                staging.unlink(missing_ok=True)
        db.execute("INSERT OR IGNORE INTO artifacts VALUES (?, ?, ?, ?)",
                   (sha, str(relative), len(body), time()))
        return sha

    def read_artifact(self, db, sha, *, production=False):
        row = db.execute("SELECT path FROM artifacts WHERE sha=?", (sha,)).fetchone()
        if row is None:
            raise Invalid("artifact is missing")
        if production or row["path"].startswith(BLOB_PREFIX):
            if self.production_storage is None:
                raise StorageUnavailable("production_storage_unavailable")
            body = self.production_storage.read_blob(sha)
        else:
            body = (self.root / row["path"]).read_bytes()
        if sha256(body).hexdigest() != sha:
            raise Invalid("artifact checksum mismatch")
        return body

    def artifact_path(self, db, sha):
        row = db.execute("SELECT path FROM artifacts WHERE sha=?", (sha,)).fetchone()
        if row is None:
            raise Invalid("artifact is missing")
        if row["path"].startswith(BLOB_PREFIX):
            if self.production_storage is None:
                raise StorageUnavailable("production_storage_unavailable")
            with self.production_storage.area("artifacts"):
                return self.production_storage.path("artifacts") / sha
        return self.root / row["path"]

    @staticmethod
    def outputs(db, run_id, node_id, *, identities=False):
        result = {}
        for row in db.execute("SELECT * FROM node_outputs WHERE run_id=? AND node_id=?", (run_id, node_id)):
            name = row["name"]
            entry = {"type": row["type"], "sha256": row["artifact_sha"]}
            if identities:
                item = artifacts.output_record(db, run_id, node_id, name)
                if item:
                    entry["artifact_id"] = item["id"]
            result[name] = entry
        return result

    def save_outputs(self, db, run_id, node_id, outputs, *, lineage_inputs=(), originals=None, edited=(), sensitivity=None):
        run = self.run(db, run_id)
        workflow = parse_json(run["template_json"])
        parents = [artifacts.reference_record(db, entry) for entry in lineage_inputs]
        identities = []
        for name, entry in outputs.items():
            db.execute("INSERT INTO node_outputs VALUES (?, ?, ?, ?, ?)",
                       (run_id, node_id, name, entry["sha256"], entry["type"]))
            original = artifacts.reference_record(db, (originals or {}).get(name, entry))
            superseded = (artifacts.output_record(db, run["parent_run_id"], node_id, name)
                          if run["rework_feedback"] is not None else None)
            item = artifacts.add_output(db, run, node_id, name, entry, workflow, parents=[*parents, original],
                                        original=original, superseded=superseded, edited=name in edited,
                                        created_at=time(), classified=sensitivity)
            identities.append(item["id"])
            self.event(db, run_id, "artifact_created", artifact_id=item["id"], node_id=node_id, output=name,
                       type=entry["type"], media_type=item["media_type"], version=item["version"])
        return identities

    def reuse_outputs(self, db, run_id, parent_id, node_id):
        outputs = self.outputs(db, parent_id, node_id, identities=True)
        for name, entry in outputs.items():
            db.execute("INSERT INTO node_outputs VALUES (?,?,?,?,?)",
                       (run_id, node_id, name, entry["sha256"], entry["type"]))
            db.execute("INSERT INTO reused_outputs VALUES (?,?,?,?)",
                       (run_id, node_id, name, entry["artifact_id"]))

    def resolve(self, db, run_id, inputs, source):
        owner, key = source[1:].split(".")
        if owner == "inputs":
            return inputs[key]
        result = self.outputs(db, run_id, owner, identities=True).get(key)
        if result is None:
            raise Invalid(f"missing artifact {source}")
        return result
