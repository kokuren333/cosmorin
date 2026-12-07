# SPDX-License-Identifier: Apache-2.0
"""Persistent execution queue and node identity, using Store transactions."""

from hashlib import sha256
from pathlib import Path
import secrets
from time import time
from uuid import uuid4

from . import modes
from . import artifacts
from .config import read_document
from .job_contract import (
    CAPABILITY_ID, ERRORS, HASH, JOB_SCHEMA, MANIFEST_SCHEMA, MAX_TRANSFER, NODE_NAME, RESULT_SCHEMA,
    SCOPES, TRANSIENT, bounded_text, capability_key, definition, digest, elapsed_usage, integer,
    execution_class, is_production, matches, media_matches, member, params_for, placement, progress_value,
    reference, resource_class_for, resource_slot,
)
from .schema import Invalid, encode, mapping, parse_json
from .workflow_contract import keys

LEASE_TTL = 60
ONLINE_TTL = 45
ENROLL_TTL = 600
FINISHED = {"succeeded", "failed", "cancelled"}

SCHEMA = (
    """CREATE TABLE capabilities (
        id TEXT PRIMARY KEY, archived INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
    )""",
    """CREATE TABLE capability_versions (
        capability_id TEXT NOT NULL REFERENCES capabilities(id), version INTEGER NOT NULL, definition_sha TEXT NOT NULL,
        spec_json TEXT NOT NULL, source_path TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('draft','published','archived')),
        created_at REAL NOT NULL, published_at REAL, PRIMARY KEY(capability_id,version)
    )""",
    """CREATE TABLE exec_nodes (
        id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, scope TEXT NOT NULL CHECK(scope IN ('local-host','trusted-node')),
        credential_sha TEXT UNIQUE, state TEXT NOT NULL CHECK(state IN ('enrolling','active','revoked','retired')),
        platform TEXT, runner_version TEXT, slots_json TEXT NOT NULL DEFAULT '{}',
        capabilities_json TEXT NOT NULL DEFAULT '[]', isolation_json TEXT NOT NULL DEFAULT '{}',
        last_seen REAL, last_ip TEXT, created_at REAL NOT NULL, online INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE node_enrollments (
        code_sha TEXT PRIMARY KEY, name TEXT NOT NULL REFERENCES exec_nodes(name), scope TEXT NOT NULL,
        expires_at REAL NOT NULL, used_at REAL
    )""",
    """CREATE TABLE jobs (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL, node_id TEXT NOT NULL, attempt INTEGER NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE, capability_id TEXT NOT NULL, capability_version INTEGER NOT NULL,
        effects TEXT NOT NULL, envelope_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('queued','leased','running','succeeded','failed','cancelled','unknown','waiting_for_human')),
        exec_node_id TEXT REFERENCES exec_nodes(id), lease_id TEXT, lease_epoch INTEGER NOT NULL DEFAULT 0,
        lease_expires REAL, impl_sha TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
        progress_json TEXT, progress_at REAL, result_json TEXT, error_class TEXT, error_msg TEXT,
        created_at REAL NOT NULL, started_at REAL, finished_at REAL, updated_at REAL NOT NULL,
        FOREIGN KEY(run_id,node_id) REFERENCES nodes(run_id,node_id),
        FOREIGN KEY(capability_id,capability_version) REFERENCES capability_versions(capability_id,version)
    )""",
    "CREATE INDEX jobs_queue ON jobs(state,capability_id,created_at)",
    "CREATE INDEX jobs_owner ON jobs(exec_node_id,state)",
    "CREATE INDEX jobs_origin ON jobs(run_id,node_id,attempt)",
    """CREATE TABLE object_locations (
        sha256 TEXT NOT NULL, exec_node_id TEXT NOT NULL REFERENCES exec_nodes(id), path TEXT NOT NULL,
        bytes INTEGER NOT NULL, media_type TEXT NOT NULL,
        asset_class TEXT NOT NULL CHECK(asset_class IN ('production','review','control')),
        sensitivity TEXT NOT NULL CHECK(sensitivity IN ('normal','secret','private')),
        availability TEXT NOT NULL CHECK(availability IN ('present','missing','unknown')),
        technical_json TEXT NOT NULL DEFAULT '{}', manifest_artifact_id TEXT REFERENCES artifact_records(id) ON DELETE SET NULL,
        source_job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL, first_seen REAL NOT NULL, verified_at REAL NOT NULL,
        PRIMARY KEY(sha256,exec_node_id)
    )""",
    """CREATE TABLE job_uploads (
        job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, epoch INTEGER NOT NULL,
        sha TEXT NOT NULL REFERENCES artifacts(sha), bytes INTEGER NOT NULL, PRIMARY KEY(job_id,epoch,sha)
    )""",
)


class GatewayError(Invalid):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def migrate(db):
    if not db.execute("SELECT 1 FROM phase2_migrations WHERE id='gateway-001'").fetchone():
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO phase2_migrations (id) VALUES ('gateway-001')")
    if db.execute("SELECT 1 FROM phase2_migrations WHERE id='gateway-002'").fetchone():
        return
    old_jobs = db.execute("SELECT sql FROM sqlite_master WHERE name='jobs'").fetchone()["sql"]
    if "'waiting_for_human'" not in old_jobs:
        # Replace the CHECK while retaining queued/running attempts and the two
        # tables which reference them. Keep foreign keys on throughout.
        tables = ("jobs", "object_locations", "job_uploads")
        for table in tables:
            source = next(sql for sql in SCHEMA if sql.startswith(f"CREATE TABLE {table} ("))
            db.execute(source.replace(f"CREATE TABLE {table} (", f"CREATE TABLE {table}_next (")
                       .replace("REFERENCES jobs(id)", "REFERENCES jobs_next(id)"))
            db.execute(f"INSERT INTO {table}_next SELECT * FROM {table}")
        for table in reversed(tables):
            db.execute(f"DROP TABLE {table}")
        for table in tables:
            db.execute(f"ALTER TABLE {table}_next RENAME TO {table}")
        for statement in SCHEMA:
            if statement.startswith("CREATE INDEX jobs_"):
                db.execute(statement)
    db.execute("INSERT INTO phase2_migrations (id) VALUES ('gateway-002')")


