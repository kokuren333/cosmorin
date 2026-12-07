# SPDX-License-Identifier: Apache-2.0
"""Platform-owned delegation workflows and their release manifest."""

from copy import deepcopy
import logging
from pathlib import Path
import tomllib
from time import time
from uuid import uuid4

from .adapter import CLOUD_MODELS
from hashlib import sha256
from .egress import provider
from .schema import Invalid, encode
from .template import PLACEHOLDER, Workflow

ROOT = Path(__file__).resolve().parents[1] / "platform/delegations"
LOG = logging.getLogger(__name__)
TOOLS = {
    "search": ("codex-search", "research", "low", "根拠を検索", "検索", "search", "検索語だけを送ります"),
    "codex": ("codex-exec", "research", "medium", "複数ステップで調査", "調査", "globe", "指示と添付を送ります"),
    "claude": ("claude-write", "reasoning", "medium", "相談", "相談", "at", "指示と添付を送ります"),
    "write": ("claude-write", "writing", "medium", "文章を書く", "執筆", "pencil", "指示と添付を送ります"),
    "review": ("claude-write", "audit", "high", "検査・講評", "レビュー", "check-circle", "対象と観点を送ります"),
}
MODEL_LABELS = {"gpt-6-luna": "Luna", "gpt-6.2-sol": "Sol", "haiku": "Haiku", "sonnet": "Sonnet", "opus": "Opus"}
PART_INPUTS = {"instruction", "attachments", "context_brief", "query"}


def validate(raw, nodes, inputs, *, platform):
    metadata = raw.get("delegation")
    if not platform:
        if "delegation" in raw:
            raise Invalid("delegation_section_not_allowed")
        return
    if not isinstance(metadata, dict) or set(metadata) != {"tool", "role", "payload", "present"}:
        raise Invalid("invalid delegation section")
    tool, role, payload, present = (metadata[key] for key in ("tool", "role", "payload", "present"))
    if not isinstance(tool, str) or tool not in TOOLS or role != TOOLS[tool][1] or raw["id"] != f"delegate-{tool}":
        raise Invalid("invalid delegation tool or role")
    if len(nodes) != 1:
        raise Invalid("delegation requires exactly one node")
    node = next(iter(nodes.values()))
    if ("styles" in raw or "style" in node or "style_pack" in node["params"]
            or "style_pack" in encode(raw)):
        raise Invalid("style_pack_not_allowed_in_delegation")
    if (node["kind"] != TOOLS[tool][0] or node["worker_input"] or node["escalate"] or node["when"]
            or set(inputs) - PART_INPUTS or any(value not in {f"$inputs.{key}" for key in PART_INPUTS}
                                                for value in node["in"].values())):
        raise Invalid("invalid delegation inputs or worker")
    if any(definition["type"] != "text" or definition.get("required") or definition.get("default") != ""
           for definition in inputs.values()):
        raise Invalid("delegation inputs require empty text defaults")
    if (not isinstance(payload, dict) or set(payload) != {"instruction", "attachments", "context_brief",
                                                         "query_from_conversation"}
            or payload["instruction"] not in ("required", "optional")
            or any(payload[key] not in ("allow", "deny") for key in ("attachments", "context_brief"))
            or type(payload["query_from_conversation"]) is not bool):
        raise Invalid("invalid delegation payload contract")
    if (not isinstance(present, dict) or set(present) != {"chat_style", "followup", "primary_output"}
            or present["chat_style"] not in ("inline_search", "card")
            or present["followup"] not in ("answer", "summary", "none")
            or present["primary_output"] not in node["out"]):
        raise Invalid("invalid delegation presentation")


