# SPDX-License-Identifier: Apache-2.0
"""Authenticated loopback HTTP and SSE for Orch."""

import argparse
from dataclasses import dataclass
from datetime import datetime
import fcntl
from http.client import HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
from pathlib import Path
import re
from secrets import compare_digest, token_urlsafe
import signal
from threading import Event, Lock, Thread
from time import monotonic, time
from urllib.parse import parse_qs, unquote, urlsplit

from . import brain_usage, gateway, runner_http
from . import artifacts, assets, egress, modes, observability, platform, reasoning, references, workflow_defaults
from .brain_profiles import CLI_PRESETS, LOCAL, ProfileError, parse_profile, profile_id
from .chat import AdapterError, ChatConflict, ChatMissing, ChatService, TurnJob
from .config import DEFAULT_CONFIG, load_config
from .engine_power import EnginePower, PowerError, read_object
from .quota import quota_view
from .registry import Registry, RegistryError
from .job_contract import MAX_TRANSFER, is_production
from .production import StorageUnavailable
from .runner import Scheduler, approval_refs, approve, ref_values
from .schema import Invalid, encode, mapping, parse_json
from .store import IdempotencyConflict, RUN_DONE, RunDeleteConflict, RunMissing, Store
from .subscriptions import CodexSubscription
from .template import SecretInfeasible, Workflow, choice, digest
from .workflow_brain import LocalEngineOff, resolve as resolve_workflow_brain
from .workflow_contract import BINARY_MEDIA, contract_view, keys, rework_options

COOKIE_NAME = "orch_session"
SESSION_SECONDS = 43200
MAX_BODY = 1024 * 1024
UPLOAD_TYPES = {assets.CHARACTER: assets.PNG_MEDIA}
ARTIFACT_MIME = {"json": "application/json", "markdown": "text/markdown; charset=utf-8",
                 "text": "text/plain; charset=utf-8", **BINARY_MEDIA}
UI_ROOT = Path(__file__).resolve().parents[1] / "ui"
UI_FIXED = {"/": "index.html", "/app.js": "app.js", "/styles.css": "styles.css",
            "/manifest.webmanifest": "manifest.webmanifest", "/sw.js": "sw.js", "/icon.png": "icon.png",
            "/icon-192.png": "icon-192.png", "/icon-maskable.png": "icon-maskable.png",
            "/apple-touch-icon.png": "apple-touch-icon.png",
            "/panels/manifest.json": "panels/manifest.json"}
UI_MODULE = re.compile(r"/(?:lib|pages|panels|renderers)/[a-z-]+\.js")
UI_MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
           ".css": "text/css; charset=utf-8", ".webmanifest": "application/manifest+json",
           ".json": "application/json", ".png": "image/png"}
UI_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
          "connect-src 'self'; manifest-src 'self'; worker-src 'self'; frame-ancestors 'none'; "
          "base-uri 'none'; form-action 'self'")
LOG_TAIL_BYTES = 4096
COMPONENT_ROUTES = {
    ("api", "chat"): "chat",
    ("api", "chats"): "chat",
    ("api", "templates"): "workflows",
    ("api", "workflows"): "workflows",
    ("api", "workflow-defaults"): "workflows",
    ("api", "runs"): "workflows",
    ("api", "nodes"): "gateway",
    ("api", "providers"): "brain_selector",
    ("api", "egress"): "egress_policy",
}
TRANSFER_ACTIONS = {("POST", "export"), ("POST", "import"), ("GET", "download"), ("HEAD", "download")}


class ApiError(Exception):
    def __init__(self, status, code, **details):
        self.status = status
        self.body = {"error": code, **details}


class Sessions:
    def __init__(self, token):
        self.token = token.encode("utf-8")
        self.values = {}
        self.lock = Lock()

    def login(self, token, previous):
        if not isinstance(token, str) or not compare_digest(self.token, token.encode("utf-8")):
            raise ApiError(401, "invalid_token")
        session = token_urlsafe(32)
        now = monotonic()
        with self.lock:
            self.values = {key: expiry for key, expiry in self.values.items() if expiry > now}
            self.values.pop(previous, None)
            self.values[session] = now + SESSION_SECONDS
        return session

    def valid(self, session):
        with self.lock:
            return self.values.get(session, 0) > monotonic()

    def logout(self, session, *, all_sessions):
        with self.lock:
            if self.values.get(session, 0) <= monotonic():
                return None
            if all_sessions:
                count = len(self.values)
                self.values.clear()
                return count
            del self.values[session]
            return 1


@dataclass
class Reply:
    status: int
    body: object = None
    content_type: str = "application/json; charset=utf-8"
    headers: tuple = ()


@dataclass
class Feed:
    scope: str
    identity: str
    chat_id: str | None = None


def mode_value(value):
    return choice(value, {"normal", "secret"}, "mode")


def parse_search(value):
    if type(value) is bool:
        value = "once" if value else "off"
    return choice(value, {"off", "once", "auto"}, "search")


def message_text(value, *, refs=()):
    optional = any(ref["type"] == "tool" and ref["id"] in {"search", "review"} for ref in refs)
    if optional and value is None:
        return ""
    if not isinstance(value, str) or not value.strip() and not optional:
        raise Invalid("content must be a nonempty string")
    return value


def integer(value, *, default, lower, upper):
    if value is None:
        return default
    if re.fullmatch(r"[0-9]{1,19}", value) and lower <= int(value) <= upper:
        return int(value)
    raise ApiError(400, "invalid_integer_parameter")


def static_ui(path):
    relative = UI_FIXED.get(path)
    if relative is None and UI_MODULE.fullmatch(path):
        relative = path[1:]
    if relative is None:
        return None
    asset = UI_ROOT / relative
    if not asset.is_file():
        raise ApiError(404, "not_found")
    return Reply(200, asset.read_bytes(), UI_MIME[asset.suffix],
                 (("Content-Security-Policy", UI_CSP),))


def display_model(config):
    state = read_object(config.model_state_file)
    repo = state.get("repo")
    quant = state.get("quant")
    if isinstance(repo, str) and repo.strip() and isinstance(quant, str) and quant.strip():
        return f"{repo.strip()} · {quant.strip()}"
    return config.strata_model