def capability(db, name, version, *, config=None):
    row = db.execute("""SELECT v.* FROM capability_versions v JOIN capabilities c ON c.id=v.capability_id
                       WHERE c.id=? AND v.version=? AND c.archived=0 AND v.state='published'""",
                     (name, version)).fetchone()
    if row is None:
        raise GatewayError(404, "capability_not_found")
    spec = parse_json(row["spec_json"])
    if config is not None and not config.capability_enabled(name, spec["resources"]):
        raise GatewayError(404, "capability_not_found")
    return {"definition_sha": row["definition_sha"], "definition": spec}


def import_capability(db, path, *, config=None):
    spec = definition(read_document(path))
    name, version = spec["id"], spec["version"]
    if config is not None and not config.capability_enabled(name, spec["resources"]):
        raise GatewayError(404, "capability_not_found")
    if path.name != f"{name}.v{version}{path.suffix}":
        raise Invalid("capability filename must match id and version")
    checksum = digest(spec)
    now = time()
    db.execute("INSERT OR IGNORE INTO capabilities(id,created_at,updated_at) VALUES (?,?,?)", (name, now, now))
    row = db.execute("SELECT definition_sha FROM capability_versions WHERE capability_id=? AND version=?",
                     (name, version)).fetchone()
    if row is not None and row["definition_sha"] != checksum:
        raise GatewayError(409, "capability_version_content_conflict")
    if row is None:
        db.execute("""INSERT INTO capability_versions VALUES (?,?,?,?,?,'published',?,?)""",
                   (name, version, checksum, encode(spec), path.name, now, now))
        db.execute("UPDATE capabilities SET updated_at=? WHERE id=?", (now, name))
    return capability(db, name, version)


def import_source(db, selector, path=None, *, config=None):
    if path is not None:
        if selector is None:
            return import_capability(db, path, config=config)
        raise Invalid("specify a capability ID or --file")
    if not isinstance(selector, str):
        raise Invalid("specify a capability ID or --file")
    if "@" in selector:
        name, version = capability_key(selector)
        pattern = f"{name}.v{version}.yaml"
    else:
        if not matches(selector, CAPABILITY_ID):
            raise Invalid("invalid capability ID")
        pattern = f"{selector}.v*.yaml"
    sources = sorted((Path(__file__).resolve().parents[1] / "capabilities").glob(pattern))
    if not sources:
        raise GatewayError(404, "capability_source_not_found")
    return [import_capability(db, source, config=config) for source in sources]


def show_capability(db, selector, *, config=None):
    if "@" in selector:
        return capability(db, *capability_key(selector), config=config)
    if not matches(selector, CAPABILITY_ID):
        raise Invalid("invalid capability ID")
    return [capability(db, selector, row["version"], config=config) for row in db.execute(
        """SELECT version FROM capability_versions WHERE capability_id=? AND state='published' ORDER BY version""",
        (selector,))]


def resolve_params(node, values):
    params = {name: values[value.removeprefix("$inputs.")] if isinstance(value, str)
              and value.startswith("$inputs.") else value for name, value in node["params"].items()}
    return params_for(node["job"]["definition"], params)


def record_reference(db, raw, rule, name, *, job_id=None):
    if isinstance(raw, dict) and "kind" in raw:
        value = reference(raw, name)
    elif isinstance(raw, dict) and "artifact_id" in raw:
        value = reference({"kind": "artifact", "artifact_id": raw["artifact_id"]}, name)
    else:
        raise Invalid(f"{name}: expected an input reference")
    kind = member(value["kind"], set(rule["accept"]), name)
    if kind == "node_path":
        return value, None, None
    if kind == "object":
        record = db.execute("""SELECT o.* FROM object_locations o JOIN exec_nodes n ON n.id=o.exec_node_id
                             WHERE o.sha256=? AND n.name=? AND o.path=? AND o.bytes=? AND o.availability='present'""",
                            (value["sha256"], value["node"], value["path"], value["bytes"])).fetchone()
        if record is None:
            raise Invalid("input_unavailable")
        parent = artifacts.record(db, record["manifest_artifact_id"])
        media = record["media_type"]
    else:
        parent = artifacts.record(db, value["artifact_id"])
        if parent is None:
            raise Invalid("input_unavailable")
        if parent["type"] == "reasoning":
            raise artifacts.ArtifactError("ref_type_not_allowed")
        record = parent
        media = parent["media_type"]
    if not media_matches(media, rule.get("media_types")):
        raise Invalid(f"{name}: input media type is outside the capability definition")
    if kind == "artifact" and job_id is not None:
        size = db.execute("SELECT bytes FROM artifacts WHERE sha=?", (parent["content_sha"],)).fetchone()[0]
        if size > MAX_TRANSFER:
            raise Invalid("input exceeds the Runner transfer limit")
        value = value | {"sha256": parent["content_sha"], "bytes": size,
                         "fetch": f"/api/runner/v1/jobs/{job_id}/inputs/{name}"}
    return value, parent, record["sensitivity"]


def prepare(db, node, resolved, mode, lineage, *, job_id=None):
    definition = node["job"]["definition"]
    incoming, parents, sensitivities, target_names = {}, list(lineage), [], set()
    for name, raw in resolved.items():
        value, parent, sensitivity = record_reference(db, raw, definition["inputs"][name], name, job_id=job_id)
        incoming[name] = value
        if parent is not None:
            parents.append(parent)
        sensitivities.append(sensitivity)
        if "node" in value:
            target_names.add(value["node"])
    if len(target_names) > 1:
        raise Invalid("input_unavailable")
    if mode != "secret" and ("secret" in sensitivities or any(
            parent is not None and parent["sensitivity"] == "secret" for parent in parents)):
        raise artifacts.ArtifactError("ref_sensitivity")
    sensitivity = artifacts.sensitivity(mode, parents)
    if sensitivity != "secret" and "private" in sensitivities:
        sensitivity = "private"
    scopes = placement(definition, sensitivity)
    target = next(iter(target_names), None)
    row = db.execute("SELECT scope FROM exec_nodes WHERE name=?", (target,)).fetchone() if target else None
    if row is not None and row["scope"] not in scopes:
        raise Invalid("placement_unavailable")
    scope = row["scope"] if row else ("local-host" if "local-host" in scopes else "trusted-node")
    return incoming, parents, sensitivity, scope


