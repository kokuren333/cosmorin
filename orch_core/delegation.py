# SPDX-License-Identifier: Apache-2.0
"""One-turn delegation using the ordinary workflow runner."""

from time import time
from uuid import uuid4

from . import artifacts, egress, modes, observability, platform
from .adapter import CLOUD_MODELS
from .chat_brain import CompletionHTTPError
from .providers import AdapterError, guarded_prompt, egress_pattern
from .registry import Registry, RegistryError, snapshot
from .router import audit as router_audit
from .router.capabilities import CAPABILITIES
from .router.guard import require_execution
from .schema import Invalid, encode, parse_json, validate
from .store import RUN_DONE
from .template import Workflow, digest

WITHDRAWN = object()

BRIEF_SCHEMA = {
    "type": "object", "required": ["brief"], "additionalProperties": False,
    "properties": {"brief": {"type": "string", "maxLength": 1500}},
}
QUERY_RETRY_GUIDANCE = (
    ' Return exactly one JSON object with the string keys "query" and "why". '
    'Use only a short search phrase and a short reason. Omit Markdown, tool calls, and any text outside the object.'
)
QUERY_RETRY_BACKOFF_S = 0.25
QUERY_RETRY_TIMEOUT_S = 15


class Delegation:
    def __init__(self, chat):
        self.chat = chat
        self.store = chat.store
        self.config = chat.config
        self.registry = Registry(chat.config, chat.store)

    def destination(self, db, ref):
        tool = ref["id"]
        configured = getattr(self.config, "delegation_tools", {}).get(tool)
        if configured is None:
            raise RegistryError(409, "delegation_unavailable")
        try:
            workflow, row = self.registry.resolve(f"delegate-{tool}", db=db, render_style=False)
        except RegistryError as error:
            raise RegistryError(409, "delegation_unavailable") from error
        model = ref.get("model", configured["model"])
        if model not in CLOUD_MODELS[configured["kind"]]:
            raise RegistryError(422, "delegation_model_not_allowed")
        selected = configured | {"model": model, "tool": tool,
                                 "model_source": "input" if "model" in ref else "role_default"}
        if tool == "search" and selected["timeout_s"] is None:
            selected["timeout_s"] = self.config.chat_search_timeout_s
        return selected, platform.deployed_workflow(workflow, selected), row

    def note(self, db, turn, code, **params):
        observability.decision(self.store, db, "chat", turn, "delegation", code, **params)

    def requirements(self, db, chat_id, ref, text, refs, mode, *, origin="explicit"):
        if mode == "secret":
            raise RegistryError(409, "delegation_unavailable_in_secret")
        if origin == "auto_router" and ref["id"] != CAPABILITIES["web_research"].tool:
            raise RegistryError(409, "delegation_unavailable")
        selected, workflow, row = self.destination(db, ref)
        if len(text) > 8000 and ref["id"] != "search":
            raise RegistryError(422, "instruction_too_long")
        payload = workflow.spec["delegation"]["payload"]
        if refs and payload["attachments"] == "deny":
            raise RegistryError(422, "delegation_attachments_not_allowed")
        if ref.get("context_brief") and payload["context_brief"] == "deny":
            raise RegistryError(422, "delegation_context_brief_not_allowed")
        target = None
        if ref["id"] == "review" and not refs:
            target = db.execute("""SELECT content FROM chat_messages
                                   WHERE chat_id=? AND role='assistant' AND superseded_by IS NULL
                                   ORDER BY rowid DESC LIMIT 1""", (chat_id,)).fetchone()
            if target is None:
                raise RegistryError(422, "review_target_missing")
        return selected, workflow, row, target["content"] if target else None

    def local_part(self, job, turn, messages, name, schema, instruction):
        self.chat.emit(turn, "phase", phase="query_gen" if name == "query" else "context_brief")
        try:
            text, _, finish, _, _ = self.chat.complete(
                job, [{"role": "system", "content": instruction}, *messages], trace_turn=turn,
                schema=schema, schema_name=name)
        except CompletionHTTPError as error:
            # Strata rejects a non-streaming completion that it cannot validate with 502.
            if name != "query" or error.status != 502:
                raise
            job.stop.wait(QUERY_RETRY_BACKOFF_S)
            job.check()
            text, _, finish, _, _ = self.chat.complete(
                job, [{"role": "system", "content": instruction + QUERY_RETRY_GUIDANCE}, *messages],
                trace_turn=turn, schema=schema, schema_name=name, timeout_s=QUERY_RETRY_TIMEOUT_S, temperature=0.0)
        try:
            value = parse_json(text)
            validate(value, schema)
            value = value[name].strip()
            if finish != "stop" or not value:
                raise Invalid("empty or unfinished local result")
            return value
        except (Invalid, KeyError, ValueError):
            raise AdapterError("failed", f"{name}_generation_failed") from None

    def prepare_auto(self, job, chat_id, turn_id, decision, resolved, context, messages):
        require_execution()
        ref = {"type": "tool", "id": CAPABILITIES[decision["capability"]].tool}
        try:
            with self.store.connection(write=True) as db:
                job.check()
                turn = self.chat.turn(db, chat_id, turn_id)
                if turn["finished_at"] is not None or turn["delegate_run_id"]:
                    return WITHDRAWN
                chat = self.chat.chat(db, chat_id)
                current = modes.effective_chat_mode(self.config, chat)
                if current == "manual":
                    return self.withdraw(db, turn_id, decision, "mode_changed")
                if current != "secret" and self.chat.router_mode()[0] != "active":
                    return self.withdraw(db, turn_id, decision, "router_disabled")
                # The final payload screen records Secret refusals even if the floor
                # changes after routing. The query generator stays local.
                selection = self.requirements(db, chat_id, ref, messages[-1]["content"], resolved,
                                              "auto", origin="auto_router")
                selected = selection[0]
                self.note(db, turn_id, "delegation_requested", tool=ref["id"], source="auto_router",
                          model=selected["model"], model_source=selected["model_source"])
            result = self.prepare(job, chat_id, turn_id, ref, resolved, context, messages, selection,
                                  origin="auto_router", router_decision=decision)
            if result is WITHDRAWN:
                self.store.unlink_deleted_artifacts()
            return result
        except (RegistryError, AdapterError, OSError):
            with self.store.connection(write=True) as db:
                job.check()
                return self.withdraw(db, turn_id, decision, "delegation_unavailable")

    def is_auto_run(self, run_id):
        with self.store.connection() as db:
            run = self.store.run(db, run_id)
            frozen = parse_json(run["snapshot_json"] or "{}").get("delegation", {})
            return bool(frozen.get("router"))

    def withdraw(self, db, turn_id, decision, reason):
        changed = db.execute("""UPDATE router_decisions SET action='withdrawn',withdraw_reason=?
                                WHERE id=? AND turn_id=? AND state='done' AND action='none'""",
                             (reason, decision["id"], turn_id)).rowcount
        if changed:
            self.note(db, turn_id, "auto_delegation_withdrawn", reason=reason)
        return WITHDRAWN

    def prepare(self, job, chat_id, turn_id, ref, resolved, context, messages, selection, *,
                origin="explicit", router_decision=None):
        require_execution()
        from .chat import QUERY_SCHEMA

        auto = origin == "auto_router"

        selected, workflow, version, target = selection
        tool = selected["tool"]
        payload = workflow.spec["delegation"]["payload"]
        parts = [{"part": "profile", "text": self.config.delegation_profile, "truncated": False}]
        if payload["query_from_conversation"]:
            query = self.local_part(job, turn_id, messages, "query", QUERY_SCHEMA,
                                    "Generate one public web search query from this conversation. "
                                    "Keep private information out of the query. Return the requested JSON.")
            parts.append({"part": "query", "text": query, "truncated": False})
        else:
            parts.append({"part": "instruction", "text": messages[-1]["content"], "truncated": False})
            truncated = {item["id"]: item["truncated"] for item in resolved}
            for item in context:
                parts.append({"part": f"attachment:{item['id']}", "ref": item["id"], "label": item["label"],
                              "text": item["content"], "truncated": truncated[item["id"]]})
            if target is not None:
                parts.append({"part": "review_target", "text": target[:16000], "truncated": len(target) > 16000})
            if ref.get("context_brief"):
                brief = self.local_part(job, turn_id, messages, "brief", BRIEF_SCHEMA,
                                        "Summarize only the context needed for the current request in 1500 characters. "
                                        "Do not quote conversation history or include names, addresses, IDs or paths.")
                parts.append({"part": "context_brief", "text": brief, "truncated": False})

        request = platform.request_prompt(workflow, parts)
        prompt, _ = guarded_prompt(request)
        meta = egress.payload_metadata(prompt)
        deny = egress_pattern(self.config, prompt, delegation=True)
        hits = egress.review_matches(self.config, prompt) if not deny else []
        rules = sorted({item["rule"] for item in hits})
        part_summary = egress.part_metadata(parts)
        with self.store.connection(write=True) as db:
            job.check()
            chat = self.chat.chat(db, chat_id)
            turn = self.chat.turn(db, chat_id, turn_id)
            current_mode = modes.effective_chat_mode(self.config, chat, turn_mode=None if auto else turn["chat_mode"])
            if auto and current_mode == "manual":
                return self.withdraw(db, turn_id, router_decision, "mode_changed")
            if current_mode == "secret":
                deny = "secret_mode"
            self.note(db, turn_id, "payload_minimized", parts=part_summary, total_chars=meta["payload_chars"])
            self.note(db, turn_id, "egress_screened", deny=[deny] if deny else [], review=rules)
            if deny:
                self.audit(db, {"chat_id": chat_id, "turn_id": turn_id, "destination": selected,
                               "meta": meta, "parts": part_summary, "mode": current_mode},
                           "refused", origin=origin, screening=[{"rule": deny, "class": "deny", "action": "refused"}])
                self.note(db, turn_id, "egress_refused", rule=deny)
                self.store.emit(db, "chat", turn_id, "tool_error", **{"class": "egress_refused", "rule": deny})
                if auto:
                    return self.withdraw(db, turn_id, router_decision,
                                         "secret_mode" if deny == "secret_mode" else "egress_refused")
                raise_after_commit = "egress_refused"
            else:
                raise_after_commit = None
                reasons = self.approval_reasons(db, chat, current_mode, parts, rules)
                if auto and reasons:
                    return self.withdraw(db, turn_id, router_decision, "approval_required")
                record = artifacts.add_record(
                    db, lineage=f"chat:{turn_id}:egress", kind="egress_payload", media="application/json",
                    label="外部へ送る内容", sha=self.store.put_artifact(db, encode({"parts": parts, "prompt": prompt}).encode()),
                    source_kind="chat", mode="normal", classified="private", created_at=time(), chat=chat_id, turn=turn_id)
                params = {"chat_id": chat_id, "turn_id": turn_id, "destination": selected, "mode": current_mode,
                          "meta": meta, "parts": part_summary, "rules": rules, "reasons": reasons,
                          "payload_id": record["id"], "payload_blob_sha": record["content_sha"],
                          "version": version["version"], "definition_sha": version["definition_sha"]}
                if tool == "search" and not reasons:
                    params["query"] = query
                if reasons:
                    self.request_approval(db, turn, params)
                    return None
                return self.make_run(db, turn, params, record, workflow, version,
                                     origin=origin, router_decision=router_decision)
        if raise_after_commit:
            raise AdapterError("refused", raise_after_commit)
        return None

    def approval_reasons(self, db, chat, mode, parts, rules):
        names = {part["part"] for part in parts}
        reasons = set()
        if rules:
            reasons.add("screen_review")
        if chat["private_taint"] and egress.CONVERSATION_PARTS & names:
            reasons.add("private_taint")
        if egress.daily_calls(db, time(), reservations=True) >= self.config.chat_daily_calls:
            reasons.add("budget")
        gates = set(self.config.egress_approval.get(mode, ())) | set(self.config.egress_approval.get("floor", ()))
        if mode == "manual":
            gates.update(("attachments", "context_brief", "review_target"))
        if "attachments" in gates and any(name.startswith("attachment:") for name in names):
            reasons.add("attachments")
        return sorted(reasons | (names & gates & {"context_brief", "review_target"}))

    @staticmethod
    def approval_hash(params, mode):
        selected = params["destination"]
        return digest([params["meta"]["payload_sha"], egress.provider(selected["kind"]),
                       selected["kind"], selected["model"], mode, params["turn_id"] if "budget" in params["reasons"] else None])

    def request_approval(self, db, turn, params):
        now, identity = time(), f"pa_{uuid4().hex}"
        kind = "delegation_budget" if params["reasons"] == ["budget"] else "egress_send"
        db.execute("""INSERT INTO policy_approvals(id,kind,target_type,target_id,target_hash,params_json,
                      state,requested_by,created_at,expires_at) VALUES (?,?,'chat_turn',?,?,?,'pending','owner',?,?)""",
                   (identity, kind, turn["id"], self.approval_hash(params, params["mode"]), encode(params),
                    now, now + self.config.egress_ttl_minutes * 60))
        db.execute("UPDATE artifact_records SET approval_id=? WHERE id=?", (identity, params["payload_id"]))
        db.execute("UPDATE chat_turns SET state='waiting_approval' WHERE id=?", (turn["id"],))
        self.note(db, turn["id"], "egress_approval_required", reasons=params["reasons"], approval_id=identity)
        self.store.emit(db, "chat", turn["id"], "approval_requested", kind=kind, approval_id=identity)
        self.store.emit(db, "chat", turn["id"], "egress_approval", approval_id=identity, state="pending")

    def make_run(self, db, turn, params, record, workflow, version, *, origin="explicit", router_decision=None):
        require_execution()
        auto = origin == "auto_router"
        now = time()
        if auto:
            reason = None
            current_mode = modes.effective_chat_mode(self.config, self.chat.chat(db, turn["chat_id"]))
            if current_mode == "secret":
                reason = "secret_mode"
                self.audit(db, params | {"mode": current_mode}, "refused", origin=origin,
                           screening=[{"rule": reason, "class": "deny", "action": "refused"}])
            elif current_mode != "auto":
                reason = "mode_changed"
            elif self.chat.router_mode()[0] != "active":
                reason = "router_disabled"
            elif (turn["finished_at"] is not None or turn["delegate_run_id"]
                  or not router_audit.fire_allowed(db, now, self.config)):
                reason = "quota_race"
            if reason:
                db.execute("DELETE FROM artifact_records WHERE id=?", (record["id"],))
                self.store.queue_unreferenced(db, [record["content_sha"]])
                return self.withdraw(db, turn["id"], router_decision, reason)
        if turn["delegate_run_id"]:
            raise RegistryError(409, "delegation_per_turn_exceeded")
        selected = params["destination"]
        initial = snapshot(self.config, workflow, {}, "normal", version)
        initial["delegation"] = {key: selected[key] for key in ("tool", "role", "model_source")}
        initial["delegation"].update(payload_parts=params["parts"], chat_mode=params["mode"],
                                     router=router_decision["id"] if auto else None,
                                     approval_id=record["approval_id"], screening=params["rules"],
                                     payload_blob_sha=params["payload_blob_sha"],
                                     **params["meta"])
        anchor = db.execute("SELECT id FROM chat_messages WHERE turn_id=? AND role='user' ORDER BY rowid DESC LIMIT 1",
                            (turn["id"],)).fetchone()["id"]
        run_id = self.store.create(
            workflow, {}, "normal", None, config=self.config, snapshot=initial, version_row=version,
            origin={"chat_id": turn["chat_id"], "after_message_id": anchor}, origin_kind="delegation",
            chat_turn_id=turn["id"], egress_payload_sha=params["meta"]["payload_sha"], db=db)
        db.execute("UPDATE artifact_records SET source_run_id=? WHERE id=?", (run_id, record["id"]))
        db.execute("UPDATE chat_turns SET delegate_run_id=?,state='running' WHERE id=?", (run_id, turn["id"]))
        if auto:
            db.execute("UPDATE chat_turns SET delegation_tool=? WHERE id=?", (selected["tool"], turn["id"]))
            db.execute("INSERT INTO router_fire_log VALUES (?,?,?,?)",
                       (router_decision["id"], now, egress.day(now), router_decision["capability"]))
            db.execute("UPDATE router_decisions SET action='fire',delegate_run_id=? WHERE id=?",
                       (run_id, router_decision["id"]))
            self.note(db, turn["id"], "auto_delegation_fired", tool=selected["tool"],
                      capability=router_decision["capability"], reason=", ".join(router_decision["reason_codes"]))
        self.store.emit(db, "chat", turn["id"], "delegation_state", run_id=run_id, tool=selected["tool"], state="queued")
        if selected["tool"] == "search":
            self.store.emit(db, "chat", turn["id"], "tool_call_started", run_id=run_id, call_id=run_id,
                            tool="web_search", query=params.get("query", ""))
        observability.decision(self.store, db, "run", run_id, "worker", "worker_selected",
                               kind=selected["kind"], model=selected["model"], source=selected["model_source"])
        return run_id

    def audit(self, db, params, outcome, *, approval_id=None, screening=(), origin="explicit"):
        dest = params["destination"]
        return egress.log(db, meta=params["meta"], kind=dest["kind"], model=dest["model"], outcome=outcome,
                          origin="delegation", reason="auto_router" if origin == "auto_router" else "explicit_at",
                          chat_id=params["chat_id"], turn_id=params["turn_id"],
                          tool=dest["tool"], chat_mode=params["mode"], parts=params["parts"], screening=screening,
                          approval_id=approval_id)

    def pending(self, db, turn):
        return db.execute("""SELECT * FROM policy_approvals WHERE target_type='chat_turn'
                             AND target_id=? AND state='pending'""", (turn,)).fetchone()

    def discard(self, db, row, state, *, actor="platform", reason=None):
        params = parse_json(row["params_json"])
        if reason:
            params["reason"] = reason
        db.execute("""UPDATE policy_approvals SET state=?,params_json=?,decided_at=?,decided_by=? WHERE id=?""",
                   (state, encode(params), time(), actor, row["id"]))
        records = self.remove_payloads(db, "approval_id", row["id"])
        if params.get("payload_blob_sha"):
            self.store.queue_unreferenced(db, [params["payload_blob_sha"]])
        self.audit(db, params, "cancelled", approval_id=row["id"])
        self.store.emit(db, "chat", row["target_id"], "egress_approval", approval_id=row["id"], state=state)
        self.chat.fail(db, row["target_id"], "cancelled", reason=reason or state)
        return records

    def remove_payloads(self, db, column, identity):
        condition = {"approval_id": "approval_id=?", "source_chat_id": "source_chat_id=?",
                     "source_run_id": "source_run_id=?"}[column]
        rows = db.execute(f"DELETE FROM artifact_records WHERE type='egress_payload' AND {condition} "
                          "RETURNING content_sha", (identity,)).fetchall()
        self.store.queue_unreferenced(db, [row["content_sha"] for row in rows])
        return bool(rows)

    def expire(self, db, now):
        rows = db.execute("""SELECT * FROM policy_approvals WHERE target_type='chat_turn'
                             AND state='pending' AND expires_at<=?""", (now,)).fetchall()
        for row in rows:
            self.discard(db, row, "expired")
        return bool(rows)

    def maintain(self, *, prune=False):
        with self.store.connection(write=True) as db:
            removed = self.expire(db, time())
            if prune:
                rows = db.execute("""DELETE FROM artifact_records AS a WHERE a.type='egress_payload'
                                    AND a.source_run_id IS NULL AND NOT EXISTS
                                    (SELECT 1 FROM policy_approvals p WHERE p.id=a.approval_id AND p.state='pending')
                                    RETURNING content_sha""").fetchall()
                self.store.queue_unreferenced(db, [row["content_sha"] for row in rows])
                egress.prune(db, self.config, time())
                removed = True
        if removed:
            self.store.unlink_deleted_artifacts()

    def approval_view(self, db, row):
        result = self.registry.approval_view(row)
        dest = result["destination"]
        result.update(provider=egress.provider(dest["kind"]), model=dest["model"], tool=dest["tool"],
                      payload_art_id=result["payload_id"], total_chars=result["meta"]["payload_chars"],
                      screening=[{"rule": rule, "class": "review"} for rule in result["rules"]])
        if row["state"] != "pending":
            return result
        record = artifacts.record(db, result["payload_id"])
        if record:
            try:
                body = self.store.read_artifact(db, record["content_sha"])
                saved = parse_json(body)
                prompt = saved["prompt"]
                if (egress.sha(body.decode()) == record["content_sha"] and
                        egress.sha(prompt) == result["meta"]["payload_sha"]):
                    labels = {part["part"]: part["label"] for part in saved["parts"] if "label" in part}
                    for part in result["parts"]:
                        if part["part"] in labels:
                            part["label"] = labels[part["part"]]
                    result.update(preview=prompt, highlights=egress.review_matches(self.config, prompt))
                    result["preview_open"] = bool(result["highlights"] or "private_taint" in result["reasons"])
            except (Invalid, OSError, ValueError, TypeError, KeyError):
                pass
        return result

    def decide(self, identity, action, target_hash):
        error, resume = None, None
        with self.store.connection(write=True) as db:
            row = self.registry.approval_row(db, identity)
            if row["state"] == "expired" or row["state"] == "pending" and row["expires_at"] <= time():
                if row["state"] == "pending":
                    self.discard(db, row, "expired")
                error = RegistryError(410, "approval_expired")
            elif row["state"] != "pending":
                error = RegistryError(409, "approval_stale")
            elif target_hash != row["target_hash"]:
                self.discard(db, row, "stale", reason="approval_stale")
                error = RegistryError(409, "approval_stale")
            elif action in ("reject", "edit"):
                self.discard(db, row, "rejected", actor="owner", reason=action)
            else:
                params = parse_json(row["params_json"])
                chat = self.chat.chat(db, params["chat_id"])
                turn = self.chat.turn(db, params["chat_id"], row["target_id"])
                current = modes.effective_chat_mode(self.config, chat, turn_mode=turn["chat_mode"])
                record = artifacts.record(db, params["payload_id"])
                selected = params["destination"]
                try:
                    workflow, version = self.registry.resolve(f"delegate-{selected['tool']}", params["version"],
                                                               db=db, render_style=False)
                except RegistryError:
                    version = None
                if (current == "secret" or self.approval_hash(params, current) != target_hash or record is None or
                        version is None or version["definition_sha"] != params["definition_sha"] or
                        record["approval_id"] != identity or
                        "budget" not in params["reasons"] and
                        egress.daily_calls(db, time(), reservations=True) >= self.config.chat_daily_calls):
                    self.discard(db, row, "stale", reason="approval_stale")
                    error = RegistryError(409, "approval_stale")
                else:
                    run_id = self.make_run(db, turn, params, record, platform.deployed_workflow(workflow, selected), version)
                    db.execute("""UPDATE policy_approvals SET state='approved',decided_by='owner',decided_at=?,
                                  result_json=? WHERE id=?""", (time(), encode({"run_id": run_id}), identity))
                    self.note(db, turn["id"], "egress_approved", approval_id=identity)
                    self.store.emit(db, "chat", turn["id"], "egress_approval", approval_id=identity, state="approved")
                    resume = (params["chat_id"], turn["id"], run_id)
        self.store.unlink_deleted_artifacts()
        if error:
            raise error
        if resume:
            self.chat.resume_delegation(*resume)


def result_view(store, db, run):
    workflow = Workflow(parse_json(run["template_json"]))
    metadata = workflow.spec["delegation"]
    present = metadata["present"]
    node, = workflow.nodes
    entries = store.outputs(db, run["id"], node, identities=True)
    primary = entries.get(present["primary_output"])
    if primary:
        observed = db.execute("SELECT calls,wall_ms FROM usage WHERE run_id=? ORDER BY attempt DESC LIMIT 1",
                              (run["id"],)).fetchone()
        content = store.read_artifact(db, primary["sha256"]).decode()
        stats = None
        if metadata["tool"] in {"search", "codex"} and (source := entries.get("sources", entries.get("findings"))):
            from .chat import normalize_findings, sources
            findings = parse_json(store.read_artifact(db, source["sha256"]))
            stats = sources(normalize_findings(findings["query"], findings))
        return {"run_id": run["id"], "tool": metadata["tool"], "present": present, "primary": primary,
                "content": content, "model": workflow.nodes[node]["params"]["model"], "sources": stats,
                "query": parse_json(content)["query"] if metadata["tool"] == "search" else None,
                "usage": dict(observed) if observed else None, "created_at": run["created_at"],
                "finished_at": run["finished_at"]}
    return None