def settings(raw):
    profile = raw.get("profile", {})
    fields = ("language", "tone", "citation_policy")
    if not isinstance(profile, dict) or any(not isinstance(profile.get(key, ""), str) for key in fields):
        raise Invalid("invalid delegation profile")
    text = "\n".join(f"{key}: {profile[key]}" for key in fields if profile.get(key))
    maximum = profile.get("max_chars", 600)
    if (type(maximum) is not int or not 0 < maximum <= 600 or len(text) > maximum
            or "styles/" in text or "style_pack" in text or "\\styles\\" in text):
        raise Invalid("invalid delegation profile length or style path")
    table, roles = raw.get("tools", {}), raw.get("roles", {})
    if not isinstance(table, dict) or not isinstance(roles, dict):
        raise Invalid("invalid delegation settings")
    if roles.get("conversation", "local-llm:qwen") != "local-llm:qwen":
        raise Invalid("delegation conversation must use local-llm:qwen")
    tools, errors = {}, []
    for tool, (kind, role, effort, label, alias, icon, summary) in TOOLS.items():
        configured = table.get(tool, {})
        value = roles.get(role, "")
        try:
            if not isinstance(configured, dict) or not isinstance(value, str):
                raise ValueError
            parts = value.split(":")
            adapter, model = parts[:2]
            actual_effort = configured.get("effort", parts[2] if len(parts) == 3 else effort)
            valid_adapters = (kind, "codex") if role == "research" else (kind,)
            efforts = {"low", "medium", "high", "xhigh", "max"} if kind == "claude-write" else {
                "minimal", "low", "medium", "high", "xhigh"}
            if (adapter not in valid_adapters or model not in CLOUD_MODELS[kind] or len(parts) > 3
                    or actual_effort not in efforts or configured.get("role", role) != role
                    or kind == "codex-search" and actual_effort != "low"):
                raise ValueError
            hints = configured.get("model_hints", {})
            timeout = configured.get("timeout_s")
            followup = configured.get("present", {}).get("followup")
            if (not isinstance(hints, dict) or any(not isinstance(hint, str) for hint in hints.values())
                    or timeout is not None and (type(timeout) is not int or timeout <= 0)
                    or followup not in (None, "none", "answer", "summary")):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            errors.append({"tool": tool, "code": "delegation_default_invalid"})
            LOG.warning("delegation_default_invalid tool=%s", tool)
            continue
        tools[tool] = {"kind": kind, "role": role, "model": model, "effort": actual_effort, "label": label,
                       "alias": alias, "icon": icon, "summary": summary, "model_hints": hints, "timeout_s": timeout,
                       "followup": followup}
    hints = raw.get("deictic_hints", [])
    if not isinstance(hints, list) or any(not isinstance(value, str) or not value for value in hints):
        raise Invalid("invalid delegation deictic hints")
    return text, tools, errors, hints


def deployed_workflow(workflow, destination):
    spec = deepcopy(workflow.spec)
    node, = spec["nodes"]
    node["params"].update(model=destination["model"], effort=destination["effort"])
    if destination["tool"] == "codex":
        node["params"]["web"] = True
    if destination["timeout_s"]:
        node["timeout_s"] = destination["timeout_s"]
    if destination["followup"]:
        spec["delegation"]["present"]["followup"] = destination["followup"]
    return Workflow(spec)


def prompt_inputs(parts):
    attachments = [part for part in parts if part["part"].startswith("attachment:")]
    return {
        "instruction": "\n\n".join(f"[{part['part']}]\n{part['text']}" for part in parts
                                   if part["part"] in {"profile", "instruction", "review_target"}),
        "attachments": "\n\n".join(f"[{part['part']}]\n{part['text']}" for part in attachments),
        "context_brief": next((f"[context_brief]\n{part['text']}" for part in parts
                               if part["part"] == "context_brief"), ""),
        "query": next((part["text"] for part in parts if part["part"] == "query"), ""),
    }


def request_prompt(workflow, parts):
    node, = workflow.nodes.values()
    inputs = prompt_inputs(parts)
    bound = {name: inputs[source.removeprefix("$inputs.")] for name, source in node["in"].items()}
    outputs = [{"name": name, "base": workflow.artifacts[kind]["base"],
                "schema": workflow.artifacts[kind].get("schema"), "schema_path": None}
               for name, kind in node["out"].items()]
    return {"kind": node["kind"], "prompt": PLACEHOLDER.sub(lambda match: bound[match[1]], node["prompt"] or ""),
            "outputs": outputs}


def manifest(root=ROOT):
    path = root / "MANIFEST.toml"
    blob = path.read_bytes()
    return tomllib.loads(blob.decode("utf-8"))["template"], sha256(blob).hexdigest()