def validate_run(db, workflow, values, mode):
    for node in workflow.nodes.values():
        if node["kind"] != "job" or not workflow.enabled(node, values):
            continue
        resolve_params(node, values)
        placement(node["job"]["definition"], mode)
        direct = {name: values[ref.split(".", 1)[1]] for name, ref in node["in"].items()
                  if ref.startswith("$inputs.") and name not in node.get("job_objects", {})}
        prepare(db, node, direct, mode, ())


def resolve_job_inputs(store, db, node, resolved):
    if not node.get("job_objects"):
        return resolved
    resolved = resolved.copy()
    for name, selector in node["job_objects"].items():
        value = resolved[name]
        manifest = mapping(parse_json(store.read_artifact(db, value["sha256"])), "media manifest")
        objects = manifest.get("objects")
        if (manifest.get("schema") != MANIFEST_SCHEMA or not isinstance(objects, list)
                or any(not isinstance(obj, dict) for obj in objects)):
            raise Invalid("input_unavailable")
        if type(selector) is int:
            obj = objects[selector] if selector < len(objects) else None
        else:
            candidates = [obj for obj in objects if obj.get("name") == selector]
            obj = candidates[0] if len(candidates) == 1 else None
        if obj is None:
            raise Invalid("input_unavailable")
        location = mapping(obj.get("location"), "object location")
        resolved[name] = reference({"kind": "object", "node": location.get("node"), "path": location.get("path"),
                                    "sha256": obj.get("sha256"), "bytes": obj.get("bytes")}, name)
    return resolved


def enqueue(store, db, run, row, node, resolved, selected_lineage, config):
    name = node["id"]
    spec = node["job"]["definition"]
    resources = spec["resources"]
    if resource_class_for(resources) == "gpu.compute" and not (config.gpu_compute_allowed or resources.get("cpu_fallback")):
        store.set_node(db, run["id"], name, "failed", error="policy_refused", message="gpu.compute is disabled")
        return
    cap = {key: spec[key] for key in ("id", "version")} | {"definition_sha": node["job"]["definition_sha"]}
    job_id = f"job_{uuid4().hex}"
    attempt = row["attempt"] + 1
    values = parse_json(run["inputs_json"])
    params = resolve_params(node, values)
    parents = [artifacts.reference_record(db, entry) for entry in selected_lineage]
    incoming, parents, sensitivity, scope = prepare(db, node, resolved, modes.exec_mode_of_run(config, db, run), parents, job_id=job_id)
    now = time()
    key = f"{run['id']}:{name}:{attempt}"
    envelope = {
        "schema": JOB_SCHEMA, "job_id": job_id, "idempotency_key": key, "capability": cap, "params": params,
        "inputs": incoming, "outputs": {key: {"type": kind} for key, kind in node["out"].items()},
        "resources": spec["resources"],
        "policy": {"scope": scope, "sensitivity": sensitivity, "secret": sensitivity == "secret",
                   "egress": "none", "upload": ["review", "control"], "workspace": "job",
                   "issued_by": "gateway", "issued_at": now},
        "origin": {"run_id": run["id"], "node_id": name, "attempt": attempt},
    }
    db.execute("""INSERT INTO jobs(id,run_id,node_id,attempt,idempotency_key,capability_id,capability_version,
                  effects,envelope_json,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,'queued',?,?)""",
               (job_id, run["id"], name, attempt, key, spec["id"], spec["version"], spec["effects"],
                encode(envelope), now, now))
    db.execute("""UPDATE nodes SET attempt=?,retry_at=NULL,started_at=COALESCE(started_at,?)
                  WHERE run_id=? AND node_id=?""", (attempt, now, run["id"], name))
    db.execute("""INSERT INTO usage(ts,run_id,node_id,attempt,kind,provider,calls,cloud)
                  VALUES (?,?,?,?,'job','node',1,0)""", (now, run["id"], name, attempt))
    identities = list(dict.fromkeys(parent["id"] for parent in parents if parent is not None))
    db.execute("INSERT INTO run_attempt_trace(run_id,node_id,attempt,inputs_json) VALUES (?,?,?,?)",
               (run["id"], name, attempt, encode(identities)))
    store.set_node(db, run["id"], name, "running", message=f"queued: {spec['id']}@{spec['version']}"
                   if resource_class_for(resources) != "gpu.exclusive" else "queued: owner action required")
    emit(store, db, {"id": job_id, "run_id": run["id"], "node_id": name,
                     "capability_id": spec["id"], "capability_version": spec["version"]}, "queued")


def checksum(value):
    return sha256(value.encode("utf-8")).hexdigest()


def enrollment(db, name, scope=None, *, rotate=False):
    if not matches(name, NODE_NAME):
        raise Invalid("invalid execution node name")
    now = time()
    if rotate:
        node = db.execute("SELECT * FROM exec_nodes WHERE name=?", (name,)).fetchone()
        if node is None or node["state"] == "retired":
            raise GatewayError(404, "node_not_found")
        scope = node["scope"]
        db.execute("UPDATE jobs SET lease_expires=? WHERE exec_node_id=? AND state IN ('leased','running')",
                   (now, node["id"]))
        db.execute("""UPDATE exec_nodes SET state='enrolling',credential_sha=NULL,online=0,
                      slots_json='{}',capabilities_json='[]',isolation_json='{}' WHERE name=?""", (name,))
    else:
        member(scope, SCOPES, "scope")
        created = db.execute("""INSERT INTO exec_nodes(id,name,scope,state,created_at) VALUES (?,?,?,'enrolling',?)
                                ON CONFLICT(name) DO NOTHING""", (f"en_{uuid4().hex}", name, scope, now))
        if not created.rowcount:
            raise GatewayError(409, "node_exists")
    code = "cenroll_" + secrets.token_hex(32)
    db.execute("DELETE FROM node_enrollments WHERE name=? OR expires_at<=?", (name, now))
    db.execute("INSERT INTO node_enrollments(code_sha,name,scope,expires_at) VALUES (?,?,?,?)",
               (checksum(code), name, scope, now + ENROLL_TTL))
    return {"name": name, "scope": scope, "code": code, "expires_at": now + ENROLL_TTL}