class Application:
    def __init__(self, config, store):
        self.config = config
        self.store = store
        self.sessions = Sessions(config.auth_token)
        self.chat = ChatService(config, store)
        self.registry = Registry(config, store)
        self.engine_power = EnginePower(config, store)
        self.codex_subscription = CodexSubscription()
        self.agy_usage = brain_usage.AgyUsage(config)
        if self.chat.router is not None:
            self.chat.router.subscription = self.codex_subscription
        self.runner_route = runner_http.route if config.profile.enabled("gateway") else None
        self.component_routes = {
            prefix for prefix, component in COMPONENT_ROUTES.items() if config.profile.enabled(component)
        }
        self.transfer_actions = TRANSFER_ACTIONS if config.profile.enabled("production_storage") else set()
        self.usage_readers = config.profile.choices("usage_readers")
        self.stopping = Event()
        self.scheduler = Scheduler(config, store)

    def templates(self):
        fields = ("id", "title", "version", "inputs", "secret", "blocking", "notes", "active_version",
                  "description", "primary_input", "approval_toggles", "nodes", "outputs", "presentation")
        return [{key: row[key] for key in fields} | {"template": row["id"]}
                for row in self.registry.list() if row["active_version"] is not None]

    @staticmethod
    def version_value(value):
        if type(value) is not int or not 1 <= value < 2**63:
            raise Invalid("version must be a positive integer")
        return value

    @staticmethod
    def run_response(row):
        return {"run_id": row["id"], "workflow_version": row["workflow_version"],
                "definition_sha": row["definition_sha"]}

    def make_run(self, request, *, validate_only):
        body = request.body()
        template = body.get("template")
        mode = mode_value(body.get("mode", "normal"))
        inputs = mapping(body.get("inputs", {}), "inputs")
        version = self.version_value(body["version"]) if "version" in body else None
        origin = None
        if "origin" in body:
            raw = keys(body["origin"], "chat_id after_message_id", "origin")
            chat_id, anchor = raw.get("chat_id"), raw.get("after_message_id")
            if not isinstance(chat_id, str) or anchor is not None and not isinstance(anchor, str):
                raise Invalid("origin requires a chat ID and optional message ID")
            origin = {"chat_id": chat_id, "after_message_id": anchor}
        if validate_only:
            return self.validate_run(template, version, inputs, mode, origin)

        key = request.key()
        identity = {"template": template, "mode": mode, "inputs": inputs}
        if origin is not None:
            identity["origin"] = origin
        if version is not None:
            identity["version"] = version
        request_sha = digest(identity)
        with self.store.connection(write=True) as db:
            previous = self.store.replay_run(key, request_sha, db=db)
            if previous:
                return Reply(200, self.run_response(self.store.run(db, previous)))
            if origin:
                self.store.validate_origin(db, mode, origin["chat_id"], origin["after_message_id"], config=self.config)
            workflow, version_row = self.registry.resolve(template, version, db=db)
            if "delegation" in workflow.spec:
                raise ApiError(409, "platform_workflow_requires_delegation")
            inputs, notes = workflow_defaults.bind_inputs(db, workflow, inputs, config=self.config)
            run_id = self.store.create(workflow, inputs, mode, None, key=key, request_sha=request_sha,
                                       config=self.config, version_row=version_row, origin=origin,
                                       db=db)
            result = self.run_response(self.store.run(db, run_id))
            return Reply(201, result | ({"notes": notes} if notes else {}))

    def validate_run(self, template, version, inputs, mode, origin):
        with self.store.connection() as db:
            db.execute("BEGIN")
            chat = self.store.validate_origin(db, mode, origin["chat_id"], origin["after_message_id"],
                                              config=self.config) if origin else None
            workflow, _ = self.registry.resolve(template, version, db=db)
            if "delegation" in workflow.spec:
                raise ApiError(409, "platform_workflow_requires_delegation")
            inputs, notes = workflow_defaults.bind_inputs(db, workflow, inputs, config=self.config)
            try:
                values = workflow.bind(inputs, mode, config=self.config, preflight=True)
            except SecretInfeasible as error:
                return Reply(200, {"ok": False, "blocking": error.blocking, "notes": error.notes + notes})
            assignments = resolve_workflow_brain(self.config, workflow, values, chat, mode)
            self.store.validate_artifact_inputs(db, workflow, values, mode, assignments)
            gateway.validate_run(db, workflow, values, mode)
        return Reply(200, {"ok": True, "blocking": [],
                           "notes": (workflow.secret_notes(values) if mode == "secret" else []) + notes})

    def workflows(self, request, path, query):
        method = request.command
        if not path and method == "GET":
            archived = choice(query.get("archived", ["0"])[-1], {"0", "1"}, "archived") == "1"
            workflow_class = choice(query.get("class", ["user"])[-1], {"user", "platform"}, "workflow class")
            manage = choice(query.get("manage", ["0"])[-1], {"0", "1"}, "manage") == "1"
            return Reply(200, self.registry.list(archived, workflow_class=workflow_class, manage=manage))
        if not path and method == "POST":
            format_name = choice(query.get("format", [None])[-1], {"json", "yaml", "yml"}, "workflow format")
            data = request.read_body(MAX_BODY, "application/octet-stream")
            return Reply(201, self.registry.install(format_name, data, "owner"))
        if not path:
            raise ApiError(404, "not_found")
        name, *rest = path
        if not rest and method == "GET":
            return Reply(200, self.registry.show(name))
        if not rest and method == "DELETE":
            self.registry.delete(name)
            return Reply(204)
        if rest == ["deactivate"] and method == "POST":
            self.registry.deactivate(name)
            return Reply(204)
        if rest == ["readiness"] and method == "GET":
            from . import workflow_configurations as configurations
            mode = mode_value(query.get("mode", ["normal"])[-1])
            with self.store.connection() as db:
                workflow, _ = self.registry.resolve(name, render_style=False, db=db)
                if not workflow.configuration:
                    raise ApiError(404, "workflow_has_no_configurations")
                values, _ = workflow_defaults.bind_inputs(db, workflow, {}, config=self.config)
            if self.config.profile.data["edition"] == "public" and name == "research-article-ja":
                from . import doctor

                status, _ = doctor.diagnose_workflow(
                    self.config, workflow, values, mode=mode, local=doctor.local_check(self.config),
                    cli=doctor.cli_checks(self.config) if mode == "normal" else {},
                    l1=doctor.check_wasm(),
                )
                return Reply(200, status)
            defaults = {key: entry.get("default") for key, entry in workflow.inputs.items()}
            defaults.update(configurations.input_defaults(workflow, self.config))
            statuses = configurations.readiness(workflow, defaults | values, self.config, mode)
            return Reply(200, {"ok": any(item["ok"] for item in statuses.values()), "configurations": statuses})
        if rest == ["events"] and method == "GET":
            with self.store.connection() as db:
                self.registry.workflow(db, name)
            return Feed("workflow", name)
        if rest == ["diff"] and method == "GET":
            old, new = [integer(query.get(key, [None])[-1], default=None, lower=1, upper=2**63 - 1)
                        for key in ("from", "to")]
            if old is None or new is None:
                raise ApiError(400, "invalid_integer_parameter")
            return Reply(200, self.registry.diff(name, old, new))
        if rest == ["activation-requests"] and method == "POST":
            version = self.version_value(request.body().get("version"))
            return Reply(201, self.registry.request_activation(name, version, "owner"))
        version = None
        if len(rest) >= 2 and rest[0] == "versions":
            version = integer(rest[1], default=None, lower=1, upper=2**63 - 1)
            rest = rest[2:]
            if method == "GET" and rest in ([], ["source"]):
                return Reply(200, self.registry.show(name, version, source=bool(rest)))
        if rest == ["archive"] and method == "POST":
            archived = request.body().get("archived")
            if type(archived) is not bool:
                raise Invalid("archived must be boolean")
            self.registry.archive(name, archived, version)
            return Reply(204)
        raise ApiError(404, "not_found")

    def approvals(self, request, path, query):
        method = request.command
        if method == "GET" and len(path) <= 1:
            state = choice(query.get("state", ["pending"])[-1], {"pending", "all"}, "state")
            self.chat.delegation.maintain()
            if path:
                with self.store.connection() as db:
                    row = self.registry.approval_row(db, path[0])
                    if row["target_type"] == "chat_turn":
                        return Reply(200, self.chat.delegation.approval_view(db, row))
            return Reply(200, self.registry.approvals(state, self.limit(query), path[0] if path else None))
        if method == "POST" and len(path) == 2 and path[1] == "decision":
            body = request.body()
            with self.store.connection() as db:
                approval = self.registry.approval_row(db, path[0])
            if approval["target_type"] == "chat_turn":
                decision = choice(body.get("decision"), {"approve", "reject", "edit"}, "decision")
                if decision == "reject" and body.get("reason") == "edit":
                    decision = "edit"
                self.chat.delegation.decide(path[0], decision, body.get("target_hash"))
                self.scheduler.wakeup.set()
            else:
                decision = choice(body.get("decision"), {"approve", "reject"}, "decision")
                self.registry.decide(path[0], decision, body.get("target_hash"), "owner")
            return Reply(204)
        raise ApiError(404, "not_found")

    def run(self, request, run_id, rest, query=None):
        method = request.command
        if not rest and method == "DELETE":
            self.store.delete_run(run_id, config=self.config)
            return Reply(204)
        with self.store.connection() as db:
            if db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is None:
                raise ApiError(404, "run_not_found")
        if not rest and method == "GET":
            run = self.store.inspect(run_id, artifact_ids=True)
            with self.store.connection() as db:
                spec = self.store.run(db, run_id)["template_json"]
                workflow = Workflow(parse_json(spec))
                run["rerun_available"] = self.registry.rerun_error(db, run["template_id"], run["workflow_version"]) is None
                storage = gateway.storage_available(self.config)
                for name, node in run["nodes"].items():
                    definition = workflow.nodes[name]
                    if (not storage and node["kind"] == "job" and node["state"] == "running"
                            and node["error_msg"] and node["error_msg"].startswith("queued:")
                            and is_production(definition["job"]["definition"]["resources"])):
                        node["error_msg"] = "制作ストレージを利用できないため待機中"
                    pending = gateway.unknown_job(db, run_id, name) if node["kind"] == "job" else None
                    if pending is not None:
                        node["reconciliation"] = {"job_id": pending["id"], "cancelled": bool(pending["cancel_requested"])}
                    elif node["state"] in {"waiting_approval", "waiting_for_human"} and node["kind"] != "job":
                        refs = approval_refs(workflow.nodes[name])
                        node["approval_inputs"] = ref_values(self.store, db, run_id, run["inputs"], refs)
            contract = contract_view(workflow)
            run["presentation"] = contract["presentation"]
            available = {f"${name}.{output}" for name, node in run["nodes"].items() for output in node["outputs"]}
            materials = run["inputs"].get("research_mode") == "materials" and workflow.configuration
            run["outputs"] = [item | ({"label": "使用した資料"} if materials and item["role"] == "sources" else {})
                              for item in contract["outputs"] if item["from"] in available
                              or not workflow.nodes[item["from"][1:].split(".")[0]].get("optional")]
            notes = [f"optional_failed:{name}:{node['error_class'] or 'failed'}"
                     for name, node in run["nodes"].items()
                     if workflow.nodes[name].get("optional") and node["state"] == "failed"]
            if notes:
                run["notes"] = notes
            run["rework"] = rework_options(workflow, run, contract) if run["rerun_available"] else None
            run["node_order"] = list(workflow.nodes)
            run["artifact_bases"] = {name: info["base"] for name, info in workflow.artifacts.items()}
            style_fields = ("style_pack", "style_sha", "style_excluded")
            rendered_styles = {}
            for event in run["events"]:
                if event["type"] == "style_rendered":
                    payload = parse_json(event["payload_json"])
                    rendered_styles[payload["node_id"]] = {key: payload[key] for key in style_fields if key in payload}
            for name, node in run["nodes"].items():
                selected = {key: node[key] for key in ("model", "effort") if node[key] is not None}
                node["params"] = workflow.nodes[name]["params"] | selected | rendered_styles.get(name, {})
            return Reply(200, run)
        if rest == ["events"] and method == "GET":
            return Feed("run", run_id)
        if rest == ["trace"] and method == "GET":
            with self.store.connection() as db:
                db.execute("BEGIN")
                trace = observability.run_trace(db, run_id, self.store.root)
                if (query or {}).get("include", [""])[-1] == "egress":
                    self.attach_egress_preview(db, trace, run_id)
                return Reply(200, trace)
        if len(rest) == 3 and rest[0] == "nodes" and rest[2] == "log" and method == "GET":
            with self.store.connection() as db:
                row = self.store.node(db, run_id, rest[1])
            path = self.store.root / "runs" / run_id / row["node_id"] / str(row["attempt"]) / "stderr.log"
            tail = ""
            try:
                with path.open("rb") as log:
                    size = log.seek(0, 2)
                    log.seek(max(0, size - LOG_TAIL_BYTES))
                    tail = log.read(LOG_TAIL_BYTES).decode("utf-8", errors="replace")
            except FileNotFoundError:
                pass
            return Reply(200, {"attempt": row["attempt"], "tail": tail})
        if method != "POST":
            raise ApiError(404, "not_found")
        if rest == ["cancel"]:
            self.store.cancel(run_id)
            self.store.unlink_deleted_artifacts()
        elif rest == ["resume"]:
            self.store.resume(run_id)
        elif rest == ["rework"]:
            body = keys(request.body(), "from_node feedback", "rework")
            from_node = body.get("from_node")
            if not isinstance(from_node, str):
                raise Invalid("from_node must be a node ID")
            key = request.key() if request.headers.get_all("Idempotency-Key") else None
            identity, created = self.store.rework(run_id, from_node, body.get("feedback"), key=key, config=self.config)
            self.scheduler.wakeup.set()
            with self.store.connection() as db:
                return Reply(201 if created else 200, self.run_response(self.store.run(db, identity)))
        elif rest == ["rerun"]:
            body = request.body()
            overrides = mapping(body.get("overrides", {}), "overrides")
            if "mode" in overrides or "mode" in body:
                raise ApiError(422, "mode_immutable")
            from_node = body.get("from_node")
            if not isinstance(from_node, str):
                raise Invalid("from_node must be a node ID")
            identity = self.store.rerun(run_id, from_node, overrides, config=self.config)
            with self.store.connection() as db:
                return Reply(201, self.run_response(self.store.run(db, identity)))
        elif len(rest) == 3 and rest[0] == "nodes" and rest[2] == "reconcile":
            body = request.body()
            with self.store.connection(write=True) as db:
                job = gateway.unknown_job(db, run_id, rest[1])
                if job is None:
                    raise ApiError(409, "job_not_unknown")
                gateway.owner_decide(self.store, db, job, body, self.scheduler.finalize_job)
            self.scheduler.wakeup.set()
        elif len(rest) == 3 and rest[0] == "nodes" and rest[2] == "decision":
            node_id = rest[1]
            with self.store.connection() as db:
                if db.execute("SELECT 1 FROM nodes WHERE run_id=? AND node_id=?", (run_id, node_id)).fetchone() is None:
                    raise ApiError(404, "node_not_found")
            body = request.body()
            decision = choice(body.get("decision"), {"approve", "reject"}, "decision")
            if body.get("imported") and not self.transfer_actions:
                raise ApiError(404, "not_found")
            approve(self.store, run_id, node_id, decision, edited=body.get("edited"), imported=body.get("imported"))
            self.scheduler.wakeup.set()
        else:
            raise ApiError(404, "not_found")
        return Reply(204)

    def upload(self, request, query):
        kind = query.get("type", [None])[-1]
        if kind not in UPLOAD_TYPES:
            raise ApiError(422, "upload_type_not_allowed")
        identity = query.get("chat_id", [None])[-1]
        key = request.key()
        try:
            body = request.read_body(assets.MAX_IMAGE, UPLOAD_TYPES[kind])
        except ApiError as error:
            if error.status == 413:
                raise ApiError(422, "invalid_image") from None
            raise
        if not assets.valid_image(body):
            raise ApiError(422, "invalid_image")
        label = unquote(request.headers.get("X-Upload-Label", ""))
        label = re.sub(r"[\x00-\x1f\x7f]", " ", label).strip()[:160] or "アップロード画像"
        with self.store.connection(write=True) as db:
            if identity is not None:
                self.store.validate_origin(db, "normal", identity, None, config=self.config)
            row = assets.upload(self.store, db, body, key, label, identity)
            if row is None:
                raise IdempotencyConflict("idempotency key already belongs to a different image")
            return Reply(201, artifacts.view(db, row))

    def artifact(self, sha):
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ApiError(404, "artifact_not_found")
        with self.store.connection() as db:
            rows = db.execute("""SELECT DISTINCT o.type,r.template_json FROM node_outputs o JOIN runs r ON r.id=o.run_id
                                 WHERE o.artifact_sha=?""", (sha,)).fetchall()
            bases = {parse_json(row["template_json"])["artifact_types"][row["type"]]["base"] for row in rows}
            if not bases:
                media = {row["media_type"] for row in db.execute(
                    "SELECT DISTINCT media_type FROM artifact_records WHERE content_sha=? AND type NOT IN ('egress_payload','reasoning')", (sha,))}
                if len(media) == 1:
                    return Reply(200, self.store.read_artifact(db, sha), next(iter(media)))
            if not bases:
                raise ApiError(404, "artifact_not_found")
            mime = ARTIFACT_MIME[next(iter(bases))] if len(bases) == 1 else ARTIFACT_MIME["text"]
            return Reply(200, self.store.read_artifact(db, sha), mime)

    def artifact_records(self, request, path, query):
        method = request.command
        if not path and method == "GET":
            filters = {"source_run_id": "run_id", "source_chat_id": "chat_id", "type": "type"}
            params = {column: query.get(key, [None])[-1] for column, key in filters.items()}
            where = " AND ".join(f"(:{column} IS NULL OR {column}=:{column})" for column in filters)
            q = references.normalized(query.get("q", [""])[-1].strip())
            limit = self.limit(query)
            with self.store.connection() as db:
                db.execute("BEGIN")
                rows = (row for row in db.execute(
                    f"SELECT * FROM artifact_records WHERE type NOT IN ('egress_payload','reasoning') AND {where} ORDER BY created_at DESC,id", params)
                        if not q or any(q in references.normalized(row[key]) for key in ("label", "type", "id")))
                return Reply(200, [artifacts.view(db, row) for row in islice(rows, limit)])
        if not path:
            raise ApiError(404, "artifact_not_found")
        identity, *rest = path
        if method == "GET" and not rest and re.fullmatch(r"[a-f0-9]{64}", identity):
            return self.artifact(identity)
        if not references.ART_ID.fullmatch(identity):
            raise ApiError(404, "artifact_not_found")
        if len(rest) == 1 and rest[0] in {"import", "export", "download"} and (method, rest[0]) not in self.transfer_actions:
            raise ApiError(404, "not_found")
        if method == "POST" and rest == ["import"]:
            key = request.key()
            with self.store.connection() as db:
                self.transfer_parent(db, identity, marked=True)
                if not gateway.storage_available(self.config):
                    raise StorageUnavailable("production_storage_unavailable")
            body = request.read_body(MAX_TRANSFER, "application/octet-stream")
            with self.store.connection(write=True) as db:
                parent = self.transfer_parent(db, identity, marked=True)
                new_id, created = artifacts.import_artifact(self.store, db, parent, body, key)
                return Reply(201 if created else 200, artifacts.view(db, artifacts.record(db, new_id)))
        if method == "POST" and rest == ["export"]:
            with self.store.connection(write=True) as db:
                row = self.transfer_parent(db, identity)
                artifacts.export(db, row)
            return Reply(200, {"download": f"/api/artifacts/{identity}/download"})
        if method not in {"GET", "HEAD"} or rest not in ([], ["content"], ["download"]):
            raise ApiError(404, "artifact_not_found")
        with self.store.connection() as db:
            db.execute("BEGIN")
            row = artifacts.record(db, identity)
            if row is None or row["type"] == "egress_payload" or (row["type"] == "reasoning" and not rest):
                raise ApiError(404, "artifact_not_found")
            if rest:
                production = artifacts.imported(db, identity) is not None
                if rest == ["download"]:
                    self.transfer_parent(db, identity, marked=True)
                    extensions = {"application/json": "json", "text/markdown": "md", "text/plain": "txt",
                                  **{mime: base for base, mime in BINARY_MEDIA.items()}}
                    extension = extensions.get(row["media_type"].split(";")[0], "bin")
                    return Reply(200, self.store.read_artifact(db, row["content_sha"], production=production),
                                 "application/octet-stream",
                                 (("Content-Disposition", f'attachment; filename="{identity}.{extension}"'),))
                return Reply(200, self.store.read_artifact(db, row["content_sha"], production=production), row["media_type"])
            return Reply(200, artifacts.view(db, row))

    @staticmethod
    def transfer_parent(db, identity, *, marked=False):
        row = artifacts.record(db, identity)
        if row is None or row["type"] == "egress_payload":
            raise ApiError(404, "artifact_not_found")
        if row["sensitivity"] == "secret":
            raise ApiError(403, "secret_artifact_export_refused")
        if row["type"] == "reasoning":
            raise ApiError(403, "reasoning_export_refused")
        if marked and not artifacts.exported(db, identity):
            raise ApiError(409, "artifact_not_exported")
        return row

    @staticmethod
    def chat_options(body):
        launch = body.get("launch", False)
        if type(launch) is not bool:
            raise Invalid("launch must be boolean")
        return references.parse_refs(body.get("refs", [])), launch

    def launch_message(self, request, chat_id, content, search, refs, *, mode=None, provider_id=None):
        headers = getattr(request, "headers", {})
        key = request.key() if "Idempotency-Key" in headers else None
        chat_id, message = self.chat.launch(chat_id, content, search, refs, mode=mode, key=key, provider_id=provider_id)
        return Reply(201, {"message_id": message}, headers=(("X-Chat-ID", chat_id),))

    def chats(self, request, path, query):
        method = request.command
        if not path:
            if method == "GET":
                return Reply(200, self.chat.list(self.limit(query), query.get("q", [None])[-1]))
            if method == "POST":
                body = request.body()
                title = body.get("title", "")
                if not isinstance(title, str) or len(title) > 200:
                    raise Invalid("title must be a string of at most 200 characters")
                identity = self.chat.create(modes.requested_mode(self.config, body), title, body.get("provider_id"))
                return Reply(201, {"chat_id": identity})
        elif path == ["search"] and method == "GET":
            limit = integer(query.get("limit", [None])[-1] or None, default=30, lower=1, upper=100)
            return Reply(200, self.chat.search(query.get("q", [""])[-1], limit))
        elif len(path) == 1:
            if method == "GET":
                return Reply(200, self.chat.inspect(path[0]))
            if method == "PATCH":
                body = request.body()
                if "mode" in body:
                    raise ApiError(422, "mode_immutable")
                keys(body, "title chat_mode provider_id", "chat patch")
                if not body or "chat_mode" in body and body["chat_mode"] not in modes.MODES:
                    raise Invalid("chat_mode must be auto, manual, or secret")
                return Reply(200, self.chat.patch(path[0], body.get("chat_mode"), body))
            if method == "DELETE":
                self.chat.delete(path[0])
                return Reply(204)
        elif len(path) == 2 and path[1] == "messages" and method == "POST":
            body = request.body()
            if "mode" in body or "chat_mode" in body:
                raise ApiError(422, "mode_immutable")
            if "provider_id" in body:
                raise ApiError(422, "provider_change_requires_chat_patch")
            refs, launch = self.chat_options(body)
            content, search = message_text(body.get("content"), refs=refs), parse_search(body.get("search", "off"))
            if launch:
                return self.launch_message(request, path[0], content, search, refs)
            _, turn_id = self.chat.start(path[0], content, search, request.key(), refs=refs)
            return Reply(202, {"turn_id": turn_id})
        elif len(path) >= 4 and path[1] == "turns":
            chat_id, _, turn_id, target, *rest = path
            if target == "events" and not rest and method == "GET":
                with self.store.connection() as db:
                    self.chat.turn(db, chat_id, turn_id)
                return Feed("chat", turn_id, chat_id)
            if target == "trace" and not rest and method == "GET":
                with self.store.connection() as db:
                    db.execute("BEGIN")
                    turn = self.chat.turn(db, chat_id, turn_id)
                    trace = observability.chat_trace(db, chat_id, turn_id, self.store.root)
                    if turn["delegate_run_id"] and "egress" in query.get("include", []):
                        self.attach_egress_preview(db, trace, turn["delegate_run_id"])
                    if "reasoning" in query.get("include", []):
                        trace["reasoning"] = reasoning.trace(db, chat_id, turn_id)
                    return Reply(200, trace)
            if target == "cancel" and not rest and method == "POST":
                self.chat.cancel(chat_id, turn_id)
                return Reply(204)
            if target == "regenerate" and not rest and method == "POST":
                return Reply(202, {"turn_id": self.chat.regenerate(chat_id, turn_id, request.key())})
            if target == "calls" and len(rest) == 2 and rest[1] == "decision" and method == "POST":
                decision = choice(request.body().get("decision"), {"allow_once", "skip"}, "decision")
                self.chat.decision(chat_id, turn_id, rest[0], decision)
                return Reply(204)
        raise ApiError(404, "not_found")

    def direct_chat(self, request):
        body = request.body()
        request.cursor()  # Validate before creating the turn.
        refs, launch = self.chat_options(body)
        if "chat_id" in body:
            if "provider_id" in body:
                raise ApiError(422, "provider_change_requires_chat_patch")
            if any(field in body for field in ("mode", "chat_mode", "message", "messages")):
                raise Invalid("a saved chat accepts content and search only")
            chat_id = body["chat_id"]
            if not isinstance(chat_id, str):
                raise Invalid("chat_id must be a string")
            content, search = message_text(body.get("content"), refs=refs), parse_search(body.get("search", "off"))
            if launch:
                return self.launch_message(request, chat_id, content, search, refs)
            _, turn_id = self.chat.start(chat_id, content, search, request.key(), **({"refs": refs} if refs else {}))
            return self.direct_chat_response(request, refs, chat_id, turn_id)
        content = body.get("content", body.get("message"))
        history = []
        if "messages" in body:
            records = body["messages"]
            if content is not None or not isinstance(records, list) or not records:
                raise Invalid("expected a nonempty messages list or content")
            for item in records:
                item = mapping(item, "message")
                role = choice(item.get("role"), {"system", "user", "assistant"}, "message role")
                history.append({"role": role, "content": message_text(item.get("content"))})
            last = history.pop()
            if last["role"] != "user":
                raise Invalid("the last message must have the user role")
            content = last["content"]
        content, search, mode = (message_text(content, refs=refs), parse_search(body.get("search", "off")),
                                 modes.requested_mode(self.config, body))
        if launch:
            if history:
                raise Invalid("launch accepts a single message")
            return self.launch_message(request, None, content, search, refs, mode=mode, provider_id=body.get("provider_id"))
        chat_id, turn_id = self.chat.start(None, content, search, None, history=history, mode=mode,
                                          refs=refs, provider_id=body.get("provider_id"))
        return self.direct_chat_response(request, refs, chat_id, turn_id)

    @staticmethod
    def direct_chat_response(request, refs, chat_id, turn_id):
        accept = getattr(request, "headers", {}).get("Accept", "")
        if any(ref["type"] == "tool" for ref in refs) and "text/event-stream" not in accept:
            return Reply(202, {"turn_id": turn_id}, headers=(("X-Chat-ID", chat_id), ("X-Turn-ID", turn_id)))
        return Feed("chat", turn_id, chat_id)

    @staticmethod
    def limit(query):
        return integer(query.get("limit", [None])[-1] or None, default=100, lower=1, upper=1000)

    def require_session(self, request, cookie, *, error="authentication_required"):
        if not self.sessions.valid(cookie):
            raise ApiError(401, error)
        if request.command in {"POST", "DELETE", "PUT", "PATCH"}:
            request.check_origin()

    def logout(self, request, cookie):
        headers = (("Set-Cookie", f"{COOKIE_NAME}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0"),)
        try:
            body = request.body(optional=True)
            all_sessions = body.get("all", False)
            if type(all_sessions) is not bool:
                raise ApiError(422, "validation_error", message="all must be boolean")
            if all_sessions:
                self.require_session(request, cookie, error="auth_required")
            count = self.sessions.logout(cookie, all_sessions=all_sessions)
            if all_sessions:
                if count is None:
                    raise ApiError(401, "auth_required")
                timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
                print(f"{timestamp} logout_all sessions_removed={count}", flush=True)
        except ApiError as error:
            return Reply(error.status, error.body, headers=headers)
        return Reply(204, headers=headers)

    def settings(self, request):
        write = request.command == "PATCH"
        if write:
            body = request.body()
            if "capture_reasoning_runs" in body:
                raise ApiError(422, "setting_not_available")
            if body.keys() != {"capture_reasoning"} or type(body["capture_reasoning"]) is not bool:
                raise Invalid("settings requires a boolean capture_reasoning")
        with self.store.connection(write=write) as db:
            if write:
                reasoning.update(db, body["capture_reasoning"])
            else:
                db.execute("BEGIN")
            return Reply(200, reasoning.settings(db, self.config))

    def provider_settings(self, request, path):
        method = request.command
        settings = self.chat.brains
        if len(path) == 2 and path[1] == "test" and method == "POST":
            provider = settings.read().get(path[0])
            if not provider.available:
                raise ApiError(422, "provider_unavailable")
            started = monotonic()
            try:
                text, usage, _, _, _ = self.chat.complete(
                    TurnJob(), [{"role": "user", "content": "Reply with OK."}],
                    provider=provider, probe=True, stream=False, max_tokens=32, timeout_s=10,
                )
            except (AdapterError, OSError, HTTPException, ValueError) as error:
                code = str(error) if isinstance(error, AdapterError) else "provider_unavailable"
                raise ApiError(422, code) from None
            if not text.strip():
                raise ApiError(422, "provider_empty_response")
            return Reply(200, {"id": provider.id, "usage": usage, "latency_ms": round((monotonic() - started) * 1000)})
        if len(path) > 1:
            raise ApiError(404, "not_found")
        body = request.body() if method in {"POST", "PATCH"} else None
        with self.store.connection(write=method != "GET") as db:
            current = settings.read()
            if not path:
                if method == "GET":
                    return Reply(200, {"default_provider_id": current.default,
                                       "providers": [profile.summary() | profile.settings() | {
                                           "editable": profile.id not in {LOCAL, settings.router_id},
                                           "preset": profile.preset,
                                       } for profile in current.profiles.values()]})
                if method == "POST":
                    identity = profile_id(body.pop("id", None))
                    if identity == LOCAL or identity in current.configured or identity in CLI_PRESETS:
                        raise ApiError(409, "provider_already_exists")
                    profile = parse_profile(identity, body)
                    if not profile.available:
                        raise ApiError(422, "provider_type_unavailable")
                    current.configured[identity] = profile
                    settings.save(current)
                    return Reply(201, profile.summary() | profile.settings())
                if method == "PATCH":
                    if body.keys() != {"default_provider_id"}:
                        raise Invalid("provider settings require default_provider_id")
                    profile = current.get(body["default_provider_id"])
                    if not profile.available:
                        raise ApiError(422, "provider_unavailable")
                    current.default_setting = profile.id
                    settings.save(current)
                    return Reply(200, {"default_provider_id": current.default})
            else:
                profile = current.get(path[0])
                if method in {"PATCH", "DELETE"}:
                    if profile.id in {LOCAL, settings.router_id}:
                        raise ApiError(409, "provider_readonly")
                    if db.execute("SELECT 1 FROM chat_turns WHERE provider_id=? AND finished_at IS NULL",
                                  (profile.id,)).fetchone():
                        raise ApiError(409, "provider_in_use")
                    if method == "PATCH":
                        if not body or set(body) & {"id", "type"}:
                            raise Invalid("provider patch cannot change id or type")
                        fields = profile.settings() | body
                        optional = ("model", "effort") if profile.type == "cli" else (
                            "credential_env", "credential_file", "stream")
                        for name in optional:
                            if name in fields and fields[name] is None:
                                del fields[name]
                        updated = parse_profile(profile.id, fields)
                        current.configured[profile.id] = updated
                        settings.save(current)
                        return Reply(200, updated.summary() | updated.settings())
                    if profile.preset:
                        raise ApiError(409, "provider_readonly")
                    if profile.id == current.default or db.execute("SELECT 1 FROM chats WHERE provider_id=?",
                                                                  (profile.id,)).fetchone():
                        raise ApiError(409, "provider_in_use")
                    del current.configured[profile.id]
                    settings.save(current)
                    db.execute("DELETE FROM brain_api_limits WHERE provider_id=?", (profile.id,))
                    return Reply(204)
        raise ApiError(404, "not_found")

    def workflow_default_settings(self, request, name):
        method = request.command
        with self.store.connection(write=method != "GET") as db:
            if method == "GET":
                self.registry.workflow(db, name)
                return Reply(200, workflow_defaults.get(db, name))
            if method == "DELETE":
                self.registry.workflow(db, name)
                workflow_defaults.delete(db, name)
                return Reply(204)
            workflow, _ = self.registry.resolve(name, render_style=False, db=db)
            body = keys(request.body(), "values", "workflow defaults")
            values = mapping(body.get("values"), "values")
            for input_name in values:
                if not workflow.inputs.get(input_name, {}).get("remember"):
                    raise ApiError(422, f"input_not_rememberable:{input_name}")
            return Reply(200, workflow_defaults.put(db, workflow, values))

    def route(self, request):
        target = urlsplit(request.path)
        method = request.command
        if method in {"GET", "HEAD"}:
            if target.path == "/health":
                return Reply(200, {"status": "ok"})
            static = static_ui(target.path)
            if static is not None:
                return static
        if target.path.startswith("/api/runner/v1/"):
            if self.runner_route is None:
                raise ApiError(404, "not_found")
            return self.runner_route(self, request, target.path.removeprefix("/api/runner/v1/").split("/"), Reply)
        cookie = request.session_cookie()
        if target.path == "/api/login" and method == "POST":
            request.check_origin()
            session = self.sessions.login(request.body().get("token"), cookie)
            return Reply(204, headers=(("Set-Cookie", f"{COOKIE_NAME}={session}; Path=/; HttpOnly; Secure; "
                                                                      f"SameSite=Strict; Max-Age={SESSION_SECONDS}"),))
        if target.path == "/api/logout" and method == "POST":
            return self.logout(request, cookie)
        self.require_session(request, cookie)
        path = target.path.strip("/").split("/")
        if "//" in target.path:
            raise ApiError(404, "not_found")
        prefix = tuple(path[:2])
        if prefix in COMPONENT_ROUTES and prefix not in self.component_routes:
            raise ApiError(404, "not_found")
        query = parse_qs(target.query, max_num_fields=20, keep_blank_values=True)
        if path == ["api", "profile"] and method == "GET":
            return Reply(200, self.config.profile.view())
        if path == ["api", "doctor"] and method == "GET" and self.config.profile.data["edition"] == "public":
            from . import doctor

            def blog():
                with self.store.connection() as db:
                    db.execute("BEGIN")
                    return doctor.read_blog(self.config, db=db)

            return Reply(200, doctor.diagnose(self.config.source, None, None, config=self.config,
                                              listening_port=request.server.server_address[1], blog=blog))
        if path == ["api", "nodes"] and method == "GET":
            with self.store.connection() as db:
                return Reply(200, gateway.nodes(db, self.config))
        if path == ["api", "templates"] and method == "GET":
            return Reply(200, self.templates())
        if path[:2] == ["api", "workflows"]:
            return self.workflows(request, path[2:], query)
        if path[:2] == ["api", "approvals"]:
            return self.approvals(request, path[2:], query)
        if path == ["api", "mentions"] and method == "GET":
            types = set(query.get("types", [",".join(sorted(references.REF_TYPES))])[-1].split(","))
            if types - references.REF_TYPES:
                raise Invalid("unknown mention type")
            return Reply(200, references.mentions(self.store, self.registry, query.get("q", [""])[-1], types,
                                                   mode_value(query.get("mode", ["normal"])[-1]), self.limit(query),
                                                   chat_id=query.get("chat_id", [None])[-1]))
        if path == ["api", "ui-config"] and method == "GET":
            default = modes.default_mode(self.config)
            model_display = display_model(self.config)
            router = {}
            if self.chat.router is not None:
                router_mode, router_reason = self.chat.router.mode()
                router["router"] = {"mode": router_mode, "reason": router_reason}
            catalog = self.chat.brains.read()
            with self.store.connection() as db:
                return Reply(200, {"default_mode": modes.compat(default), "default_chat_mode": default,
                                   "model_label": self.config.model_label,
                                   "model_id": self.config.strata_model, "display_model": model_display,
                                   "default_provider_id": catalog.default,
                                   "provider_choices": [profile.summary() for profile in catalog.profiles.values()],
                                   "chat_mode_floor": modes.floor(self.config),
                                   **router,
                                   "capture_reasoning": reasoning.enabled(db, self.config),
                                   "delegation": {"tools": platform.tool_view(self.config, self.registry, db),
                                                  "errors": self.config.delegation_errors,
                                                  "deictic_hints": self.config.delegation_hints}})
        if path[:2] == ["api", "egress"] and method == "GET":
            return self.egress(path[2:], query)
        if path == ["api", "engine-power"]:
            if method == "GET":
                return Reply(200, self.engine_power.status())
            if method == "POST":
                self.engine_power.change(request.body())
                return Reply(202, {"accepted": True})
        if path == ["api", "settings"] and method in {"GET", "PATCH"}:
            return self.settings(request)
        if path == ["api", "brain-usage", "agy"] and method == "POST" and "agy" in self.usage_readers:
            if request.body(optional=True):
                raise Invalid("Antigravity quota refresh does not accept arguments")
            if modes.floor(self.config) == "secret":
                raise ApiError(422, "secret_requires_local_provider")
            if not any(profile.cli == "agy" for profile in self.chat.brains.read().profiles.values()):
                raise ApiError(422, "provider_unavailable")
            reading = self.agy_usage.refresh()
            if reading is None:
                raise ApiError(502, "agy_usage_unavailable")
            return Reply(200, reading)
        if path == ["api", "brain-usage"] and method == "GET" and self.usage_readers:
            codex = self.codex_subscription.view() if "codex" in self.usage_readers else {"windows": {}}
            agy = brain_usage.agy_view(self.config.data) if "agy" in self.usage_readers else {"windows": {}}
            profiles = self.chat.brains.read().profiles.values()
            with self.store.connection() as db:
                db.execute("BEGIN")
                return Reply(200, brain_usage.view(db, profiles, codex, agy, self.usage_readers))
        if path[:2] == ["api", "providers"] and method in {"GET", "POST", "PATCH", "DELETE"}:
            return self.provider_settings(request, path[2:])
        if len(path) == 3 and path[:2] == ["api", "workflow-defaults"] and method in {"GET", "PUT", "DELETE"}:
            return self.workflow_default_settings(request, path[2])
        if path == ["api", "reasoning"] and method == "DELETE":
            return Reply(204, headers=(("X-Deleted", str(reasoning.purge(self.store))),))
        if path == ["api", "quota"] and method == "GET":
            codex = self.codex_subscription.view()
            with self.store.connection() as db:
                db.execute("BEGIN")
                return Reply(200, quota_view(db, self.config, codex))
        if path == ["api", "chat"] and method == "POST":
            return self.direct_chat(request)
        if path[:2] == ["api", "chats"]:
            return self.chats(request, path[2:], query)
        if path == ["api", "runs"]:
            if method == "POST":
                return self.make_run(request, validate_only=False)
            if method == "GET":
                mode = query.get("mode", [None])[-1] or None
                origin = choice(query.get("origin_kind", ["workflow"])[-1], {"workflow", "delegation", "all"}, "origin_kind")
                return Reply(200, self.store.list(origin_kind=origin, state=query.get("state", [None])[-1] or None,
                                                  mode=mode_value(mode) if mode else None, limit=self.limit(query),
                                                  chat_id=query.get("chat_id", [None])[-1]))
        if path == ["api", "runs", "validate"] and method == "POST":
            return self.make_run(request, validate_only=True)
        if path[:2] == ["api", "runs"] and len(path) >= 3:
            return self.run(request, path[2], path[3:], query)
        if path == ["api", "uploads"] and method == "POST":
            return self.upload(request, query)
        if path[:2] == ["api", "artifacts"]:
            return self.artifact_records(request, path[2:], query)
        raise ApiError(404, "not_found")

    def attach_egress_preview(self, db, trace, run_id):
        row = db.execute("""SELECT a.content_sha,r.egress_payload_sha FROM artifact_records a
                            JOIN runs r ON r.id=a.source_run_id WHERE a.type='egress_payload' AND r.id=?
                            AND EXISTS (SELECT 1 FROM egress_log e WHERE e.run_id=r.id AND e.outcome IN ('sent','failed'))""",
                         (run_id,)).fetchone()
        if row is None:
            return
        try:
            raw = self.store.read_artifact(db, row["content_sha"])
            prompt = parse_json(raw)["prompt"]
            if egress.sha(raw.decode()) == row["content_sha"] and egress.sha(prompt) == row["egress_payload_sha"]:
                for span in trace["spans"]:
                    if span["egress"].get("egress_id") and not span["egress"].get("refused"):
                        span["egress"]["preview"] = prompt
        except (OSError, Invalid, KeyError, TypeError):
            return

    def egress(self, path, query):
        with self.store.connection() as db:
            if path == ["daily"]:
                start, end = (query.get(key, [None])[-1] for key in ("from", "to"))
                rows = db.execute("""SELECT * FROM egress_daily WHERE (? IS NULL OR day>=?)
                                     AND (? IS NULL OR day<=?) ORDER BY day DESC,provider,origin""",
                                  (start, start, end, end))
                return Reply(200, [dict(row) for row in rows])
            if path:
                raise ApiError(404, "not_found")
            since = query.get("since", [None])[-1]
            if since is not None:
                try:
                    since = float(since)
                except ValueError:
                    since = datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()
            chat, run, outcome = (query.get(key, [None])[-1] for key in ("chat_id", "run_id", "outcome"))
            rows = db.execute("""SELECT l.*, a.id AS payload_artifact_id FROM egress_log l
                                 LEFT JOIN artifact_records a ON a.source_run_id=l.run_id
                                      AND a.type='egress_payload'
                                 WHERE (? IS NULL OR l.ts>=?) AND (? IS NULL OR l.chat_id=?)
                                   AND (? IS NULL OR l.run_id=?) AND (? IS NULL OR l.outcome=?)
                                 ORDER BY l.ts DESC,l.id DESC LIMIT ?""",
                              (since, since, chat, chat, run, run, outcome, outcome, self.limit(query)))
            return Reply(200, [egress.view(row) for row in rows])

    def events(self, feed, cursor, *, first=False):
        with self.store.connection() as db:
            db.execute("BEGIN")
            start = None
            if feed.scope == "run":
                run = db.execute("SELECT state,event_start_seq FROM runs WHERE id=?", (feed.identity,)).fetchone()
                finished = run is None or run["state"] in (*RUN_DONE, "interrupted")
                start = run["event_start_seq"] if run else None
            elif feed.scope == "chat":
                turn = db.execute("SELECT finished_at,event_start_seq FROM chat_turns WHERE id=? AND chat_id=?",
                                  (feed.identity, feed.chat_id)).fetchone()
                finished = turn is None or turn["finished_at"] is not None
                start = turn["event_start_seq"] if turn else None
            else:
                finished = False
            scope = (feed.scope, feed.identity)
            reset = None
            if first and cursor and start is not None:
                earliest = db.execute("SELECT MIN(seq) FROM events WHERE scope=? AND scope_id=?", scope).fetchone()[0]
                if earliest is not None and earliest > start and cursor < earliest:
                    reset = earliest - 1
            rows = db.execute("""SELECT seq,ts,type,payload_json FROM events WHERE scope=? AND scope_id=? AND seq>?
                                 ORDER BY seq LIMIT 256""", (*scope, cursor)).fetchall()
            return rows, finished and len(rows) < 256, reset


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def app(self):
        return self.server.app

    def log_message(self, *args):
        # Request lines can contain arbitrary tokens or other user input.
        pass

    def session_cookie(self):
        try:
            values = SimpleCookie()
            values.load("; ".join(self.headers.get_all("Cookie", [])))
            session = values.get(COOKIE_NAME)
            return session.value if session else None
        except CookieError:
            return None

    def check_origin(self):
        origin = self.headers.get("Origin")
        if self.headers.get("Sec-Fetch-Site") == "cross-site" or (origin and origin not in (
                f"https://{self.headers.get('Host')}", f"http://{self.headers.get('Host')}")):
            raise ApiError(403, "invalid_origin")

    def key(self):
        keys = self.headers.get_all("Idempotency-Key", [])
        if len(keys) != 1 or not re.fullmatch(r"[\x21-\x7e]{1,255}", keys[0]):
            raise ApiError(400, "idempotency_key_required")
        return keys[0]

    def cursor(self):
        return integer(self.headers.get("Last-Event-ID") or None, default=0, lower=0, upper=2**63 - 1)

    def read_body(self, maximum, mime):
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0]) or self.headers.get("Transfer-Encoding"):
            raise ApiError(400, "invalid_content_length")
        size = int(lengths[0])
        if size > maximum:
            raise ApiError(413, "body_too_large")
        if self.headers.get_content_type() != mime:
            raise ApiError(415, "application_json_required" if mime == "application/json" else "binary_body_required")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ApiError(400, "invalid_content_length")
        return raw

    def body(self, *, optional=False):
        if (optional and not self.headers.get("Transfer-Encoding")
                and self.headers.get_all("Content-Length", []) in ([], ["0"])):
            return {}
        raw = self.read_body(MAX_BODY, "application/json")
        try:
            body = mapping(parse_json(raw.decode("utf-8")), "body")
            encode(body).encode("utf-8")  # Reject unpaired JSON surrogate escapes.
            return body
        except (ValueError, RecursionError) as error:
            raise ApiError(400, "invalid_json") from error

    def headers_for(self, status, mime, headers):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if not any(key == "Content-Security-Policy" for key, _ in headers):
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()

    def send_reply(self, reply):
        if reply.body is None:
            payload = b""
        elif isinstance(reply.body, bytes):
            payload = reply.body
        else:
            payload = encode(reply.body).encode("utf-8")
        extra = (("Content-Length", str(len(payload))),) if reply.status != 204 else ()
        self.headers_for(reply.status, reply.content_type, (*reply.headers, *extra))
        if payload and self.command != "HEAD":
            self.wfile.write(payload)

    def stream(self, feed, cursor):
        headers = [("X-Accel-Buffering", "no")]
        if feed.chat_id:
            headers.extend([("X-Chat-ID", feed.chat_id), ("X-Turn-ID", feed.identity)])
        self.headers_for(200, "text/event-stream; charset=utf-8", headers)
        self.wfile.write(b": connected\n\n")
        idle = monotonic()
        first = True
        while not self.app.stopping.is_set():
            rows, finished, reset = self.app.events(feed, cursor, first=first)
            first = False
            if reset is not None:
                self.write_event(reset, time(), "reset", {"reason": "cursor_pruned"})
            for row in rows:
                self.write_event(row["seq"], row["ts"], row["type"], parse_json(row["payload_json"]))
                cursor = row["seq"]
            if finished:
                return
            if rows:
                idle = monotonic()
            elif monotonic() - idle >= 5:
                self.wfile.write(b": keepalive\n\n")
                idle = monotonic()
            if len(rows) < 256:
                self.app.stopping.wait(0.1)

    def write_event(self, seq, ts, event, payload):
        body = encode(payload | {"v": 1, "seq": seq, "ts": ts})
        self.wfile.write(f"id: {seq}\nevent: {event}\ndata: {body}\n\n".encode())

    def dispatch(self):
        self.close_connection = True
        self.connection.settimeout(15)
        try:
            try:
                reply = self.app.route(self)
                cursor = self.cursor() if isinstance(reply, Feed) else None
            except ApiError as error:
                reply = Reply(error.status, error.body)
            except (RegistryError, gateway.GatewayError, ProfileError) as error:
                reply = Reply(error.status, {"error": error.code})
            except PowerError as error:
                reply = Reply(error.status, {"error": error.code, **error.details})
            except StorageUnavailable as error:
                reply = Reply(503, {"error": str(error)})
            except artifacts.ArtifactError as error:
                conflict = error.code.startswith("search_unavailable") or error.code in {"import_idempotency_conflict", "ref_private_to_cloud"}
                reply = Reply(409 if conflict else 422, {"error": error.code})
            except ChatMissing as error:
                reply = Reply(404, {"error": str(error)})
            except ChatConflict as error:
                status = 422 if error.code == "search_mode_not_enabled" else 409
                reply = Reply(status, {"error": error.code})
            except SecretInfeasible as error:
                reply = Reply(422, {"error": "secret_mode_infeasible", "blocking": error.blocking, "notes": error.notes})
            except LocalEngineOff as error:
                reply = Reply(409, {"error": "local_engine_off", "node_id": error.node_id, "message": str(error)})
            except IdempotencyConflict:
                reply = Reply(409, {"error": "idempotency_conflict"})
            except RunMissing:
                reply = Reply(404, {"error": "run_not_found"})
            except RunDeleteConflict as error:
                reply = Reply(409, {"error": error.code, "message": str(error)})
            except Invalid as error:
                message = str(error)
                code = message if re.fullmatch(r"E_(?:RESEARCH|IMAGE|EXEC|BRAIN)_[A-Z0-9_]+", message) else "validation_error"
                reply = Reply(422, {"error": code, "message": message})
            except (UnicodeError, ValueError, OverflowError, RecursionError):
                reply = Reply(400, {"error": "invalid_request"})
            except OSError:
                reply = Reply(500, {"error": "storage_unavailable"})
            if isinstance(reply, Feed):
                self.stream(reply, cursor)
            else:
                self.send_reply(reply)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    do_GET = do_HEAD = do_POST = do_DELETE = do_OPTIONS = do_PUT = do_PATCH = do_TRACE = do_CONNECT = dispatch