def status(registry):
    root = (getattr(registry.config, "platform_root", None) or ROOT)
    entries, _ = manifest(root)
    expected = {entry["id"]: entry for entry in entries}
    rows = []
    with registry.store.connection() as db:
        for tool in TOOLS:
            name = f"delegate-{tool}"
            if not registry.config.profile.workflow_enabled(name):
                continue
            entry = expected.get(name, {})
            version = entry.get("version")
            active = registry.active(db, name)
            source = db.execute("SELECT source_status FROM workflows WHERE id=? AND class='platform'",
                                (name,)).fetchone()
            current = db.execute("SELECT version,definition_sha FROM workflow_versions WHERE workflow_id=? "
                                 "ORDER BY version DESC LIMIT 1", (name,)).fetchone()
            match = (current is not None and current["version"] == version
                     and current["definition_sha"] == entry.get("definition_sha")
                     and source is not None and source["source_status"] == "ok")
            rows.append({"id": name, "active_version": active, "manifest_version": version,
                         "matches_manifest": match, "status": "一致" if match else "目録と不一致"})
    return rows


def bootstrap(registry):
    entries, manifest_sha = manifest((getattr(registry.config, "platform_root", None) or ROOT))
    with registry.store.connection(write=True) as db:
        for entry in entries:
            name, version = entry["id"], entry["version"]
            if not registry.config.profile.workflow_enabled(name):
                continue
            current = registry.active(db, name)
            target = db.execute("""SELECT v.* FROM workflow_versions v JOIN workflows w ON w.id=v.workflow_id
                                   WHERE w.class='platform' AND v.workflow_id=? AND v.version=?""",
                                (name, version)).fetchone()
            if current is not None and current >= version:
                continue
            if target is None or target["state"] == "archived" or target["definition_sha"] != entry["definition_sha"]:
                if current is None:
                    LOG.warning("platform_template_unapproved id=%s", name)
                continue
            now, identity = time(), f"pa_{uuid4().hex}"
            db.execute("""INSERT INTO policy_approvals(id,kind,target_type,target_id,target_hash,params_json,
                          state,requested_by,decided_by,created_at,decided_at,expires_at,result_json)
                          VALUES (?,'workflow_activation','workflow',?,?,?,'approved','platform_bootstrap',
                                  'platform_bootstrap',?,?,?,?)""",
                       (identity, name, registry.target_hash(name, target, current),
                        encode({"version": version, "manifest_sha": manifest_sha}), now, now, now,
                        encode({"active_version": version})))
            registry.set_active(db, name, current, version, identity, "platform_bootstrap", now)
            registry.store.emit(db, "workflow", name, "decision", code="platform_template_activated",
                                params={"id": name, "version": version, "source": "bootstrap"})


def tool_view(config, registry, db):
    result = []
    for tool, (kind, _, _, label, alias, icon, summary) in TOOLS.items():
        selected = getattr(config, "delegation_tools", {}).get(tool)
        name = f"delegate-{tool}"
        if not config.profile.workflow_enabled(name):
            continue
        active = db.execute("""SELECT a.version FROM workflow_active a JOIN workflows w ON w.id=a.workflow_id
                              WHERE w.id=? AND w.class='platform' AND NOT w.archived""", (name,)).fetchone()
        destination = "Anthropic" if provider(kind) == "anthropic" else "OpenAI"
        model = selected["model"] if selected else None
        hints = selected["model_hints"] if selected else {}
        models = sorted(CLOUD_MODELS[kind], key=lambda value: (value != "haiku", value != model, value))
        item = {"id": tool, "type": "tool", "label": f"@{tool} · {label}", "alias": alias, "icon": icon,
                "model": model, "model_label": MODEL_LABELS.get(model, ""), "provider": destination, "sends": summary,
                "sublabel": f"{MODEL_LABELS.get(model, '')} · {destination} へ{summary}" if selected else "未承認の版",
                "models": [{"id": value, "label": MODEL_LABELS[value], "hint": hints.get(value, "")}
                           for value in models],
                "available": bool(active and selected)}
        if not item["available"]:
            item["disabled_reason"] = "unapproved" if selected else "delegation_default_invalid"
            item["sublabel"] = "未承認の版。設定 → ワークフローで承認してください" if selected else "委任の既定モデルが無効です"
        result.append(item)
    return result