def enroll(db, body, *, local):
    code = body.get("code")
    if not matches(code, r"cenroll_[a-f0-9]{64}"):
        raise GatewayError(401, "invalid_enrollment")
    now = time()
    pending = db.execute("""SELECT e.*,n.id,n.state FROM node_enrollments e JOIN exec_nodes n USING(name)
                            WHERE code_sha=? AND used_at IS NULL AND expires_at>?""", (checksum(code), now)).fetchone()
    if pending is None or pending["state"] != "enrolling" or pending["scope"] == "local-host" and not local:
        raise GatewayError(401, "invalid_enrollment")
    credential = "cnode_" + secrets.token_hex(32)
    db.execute("UPDATE node_enrollments SET used_at=? WHERE code_sha=?", (now, pending["code_sha"]))
    db.execute("UPDATE exec_nodes SET state='active',credential_sha=? WHERE id=?",
               (checksum(credential), pending["id"]))
    return {"node_id": pending["id"], "name": pending["name"], "scope": pending["scope"], "credential": credential}


def authenticate(db, credential, *, local):
    if not matches(credential, r"cnode_[a-f0-9]{64}"):
        raise GatewayError(401, "node_authentication_required")
    node = db.execute("SELECT * FROM exec_nodes WHERE credential_sha=? AND state='active'",
                      (checksum(credential),)).fetchone()
    if node is None or node["scope"] == "local-host" and not local:
        raise GatewayError(401, "node_authentication_required")
    return node


def node_action(store, db, name, action):
    node = db.execute("SELECT * FROM exec_nodes WHERE name=?", (name,)).fetchone()
    if node is None or node["state"] == "retired":
        raise GatewayError(404, "node_not_found")
    db.execute("UPDATE exec_nodes SET state=?,credential_sha=NULL,online=0 WHERE id=?",
               ("retired" if action == "retire" else "revoked", node["id"]))
    db.execute("DELETE FROM node_enrollments WHERE name=?", (name,))
    if node["online"]:
        store.emit(db, "exec_node", node["id"], "node.offline", name=name)
    db.execute("UPDATE jobs SET lease_expires=? WHERE exec_node_id=? AND state IN ('leased','running')",
               (time(), node["id"]))


def storage_available(config):
    return bool(config.production_storage and config.production_storage.available())


def nodes(db, config):
    now = time()
    storage = storage_available(config)
    result = []
    for row in db.execute("SELECT * FROM exec_nodes ORDER BY name"):
        readiness = parse_json(row["isolation_json"])
        names, unavailable = [], {}
        for entry in parse_json(row["capabilities_json"]):
            name = f"{entry['id']}@{entry['version']}"
            try:
                spec = capability(db, entry["id"], entry["version"])["definition"]
            except GatewayError:
                if config.profile.capability_enabled(entry["id"]):
                    names.append(name)
                    unavailable[name] = "capability_not_found"
                continue
            if not config.capability_enabled(entry["id"], spec["resources"]):
                continue
            names.append(name)
            reason = resource_unavailable(config, spec["resources"], row, readiness, storage)
            if reason:
                unavailable[name] = reason
        result.append({"id": row["id"], "name": row["name"], "scope": row["scope"], "state": row["state"],
                       "online": row["state"] == "active" and (row["last_seen"] or 0) > now - ONLINE_TTL,
                       "capabilities": names, "unavailable_capabilities": unavailable,
                       "cpu_limit": readiness.get("cpu_limit"),
                       "active_jobs": db.execute("""SELECT COUNT(*) FROM jobs WHERE exec_node_id=?
                           AND state IN ('leased','running')""", (row["id"],)).fetchone()[0]})
    return result


def emit(store, db, job, event, **payload):
    store.event(db, job["run_id"], f"job.{event}", job_id=job["id"], node_id=job["node_id"],
                capability=f"{job['capability_id']}@{job['capability_version']}", **payload)


def heartbeat(store, db, node, body, peer, config):
    keys(body, "capabilities slots isolation leases platform runner_version", "heartbeat")
    platform = bounded_text(body.get("platform"), "platform", 80)
    version = bounded_text(body.get("runner_version"), "runner_version", 80)
    slots = keys(body.get("slots"), "cpu gpu", "slots")
    for count in slots.values():
        integer(count, "slots", upper=64)
    isolation = keys(body.get("isolation", {}), "offline production_storage cpu_limit gpu_compute_ready", "isolation")
    for name in ("offline", "production_storage", "gpu_compute_ready"):
        if name in isolation and type(isolation[name]) is not bool:
            raise Invalid(f"invalid Runner readiness: {name}")
    if "cpu_limit" in isolation:
        member(isolation["cpu_limit"], {"systemd-run", "nice+taskset"}, "cpu_limit")
    ads = body.get("capabilities")
    leases = body.get("leases", [])
    if not isinstance(ads, list) or len(ads) > 128 or not isinstance(leases, list) or len(leases) > 128:
        raise Invalid("invalid heartbeat lists")
    accepted = []
    seen = set()
    for ad in ads:
        keys(ad, "id version definition_sha impl_sha", "capability advertisement")
        if not matches(ad.get("id"), CAPABILITY_ID) or not matches(ad.get("impl_sha"), HASH):
            raise Invalid("invalid capability advertisement")
        version_number = integer(ad.get("version"), "version", lower=1)
        identity = (ad["id"], version_number)
        if identity in seen:
            raise Invalid("duplicate capability advertisement")
        seen.add(identity)
        try:
            published = capability(db, *identity, config=config)
        except GatewayError:
            continue
        if published["definition_sha"] == ad.get("definition_sha"):
            accepted.append(ad)
    now = time()
    renewed = []
    for lease in leases:
        keys(lease, "job_id lease_id epoch", "lease")
        integer(lease.get("epoch"), "epoch", lower=1)
        bounded_text(lease.get("job_id"), "job_id", 80)
        bounded_text(lease.get("lease_id"), "lease_id", 80)
        update = db.execute("""UPDATE jobs SET lease_expires=? WHERE id=? AND exec_node_id=? AND lease_id=? AND lease_epoch=?
                               AND state IN ('leased','running') AND lease_expires>?""",
                            (now + LEASE_TTL, lease["job_id"], node["id"], lease["lease_id"], lease["epoch"], now))
        if update.rowcount:
            renewed.append(lease["job_id"])
    serialized = encode(accepted)
    db.execute("""UPDATE exec_nodes SET platform=?,runner_version=?,slots_json=?,capabilities_json=?,isolation_json=?,
                  last_seen=?,last_ip=?,online=1 WHERE id=?""",
               (platform, version, encode(slots), serialized, encode(isolation), now, peer, node["id"]))
    if not node["online"]:
        store.emit(db, "exec_node", node["id"], "node.online", name=node["name"])
    if node["last_ip"] and node["last_ip"] != peer:
        store.emit(db, "exec_node", node["id"], "node.address_changed", name=node["name"])
    if serialized != node["capabilities_json"]:
        store.emit(db, "exec_node", node["id"], "node.capabilities", name=node["name"],
                   capabilities=[f"{ad['id']}@{ad['version']}" for ad in accepted])
    jobs = db.execute("""SELECT id,state,cancel_requested FROM jobs WHERE exec_node_id=?
                         AND state IN ('leased','running','unknown')""", (node["id"],)).fetchall()
    return {"cancel": [job["id"] for job in jobs if job["cancel_requested"] and job["state"] != "unknown"],
            "reconcile": [job["id"] for job in jobs if job["state"] == "unknown"],
            "server_time": now, "lease_ttl_s": LEASE_TTL, "renewed": renewed}


