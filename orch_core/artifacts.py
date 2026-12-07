# SPDX-License-Identifier: Apache-2.0
"""Artifact identities, content lineage, and sensitivity."""

from hashlib import sha256
from time import time
from uuid import uuid4

from . import modes
from .schema import Invalid, encode, parse_json
from .workflow_contract import MEDIA

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS artifact_records (
        id TEXT PRIMARY KEY, lineage_id TEXT NOT NULL, version INTEGER NOT NULL,
        type TEXT NOT NULL, media_type TEXT NOT NULL, label TEXT NOT NULL,
        content_sha TEXT NOT NULL REFERENCES artifacts(sha), bytes INTEGER NOT NULL,
        source_kind TEXT NOT NULL CHECK(source_kind IN ('run','chat','approval_edit')),
        source_run_id TEXT REFERENCES runs(id), source_node_id TEXT, output_name TEXT,
        source_chat_id TEXT REFERENCES chats(id) ON DELETE SET NULL, source_turn_id TEXT,
        parent_ids_json TEXT NOT NULL, sensitivity TEXT NOT NULL CHECK(sensitivity IN ('normal','secret','private')),
        created_at REAL NOT NULL, UNIQUE(lineage_id,version))""",
    """CREATE INDEX IF NOT EXISTS artifact_records_run ON artifact_records(source_run_id,source_node_id,output_name)""",
    """CREATE INDEX IF NOT EXISTS artifact_records_sha ON artifact_records(content_sha,type)""",
    """CREATE INDEX IF NOT EXISTS artifact_records_chat ON artifact_records(source_chat_id,created_at)""",
    """CREATE TABLE IF NOT EXISTS reused_outputs (
        run_id TEXT NOT NULL, node_id TEXT NOT NULL, name TEXT NOT NULL,
        artifact_id TEXT NOT NULL REFERENCES artifact_records(id),
        PRIMARY KEY(run_id,node_id,name),
        FOREIGN KEY(run_id,node_id,name) REFERENCES node_outputs(run_id,node_id,name) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS phase2_migrations (id TEXT PRIMARY KEY)""",
]



def migrate_transfer(db):
    db.execute("""CREATE TABLE IF NOT EXISTS artifact_exports (
        artifact_id TEXT PRIMARY KEY REFERENCES artifact_records(id) ON DELETE CASCADE,
        created_at REAL NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS artifact_imports (
        artifact_id TEXT PRIMARY KEY REFERENCES artifact_records(id) ON DELETE CASCADE,
        parent_id TEXT NOT NULL REFERENCES artifact_records(id),
        request_key TEXT NOT NULL UNIQUE
    )""")


def exported(db, identity):
    return db.execute("SELECT 1 FROM artifact_exports WHERE artifact_id=?", (identity,)).fetchone() is not None


def export(db, row):
    db.execute("INSERT OR IGNORE INTO artifact_exports VALUES (?,?)", (row["id"], time()))


def import_artifact(store, db, parent, body, key):
    previous = db.execute("""SELECT a.*,i.parent_id FROM artifact_imports i JOIN artifact_records a
                             ON a.id=i.artifact_id WHERE i.request_key=?""", (key,)).fetchone()
    if previous:
        if previous["parent_id"] != parent["id"] or previous["content_sha"] != sha256(body).hexdigest():
            raise ArtifactError("import_idempotency_conflict")
        return previous["id"], False
    sha = store.put_artifact(db, body, production=True)
    # The owner supplies an edited version through the existing lineage model.
    item = add_record(db, lineage=parent["lineage_id"], kind=parent["type"], media=parent["media_type"],
                      label=parent["label"], sha=sha, source_kind="approval_edit", mode="normal",
                      parents=[parent], created_at=time())
    db.execute("INSERT INTO artifact_imports VALUES (?,?,?)", (item["id"], parent["id"], key))
    return item["id"], True


def import_for(db, identity, parent):
    if parent is None or not isinstance(identity, str):
        return None
    return db.execute("""SELECT a.* FROM artifact_imports i JOIN artifact_records a ON a.id=i.artifact_id
                         WHERE i.artifact_id=? AND i.parent_id=?""", (identity, parent["id"])).fetchone()


def imported(db, identity):
    return db.execute("SELECT parent_id FROM artifact_imports WHERE artifact_id=?", (identity,)).fetchone()


class ArtifactError(Invalid):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def sensitivity(mode, parents):
    values = {entry["sensitivity"] for entry in parents if entry is not None}
    if mode == "secret" or "secret" in values:
        return "secret"
    return "private" if "private" in values else "normal"


def record(db, identity):
    return db.execute("SELECT * FROM artifact_records WHERE id=?", (identity,)).fetchone()


def reference_record(db, entry):
    if not isinstance(entry, dict):
        return None
    identity = entry.get("artifact_id")
    return record(db, identity) if identity else None


def output_record(db, run, node, name):
    reused = db.execute("""SELECT artifact_id FROM reused_outputs WHERE run_id=? AND node_id=? AND name=?""",
                        (run, node, name)).fetchone()
    if reused:
        return record(db, reused["artifact_id"])
    return db.execute("""SELECT * FROM artifact_records WHERE source_run_id=? AND source_node_id=? AND output_name=?
                      ORDER BY version DESC LIMIT 1""", (run, node, name)).fetchone()


def add_record(db, *, lineage, kind, media, label, sha, source_kind, mode, created_at,
               run=None, node=None, name=None, chat=None, turn=None, parents=(), classified=None):
    identity = f"art_{uuid4().hex}"
    version = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM artifact_records WHERE lineage_id=?",
                         (lineage,)).fetchone()[0]
    size = db.execute("SELECT bytes FROM artifacts WHERE sha=?", (sha,)).fetchone()[0]
    parent_ids = list(dict.fromkeys(row["id"] for row in parents if row is not None))
    db.execute("""INSERT INTO artifact_records(id,lineage_id,version,type,media_type,label,content_sha,bytes,source_kind,
                  source_run_id,source_node_id,output_name,source_chat_id,source_turn_id,parent_ids_json,sensitivity,created_at)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (identity, lineage, version, kind, media, label, sha, size, source_kind, run, node, name,
                chat, turn, encode(parent_ids), classified or sensitivity(mode, parents), created_at))
    return record(db, identity)


def add_output(db, run, node, name, entry, workflow, *, parents=(), original=None, superseded=None,
               edited=False, created_at, classified=None):
    artifact_type = workflow["artifact_types"][entry["type"]]
    media = artifact_type.get("media_type", MEDIA[artifact_type["base"]])
    previous = superseded if superseded is not None else original if edited else None
    lineage = previous["lineage_id"] if previous is not None else f"{run['id']}:{node}:{name}"
    if superseded is not None:
        parents = [superseded, *parents]
        if classified is not None:
            classified = sensitivity(modes.artifact_mode(run), [*parents, {"sensitivity": classified}])
    return add_record(db, lineage=lineage, kind=entry["type"], media=media, label=artifact_type.get("label", name),
                      sha=entry["sha256"], source_kind="approval_edit" if edited else "run", mode=modes.artifact_mode(run),
                      created_at=created_at, run=run["id"], node=node, name=name, chat=run["chat_id"], turn=run["chat_turn_id"] if "chat_turn_id" in run.keys() else None, parents=parents, classified=classified)


def add_findings(db, call, chat, mode, turn, sha, now):
    return add_record(db, lineage=f"chat:{call}:findings", kind="findings", media=MEDIA["json"], label="findings",
                      sha=sha, source_kind="chat", mode=mode, created_at=now, chat=chat, turn=turn)


def view(db, row):
    result = dict(row)
    result["parent_ids"] = parse_json(result.pop("parent_ids_json"))
    result["exported"] = exported(db, row["id"]) if row["sensitivity"] != "secret" else False
    origin = imported(db, row["id"])
    if origin is not None:
        result.update(source_kind="import", imported_from=origin["parent_id"])
    result["versions"] = [dict(item) for item in db.execute(
        """SELECT r.id,r.version,CASE WHEN i.artifact_id IS NULL THEN r.source_kind ELSE 'import' END source_kind,
                  r.created_at,i.parent_id imported_from FROM artifact_records r LEFT JOIN artifact_imports i ON i.artifact_id=r.id
           WHERE r.lineage_id=? ORDER BY r.version""", (row["lineage_id"],))]
    return result


def remove_run_records(db, run_id):
    # Retained identities include the ancestors of surviving records and direct
    # artifact inputs. A detached identity can be collected after its last use.
    rows = db.execute("""
        WITH RECURSIVE retained(id) AS (
            SELECT id FROM artifact_records
            WHERE (source_run_id IS NOT NULL AND source_run_id!=:run) OR source_kind='chat'
            UNION SELECT artifact_id FROM artifact_exports
            UNION SELECT artifact_id FROM artifact_imports
            UNION SELECT artifact_id FROM reused_outputs
            UNION
            SELECT a.id FROM runs r JOIN json_each(r.inputs_json) input
            JOIN artifact_records a ON CASE WHEN input.type='object' THEN (
                a.id=json_extract(input.value,'$.artifact_id') OR (
                    json_extract(input.value,'$.artifact_id') IS NULL
                    AND a.content_sha=json_extract(input.value,'$.sha256')
                    AND a.type=json_extract(input.value,'$.type'))) END
            WHERE r.id!=:run
            UNION
            SELECT json_extract(ref.value,'$.id') FROM chat_messages m, json_each(m.refs_json) ref
            WHERE json_extract(ref.value,'$.type')='artifact'
            UNION
            SELECT p.value FROM retained r JOIN artifact_records a ON a.id=r.id, json_each(a.parent_ids_json) p
        )
        DELETE FROM artifact_records
        WHERE (source_run_id=:run OR source_run_id IS NULL AND source_kind!='chat' AND type!='egress_payload')
          AND id NOT IN (SELECT id FROM retained WHERE id IS NOT NULL)
        RETURNING content_sha
    """, {"run": run_id}).fetchall()
    db.execute("UPDATE artifact_records SET source_run_id=NULL WHERE source_run_id=?", (run_id,))
    return {row["content_sha"] for row in rows}


def backfill(db):
    if db.execute("SELECT 1 FROM phase2_migrations WHERE id='artifact_records'").fetchone():
        return
    for run in db.execute("SELECT * FROM runs ORDER BY created_at,id"):
        workflow = parse_json(run["template_json"])
        nodes = {node["id"]: node for node in workflow["nodes"]}
        rows = db.execute("""SELECT o.*,COALESCE(n.finished_at,a.created_at) ts,ap.edited_json FROM node_outputs o
                             JOIN artifacts a ON a.sha=o.artifact_sha JOIN nodes n USING(run_id,node_id)
                             LEFT JOIN approvals ap ON ap.run_id=o.run_id AND ap.node_id=o.node_id AND ap.route=-1
                             WHERE o.run_id=?""", (run["id"],)).fetchall()
        by_node = {}
        for row in rows:
            by_node.setdefault(row["node_id"], []).append(row)
        for node_id, node in nodes.items():
            for row in by_node.get(node_id, ()):
                name = row["name"]
                entry = {"type": row["type"], "sha256": row["artifact_sha"]}
                ref = node["in"].get(name, node["passthrough"].get(name, ""))
                owner, _, output = ref.removeprefix("$").partition(".")
                original = output_record(db, run["id"], owner, output) if output and owner != "inputs" else None
                if output and owner == "inputs":
                    source = parse_json(run["inputs_json"]).get(output)
                    if isinstance(source, dict) and "sha256" in source:
                        original = db.execute("""SELECT * FROM artifact_records WHERE content_sha=? AND type=?
                                                AND (sensitivity!='secret' OR ?='secret')
                                                ORDER BY created_at,id LIMIT 1""",
                                              (source["sha256"], source["type"], modes.run_mode(run))).fetchone()
                edited = name in parse_json(row["edited_json"] or "{}")
                if edited and original is None:
                    # Legacy rows lacking a recoverable original still retain the edited content.
                    add_output(db, run, node_id, name, entry, workflow, created_at=row["ts"], edited=True)
                else:
                    add_output(db, run, node_id, name, entry, workflow, created_at=row["ts"],
                               original=original, edited=edited, parents=[original])
    for row in db.execute("""SELECT c.id chat_id,c.mode,t.id turn_id,k.id,k.findings_sha,
                            COALESCE(k.finished_at,k.started_at) ts FROM chat_tool_calls k
                            JOIN chat_turns t ON t.id=k.turn_id JOIN chats c ON c.id=t.chat_id
                            WHERE k.findings_sha IS NOT NULL"""):
        add_findings(db, row["id"], row["chat_id"], row["mode"], row["turn_id"], row["findings_sha"], row["ts"])
    db.execute("INSERT INTO phase2_migrations VALUES ('artifact_records')")