def run_scheduler(app, scheduler):
    while not app.stopping.is_set():
        if scheduler.serve():
            return
        app.stopping.wait(app.config.tick_s)


def serve(config):
    if not config.auth_token.strip():
        raise Invalid("auth.token is required to start orchd")
    with ThreadingHTTPServer((config.server_host, config.server_port), Handler) as server:
        store = Store(config.data, config.production_storage, orch_assets=config.orch_assets)
        lock_path = store.root / "orchd.lock"
        with lock_path.open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Invalid("orchd already owns this data directory") from None
            with (store.root / "orchd.jsonl").open("a", encoding="utf-8") as log:
                log.write(encode({"ts": time(), "event": "profile_loaded", "id": config.profile.data["id"],
                                  "sha256": config.profile.sha256}) + "\n")
            app = server.app = Application(config, store)
            app.registry.import_sources()
            app.chat.recover()
            reasoning.expire(store, config)
            next_expiration = monotonic() + reasoning.SECONDS_PER_DAY
            scheduler = app.scheduler
            worker = Thread(target=run_scheduler, args=(app, scheduler))
            worker.start()

            def stop(*_):
                app.stopping.set()

            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, stop)
            server.timeout = 0.2
            print(f"orchd listening on {server.server_address[0]}:{server.server_address[1]}", flush=True)
            try:
                next_expiry = monotonic()
                next_prune = monotonic() + 86400
                while not app.stopping.is_set():
                    server.handle_request()
                    now = monotonic()
                    if now >= next_expiry:
                        prune = now >= next_prune
                        app.chat.delegation.maintain(prune=prune)
                        if app.chat.router is not None:
                            app.chat.router.kick(pending_only=True)
                            if prune:
                                app.chat.router.prune()
                        next_expiry = now + 1
                        if prune:
                            next_prune = now + 86400
                    if now >= next_expiration:
                        reasoning.expire(store, config)
                        next_expiration = monotonic() + reasoning.SECONDS_PER_DAY
            finally:
                app.stopping.set()
                scheduler.stop.set()
                scheduler.wakeup.set()
                app.chat.close()
                worker.join()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Cosmorin HTTP server")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--data-dir")
    parser.add_argument("--profile", metavar="ID|PATH")
    args = parser.parse_args(argv)
    try:
        serve(load_config(args.config, data=args.data_dir, profile=args.profile))
    except (Invalid, OSError) as error:
        parser.exit(1, f"orchd: {error}\n")
    return 0