def resource_unavailable(config, resources, node, readiness, storage):
    if is_production(resources) and (not storage or readiness.get("production_storage") is not True
                                     or node["scope"] != "local-host"):
        return "production_storage_unavailable"
    primary = resource_class_for(resources)
    if primary == "gpu.exclusive":
        return "owner_action_required"
    if primary == "gpu.compute" and not (config.gpu_compute_allowed or resources.get("cpu_fallback")):
        return "policy_refused"
    if primary == "gpu.codec" and not (config.gpu_codec_allowed or resources.get("cpu_fallback")):
        return "gpu_codec_queue_only"
    if primary == "cpu.heavy" and not readiness.get("cpu_limit"):
        return "cpu_limit_unavailable"
    return None


def lease(store, db, node, body, config):
    keys(body, "slots wait_s", "lease")
    slots = keys(body.get("slots"), "cpu gpu", "slots")
    for count in slots.values():
        integer(count, "slots", upper=64)
    now = time()
    if (node["last_seen"] or 0) <= now - ONLINE_TTL:
        return None
    advertised = {(item["id"], item["version"]): item for item in parse_json(node["capabilities_json"])}
    capacity = parse_json(node["slots_json"])
    readiness = parse_json(node["isolation_json"])
    storage = storage_available(config)
    active = db.execute("""SELECT capability_id,exec_node_id,envelope_json FROM jobs
                           WHERE (state IN ('leased','running') AND lease_expires>?) OR state='unknown'""",
                        (now,)).fetchall()
    busy_slots, by_cap, heavy = {}, {}, False
    for job in active:
        envelope = parse_json(job["envelope_json"])
        selected = execution_class(envelope)
        heavy |= selected == "cpu.heavy"
        count, limit = by_cap.get(job["capability_id"], (0, 64))
        by_cap[job["capability_id"]] = (count + 1, min(limit, envelope["resources"].get("max_concurrency", 64)))
        if job["exec_node_id"] == node["id"]:
            slot = resource_slot(selected)
            busy_slots[slot] = busy_slots.get(slot, 0) + 1
    for job in db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY created_at,id").fetchall():
        ad = advertised.get((job["capability_id"], job["capability_version"]))
        if ad is None:
            continue
        envelope = parse_json(job["envelope_json"])
        policy = envelope["policy"]
        if policy["scope"] != node["scope"] or ad["definition_sha"] != envelope["capability"]["definition_sha"]:
            continue
        if policy["secret"] and (node["scope"] != "local-host"
                                 or parse_json(node["isolation_json"]).get("offline") is not True):
            continue
        if any(ref.get("node", node["name"]) != node["name"] for ref in envelope["inputs"].values()):
            continue
        resources = envelope["resources"]
        if not config.capability_enabled(job["capability_id"], resources):
            continue
        count, limit = by_cap.get(job["capability_id"], (0, 64))
        if (resource_unavailable(config, resources, node, readiness, storage)
                or count >= min(limit, resources.get("max_concurrency", 64))):
            continue
        primary = resource_class_for(resources)
        candidates = [primary]
        if resources.get("cpu_fallback"):
            candidates.append(resources["cpu_fallback"])
        selected = None
        for candidate in candidates:
            slot = resource_slot(candidate)
            if not slots.get(slot, 0) or busy_slots.get(slot, 0) >= capacity.get(slot, 0):
                continue
            if candidate == "cpu.heavy" and (heavy or not readiness.get("cpu_limit")):
                continue
            if candidate == "gpu.codec" and not config.gpu_codec_allowed:
                continue
            if candidate == "gpu.compute" and not (config.gpu_compute_allowed and readiness.get("gpu_compute_ready")):
                continue
            selected = candidate
            break
        if selected is None:
            continue
        if "class" in resources or selected != primary:
            envelope["execution_class"] = selected
        lease_id = secrets.token_hex(32)
        epoch = job["lease_epoch"] + 1
        db.execute("""UPDATE jobs SET state='leased',exec_node_id=?,lease_id=?,lease_epoch=?,lease_expires=?,
                      impl_sha=?,updated_at=?,envelope_json=? WHERE id=?""",
                   (node["id"], lease_id, epoch, now + LEASE_TTL, ad["impl_sha"], now, encode(envelope), job["id"]))
        store.set_node(db, job["run_id"], job["node_id"], "running", message=f"leased: {node['name']}")
        emit(store, db, job, "leased", exec_node=node["name"])
        return {"envelope": envelope, "lease_id": lease_id, "epoch": epoch}
    return None


def owned_job(db, node, identity):
    job = db.execute("SELECT * FROM jobs WHERE id=? AND exec_node_id=?", (identity, node["id"])).fetchone()
    if job is None:
        raise GatewayError(404, "job_not_found")
    return job


