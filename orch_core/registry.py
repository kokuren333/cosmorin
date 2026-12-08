# SPDX-License-Identifier: Apache-2.0
"""Workflow versions and transactional activation approvals."""

from copy import deepcopy
from difflib import unified_diff
from json import JSONDecodeError
import logging
from pathlib import Path
import re
import shutil
import subprocess
from time import time
from uuid import uuid4

from . import gateway, workflow_configurations, workflow_defaults
from .adapter import HUMAN_KINDS, PROTOCOL, enabled_kind, is_cloud
from .schema import Invalid, encode, parse_json
from .template import Workflow, apply_style_assets, digest, load_workflow
from .wasm_program import TOOL_PREFIX, program_arguments, program_tool, tool_name
from .workflow_contract import LOADER_VERSION, contract_view

WORKFLOW_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
SOURCE_NAME = re.compile(r"([a-z0-9][a-z0-9_-]*)(?:\.v([1-9][0-9]*))?")
LOG = logging.getLogger(__name__)

APPROVAL_SCHEMA = """CREATE TABLE IF NOT EXISTS policy_approvals (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('workflow_activation','egress_send','delegation_budget')),
        target_type TEXT NOT NULL, target_id TEXT NOT NULL, target_hash TEXT NOT NULL,
        params_json TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','approved','rejected','expired','stale','cancelled')),
        requested_by TEXT NOT NULL, decided_by TEXT, created_at REAL NOT NULL, decided_at REAL,
        expires_at REAL NOT NULL, result_json TEXT)"""

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS workflows (
        id TEXT PRIMARY KEY, archived INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
        updated_at REAL NOT NULL, source_status TEXT NOT NULL, source_detail TEXT)""",
    """CREATE TABLE IF NOT EXISTS workflow_versions (
        workflow_id TEXT NOT NULL REFERENCES workflows(id), version INTEGER NOT NULL,
        definition_sha TEXT NOT NULL, spec_json TEXT NOT NULL, source_json TEXT NOT NULL,
        source_path TEXT NOT NULL, source_commit TEXT, source_dirty INTEGER, loader_version INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('draft','published','archived')), unarchive_state TEXT,
        created_at REAL NOT NULL, published_at REAL, PRIMARY KEY(workflow_id,version))""",
    """CREATE TABLE IF NOT EXISTS workflow_active (
        workflow_id TEXT PRIMARY KEY, version INTEGER NOT NULL, changed_at REAL NOT NULL, approval_id TEXT,
        FOREIGN KEY(workflow_id,version) REFERENCES workflow_versions(workflow_id,version))""",
    """CREATE TABLE IF NOT EXISTS workflow_active_history (
        workflow_id TEXT NOT NULL REFERENCES workflows(id), from_version INTEGER, to_version INTEGER NOT NULL,
        approval_id TEXT, changed_by TEXT NOT NULL, ts REAL NOT NULL)""",
    # An upload or deletion takes precedence over future scans of the shipped templates.
    """CREATE TABLE IF NOT EXISTS workflow_installations (
        workflow_id TEXT PRIMARY KEY, deleted_through INTEGER)""",
    APPROVAL_SCHEMA,
    """CREATE INDEX IF NOT EXISTS policy_approvals_target ON policy_approvals(target_id,state,created_at)""",
]


class RegistryError(Invalid):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def git_identity(path, *, paths=(), exec_path=None):
    executable = shutil.which("git", path=exec_path) or "git"

    def git(*args):
        return subprocess.run([executable, "--no-optional-locks", "-C", str(path), *args],
                              capture_output=True, text=True, timeout=5, check=True).stdout.strip()
    try:
        commit = git("rev-parse", "HEAD")
        dirty = bool(git("status", "--porcelain", "--untracked-files=normal", "--", *paths))
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}
    return {"commit": commit, "dirty": dirty}


def workflow_style(workflow, values):
    styles = {}
    for name, node in workflow.nodes.items():
        if "style" not in node or (workflow.configuration and not values.get("_configuration_module_style_pack")):
            continue
        worker = workflow.selection(node, values)
        variant = "cloud" if is_cloud(worker["kind"]) else "local"
        _, rendered = node["style"][variant]
        pack, version = rendered["style_pack"].rsplit("@v", 1)
        styles[name] = {"pack": pack, "version": int(version),
                        "style_sha": rendered["style_sha"]}
    return styles


def snapshot(config, workflow, values, mode, row=None):
    models = {}
    for name, node in workflow.nodes.items():
        selected = (workflow.selection(node, values) if workflow.enabled(node, values) else
                    {"kind": node["kind"], "model": node["params"].get("model")})
        if selected["kind"] == "local-llm":
            selected = selected | {"model": selected["model"] or config.strata_model}
        models[name] = selected | {"effort": node["params"].get("effort")}
    return {
        "workflow": {"id": workflow.id, "version": row["version"] if row else None,
                     "definition_sha": row["definition_sha"] if row else None,
                     "source_commit": row["source_commit"] if row else None,
                     "source_dirty": bool(row["source_dirty"]) if row and row["source_dirty"] is not None else None},
        "loader_version": LOADER_VERSION,
        "orch_commit": git_identity(Path(__file__).resolve().parents[1], exec_path=config.adapter_path),
        "adapter_protocol": PROTOCOL, "models": models, "local_model": config.strata_model,
        "style": workflow_style(workflow, values),
        "config_digests": {name: value for name, value in config.config_digests.items()
                           if name not in {"delegation.toml", "egress-review.txt"} or "delegation" in workflow.spec},
        "mode": mode, "source": "registry" if row else "file",
        **(workflow_configurations.snapshot(workflow, values) if workflow.configuration else {}),
    }


class Registry:
    def __init__(self, config, store):
        self.config = config
        self.store = store

    def available(self, spec):
        if not self.config.profile.workflow_enabled(spec["id"]):
            return False
        for node in spec["nodes"]:
            kinds = set(node["possible_kinds"]) | {route["worker"]["kind"] for route in node["escalate"]}
            if any(not enabled_kind(self.config, kind) for kind in kinds):
                return False
            job = node.get("job")
            if job and not self.config.capability_enabled(job["definition"]["id"], job["definition"]["resources"]):
                return False
        return True

    def import_sources(self, only=None):
        from . import platform

        if only and not self.config.profile.workflow_enabled(only):
            raise RegistryError(404, "workflow_not_found")
        if only and only.startswith("delegate-"):
            result = self._import_sources(only, platform_class=True)
        else:
            result = self._import_sources(only)
            if only is None:
                result.update(self._import_sources(platform_class=True))
        if self.config.profile.choices("delegation") and (only is None or only.startswith("delegate-")):
            platform.bootstrap(self)
        return result

    def _import_sources(self, only=None, *, platform_class=False):
        from .platform import ROOT

        if not platform_class and not self.config.profile.templates_enabled():
            return {}
        workflow_class = "platform" if platform_class else "user"
        if only is not None and not WORKFLOW_ID.fullmatch(only):
            raise RegistryError(404, "workflow_not_found")
        root = (getattr(self.config, "platform_root", None) or ROOT) if platform_class else self.config.templates
        with self.store.connection() as db:
            managed = {row["workflow_id"] for row in db.execute("SELECT workflow_id FROM workflow_installations")}
        grouped = {}
        for path in sorted(root.iterdir()) if root.is_dir() else ():
            match = SOURCE_NAME.fullmatch(path.stem)
            if (path.suffix not in {".yaml", ".yml", ".json"} or not match
                    or not path.is_file() or not path.resolve().is_relative_to(root)):
                continue
            name = f"delegate-{match[1]}" if platform_class else match[1]
            if not platform_class and name.startswith("delegate-"):
                self.log_source_issue(name, "invalid", "reserved platform workflow ID")
                continue
            if name not in managed and self.config.profile.workflow_enabled(name) and (only is None or only == name):
                grouped.setdefault(name, []).append(path)
        identity = git_identity(root, exec_path=self.config.adapter_path)
        results = {}
        for name, paths in grouped.items():
            candidates = []
            status, detail = "ok", None
            for path in paths:
                source = {}
                try:
                    with self.store.connection() as db:
                        workflow = load_workflow(path, self.config, render_style=False, sources=source,
                                                 platform=platform_class, capabilities=lambda *key: gateway.capability(db, *key))
                    if workflow.id != name:
                        raise Invalid("workflow.id must match its source filename")
                    declared = SOURCE_NAME.fullmatch(path.stem)[2]
                    if declared and declared != str(workflow.spec["version"]):
                        raise Invalid("workflow.version must match the version in its source filename")
                    candidates.append((workflow.spec["version"], path, workflow, source))
                except (ValueError, OSError, RecursionError) as error:
                    status, detail = "invalid", f"{path.name}: {error}"
                    self.log_source_issue(name, status, detail)
            with self.store.connection(write=True) as db:
                if db.execute("SELECT 1 FROM workflow_installations WHERE workflow_id=?", (name,)).fetchone():
                    continue
                prior = db.execute("SELECT class FROM workflows WHERE id=?", (name,)).fetchone()
                if prior is not None and prior["class"] != workflow_class:
                    detail = "workflow_class_conflict"
                    self.log_source_issue(name, "conflict", detail)
                    results[name] = {"status": "conflict", "detail": detail}
                    continue
                now = time()
                db.execute("""INSERT OR IGNORE INTO workflows(id,archived,created_at,updated_at,source_status,
                              source_detail,class) VALUES (?,0,?,?,?,?,?)""",
                           (name, now, now, status, detail, workflow_class))
                internal = None
                for version, path, workflow, source in sorted(candidates):
                    existing = db.execute("SELECT definition_sha FROM workflow_versions WHERE workflow_id=? AND version=?",
                                          (name, version)).fetchone()
                    if existing:
                        if existing["definition_sha"] != workflow.sha:
                            status, detail = "conflict", f"version_content_conflict: {path.name} v{version}"
                            self.log_source_issue(name, status, detail)
                        else:
                            internal = workflow.internal
                        continue
                    self.register_version(db, workflow, source, path.name, identity, now)
                    if not platform_class and self.active(db, name) is None and not db.execute(
                        "SELECT 1 FROM workflow_active_history WHERE workflow_id=? LIMIT 1", (name,)
                    ).fetchone():
                        self.set_active(db, name, None, version, None, "bootstrap", now)
                    internal = workflow.internal
                db.execute("""UPDATE workflows SET source_status=?,source_detail=?,updated_at=?,
                              internal=COALESCE(?,internal) WHERE id=?""", (status, detail, now, internal, name))
            results[name] = {"status": status, "detail": detail}
        with self.store.connection(write=True) as db:
            rows = db.execute("""SELECT id FROM workflows WHERE class=? AND (? IS NULL OR id=?)
                                 AND id NOT IN (SELECT workflow_id FROM workflow_installations)""",
                              (workflow_class, only, only)).fetchall()
            for row in rows:
                name = row["id"]
                if name not in grouped:
                    db.execute("UPDATE workflows SET source_status='missing',source_detail=? WHERE id=?",
                               ("workflow source file is missing", name))
                    results[name] = {"status": "missing", "detail": "workflow source file is missing"}
        if only and not results:
            raise RegistryError(404, "workflow_not_found")
        return results

    @staticmethod
    def register_version(db, workflow, sources, main, identity, now):
        db.execute("""INSERT INTO workflow_versions(workflow_id,version,definition_sha,spec_json,
                      source_json,source_path,source_commit,source_dirty,loader_version,state,created_at)
                      VALUES (?,?,?,?,?,?,?,?,?,'draft',?)""",
                   (workflow.id, workflow.spec["version"], workflow.sha, encode(workflow.spec),
                    encode(sources), main, identity["commit"], identity["dirty"], LOADER_VERSION, now))

    def install(self, format_name, data, actor):
        try:
            body = data.decode("utf-8")
        except UnicodeError as error:
            raise Invalid("workflow template must be UTF-8") from error
        main = f"workflow.{format_name}"
        sources = {}
        with self.store.connection(write=True) as db:
            try:
                workflow = load_workflow(main, self.config, render_style=False, sources=sources, upload=body,
                                         capabilities=lambda *key: gateway.capability(db, *key))
            except gateway.GatewayError as error:
                raise Invalid(error.code) from error
            except JSONDecodeError as error:
                raise Invalid(f"invalid workflow JSON at line {error.lineno}, column {error.colno}") from error
            except (OSError, RecursionError) as error:
                raise Invalid("workflow template could not be read") from error
            name = workflow.id
            if name.startswith("delegate-"):
                raise Invalid("reserved platform workflow ID")
            if not self.available(workflow.spec):
                raise Invalid("workflow requires a node kind or capability disabled by the profile")
            apply_style_assets(deepcopy(workflow.spec), self.config)
            for node in workflow.nodes.values():
                if "program" not in node["possible_kinds"] and not any(
                    route["worker"]["kind"] == "program" for route in node["escalate"]
                ):
                    continue
                try:
                    entry, args = program_arguments(node["params"])
                    for tool in [entry, *(tool_name(arg) for arg in args if arg.startswith(TOOL_PREFIX))]:
                        program_tool(self.config.orch_tools, tool)
                except ValueError as error:
                    raise Invalid(f"{node['id']}: {error}") from error
            prior = db.execute("SELECT class FROM workflows WHERE id=?", (name,)).fetchone()
            if prior is not None and prior["class"] != "user":
                raise RegistryError(409, "workflow_class_conflict")
            latest = db.execute("SELECT MAX(version) FROM workflow_versions WHERE workflow_id=?", (name,)).fetchone()[0]
            installation = db.execute("SELECT deleted_through FROM workflow_installations WHERE workflow_id=?",
                                      (name,)).fetchone()
            retired = installation["deleted_through"] if installation else None
            version = latest + 1 if latest is not None else max(workflow.spec["version"], (retired or 0) + 1)
            if version >= 2**63:
                raise RegistryError(409, "workflow_version_limit")
            workflow = Workflow(workflow.spec | {"version": version}, internal=workflow.internal)
            while main in sources:
                main = f"_{main}"
            sources[main] = body
            now = time()
            db.execute("""INSERT INTO workflows(id,created_at,updated_at,source_status,internal)
                          VALUES (?,?,?,'ok',?) ON CONFLICT(id) DO UPDATE SET archived=0,source_status='ok',
                          source_detail=NULL,internal=excluded.internal""", (name, now, now, workflow.internal))
            db.execute("INSERT OR IGNORE INTO workflow_installations(workflow_id) VALUES (?)", (name,))
            self.register_version(db, workflow, sources, main, {"commit": None, "dirty": None}, now)
            self.activate(name, version, actor, db=db)
            return {"id": name, "title": workflow.spec["title"], "active_version": version,
                    "definition_sha": workflow.sha}

    def deactivate(self, name):
        with self.store.connection(write=True) as db:
            if self.workflow(db, name)["class"] != "user":
                raise RegistryError(409, "platform_workflow_managed")
            db.execute("DELETE FROM workflow_active WHERE workflow_id=?", (name,))
            now = time()
            db.execute("UPDATE workflows SET updated_at=? WHERE id=?", (now, name))
            db.execute("""UPDATE policy_approvals SET state='cancelled',decided_at=? WHERE kind='workflow_activation'
                          AND target_id=? AND state='pending'""", (now, name))
            self.store.emit(db, "workflow", name, "deactivated")

    def delete(self, name):
        with self.store.connection(write=True) as db:
            if self.workflow(db, name)["class"] != "user":
                raise RegistryError(409, "platform_workflow_managed")
            db.execute("""INSERT INTO workflow_installations(workflow_id,deleted_through)
                          SELECT ?,COALESCE(MAX(version),0) FROM workflow_versions WHERE workflow_id=?
                          ON CONFLICT(workflow_id) DO UPDATE SET deleted_through=
                          MAX(COALESCE(deleted_through,0),excluded.deleted_through)""", (name, name))
            db.execute("DELETE FROM workflow_active WHERE workflow_id=?", (name,))
            db.execute("DELETE FROM workflow_active_history WHERE workflow_id=?", (name,))
            db.execute("DELETE FROM workflow_versions WHERE workflow_id=?", (name,))
            db.execute("DELETE FROM policy_approvals WHERE kind='workflow_activation' AND target_id=?", (name,))
            workflow_defaults.delete(db, name)
            db.execute("DELETE FROM workflows WHERE id=?", (name,))
            self.store.emit(db, "workflow", name, "deleted")

    def replace_draft(self, name, version, expected_sha):
        if not re.fullmatch(r"[a-f0-9]{64}", expected_sha) or not 1 <= version < 2**63:
            raise Invalid("replacement requires a version and its current definition SHA-256")
        root = self.config.templates
        identity = git_identity(root, exec_path=self.config.adapter_path)
        with self.store.connection(write=True) as db:
            workflow_row = self.workflow(db, name)
            if (workflow_row["class"] != "user" or workflow_row["archived"] or db.execute(
                "SELECT 1 FROM workflow_installations WHERE workflow_id=?", (name,)
            ).fetchone()):
                raise RegistryError(409, "workflow_draft_not_replaceable")
            previous = self.version(db, name, version)
            if (previous["state"] != "draft" or previous["published_at"] is not None
                    or self.active(db, name) == version):
                raise RegistryError(409, "workflow_draft_not_replaceable")
            if previous["definition_sha"] != expected_sha:
                raise RegistryError(409, "workflow_draft_changed")
            if db.execute("SELECT 1 FROM runs WHERE template_id=? AND workflow_version=? LIMIT 1",
                          (name, version)).fetchone():
                raise RegistryError(409, "workflow_draft_not_replaceable")
            path = (root / previous["source_path"]).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise RegistryError(404, "workflow_draft_source_not_found")
            source = {}
            workflow = load_workflow(path, self.config, sources=source, render_style=False,
                                     capabilities=lambda *key: gateway.capability(db, *key))
            if workflow.id != name or workflow.spec["version"] != version:
                raise Invalid("replacement source must have the same workflow ID and version")
            apply_style_assets(deepcopy(workflow.spec), self.config)
            now = time()
            db.execute("""UPDATE workflow_versions SET definition_sha=?,spec_json=?,source_json=?,source_commit=?,
                          source_dirty=?,loader_version=? WHERE workflow_id=? AND version=?""",
                       (workflow.sha, encode(workflow.spec), encode(source), identity["commit"],
                        identity["dirty"], LOADER_VERSION, name, version))
            db.execute("UPDATE workflows SET updated_at=? WHERE id=?", (now, name))
            db.execute("""UPDATE workflows SET source_status='ok',source_detail=NULL
                          WHERE id=? AND source_detail=?""",
                       (name, f"version_content_conflict: {path.name} v{version}"))
            if workflow.sha != expected_sha:
                db.execute("""UPDATE policy_approvals SET state='stale',decided_at=? WHERE kind='workflow_activation'
                              AND target_id=? AND state='pending' AND json_extract(params_json,'$.version')=?""",
                           (now, name, version))
                self.store.emit(db, "workflow", name, "draft_replaced", version=version,
                                previous_sha=expected_sha, definition_sha=workflow.sha)
            return {"id": name, "version": version, "version_state": "draft", "definition_sha": workflow.sha,
                    "active_version": self.active(db, name)}

    def log_source_issue(self, name, status, detail):
        LOG.warning("workflow import %s: %s", name, detail)
        with (self.store.root / "orchd.jsonl").open("a", encoding="utf-8") as log:
            log.write(encode({"ts": time(), "event": "workflow_source", "workflow_id": name,
                              "status": status, "detail": detail}) + "\n")

    @staticmethod
    def active(db, name):
        row = db.execute("SELECT version FROM workflow_active WHERE workflow_id=?", (name,)).fetchone()
        return row["version"] if row else None

    @staticmethod
    def rerun_error(db, name, version):
        if version is None:
            return None
        removed = db.execute("""SELECT 1 FROM workflow_installations
                                WHERE workflow_id=? AND deleted_through>=?""", (name, version)).fetchone()
        if removed:
            return RegistryError(404, "template_not_found")
        inactive = db.execute("""SELECT 1 FROM workflows w LEFT JOIN workflow_active a ON a.workflow_id=w.id
                                  WHERE w.id=? AND w.class='user' AND a.version IS NULL""", (name,)).fetchone()
        if inactive:
            return RegistryError(409, "version_not_runnable")
        return None

    def workflow(self, db, name):
        if not self.config.profile.workflow_enabled(name):
            raise RegistryError(404, "workflow_not_found")
        row = db.execute("SELECT * FROM workflows WHERE id=?", (name,)).fetchone()
        if row is None:
            raise RegistryError(404, "workflow_not_found")
        return row

    def version(self, db, name, version):
        row = db.execute("SELECT * FROM workflow_versions WHERE workflow_id=? AND version=?", (name, version)).fetchone()
        if row is None or not self.available(parse_json(row["spec_json"])):
            raise RegistryError(404, "version_not_found")
        return row

    def resolve(self, name, version=None, *, render_style=True, db=None):
        if not isinstance(name, str) or not WORKFLOW_ID.fullmatch(name):
            raise RegistryError(404, "template_not_found")
        if db is None:
            with self.store.connection() as connection:
                connection.execute("BEGIN")
                return self.resolve(name, version, render_style=render_style, db=connection)
        try:
            workflow_row = self.workflow(db, name)
        except RegistryError:
            raise RegistryError(404, "template_not_found") from None
        if workflow_row["archived"]:
            raise RegistryError(409, "version_not_runnable")
        active = self.active(db, name)
        if active is None and workflow_row["class"] == "user":
            raise RegistryError(409, "version_not_runnable")
        selected = active if version is None else version
        row = self.version(db, name, selected)
        if row["state"] != "published":
            raise RegistryError(409, "version_not_runnable")
        spec = parse_json(row["spec_json"])
        return Workflow(apply_style_assets(spec, self.config) if render_style else spec), row

    @staticmethod
    def set_active(db, name, old, new, approval_id, actor, now):
        db.execute("""INSERT INTO workflow_active VALUES (?,?,?,?)
                      ON CONFLICT(workflow_id) DO UPDATE SET version=excluded.version,
                      changed_at=excluded.changed_at, approval_id=excluded.approval_id""",
                   (name, new, now, approval_id))
        db.execute("""UPDATE workflow_versions SET state='published',published_at=COALESCE(published_at,?)
                      WHERE workflow_id=? AND version=?""", (now, name, new))
        db.execute("INSERT INTO workflow_active_history VALUES (?,?,?,?,?,?)",
                   (name, old, new, approval_id, actor, now))
        db.execute("UPDATE workflows SET updated_at=? WHERE id=?", (now, name))

    def view(self, db, workflow_row, version_row, *, detailed=False):
        name = workflow_row["id"]
        active = self.active(db, name)
        versions = db.execute(
            """SELECT v.version,v.state,v.definition_sha,v.source_commit,v.source_dirty,v.created_at,v.published_at,
                      (SELECT COUNT(*) FROM runs r WHERE r.template_id=v.workflow_id AND r.workflow_version=v.version) run_count
               FROM workflow_versions v WHERE workflow_id=? ORDER BY v.version DESC""", (name,)).fetchall()
        if version_row is None:
            result = {"id": name, "title": name, "description": ""}
        else:
            workflow = Workflow(parse_json(version_row["spec_json"]))
            result = contract_view(workflow)
            for input_name, default in workflow_configurations.input_defaults(workflow, self.config).items():
                result["inputs"][input_name]["default"] = default
            result["inputs"] = workflow_defaults.view(db, workflow, result["inputs"])
            result.update(version=version_row["version"], definition_sha=version_row["definition_sha"],
                          version_state=version_row["state"])
        result.update(active_version=active, archived=bool(workflow_row["archived"]),
                      internal=bool(workflow_row["internal"]),
                      source_status=workflow_row["source_status"],
                      **{"class": workflow_row["class"]},
                      last_used_at=db.execute("SELECT MAX(created_at) FROM runs WHERE template_id=?", (name,)).fetchone()[0],
                      versions=[dict(row) for row in versions] if detailed else len(versions))
        if detailed:
            result.update(source_detail=workflow_row["source_detail"], active_history=[dict(row) for row in db.execute(
                "SELECT * FROM workflow_active_history WHERE workflow_id=? ORDER BY ts DESC, rowid DESC", (name,))])
        return result

    def display_version(self, db, name, active):
        if active is not None:
            return self.version(db, name, active)
        return next((row for row in db.execute(
            "SELECT * FROM workflow_versions WHERE workflow_id=? ORDER BY version DESC", (name,)
        ) if self.available(parse_json(row["spec_json"]))), None)

    def list(self, archived=False, *, workflow_class="user", manage=False):
        with self.store.connection() as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT w.*,a.version FROM workflows w LEFT JOIN workflow_active a ON a.workflow_id=w.id
                                 WHERE w.archived=? AND w.class=? AND (w.internal=0 OR ?) ORDER BY w.id""",
                              (int(archived), workflow_class, manage)).fetchall()
            visible = []
            for row in rows:
                if not self.config.profile.workflow_enabled(row["id"]):
                    continue
                try:
                    version = self.display_version(db, row["id"], row["version"])
                except RegistryError:
                    continue
                visible.append(self.view(db, row, version))
            return visible

    def show(self, name, version=None, *, source=False):
        with self.store.connection() as db:
            db.execute("BEGIN")
            row = self.workflow(db, name)
            record = (self.display_version(db, name, self.active(db, name)) if version is None
                      else self.version(db, name, version))
            if source:
                return {"files": parse_json(record["source_json"]), "main": record["source_path"]}
            return self.view(db, row, record, detailed=version is None)

    def archive(self, name, archived, version=None):
        with self.store.connection(write=True) as db:
            self.workflow(db, name)
            if version is None:
                db.execute("UPDATE workflows SET archived=?,updated_at=? WHERE id=?", (int(archived), time(), name))
                return
            row = self.version(db, name, version)
            if archived and version == self.active(db, name):
                raise RegistryError(409, "active_version")
            if archived and row["state"] != "archived":
                db.execute("""UPDATE workflow_versions SET unarchive_state=state,state='archived'
                              WHERE workflow_id=? AND version=?""", (name, version))
            if not archived and row["state"] == "archived":
                db.execute("""UPDATE workflow_versions SET state=unarchive_state,unarchive_state=NULL
                              WHERE workflow_id=? AND version=?""", (name, version))

    def diff(self, name, old, new, *, db=None):
        if db is None:
            with self.store.connection() as connection:
                connection.execute("BEGIN")
                return self.diff(name, old, new, db=connection)
        def load(version):
            if version is None:
                return {}, {}, None
            row = self.version(db, name, version)
            return parse_json(row["spec_json"]), parse_json(row["source_json"]), row["source_path"]

        before, old_files, old_main = load(old)
        after, new_files, new_main = load(new)
        a_nodes, b_nodes = ({node["id"]: node for node in spec.get("nodes", [])} for spec in (before, after))
        common = a_nodes.keys() & b_nodes.keys()
        def changed(a, b):
            return sorted(key for key in a.keys() | b.keys() if a.get(key) != b.get(key))
        summary = {
            "nodes_added": sorted(b_nodes.keys() - a_nodes.keys()),
            "nodes_removed": sorted(a_nodes.keys() - b_nodes.keys()),
            "nodes_changed": sorted(key for key in common if a_nodes[key] != b_nodes[key]),
            "prompts_changed": sorted(key for key in a_nodes.keys() | b_nodes.keys()
                                      if a_nodes.get(key, {}).get("prompt") != b_nodes.get(key, {}).get("prompt")),
            "inputs_changed": changed(before.get("inputs", {}), after.get("inputs", {})),
            "outputs_changed": changed(
                {output["from"]: output for output in contract_view(Workflow(before))["outputs"]} if before else {},
                {output["from"]: output for output in contract_view(Workflow(after))["outputs"]}),
            "presentation_changed": before.get("presentation", {}) != after.get("presentation", {}),
        }
        widening = [{"kind": kind, "detail": item}
                    for kind in ("capability", "egress")
                    for key in ("capabilities_effective" if kind == "capability" else "egress_effective",)
                    for item in sorted(set(after.get(key, [])) - set(before.get(key, [])))]
        for key, value in after.get("guards", {}).items():
            if key == "max_local_tokens" and key not in before.get("guards", {}) and before:
                continue
            previous = before.get("guards", {}).get(key, 0)
            if value > previous:
                widening.append({"kind": "guard", "detail": f"{key}: {previous} → {value}"})
        if "max_local_tokens" in before.get("guards", {}) and "max_local_tokens" not in after.get("guards", {}):
            widening.append({"kind": "guard", "detail": "max_local_tokens removed"})
        def approvals(spec, nodes):
            return ({gate["node"] for gate in spec.get("policy", {}).get("approval", [])}
                    | {node["id"] for node in nodes.values() if node["kind"] in HUMAN_KINDS})
        widening.extend({"kind": "approval_removed", "detail": item}
                        for item in sorted(approvals(before, a_nodes) - approvals(after, b_nodes)))
        def file_diff(left, right):
            old_lines = old_files.get(left, "").splitlines(keepends=True)
            new_lines = new_files.get(right, "").splitlines(keepends=True)
            lines = unified_diff(old_lines, new_lines, fromfile=f"a/{left}" if left else "/dev/null",
                                 tofile=f"b/{right}" if right else "/dev/null", lineterm="\n")
            return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                           for line in lines)

        paths = (old_files.keys() | new_files.keys()) - {old_main, new_main}
        unified = file_diff(old_main, new_main) + "".join(
            file_diff(path if path in old_files else None, path if path in new_files else None)
            for path in sorted(paths))
        return {"summary": summary, "widening": widening, "unified": unified}

    @staticmethod
    def target_hash(name, row, active):
        return digest([name, row["definition_sha"], active])

    def request_activation(self, name, version, actor, *, db=None):
        if db is None:
            with self.store.connection(write=True) as connection:
                return self.request_activation(name, version, actor, db=connection)
        self.workflow(db, name)
        target = self.version(db, name, version)
        active = self.active(db, name)
        if target["state"] == "archived":
            raise RegistryError(409, "version_not_activatable")
        if active == version:
            raise RegistryError(409, "already_active")
        now = time()
        expires = now + self.config.approval_ttl_hours * 3600
        identity = f"pa_{uuid4().hex}"
        target_hash = self.target_hash(name, target, active)
        db.execute("""UPDATE policy_approvals SET state=CASE WHEN expires_at<=? THEN 'expired' ELSE 'stale' END,
                      decided_at=? WHERE kind='workflow_activation' AND target_id=? AND state='pending'""",
                   (now, now, name))
        difference = self.diff(name, active, version, db=db)
        entry = {"version": version, "from_version": active, "diff": difference}
        db.execute("""INSERT INTO policy_approvals(id,kind,target_type,target_id,target_hash,params_json,
                      state,requested_by,created_at,expires_at) VALUES (?,'workflow_activation','workflow',?,?,?,
                      'pending',?,?,?)""", (identity, name, target_hash, encode(entry), actor, now, expires))
        self.store.emit(db, "workflow", name, "approval_requested", kind="policy", approval_id=identity)
        return {"approval_id": identity, "target_hash": target_hash, "expires_at": expires,
                "diff": difference, "widening": difference["widening"]}

    def decide(self, identity, decision, target_hash, actor, *, db=None):
        if db is None:
            with self.store.connection(write=True) as connection:
                error = self.decide(identity, decision, target_hash, actor, db=connection)
            if error:
                raise error
            return
        row = self.approval_row(db, identity)
        now = time()
        if row["state"] == "expired" or row["state"] == "pending" and row["expires_at"] <= now:
            if row["state"] == "pending":
                db.execute("UPDATE policy_approvals SET state='expired',decided_at=? WHERE id=?", (now, identity))
            return RegistryError(410, "approval_expired")
        if row["state"] != "pending" or target_hash != row["target_hash"]:
            return RegistryError(409, "approval_stale")
        name = row["target_id"]
        version = parse_json(row["params_json"])["version"]
        target = self.version(db, name, version)
        active = self.active(db, name)
        if target["state"] == "archived" or self.target_hash(name, target, active) != target_hash:
            db.execute("UPDATE policy_approvals SET state='stale',decided_at=? WHERE id=?", (now, identity))
            return RegistryError(409, "approval_stale")
        state = "approved" if decision == "approve" else "rejected"
        if decision == "approve":
            self.set_active(db, name, active, version, identity, actor, now)
            if self.workflow(db, name)["class"] == "platform":
                self.store.emit(db, "workflow", name, "decision", code="platform_template_activated",
                                params={"id": name, "version": version, "source": "approval"})
        db.execute("""UPDATE policy_approvals SET state=?,decided_by=?,decided_at=?,result_json=? WHERE id=?""",
                   (state, actor, now, encode({"active_version": version if state == "approved" else active}), identity))
        self.store.emit(db, "workflow", name, "policy_approval", approval_id=identity, state=state)
        return None

    def activate(self, name, version, actor, *, db):
        request = self.request_activation(name, version, actor, db=db)
        error = self.decide(request["approval_id"], "approve", request["target_hash"], actor, db=db)
        if error:
            raise error
        return request | {"active_version": version}

    def activate_cli(self, name, version):
        with self.store.connection(write=True) as db:
            return self.activate(name, version, "cli", db=db)

    @staticmethod
    def approval_row(db, identity):
        row = db.execute("SELECT * FROM policy_approvals WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise RegistryError(404, "approval_not_found")
        return row

    @staticmethod
    def approval_view(row):
        result = dict(row)
        result["approval_id"] = result["id"]
        params = parse_json(result.pop("params_json"))
        if row["kind"] != "workflow_activation":
            return result | {"turn_id": row["target_id"], "title": "外部へ送る内容の確認",
                             "decide_via": f"/api/approvals/{row['id']}/decision", **params}
        result["workflow_id"] = result["target_id"]
        result.update(params)
        result["widening"] = params.get("diff", {}).get("widening", [])
        result["result"] = parse_json(result.pop("result_json")) if result["result_json"] else None
        result.pop("result_json", None)
        result["title"] = f"{row['target_id']} v{params['version']}"
        result["decide_via"] = f"/api/approvals/{row['id']}/decision"
        return result

    def approvals(self, state, limit, identity=None):
        with self.store.connection(write=True) as db:
            now = time()
            db.execute("""UPDATE policy_approvals SET state='expired',decided_at=?
                          WHERE kind='workflow_activation' AND state='pending' AND expires_at<=?""", (now, now))
            if identity:
                return self.approval_view(self.approval_row(db, identity))
            policy = [
                {key: item[key] for key in ("approval_id", "kind", "title", "state", "created_at", "expires_at",
                                            "decide_via", "workflow_id", "chat_id", "turn_id") if key in item}
                for item in (self.approval_view(row) for row in db.execute("""SELECT * FROM policy_approvals WHERE (?='all' OR state='pending')
                                         ORDER BY created_at DESC LIMIT ?""", (state, limit)))]
            node_rows = db.execute(
                """SELECT n.run_id,n.node_id,n.state,r.chat_id,COALESCE(MAX(e.ts),r.created_at) ts
                   FROM nodes n JOIN runs r ON r.id=n.run_id LEFT JOIN events e ON e.run_id=n.run_id
                     AND e.type='approval_requested' AND json_extract(e.payload_json,'$.node_id')=n.node_id
                   WHERE n.state IN ('waiting_approval','waiting_for_human','escalation_wait') GROUP BY n.run_id,n.node_id
                   ORDER BY ts DESC LIMIT ?""", (limit,)).fetchall()
            nodes = [{"approval_id": None, "kind": "node_gate" if row["state"] != "escalation_wait" else "escalation",
                      "run_id": row["run_id"], "chat_id": row["chat_id"], "node_id": row["node_id"],
                      "title": row["node_id"], "state": "pending",
                      "created_at": row["ts"],
                      "decide_via": f"/api/runs/{row['run_id']}/nodes/{row['node_id']}/decision"} for row in node_rows]
            if state == "all":
                nodes.extend({"approval_id": None, "kind": "node_gate" if row["route"] < 0 else "escalation",
                              "run_id": row["run_id"], "node_id": row["node_id"], "title": row["node_id"],
                              "state": "approved" if row["decision"] == "approve" else "rejected",
                              "created_at": row["ts"],
                              "decide_via": f"/api/runs/{row['run_id']}/nodes/{row['node_id']}/decision"}
                             for row in db.execute("SELECT * FROM approvals ORDER BY ts DESC LIMIT ?", (limit,)))
            return sorted(policy + nodes, key=lambda entry: entry["created_at"], reverse=True)[:limit]
