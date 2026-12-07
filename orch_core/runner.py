# SPDX-License-Identifier: Apache-2.0
"""The single-writer scheduler, with one subprocess per runnable attempt."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
from time import monotonic, time

from . import artifacts, egress, gateway, modes, observability, platform
from .adapter import (
    API_WORKERS, CHAT_PROVIDER, EXIT_ERRORS, HUMAN_KINDS, LUNA, PROTOCOL,
    allowed_in_mode, enabled_kind, is_cloud, minimal_env, registered_extensions,
)
from .job_contract import is_production
from .providers import AdapterError, cloud_payload, guarded_prompt, provider_name
from .quota import workflow_wait
from .schema import Invalid, encode, mapping, parse_json
from .store import NODE_DONE, REUSABLE, RUN_DONE
from .subscriptions import record_claude
from .template import PLACEHOLDER, REWORK_FEEDBACK, Workflow, active_refs, digest, quota_pool, ref_parts
from .workflow_contract import BINARY_MEDIA


@dataclass
class Result:
    outputs: dict[str, bytes] = field(default_factory=dict)
    usage: dict = field(default_factory=dict)
    error: str | None = None
    message: str | None = None
    wall_ms: int = 0
    exit_code: int | None = None


def stop_process(process, grace):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        output = process.communicate(timeout=grace)
    except subprocess.TimeoutExpired:
        output = None
    finally:
        # A child can close its pipes and outlive the adapter that started it.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return process.communicate() if output is None else output


def read_response(stdout, code, request, attempt_dir):
    nonzero = EXIT_ERRORS.get(code, "failed")
    usage = {}
    try:
        response = mapping(parse_json(stdout), "response")
        usage = mapping(response.get("usage", {}), "usage")
        if code:
            error = mapping(response.get("error"), "error")
            return Result(error=nonzero, message=str(error.get("message", nonzero)), usage=usage)
        if response.get("status") != "ok" or response.get("error") is not None:
            raise Invalid("inconsistent adapter response")
        expected = {item["name"] for item in request["outputs"]}
        outputs = {}
        for item in response["outputs"]:
            item = mapping(item, "output")
            name = item.get("name")
            if not isinstance(name, str) or name not in expected or name in outputs:
                raise Invalid("undeclared or duplicate adapter output")
            path = (attempt_dir / item["path"]).resolve()
            if not path.is_relative_to(attempt_dir / "out") or not path.is_file():
                raise Invalid("adapter output is outside its output directory or missing")
            outputs[name] = path.read_bytes()
        if outputs.keys() != expected:
            raise Invalid("adapter did not return every declared output")
        return Result(outputs=outputs, usage=usage)
    except (Invalid, KeyError, TypeError, OSError, ValueError) as error:
        return Result(error=nonzero if code else "schema_invalid", message=str(error), usage=usage)


def attempt_response(attempt_dir, result, stdout=b""):
    if not stdout:
        stdout = encode({"status": "error", "outputs": [], "usage": result.usage,
                         "error": {"class": result.error, "message": result.message}}).encode()
    (attempt_dir / "response.json").write_bytes(stdout)


def call_adapter(config, attempt_dir, request, stop):
    if stop.is_set():
        return Result(error="interrupted", usage={"calls": 0})
    started = monotonic()
    fake = request.pop("fake", None)
    real = fake is None
    if is_cloud(request["kind"]) and (real or request.get("mode_db")):
        try:
            if request.pop("payload_invalid", False):
                raise AdapterError("refused", "payload_mismatch")
            cloud_payload(config, request)
        except AdapterError as error:
            attempt_dir.mkdir(mode=0o700, parents=True)
            result = Result(error=error.kind, message=str(error), usage={"calls": 0}, exit_code=14,
                            wall_ms=round((monotonic() - started) * 1000))
            attempt_response(attempt_dir, result)
            return result
    scratch = Path(request["scratch_dir"])
    home = Path.home() if real and (request["kind"] == "program" or is_cloud(request["kind"])) else attempt_dir / "home"
    directories = [scratch, Path(request["out_dir"])]
    if home == attempt_dir / "home":
        directories.append(home)
    for directory in directories:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    for item in request["outputs"]:
        schema = item.pop("schema", None)
        if schema is not None:
            Path(item["schema_path"]).write_text(encode(schema), encoding="utf-8")
    if not real:
        request["fake"] = fake
    request_body = encode(request)
    if not request.get("delegation"):
        (attempt_dir / "request.json").write_text(request_body, encoding="utf-8")
    if real and request["kind"] == CHAT_PROVIDER:
        # The normal API transport reads configured credentials in the service process.
        from .worker_adapter import execute

        response, code = execute(config, CHAT_PROVIDER, request, stop=stop)
        stdout = encode(response).encode()
        result = read_response(stdout, code, request, attempt_dir)
        if stop.is_set():
            result.error = "interrupted"
        result.exit_code = code
        result.wall_ms = round((monotonic() - started) * 1000)
        if result.error == "refused":
            (attempt_dir / "request.json").unlink(missing_ok=True)
        attempt_response(attempt_dir, result, stdout)
        return result
    project = Path(__file__).resolve().parents[1]
    if real:
        command = [sys.executable, "-I", str(project / "orch-adapter"), request["kind"],
                   "--config", str(config.source), "--profile", str(config.profile.source)]
    else:
        bootstrap = ("import sys; sys.path.insert(0, sys.argv[1]); "
                     "from orch_core.fake import main; sys.exit(main())")
        command = [sys.executable, "-I", "-c", bootstrap, str(project)]
    env = minimal_env(path=config.adapter_path, home=home, lang=config.adapter_lang)
    if real and request["kind"] in API_WORKERS:
        from .brain_profiles import workflow_api_profile

        try:
            name = workflow_api_profile(config, request["kind"]).credential_env
        except (OSError, ValueError):
            name = None
        if name and name in os.environ:
            env[name] = os.environ[name]
    with (attempt_dir / "stderr.log").open("wb") as stderr:
        if stop.is_set():
            return Result(error="interrupted", usage={"calls": 0})
        with subprocess.Popen(
            command,
            cwd=scratch, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, start_new_session=True,
        ) as process:
            deadline = started + request["timeout_s"]
            body = request_body.encode()
            while True:
                timed_out = monotonic() >= deadline
                if stop.is_set() or timed_out:
                    stop_process(process, config.terminate_grace_s)
                    stdout = b""
                    result = Result(error="interrupted" if stop.is_set() else "timeout",
                                    usage={"calls": 1} if real and is_cloud(request["kind"]) else {},
                                    exit_code=process.returncode if stop.is_set() else 124)
                    if result.error == "timeout" and real and request["kind"] == "local-llm":
                        result.message = "local_unavailable"
                    break
                try:
                    stdout, _ = process.communicate(body, timeout=min(0.05, max(0, deadline - monotonic())))
                    result = read_response(stdout, process.returncode, request, attempt_dir)
                    result.exit_code = process.returncode
                    break
                except subprocess.TimeoutExpired:
                    body = None
    if result.error == "refused":
        (attempt_dir / "request.json").unlink(missing_ok=True)
    attempt_response(attempt_dir, result, stdout)
    result.wall_ms = round((monotonic() - started) * 1000)
    return result


def ref_values(store, db, run_id, inputs, refs, *, feedback=""):
    return {name: feedback if source == REWORK_FEEDBACK else store.resolve(db, run_id, inputs, source)
            for name, source in refs.items()}


def current_worker(row):
    return {"kind": row["kind"], "model": row["model"]}


def approval_refs(node):
    return {key: node["in"][key] if key in node["in"] else node["passthrough"][key]
            for key in node["out"]}


def approve(store, run_id, name, decision, *, edited=None, imported=None, note=None):
    with store.connection(write=True) as db:
        run = store.run(db, run_id)
        row = store.node(db, run_id, name)
        if run["state"] not in ("running", "waiting", "waiting_for_human") or row["state"] not in (
            "waiting_approval", "waiting_for_human", "escalation_wait",
        ):
            raise Invalid(f"{name}: node is not waiting for a decision")
        if row["state"] == "waiting_for_human" and row["kind"] == "job":
            if edited is not None or imported is not None:
                raise Invalid("paused Runner jobs do not accept edited outputs")
            job = gateway.waiting_job(db, run_id, name)
            if job is None:
                raise Invalid("job is not waiting for a decision")
            gateway.decide_waiting_job(store, db, job, decision, note)
            return
        workflow = Workflow(parse_json(run["template_json"]))
        node = workflow.nodes[name]
        route = row["pending_route"] if row["state"] == "escalation_wait" else -1
        edits = {}
        if edited is not None:
            if decision != "approve" or route != -1:
                raise Invalid("edits require a human-approval decision")
            if isinstance(edited, str) and len(node["out"]) == 1:
                edited = {next(iter(node["out"])): edited}
            mapping(edited, "edited outputs")
            unknown = edited.keys() - node["out"].keys()
            if unknown:
                raise Invalid(f"unknown edited output {sorted(unknown)[0]}")
        if imported is not None:
            mapping(imported, "imported outputs")
            if decision != "approve" or row["state"] != "waiting_for_human" or set(imported) - node["out"].keys():
                raise Invalid("imported outputs require approval at a human wait node")
            if edited and set(imported) & edited.keys():
                raise Invalid("an output cannot be both edited and imported")
        if decision == "reject":
            store.set_node(db, run_id, name, "failed", error="rejected")
        elif route != -1:
            select_route(store, db, run, node, route)
        else:
            inputs = parse_json(run["inputs_json"])
            outputs = ref_values(store, db, run_id, inputs, approval_refs(node))
            originals = outputs.copy()
            for key, value in (edited or {}).items():
                kind = node["out"][key]
                if workflow.artifacts[kind]["base"] == "json":
                    body = encode(value).encode()
                elif isinstance(value, str):
                    body = value.encode()
                else:
                    raise Invalid(f"{key}: expected edited text")
                workflow.validate_artifact(kind, body)
                edits[key] = store.put_artifact(db, body)
                outputs[key] = {"type": kind, "sha256": edits[key]}
            for key, identity in (imported or {}).items():
                original = artifacts.reference_record(db, originals[key])
                item = artifacts.import_for(db, identity, original)
                if original is None or item is None or item["type"] != node["out"][key]:
                    raise Invalid(f"{key}: imported artifact does not descend from this output")
                workflow.validate_artifact(item["type"], store.read_artifact(db, item["content_sha"], production=True))
                outputs[key] = {"type": item["type"], "sha256": item["content_sha"], "artifact_id": item["id"]}
            store.save_outputs(db, run_id, name, outputs, originals=originals, edited=edits,
                               lineage_inputs=[outputs[key] for key in imported or {}])
            store.set_node(db, run_id, name, "succeeded")
        db.execute("INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (run_id, name, route, decision, encode(edits) if edits else None, note, time()))
        store.event(db, run_id, "approval", node_id=name, route=route, decision=decision)


def select_route(store, db, run, node, route):
    selected = node["escalate"][route]["worker"]
    run_id, name = run["id"], node["id"]
    if not allowed_in_mode(modes.run_mode(run), selected["kind"]):
        store.set_node(db, run_id, name, "failed", error="refused", message="worker forbidden in run mode")
        return
    db.execute(
        """UPDATE nodes SET kind=?, model=?, route=?, pending_route=NULL, retries=0, retry_at=NULL
           WHERE run_id=? AND node_id=?""", (selected["kind"], selected["model"], route, run_id, name),
    )
    store.set_node(db, run_id, name, "ready")


class Scheduler:
    def __init__(self, config, store):
        self.config = config
        self.store = store
        self.stop = Event()
        self.wakeup = Event()
        self.jobs = {}
        self.launch_after_commit = []

    def serve(self, *, once=False):
        with self.store.scheduler_lock() as acquired:
            if not acquired:
                return False
            self.store.recover(start=True)
            with ThreadPoolExecutor(max_workers=self.config.concurrency) as executor:
                try:
                    self.loop(executor, once)
                finally:
                    for future, stop in self.jobs.values():
                        stop.set()
            self.collect()
            # Mark unfinished attempts interrupted under the lock before releasing ownership.
            with self.store.connection(write=True) as db:
                db.execute("DELETE FROM runner_session")
            self.store.recover()
        return True

    def loop(self, executor, once):
        while not self.stop.is_set():
            self.wakeup.clear()
            self.collect()
            with self.store.connection(write=True) as db:
                gateway.expire(self.store, db, self.finalize_job)
                runs = db.execute(
                    "SELECT * FROM runs WHERE state IN ('queued','running','waiting','waiting_for_human') ORDER BY created_at",
                ).fetchall()
                for run in runs:
                    self.advance(db, run)
            for identity, attempt_dir, request, stop in self.launch_after_commit:
                future = executor.submit(call_adapter, self.config, attempt_dir, request, stop)
                self.jobs[identity] = (future, stop)
            self.launch_after_commit.clear()
            if once and not self.jobs:
                return
            self.wakeup.wait(min(self.config.tick_s, 0.05) if self.jobs else self.config.tick_s)

    def collect(self):
        for (run_id, name), (future, stop) in list(self.jobs.items()):
            with self.store.connection(write=True) as db:
                run = self.store.run(db, run_id)
                row = self.store.node(db, run_id, name)
                if run["state"] in RUN_DONE or row["state"] != "running":
                    stop.set()
                if not future.done():
                    continue
                del self.jobs[run_id, name]
                try:
                    result = future.result()
                except (OSError, ValueError) as error:
                    result = Result(error="bad_request", message=str(error))
                if run["state"] not in RUN_DONE and row["state"] == "running" and result.error != "interrupted":
                    workflow = Workflow(parse_json(run["template_json"]))
                    self.finish(db, run, row, workflow, result)
                self.record_usage(db, row, result)
                db.execute("""UPDATE run_attempt_trace SET finished_at=?,refused=?
                              WHERE run_id=? AND node_id=? AND attempt=?""",
                           (time(), int(result.error == "refused"), run_id, name, row["attempt"]))
            if result.error == "refused":
                self.store.unlink_deleted_artifacts()

    def finalize_job(self, db, job, outcome, usage, outputs, error, *, orphan=False):
        run = self.store.run(db, job["run_id"])
        row = self.store.node(db, job["run_id"], job["node_id"])
        workflow = Workflow(parse_json(run["template_json"]))
        node = workflow.nodes[row["node_id"]]
        encoded = {}
        for name, value in outputs.items():
            kind = node["out"][name]
            base = workflow.artifacts[kind]["base"]
            if base in BINARY_MEDIA:
                body = gateway.uploaded_output(self.store, db, job, value)
            elif base == "json":
                body = encode(value).encode("utf-8")
            elif isinstance(value, str):
                body = value.encode("utf-8")
            else:
                raise Invalid("job text output must be a string")
            workflow.validate_artifact(kind, body)
            encoded[name] = body
        result = Result(outputs=encoded, error="cancelled" if outcome == "cancelled" else error,
                        message=error, wall_ms=usage.get("wall_ms", 0), exit_code=usage.get("exit_code"))
        ids = {}
        if not orphan:
            if outcome == "cancelled":
                self.store.set_node(db, run["id"], row["node_id"], "cancelled")
            else:
                envelope = parse_json(job["envelope_json"])
                self.finish(db, run, row, workflow, result, job_sensitivity=envelope["policy"]["sensitivity"],
                            production=is_production(envelope["resources"]))
                if not result.error:
                    ids = {name: entry["artifact_id"] for name, entry in self.store.outputs(
                        db, run["id"], row["node_id"], identities=True).items()}
        self.record_usage(db, row, result)
        db.execute("""UPDATE run_attempt_trace SET finished_at=?,refused=?
                      WHERE run_id=? AND node_id=? AND attempt=?""",
                   (time(), int(error == "policy_refused"), job["run_id"], job["node_id"], job["attempt"]))
        return ids

    def record_usage(self, db, row, result):
        usage = result.usage

        def counter(key):
            value = usage.get(key)
            return value if type(value) is int and 0 <= value < 2**63 else None

        provider = usage.get("provider")
        model = usage.get("model")
        calls = counter("calls")
        if provider == "anthropic-claude" == provider_name(row["kind"], self.config):
            record_claude(db, usage.get("subscription"))
        db.execute(
            """UPDATE usage SET provider=COALESCE(?, provider), calls=COALESCE(?, calls),
               model=COALESCE(?, model), in_tok=?, out_tok=?, cached_tok=?, wall_ms=?, outcome=?, exit_code=?
               WHERE run_id=? AND node_id=? AND attempt=?""",
            (provider if isinstance(provider, str) else None, None if provider == "fake" else calls,
             model if isinstance(model, str) else None,
             counter("in_tok"), counter("out_tok"), counter("cached_tok"), result.wall_ms,
             result.error or "ok", result.exit_code,
             row["run_id"], row["node_id"], row["attempt"]),
        )
        if is_cloud(row["kind"]):
            self.record_egress(db, row, result)

    def record_egress(self, db, row, result):
        keys = (row["run_id"], row["node_id"], row["attempt"])
        trace = db.execute("SELECT egress_json FROM run_attempt_trace WHERE run_id=? AND node_id=? AND attempt=?",
                           keys).fetchone()
        if trace is None or not trace["egress_json"]:
            return
        evidence = parse_json(trace["egress_json"])
        observed = db.execute("SELECT calls,in_tok,out_tok,cached_tok,wall_ms FROM usage "
                              "WHERE run_id=? AND node_id=? AND attempt=?", keys).fetchone()
        if result.error == "refused":
            outcome = "refused"
            evidence["screening"] = [{"rule": result.message, "class": "deny", "action": "refused"}]
        elif result.error == "interrupted":
            outcome = "failed" if observed and observed["calls"] else "cancelled"
        else:
            outcome = "failed" if result.error else "sent"
        egress.log(db, **evidence, outcome=outcome, usage=dict(observed) if observed else None,
                   run_id=keys[0], node_id=keys[1], attempt=keys[2])
        if evidence["origin"] == "delegation" and outcome == "refused":
            run = self.store.run(db, row["run_id"])
            sealed = parse_json(run["snapshot_json"] or "{}").get("delegation", {}).get("payload_blob_sha")
            rows = db.execute("""DELETE FROM artifact_records WHERE source_run_id=? AND type='egress_payload'
                                 RETURNING content_sha""", (run["id"],)).fetchall()
            self.store.queue_unreferenced(db, [item["content_sha"] for item in rows] + ([sealed] if sealed else []))


    def finish(self, db, run, row, workflow, result, *, job_sensitivity=None, production=False):
        run_id, name = run["id"], row["node_id"]
        node = workflow.nodes[name]
        if not result.error:
            try:
                for key, body in result.outputs.items():
                    value = workflow.validate_artifact(node["out"][key], body)
                    if node["kind"] == "codex-search" and node["out"][key] == "chat_findings":
                        from .chat import normalize_findings
                        result.outputs[key] = encode(normalize_findings(value["query"], value)).encode()
            except Invalid as error:
                result.error, result.message = "schema_invalid", str(error)
        if not result.error:
            outputs = {
                key: {"type": node["out"][key], "sha256": self.store.put_artifact(db, body, production=production)}
                for key, body in result.outputs.items()
            }
            trace = db.execute("SELECT inputs_json FROM run_attempt_trace WHERE run_id=? AND node_id=? AND attempt=?",
                               (run_id, name, row["attempt"])).fetchone()
            lineage = [{"artifact_id": item} for item in parse_json(trace["inputs_json"])] if trace else []
            ids = self.store.save_outputs(db, run_id, name, outputs, lineage_inputs=lineage,
                                          sensitivity=job_sensitivity)
            db.execute("UPDATE run_attempt_trace SET outputs_json=? WHERE run_id=? AND node_id=? AND attempt=?",
                       (encode(ids), run_id, name, row["attempt"]))
            self.store.set_node(db, run_id, name, "succeeded")
            return
        if result.error == "refused":
            observability.decision(self.store, db, "run", run_id, "egress", "egress_refused",
                                   node_id=name, rule=result.message if result.message in {
                                       "internal_ip", "tailscale_ip", "secret_mode", "payload_mismatch", "artifact_private_to_cloud",
                                       *(rule for rule, _ in self.config.egress_deny)
                                   } else "preflight")
        if row["kind"] == "job":
            spec = node["job"]["definition"]
            retry = spec["retry"]
            maximum = min(retry["max_attempts"], node.get("max_attempts", retry["max_attempts"]))
            transient = result.error in gateway.TRANSIENT or result.error == "node_lost" and spec["effects"] == "none"
            if transient and row["attempt"] < maximum:
                at = time() + retry["backoff_s"][row["attempt"] - 1]
                db.execute("UPDATE nodes SET retries=retries+1,retry_at=? WHERE run_id=? AND node_id=?",
                           (at, run_id, name))
                observability.decision(self.store, db, "run", run_id, "retry", "retry_scheduled", node_id=name,
                                       error_class=result.error, attempt=row["attempt"] + 1, max=maximum)
                self.store.set_node(db, run_id, name, "ready", error=result.error)
            else:
                self.store.set_node(db, run_id, name, "failed", error=result.error, message=result.message)
            return
        if "max_attempts" in node and row["attempt"] >= node["max_attempts"]:
            self.final_failure(db, run, node, result)
            return
        if result.error == "provider_limit" and (node.get("optional") or node.get("on_failure")):
            self.final_failure(db, run, node, result)
            return
        if result.error == "provider_limit":
            db.execute("UPDATE nodes SET retry_at=? WHERE run_id=? AND node_id=?",
                       (time() + self.config.provider_retry_s, run_id, name))
            self.store.set_node(db, run_id, name, "quota_wait", error=result.error)
            observability.decision(self.store, db, "run", run_id, "quota", "quota_wait",
                                   node_id=name, pool=row["pool"], window="provider")
            return
        retry = node["retry"]
        if result.error in retry["on"] and row["retries"] < retry["max"]:
            db.execute("UPDATE nodes SET retries=retries+1 WHERE run_id=? AND node_id=?", (run_id, name))
            observability.decision(self.store, db, "run", run_id, "retry", "retry_scheduled", node_id=name,
                                   error_class=result.error, attempt=row["attempt"] + 1, max=retry["max"] + 1)
            self.store.set_node(db, run_id, name, "ready", error=result.error, message=result.message)
            return
        if row["kind"] == "local-llm" and result.message == "local_unavailable":
            result.error = "local_unavailable"
            self.final_failure(db, run, node, result)
            return
        routes = node["escalate"]
        if workflow.configuration and parse_json(run["inputs_json"])["configuration"] != "advanced":
            routes = []
        for index in range(row["route"] + 1, len(routes)):
            route = node["escalate"][index]
            if result.error not in route["on"]:
                continue
            if not allowed_in_mode(modes.run_mode(run), route["worker"]["kind"]):
                self.final_failure(db, run, node, Result(error="refused", message="escalation worker forbidden in run mode"))
            elif route["approval"] == "required":
                db.execute("UPDATE nodes SET pending_route=? WHERE run_id=? AND node_id=?",
                           (index, run_id, name))
                self.store.set_node(db, run_id, name, "escalation_wait", error=result.error)
                observability.decision(self.store, db, "run", run_id, "worker", "escalation_proposed",
                                       node_id=name, to=route["worker"])
            else:
                select_route(self.store, db, run, node, index)
            return
        self.final_failure(db, run, node, result)

    def final_failure(self, db, run, node, result):
        run_id, name = run["id"], node["id"]
        state = "failed"
        if node.get("on_failure") == "passthrough":
            inputs = parse_json(run["inputs_json"])
            outputs = ref_values(self.store, db, run_id, inputs, node["passthrough"])
            self.store.save_outputs(db, run_id, name, outputs, lineage_inputs=outputs.values())
            self.store.event(db, run_id, "fallback_passthrough", node_id=name, error_class=result.error)
            state = "skipped"
        self.store.set_node(db, run_id, name, state, error=result.error, message=result.message)

    def advance(self, db, run):
        run_id = run["id"]
        if run["state"] == "queued":
            db.execute("UPDATE runs SET exec_mode_at_start=COALESCE(exec_mode_at_start,?) WHERE id=?",
                       (modes.exec_mode_of_run(self.config, db, run), run_id))
            self.store.set_run(db, run_id, "running", active=True)
            run = self.store.run(db, run_id)
        workflow = Workflow(parse_json(run["template_json"]))
        inputs = parse_json(run["inputs_json"])
        node_rows = self.store.nodes(db, run_id)
        if self.exceeds_usage(db, run_id, workflow.guards):
            self.fail_guard(db, run_id, node_rows, "run usage limit exceeded")
            return
        elapsed = run["active_seconds"]
        if run["active_since"] is not None:
            elapsed += max(0, time() - run["active_since"])
        if elapsed >= workflow.guards["max_wall_minutes"] * 60:
            required_completed = all(row["state"] in REUSABLE or workflow.nodes[name].get("optional")
                                     for name, row in node_rows.items())
            if required_completed:
                for name, row in node_rows.items():
                    if row["state"] not in NODE_DONE:
                        running = self.jobs.get((run_id, name))
                        if running:
                            running[1].set()
                        self.store.set_node(db, run_id, name, "failed", error="guard", message="run wall time limit exceeded")
                self.store.set_run(db, run_id, "succeeded")
            else:
                self.fail_guard(db, run_id, node_rows, "run wall time limit exceeded")
            return

        reuse_exact = run["rework_feedback"] is not None
        forced = set(parse_json(run["forced_json"])) if reuse_exact else set()
        for name, node in workflow.nodes.items():
            row = node_rows[name]
            if row["state"] not in ("pending", "ready", "quota_wait"):
                continue
            try:
                if reuse_exact and name not in forced:
                    old = self.store.node(db, run["parent_run_id"], name)
                    self.reuse_node(db, run, name, old, exact=True)
                    node_rows[name] = self.store.node(db, run_id, name)
                    continue
                enabled = self.node_enabled(db, run_id, workflow, node, inputs, node_rows)
                if enabled is None:
                    node_rows[name] = self.store.node(db, run_id, name)
                    continue
                if node.get("optional"):
                    if not enabled:
                        self.store.set_node(db, run_id, name, "skipped")
                        node_rows[name] = self.store.node(db, run_id, name)
                        continue
                    if any(self.optional_dependency_unavailable(db, run_id, dep, node_rows[dep])
                           for dep in node["deps"]):
                        self.store.set_node(db, run_id, name, "skipped", error="dependency_skipped")
                        node_rows[name] = self.store.node(db, run_id, name)
                        continue
                selected = current_worker(row)
                if enabled and row["state"] == "pending" and "worker_from" in node:
                    producer = node_rows[node["worker_from"]]
                    if producer["state"] not in REUSABLE:
                        if producer["state"] in NODE_DONE:
                            self.store.set_node(db, run_id, name, "blocked", error="dependency_failed")
                            node_rows[name] = self.store.node(db, run_id, name)
                        continue
                    selected = current_worker(producer)
                refs = active_refs(node, enabled, selected["kind"])
                dependencies = set(node["after"])
                sources = list(refs.values())
                if enabled and node.get("on_failure"):
                    sources.extend(node["passthrough"].values())
                for ref in sources:
                    if ref == REWORK_FEEDBACK:
                        continue
                    owner, _key = ref_parts(ref, name)
                    if owner != "inputs":
                        dependencies.add(owner)
                states = [node_rows[dep]["state"] for dep in dependencies]
                if any(state in ("failed", "blocked", "cancelled") for state in states):
                    self.store.set_node(db, run_id, name, "blocked", error="dependency_failed")
                elif all(state in REUSABLE for state in states):
                    if self.schedule_node(db, run, row, workflow, node, inputs, enabled, refs, selected):
                        return
            except (Invalid, OSError) as error:
                self.store.set_node(db, run_id, name, "failed", error="bad_request", message=str(error))
            node_rows[name] = self.store.node(db, run_id, name)

        states = {row["state"] for row in node_rows.values()}
        if states <= set(NODE_DONE):
            required_failed = any(row["state"] in {"failed", "blocked"} and not workflow.nodes[name].get("optional")
                                  for name, row in node_rows.items())
            self.store.set_run(db, run_id, "failed" if required_failed else
                               "cancelled" if "cancelled" in states else "succeeded")
        elif any(row["state"] in {"running", "ready"} and (
                 row["kind"] != "job" or db.execute("""SELECT 1 FROM jobs WHERE run_id=? AND node_id=?
                     AND attempt=? AND state IN ('leased','running')""", (run_id, row["node_id"], row["attempt"])
                 ).fetchone()) for row in node_rows.values()):
            self.store.set_run(db, run_id, "running", active=True)
        elif "waiting_for_human" in states:
            self.store.set_run(db, run_id, "waiting_for_human", active="quota_wait" in states)
        else:
            self.store.set_run(db, run_id, "waiting", active="quota_wait" in states)

    def optional_dependency_unavailable(self, db, run_id, dependency, row):
        return row["state"] in {"failed", "blocked", "cancelled"} or (
            row["state"] == "skipped" and not self.store.outputs(db, run_id, dependency)
        )

    def node_enabled(self, db, run_id, workflow, node, inputs, node_rows):
        when = node["when"]
        if not workflow.enabled(node, inputs):
            return False
        if not isinstance(when, dict):
            return True
        owner, _output = ref_parts(when["artifact"], node["id"])
        state = node_rows[owner]["state"]
        if node.get("optional") and self.optional_dependency_unavailable(db, run_id, owner, node_rows[owner]):
            self.store.set_node(db, run_id, node["id"], "skipped", error="dependency_skipped")
            return None
        if state in REUSABLE:
            ref = self.store.resolve(db, run_id, inputs, when["artifact"])
            artifact = workflow.validate_artifact(ref["type"], self.store.read_artifact(db, ref["sha256"]))
            return artifact[when["field"]] is when["equals"]
        if state in NODE_DONE:
            self.store.set_node(db, run_id, node["id"], "blocked", error="dependency_failed")
        return None

    def schedule_node(self, db, run, row, workflow, node, inputs, enabled, refs, selected):
        run_id, name = run["id"], node["id"]
        if selected != current_worker(row):
            db.execute("UPDATE nodes SET kind=?, model=? WHERE run_id=? AND node_id=?",
                       (selected["kind"], selected["model"], run_id, name))
        if enabled and (not enabled_kind(self.config, selected["kind"])
                        or not allowed_in_mode(modes.run_mode(run), selected["kind"])
                        or selected["kind"] == "codex-search" and selected["model"] != LUNA):
            self.store.set_node(db, run_id, name, "failed", error="refused",
                                message="worker forbidden in run mode or search model is not Luna")
            return False
        downstream = workflow.spec.get("revision", {}).get("feedback_propagation") == "downstream"
        propagate = name == run["rerun_from"] or (
            downstream and REWORK_FEEDBACK in refs.values() and name in parse_json(run["forced_json"])
        )
        feedback = run["rework_feedback"] if propagate else None
        resolved = ref_values(self.store, db, run_id, inputs, refs, feedback=feedback or "")
        lineage = list(resolved.values())
        if isinstance(node["when"], dict) and workflow.enabled(node, inputs):
            lineage.append(self.store.resolve(db, run_id, inputs, node["when"]["artifact"]))
        if enabled and selected["kind"] == "job":
            spec = node["job"]["definition"]
            if not self.config.capability_enabled(spec["id"], spec["resources"]):
                self.store.set_node(db, run_id, name, "failed", error="refused", message="capability disabled by profile")
                return False
            resolved = gateway.resolve_job_inputs(self.store, db, node, resolved)
        if row["state"] == "pending":
            types = {kind: workflow.artifacts[kind] for kind in sorted(set(node["out"].values()))}
            definition = node
            if enabled and "style" in node and (not workflow.configuration
                                                or inputs["_configuration_module_style_pack"]):
                variant = "cloud" if is_cloud(selected["kind"]) else "local"
                _body, style_params = node["style"][variant]
                definition = {key: value for key, value in node.items() if key != "style"}
                definition["params"] = node["params"] | style_params
            elif "style" in node:
                definition = {key: value for key, value in node.items() if key != "style"}
            cache_inputs = {name: {k: v for k, v in value.items() if k != "artifact_id"}
                            if isinstance(value, dict) else value for name, value in resolved.items()}
            binding = (parse_json(run["snapshot_json"])["chat_brain"][name]
                       if selected["kind"] == CHAT_PROVIDER else selected)
            key = digest([definition, enabled, binding, cache_inputs, types])
            db.execute("UPDATE nodes SET cache_key=? WHERE run_id=? AND node_id=?", (key, run_id, name))
            if selected["kind"] not in {"job", "human-wait"} and self.reuse(db, run, name, key, lineage):
                return False
            if not enabled:
                self.store.save_outputs(db, run_id, name, resolved, lineage_inputs=lineage)
                self.store.set_node(db, run_id, name, "skipped")
                artifact_condition = isinstance(node["when"], dict)
                observability.decision(self.store, db, "run", run_id, "node", "node_skipped", node_id=name,
                                       reason="when_artifact" if artifact_condition else "when_input",
                                       detail="条件を満たさなかった" if artifact_condition else "入力でオフ")
                return False
            self.store.set_node(db, run_id, name, "ready")
        if selected["kind"] in HUMAN_KINDS:
            self.store.set_node(db, run_id, name,
                                "waiting_for_human" if selected["kind"] == "human-wait" else "waiting_approval")
            return False

        if selected["kind"] != "job" and len(self.jobs) + len(self.launch_after_commit) >= self.config.concurrency:
            return False
        if row["retry_at"] is not None and time() < row["retry_at"]:
            return False
        if "max_attempts" in node and row["attempt"] >= node["max_attempts"]:
            self.final_failure(db, run, node, Result(error="guard", message="node attempt limit reached"))
            return False
        if selected["kind"] == "job":
            gateway.enqueue(self.store, db, run, row, node, resolved, lineage, self.config)
            return False
        return self.dispatch(db, run, row, node, workflow, resolved, selected, lineage)

    def reuse(self, db, run, name, key, lineage_inputs):
        parent = run["parent_run_id"]
        if parent is None or name in parse_json(run["forced_json"]):
            return False
        old = self.store.node(db, parent, name)
        if old["state"] not in REUSABLE or old["cache_key"] != key:
            return False
        self.reuse_node(db, run, name, old, lineage_inputs=lineage_inputs)
        return True

    def reuse_node(self, db, run, name, old, *, exact=False, lineage_inputs=()):
        parent = run["parent_run_id"]
        run_id = run["id"]
        if exact:
            self.store.reuse_outputs(db, run_id, parent, name)
        else:
            self.store.save_outputs(db, run_id, name, self.store.outputs(db, parent, name, identities=True),
                                    lineage_inputs=lineage_inputs)
        db.execute("UPDATE nodes SET reused_from=?, kind=?, model=?, cache_key=? WHERE run_id=? AND node_id=?",
                   (parent, old["kind"], old["model"], old["cache_key"], run_id, name))
        db.execute(
            """INSERT INTO approvals SELECT ?, node_id, route, decision, edited_json, note, ts
               FROM approvals WHERE run_id=? AND node_id=?""", (run_id, parent, name),
        )
        self.store.set_node(db, run_id, name, old["state"],
                            error=old["error_class"] if exact else None, message=old["error_msg"] if exact else None)
        self.store.event(db, run_id, "node_reused", node_id=name, parent_run_id=parent)
        observability.decision(self.store, db, "run", run_id, "node", "node_reused", node_id=name, parent_run_id=parent)

    def fail_guard(self, db, run_id, rows, message):
        for name, row in rows.items():
            if row["state"] not in NODE_DONE:
                self.store.set_node(db, run_id, name, "failed", error="guard", message=message)
        gateway.request_cancel(self.store, db, run_id)
        self.store.set_run(db, run_id, "failed", error="guard")
        for (job_run, _name), (_future, stop) in self.jobs.items():
            if run_id == job_run:
                stop.set()
        for (job_run, _name), _attempt_dir, _request, stop in self.launch_after_commit:
            if run_id == job_run:
                stop.set()

    @staticmethod
    def budget(db, run_id):
        row = db.execute(
            """SELECT COALESCE(SUM(CASE WHEN u.cloud THEN u.calls ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN u.kind='local-llm'
                 THEN COALESCE(u.in_tok, 0) + COALESCE(u.out_tok,
                      CASE WHEN n.state='running' AND n.attempt=u.attempt
                           THEN u.reserved_tokens ELSE 0 END)
                 ELSE 0 END), 0)
               FROM usage u JOIN nodes n USING(run_id,node_id) WHERE run_id=?""", (run_id,),
        ).fetchone()
        return tuple(row)

    def exceeds_usage(self, db, run_id, guards):
        calls, tokens = self.budget(db, run_id)
        return calls > guards["max_cloud_calls"] or tokens > guards.get("max_local_tokens", tokens)

    def dispatch(self, db, run, row, node, workflow, resolved, selected, lineage):
        run_id, name = run["id"], node["id"]
        kind = selected["kind"]
        if not enabled_kind(self.config, kind) or not allowed_in_mode(modes.run_mode(run), kind):
            self.store.set_node(db, run_id, name, "failed", error="refused")
            return False
        quota = node["quota"]
        pool = quota_pool(quota["pool"] if quota else "auto", selected)
        calls = quota["calls"] if quota else 1
        cloud = is_cloud(kind)
        used_calls, used_tokens = self.budget(db, run_id)
        if cloud and used_calls + calls > workflow.guards["max_cloud_calls"]:
            if node.get("optional") or node.get("on_failure"):
                self.final_failure(db, run, node, Result(error="guard", message="run cloud call limit exceeded"))
                return False
            self.fail_guard(db, run_id, self.store.nodes(db, run_id), "run cloud call limit exceeded")
            return True
        tokens = 0
        if kind == "local-llm" and "max_local_tokens" in workflow.guards:
            tokens = workflow.guards["max_local_tokens"] - used_tokens
            if tokens <= 0:
                pending = db.execute(
                    """SELECT 1 FROM usage u JOIN nodes n USING(run_id,node_id)
                       WHERE u.run_id=? AND u.reserved_tokens>0 AND u.wall_ms IS NULL
                         AND n.state='running' AND n.attempt=u.attempt""", (run_id,),
                ).fetchone()
                if pending:
                    return False
                self.fail_guard(db, run_id, self.store.nodes(db, run_id), "run local token limit reached")
                return True
            tokens = min(tokens, node["params"].get("max_tokens", tokens))
        wait = workflow_wait(db, self.config, pool) if pool else None
        if wait:
            if row["state"] != "quota_wait":
                self.store.set_node(db, run_id, name, "quota_wait")
                observability.decision(self.store, db, "run", run_id, "quota", "quota_wait", node_id=name,
                                       pool=pool, window=wait)
            return False
        attempt = row["attempt"] + 1
        attempt_dir = self.store.root / "runs" / run_id / name / str(attempt)
        request = self.request(db, workflow, run, node, selected, resolved, attempt, attempt_dir, tokens)
        db.execute(
            """UPDATE nodes SET attempt=?, pool=?, retry_at=NULL, started_at=COALESCE(started_at, ?)
               WHERE run_id=? AND node_id=?""", (attempt, pool, time(), run_id, name),
        )
        real = request["fake"] is None
        model = request["params"].get("model") or (self.config.strata_model if real and kind == "local-llm" else None)
        provider = request["brain"]["provider"] if kind == CHAT_PROVIDER else provider_name(kind, self.config)
        db.execute(
            """INSERT INTO usage(ts,run_id,node_id,attempt,pool,kind,provider,model,calls,cloud,reserved_tokens)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (time(), run_id, name, attempt, pool, kind, provider if real else "fake", model,
             calls, int(cloud), tokens),
        )
        self.store.set_node(db, run_id, name, "running")
        identities = list(dict.fromkeys(value["artifact_id"] for value in lineage
                                        if isinstance(value, dict) and "artifact_id" in value))
        style = None
        if "style_sha" in request["params"]:
            params = request["params"]
            pack, version = params["style_pack"].rsplit("@v", 1)
            style = {"pack": pack, "version": int(version), "excluded": params["style_excluded"]}
            observability.decision(self.store, db, "run", run_id, "style", "style_resolved", node_id=name, **style)
        evidence = None
        if cloud:
            frozen = parse_json(run["snapshot_json"] or "{}").get("delegation", {})
            prompt, _ = guarded_prompt(request, registered_extensions(self.config))
            meta = egress.payload_metadata(prompt)
            reason = ("auto_router" if frozen.get("router") else "explicit_at") if frozen else (
                "escalation" if row["route"] >= 0 else "workflow_node")
            evidence = {"kind": kind, "model": model, "meta": meta,
                        "origin": run["origin_kind"] or "workflow", "chat_id": run["chat_id"],
                        "turn_id": run["chat_turn_id"],
                        "reason": reason,
                        "tool": frozen.get("tool"), "chat_mode": frozen.get("chat_mode"),
                        "parts": frozen.get("payload_parts", egress.part_metadata(
                            [{"part": "prompt", "text": prompt, "truncated": False}])),
                        "screening": [{"rule": rule, "class": "review", "action": "approved"}
                                      for rule in frozen.get("screening", ())],
                        "approval_id": frozen.get("approval_id")}
            if kind == CHAT_PROVIDER:
                evidence["destination"] = provider
            if frozen:
                evidence["meta"] = {key: frozen[key] for key in meta}
        db.execute("""INSERT INTO run_attempt_trace(run_id,node_id,attempt,inputs_json,style_json,egress_json)
                      VALUES (?,?,?,?,?,?)""",
                   (run_id, name, attempt, encode(identities), encode(style), encode(evidence) if evidence else None))
        parents = [artifacts.record(db, identity) for identity in identities]
        if cloud and any(item is not None and item["sensitivity"] != "normal" for item in parents):
            result = Result(error="refused", message="artifact_private_to_cloud")
            self.finish(db, run, self.store.node(db, run_id, name), workflow, result)
            self.record_usage(db, self.store.node(db, run_id, name), Result(
                error=result.error, message=result.message, usage={"calls": 0, "provider": provider}))
            db.execute("""UPDATE run_attempt_trace SET refused=1,finished_at=? WHERE run_id=? AND node_id=? AND attempt=?""",
                       (time(), run_id, name, attempt))
            return False
        if "style_sha" in request["params"]:
            params = request["params"]
            self.store.event(db, run_id, "style_rendered", node_id=name, attempt=attempt,
                             style_pack=params["style_pack"], style_sha=params["style_sha"],
                             style_excluded=params["style_excluded"])
        stop = Event()
        # Launch only after the transaction has committed the attempt identity and reservation.
        self.launch_after_commit.append(((run_id, name), attempt_dir, request, stop))
        return False

    def request(self, db, workflow, run, node, selected, resolved, attempt, attempt_dir, tokens):
        params = node["params"].copy()
        params.pop("model", None)
        if selected["model"] is not None:
            params["model"] = selected["model"]
        elif selected["kind"] == "local-llm" and run["snapshot_json"]:
            params["model"] = parse_json(run["snapshot_json"])["local_model"]
        if tokens:
            params["max_tokens"] = tokens
        values, records = {}, []
        if "style" in node and (not workflow.configuration or
                                parse_json(run["inputs_json"]).get("_configuration_module_style_pack")):
            variant = "cloud" if is_cloud(selected["kind"]) else "local"
            values["style"], style_params = node["style"][variant]
            params.update(style_params)
        elif "style" in node:
            params.pop("style_pack", None)
            values["style"] = ""
        if workflow.configuration and selected["kind"] == "program":
            params["offline"] = True
        for name, value in resolved.items():
            if isinstance(value, dict) and {"sha256", "type"} <= value.keys():
                body = self.store.read_artifact(db, value["sha256"])
                artifact = workflow.validate_artifact(value["type"], body)
                # Binary inputs are staged as files, never expanded into cloud text prompts.
                values[name] = artifact if not isinstance(artifact, bytes) else ""
                path = self.store.artifact_path(db, value["sha256"])
                records.append({"name": name, "path": str(path), **{key: value[key] for key in ("type", "sha256")}})
            else:
                values[name] = value
                records.append({"name": name, "type": "input", "value": value})

        def substitute(match):
            value = values[match[1]]
            return value if isinstance(value, str) else encode(value)

        outputs = []
        for name, kind in node["out"].items():
            definition = workflow.artifacts[kind]
            outputs.append({"name": name, "type": kind, "base": definition["base"],
                            "schema": definition.get("schema"),
                            "schema_path": str(attempt_dir / f"{name}.schema.json")
                            if "schema" in definition else None})
        fake = parse_json(run["fake_json"])
        plan = None
        if fake is not None:
            node_plan = fake.get(node["id"], {})
            overrides = node_plan.get("attempts", {}).get(str(attempt), {})
            plan = {key: value for key, value in node_plan.items() if key != "attempts"} | overrides
        request = {
            "protocol": PROTOCOL, "run_id": run["id"], "node_id": node["id"], "attempt": attempt,
            "kind": selected["kind"], "params": params, "mode": modes.run_mode(run),
            "prompt": PLACEHOLDER.sub(substitute, node["prompt"] or ""), "inputs": records,
            "outputs": outputs, "scratch_dir": str(attempt_dir / "scratch"),
            "out_dir": str(attempt_dir / "out"), "timeout_s": node["timeout_s"],
            "fake": plan, "runner_pid": os.getpid(),
        }
        if selected["kind"] == CHAT_PROVIDER:
            request["brain"] = parse_json(run["snapshot_json"])["chat_brain"][node["id"]]
        if is_cloud(selected["kind"]):
            request["mode_db"] = str(self.store.db_path.resolve())
        else:
            request["mode"] = modes.exec_mode_of_run(self.config, db, run)
        if run["origin_kind"] == "delegation":
            request.update(delegation=True, egress_payload_sha=run["egress_payload_sha"], inputs=[])
            record = db.execute("""SELECT content_sha FROM artifact_records WHERE type='egress_payload'
                                  AND source_run_id=? AND source_turn_id=? AND sensitivity='private'""",
                                (run["id"], run["chat_turn_id"])).fetchone()
            try:
                if record is None:
                    raise Invalid("missing egress payload")
                body = self.store.read_artifact(db, record["content_sha"])
                saved = parse_json(body)
                request["prompt"] = platform.request_prompt(workflow, saved["parts"])["prompt"]
                rendered, _ = guarded_prompt(request, registered_extensions(self.config))
                if (egress.sha(body.decode()) != record["content_sha"] or rendered != saved["prompt"]
                        or egress.sha(rendered) != run["egress_payload_sha"]):
                    raise Invalid("mismatched egress payload")
            except (Invalid, OSError, ValueError, KeyError, TypeError, StopIteration):
                request.update(payload_invalid=True, prompt="")
        return request