def fence(job, lease_id, epoch, *, active=True):
    integer(epoch, "epoch", lower=1)
    if (job["lease_id"] != lease_id or job["lease_epoch"] != epoch
            or active and (job["state"] not in {"leased", "running"} or job["lease_expires"] <= time())):
        raise GatewayError(409, "stale_lease")


def start(store, db, node, job):
    if job["cancel_requested"]:
        raise GatewayError(409, "cancel_requested")
    if job["state"] == "running":
        return
    now = time()
    db.execute("UPDATE jobs SET state='running',started_at=?,updated_at=? WHERE id=?", (now, now, job["id"]))
    store.set_node(db, job["run_id"], job["node_id"], "running", message=f"running: {node['name']}")
    emit(store, db, job, "started", exec_node=node["name"])


def release_before_start(store, db, job, *, human):
    if job["state"] != "leased" or job["cancel_requested"]:
        raise GatewayError(409, "job_cannot_release_lease")
    if not human:
        requeue(store, db, job)
        return
    db.execute("""UPDATE jobs SET state='waiting_for_human',exec_node_id=NULL,lease_id=NULL,
                  lease_expires=NULL,impl_sha=NULL,updated_at=? WHERE id=?""", (time(), job["id"]))
    store.set_node(db, job["run_id"], job["node_id"], "waiting_for_human")
    emit(store, db, job, "waiting_for_human")


def waiting_job(db, run_id, node_id):
    return db.execute("""SELECT * FROM jobs WHERE run_id=? AND node_id=? AND state='waiting_for_human'""",
                      (run_id, node_id)).fetchone()


def decide_waiting_job(store, db, job, decision, note):
    if decision == "approve":
        requeue(store, db, job)
    else:
        terminal(store, db, job, "failed", error="rejected")
        db.execute("UPDATE usage SET outcome='rejected' WHERE run_id=? AND node_id=? AND attempt=?",
                   (job["run_id"], job["node_id"], job["attempt"]))
        db.execute("UPDATE run_attempt_trace SET finished_at=? WHERE run_id=? AND node_id=? AND attempt=?",
                   (time(), job["run_id"], job["node_id"], job["attempt"]))
        store.set_node(db, job["run_id"], job["node_id"], "failed", error="rejected")
    route = -1 - job["lease_epoch"]
    db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?)",
               (job["run_id"], job["node_id"], route, decision, None, note, time()))
    store.event(db, job["run_id"], "approval", node_id=job["node_id"], route=route, decision=decision)


def progress(store, db, node, job, body):
    if job["state"] != "running":
        raise GatewayError(409, "job_not_running")
    fraction = progress_value(body.get("progress"))
    now = time()
    if job["progress_at"] is not None and now - job["progress_at"] < 5:
        return
    db.execute("UPDATE jobs SET progress_json=?,progress_at=? WHERE id=?", (encode({"progress": fraction}), now, job["id"]))
    store.set_node(db, job["run_id"], job["node_id"], "running", message=f"running: {node['name']} {fraction:.0%}")
    emit(store, db, job, "progress", exec_node=node["name"], progress=fraction)


def input_artifact(store, db, node, job, name):
    envelope = parse_json(job["envelope_json"])
    entry = envelope["inputs"].get(name)
    if not entry or entry["kind"] != "artifact":
        raise GatewayError(404, "job_input_not_found")
    row = artifacts.record(db, entry["artifact_id"])
    if (row is None or row["type"] == "reasoning" or row["content_sha"] != entry["sha256"]
            or row["sensitivity"] == "secret" and node["scope"] != "local-host"):
        raise GatewayError(403, "job_input_unavailable")
    return store.read_artifact(db, entry["sha256"])


def upload(store, db, job, digest_value, body):
    if job["state"] != "running" or job["cancel_requested"]:
        raise GatewayError(409, "job_not_running")
    envelope = parse_json(job["envelope_json"])
    if not envelope["policy"]["upload"] or sha256(body).hexdigest() != digest_value:
        raise GatewayError(422, "upload_checksum_mismatch")
    epoch = job["lease_epoch"]
    if db.execute("SELECT 1 FROM job_uploads WHERE job_id=? AND epoch=? AND sha=?",
                  (job["id"], epoch, digest_value)).fetchone():
        return
    uploaded = db.execute("SELECT COALESCE(SUM(bytes),0) FROM job_uploads WHERE job_id=? AND epoch=?",
                          (job["id"], epoch)).fetchone()[0]
    if uploaded + len(body) > envelope["resources"]["max_upload_bytes"]:
        raise GatewayError(413, "upload_too_large")
    store.put_artifact(db, body, production=is_production(envelope["resources"]))
    db.execute("INSERT INTO job_uploads VALUES (?,?,?,?)", (job["id"], epoch, digest_value, len(body)))


def uploaded_output(store, db, job, value):
    entry = keys(value, "upload_sha256", "binary output")
    checksum = entry.get("upload_sha256")
    if not matches(checksum, HASH):
        raise Invalid("invalid binary output checksum")
    if not db.execute("SELECT 1 FROM job_uploads WHERE job_id=? AND epoch=? AND sha=?",
                      (job["id"], job["lease_epoch"], checksum)).fetchone():
        raise GatewayError(422, "binary_output_missing")
    resources = parse_json(job["envelope_json"])["resources"]
    return store.read_artifact(db, checksum, production=is_production(resources))


def result_data(db, job, node, body):
    keys(body, "schema job_id lease_id epoch outcome error usage outputs", "result")
    if len(body) != 8 or body.get("schema") != RESULT_SCHEMA or body.get("job_id") != job["id"]:
        raise Invalid("invalid result identity")
    outcome = member(body.get("outcome"), FINISHED, "outcome")
    usage = elapsed_usage(body.get("usage"))
    outputs = mapping(body.get("outputs"), "outputs")
    error = body.get("error")
    if outcome == "failed":
        error = keys(error, "class message", "error")
        # node_lost is reserved for the control plane's lease expiry.
        member(error.get("class"), ERRORS - {"node_lost"}, "error class")
        bounded_text(error.get("message"), "error message", 500)
    elif error is not None:
        raise Invalid("unexpected error")
    envelope = parse_json(job["envelope_json"])
    expected = envelope["outputs"] if outcome == "succeeded" else {}
    if outputs.keys() != expected.keys():
        raise Invalid("missing or undeclared output")
    manifests = {}
    for name, entry in expected.items():
        if entry["type"] == "media-manifest":
            manifests[name] = validate_manifest(db, job, node, envelope, outputs[name])
    return outcome, usage, outputs, error, manifests


def validate_manifest(db, job, node, envelope, value):
    manifest = keys(value, "schema objects previews measurements", "manifest")
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise Invalid("invalid manifest schema")
    objects = manifest.get("objects")
    previews = manifest.get("previews", [])
    if not isinstance(objects, list) or not objects or not isinstance(previews, list):
        raise Invalid("invalid manifest entries")
    mapping(manifest.get("measurements", {}), "measurements")
    seen = set()
    for item in objects:
        keys(item, "name sha256 bytes media_type asset_class location technical", "object")
        bounded_text(item.get("name"), "object name", 255)
        checksum_value = item.get("sha256")
        if not matches(checksum_value, HASH) or checksum_value in seen:
            raise Invalid("invalid or duplicate object checksum")
        seen.add(checksum_value)
        integer(item.get("bytes"), "object bytes")
        media = item.get("media_type")
        if not matches(media, r"[a-z0-9.-]+/[a-z0-9.+-]+"):
            raise Invalid("invalid object media type")
        member(item.get("asset_class"), {"production", "review", "control"}, "asset class")
        location = keys(item.get("location"), "node path", "location")
        if location.get("node") != node["name"]:
            raise Invalid("object location does not belong to the execution node")
        bounded_text(location.get("path"), "object path", 4096)
        mapping(item.get("technical"), "technical")
    media_ref = envelope["inputs"].get("media")
    if job["capability_id"] == "media.inspect":
        if len(objects) != 1 or objects[0]["asset_class"] != "production":
            raise Invalid("media.inspect must report one production object")
        if "sha256" in media_ref and (objects[0]["sha256"], objects[0]["bytes"]) != (
                media_ref["sha256"], media_ref["bytes"]):
            raise Invalid("manifest input checksum mismatch")
        if media_ref["kind"] != "artifact" and objects[0]["location"]["path"] != media_ref["path"]:
            raise Invalid("manifest input location mismatch")
    for preview in previews:
        keys(preview, "sha256 role media_type of", "preview")
        if (not matches(preview.get("sha256"), HASH) or not matches(preview.get("of"), HASH)
                or preview["of"] not in seen or not matches(preview.get("media_type"), r"(?:image|video)/[a-z0-9.+-]+")):
            raise Invalid("invalid preview")
        member(preview.get("role"), {"thumbnail", "contact_sheet", "keyframe", "proxy"}, "preview role")
        if not db.execute("SELECT 1 FROM job_uploads WHERE job_id=? AND epoch=? AND sha=?",
                          (job["id"], job["lease_epoch"], preview["sha256"])).fetchone():
            raise GatewayError(422, "preview_missing")
    return manifest


def register_locations(db, job, node, manifest, artifact_id, sensitivity):
    now = time()
    for obj in manifest["objects"]:
        db.execute("""INSERT INTO object_locations VALUES (?,?,?,?,?,?,?,'present',?,?,?,?,?)
                      ON CONFLICT(sha256,exec_node_id) DO UPDATE SET path=excluded.path,bytes=excluded.bytes,
                      media_type=excluded.media_type,asset_class=excluded.asset_class,sensitivity=excluded.sensitivity,
                      availability='present',technical_json=excluded.technical_json,
                      manifest_artifact_id=excluded.manifest_artifact_id,source_job_id=excluded.source_job_id,
                      verified_at=excluded.verified_at
                      WHERE CASE object_locations.sensitivity WHEN 'secret' THEN 2 WHEN 'private' THEN 1 ELSE 0 END
                         <= CASE excluded.sensitivity WHEN 'secret' THEN 2 WHEN 'private' THEN 1 ELSE 0 END""",
                   (obj["sha256"], node["id"], obj["location"]["path"], obj["bytes"], obj["media_type"],
                    obj["asset_class"], sensitivity, encode(obj["technical"]), artifact_id, job["id"], now, now))


def terminal(store, db, job, outcome, *, error=None, result=None):
    now = time()
    serialized = encode(result) if result is not None else None
    db.execute("""UPDATE jobs SET state=?,error_class=?,error_msg=?,result_json=?,updated_at=?,finished_at=?
                  WHERE id=?""", (outcome, error, error, serialized, now, now, job["id"]))
    emit(store, db, job, outcome, error_class=error)


def complete(store, db, node, job, body, finalize, *, reconciling=False):
    fence(job, body.get("lease_id"), body.get("epoch"), active=False)
    if job["state"] in FINISHED:
        if job["result_json"] is None:
            raise GatewayError(409, "stale_lease")
        if job["result_json"] == encode(body):
            return True
        emit(store, db, job, "completion_conflict")
        return False
    if not reconciling:
        if job["state"] == "unknown":
            raise GatewayError(409, "reconciliation_required")
        fence(job, body.get("lease_id"), body.get("epoch"))
        if job["state"] != "running" and not (job["state"] == "leased" and body.get("outcome") == "cancelled"):
            raise GatewayError(409, "job_not_running")
    outcome, usage, outputs, error, manifests = result_data(db, job, node, body)
    envelope = parse_json(job["envelope_json"])
    cancellation = job["cancel_requested"] or store.run(db, job["run_id"])["state"] in FINISHED
    code = error["class"] if error else None
    terminal(store, db, job, "cancelled" if cancellation else outcome, error=code, result=body)
    ids = finalize(db, job, "cancelled" if cancellation else outcome, usage, outputs, code, orphan=cancellation)
    sensitivity = envelope["policy"]["sensitivity"]
    for name, manifest in manifests.items():
        manifest_id = ids.get(name)
        register_locations(db, job, node, manifest, manifest_id, sensitivity)
        if not manifest_id:
            continue
        parent = artifacts.record(db, manifest_id)
        for preview in manifest.get("previews", []):
            artifacts.add_record(db, lineage=f"{manifest_id}:{preview['role']}:{preview['sha256']}", kind=preview["role"],
                                 media=preview["media_type"], label=preview["role"], sha=preview["sha256"],
                                 source_kind="run", mode="secret" if sensitivity == "secret" else "normal",
                                 created_at=time(), run=job["run_id"], node=job["node_id"], parents=[parent])
    if code == "input_unavailable":
        for value in envelope["inputs"].values():
            if value["kind"] == "object":
                db.execute("UPDATE object_locations SET availability='missing' WHERE sha256=? AND exec_node_id=?",
                           (value["sha256"], node["id"]))
    return True


def expire(store, db, finalize):
    now = time()
    for row in db.execute("""UPDATE exec_nodes SET online=0 WHERE online=1 AND last_seen<=?
                             RETURNING id,name""", (now - ONLINE_TTL,)).fetchall():
        store.emit(db, "exec_node", row["id"], "node.offline", name=row["name"])
    expired = db.execute("SELECT * FROM jobs WHERE state IN ('leased','running') AND lease_expires<=?", (now,)).fetchall()
    for job in expired:
        if job["state"] == "leased" and not job["cancel_requested"]:
            requeue(store, db, job)
        elif job["state"] == "running" and job["effects"] != "none":
            db.execute("UPDATE jobs SET state='unknown',updated_at=? WHERE id=?", (now, job["id"]))
            if not job["cancel_requested"]:
                store.set_node(db, job["run_id"], job["node_id"], "waiting_approval",
                               error="unknown", message="結果不明。実行ノードの照合待ち")
            emit(store, db, job, "unknown", error_class="node_lost")
        else:
            outcome = "cancelled" if job["cancel_requested"] else "failed"
            error = "node_lost" if outcome == "failed" else None
            terminal(store, db, job, outcome, error=error)
            finalize(db, job, outcome, {}, {}, error, orphan=bool(job["cancel_requested"]))


def requeue(store, db, job):
    envelope = parse_json(job["envelope_json"])
    envelope.pop("execution_class", None)
    db.execute("""UPDATE jobs SET state='queued',exec_node_id=NULL,lease_id=NULL,lease_expires=NULL,
                  progress_json=NULL,progress_at=NULL,started_at=NULL,updated_at=?,envelope_json=? WHERE id=?""",
               (time(), encode(envelope), job["id"]))
    store.set_node(db, job["run_id"], job["node_id"], "running", message="queued: awaiting execution node")
    emit(store, db, job, "queued")


def request_cancel(store, db, run_id):
    for job in db.execute("SELECT * FROM jobs WHERE run_id=? AND state IN ('queued','leased','running','unknown','waiting_for_human')",
                          (run_id,)).fetchall():
        if job["state"] in {"queued", "waiting_for_human"}:
            terminal(store, db, job, "cancelled")
            db.execute("UPDATE usage SET outcome='cancelled' WHERE run_id=? AND node_id=? AND attempt=?",
                       (run_id, job["node_id"], job["attempt"]))
            db.execute("UPDATE run_attempt_trace SET finished_at=? WHERE run_id=? AND node_id=? AND attempt=?",
                       (time(), run_id, job["node_id"], job["attempt"]))
        else:
            db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job["id"],))


def reconcile(store, db, node, job, body, finalize):
    keys(body, "status lease_id epoch result", "reconcile")
    status = member(body.get("status"), {"not_started", "started_not_finished", "finished"}, "reconcile status")
    fence(job, body.get("lease_id"), body.get("epoch"), active=False)
    if status == "finished":
        if job["state"] not in FINISHED | {"unknown"}:
            raise GatewayError(409, "job_not_unknown")
        was_unknown = job["state"] == "unknown"
        accepted = complete(store, db, node, job, mapping(body.get("result"), "result"), finalize, reconciling=True)
        if was_unknown:
            emit(store, db, job, "reconciled", status=status)
        return accepted
    if job["state"] != "unknown":
        raise GatewayError(409, "job_not_unknown")
    if status == "not_started":
        if job["cancel_requested"]:
            terminal(store, db, job, "cancelled")
            finalize(db, job, "cancelled", {}, {}, None, orphan=True)
        else:
            requeue(store, db, job)
    elif job["progress_json"] == encode({"reconcile": status}):
        return True
    else:
        db.execute("UPDATE jobs SET progress_json=? WHERE id=?", (encode({"reconcile": status}), job["id"]))
    emit(store, db, job, "reconciled", status=status)
    return True


def unknown_job(db, run_id, node_id):
    return db.execute("SELECT * FROM jobs WHERE run_id=? AND node_id=? AND state='unknown'", (run_id, node_id)).fetchone()


def owner_decide(store, db, job, body, finalize):
    keys(body, "decision outputs", "reconciliation decision")
    decision = member(body.get("decision"), {"fail", "retry", "register"}, "decision")
    outcome = "cancelled" if job["cancel_requested"] else "failed"
    if decision == "retry":
        if outcome == "cancelled":
            raise GatewayError(409, "run_cancelled")
        run = store.run(db, job["run_id"])
        workflow = parse_json(run["template_json"])
        node = next(node for node in workflow["nodes"] if node["id"] == job["node_id"])
        if job["attempt"] >= node.get("max_attempts", 2**63 - 1):
            raise GatewayError(409, "node_attempt_limit")
    if decision == "register":
        node = db.execute("SELECT * FROM exec_nodes WHERE id=?", (job["exec_node_id"],)).fetchone()
        result = {"schema": RESULT_SCHEMA, "job_id": job["id"], "lease_id": job["lease_id"],
                  "epoch": job["lease_epoch"], "outcome": "succeeded", "error": None, "outputs": body.get("outputs"),
                  "usage": {"wall_ms": 0, "exit_code": None}}
        complete(store, db, node, job, result, finalize, reconciling=True)
    else:
        terminal(store, db, job, outcome, error="outcome_unknown" if outcome == "failed" else None)
        finalize(db, job, outcome, {}, {}, "outcome_unknown", orphan=bool(job["cancel_requested"]))
        if decision == "retry":
            store.set_node(db, job["run_id"], job["node_id"], "ready")
    emit(store, db, job, "reconciled", decision=decision)


def delete_run_jobs(db, run_id):
    blobs = {row[0] for row in db.execute("SELECT u.sha FROM job_uploads u JOIN jobs j ON u.job_id=j.id WHERE j.run_id=?",
                                          (run_id,))}
    db.execute("DELETE FROM jobs WHERE run_id=?", (run_id,))
    return blobs
