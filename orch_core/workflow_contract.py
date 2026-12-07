# SPDX-License-Identifier: Apache-2.0
"""Validation and API metadata for the declarative workflow contract."""

import re

from .adapter import HUMAN_KINDS, PROTOCOL, is_cloud
from .schema import Invalid, mapping

LOADER_VERSION = 5
BINARY_MEDIA = {"png": "image/png", "zip": "application/zip", "mp4": "video/mp4"}
MEDIA = {"markdown": "text/markdown", "text": "text/plain", "json": "application/json", **BINARY_MEDIA}
KINDS_POLICY = {
    "local-llm": ({"llm.local"}, set()),
    "codex-search": ({"web.search"}, {"openai"}),
    "codex-image": ({"llm.cloud", "image.generate"}, {"openai"}),
    "openai-api": ({"llm.cloud"}, {"openai"}),
    "anthropic-api": ({"llm.cloud"}, {"anthropic"}),
    "claude-write": ({"llm.cloud"}, {"anthropic"}),
    "codex-exec": ({"llm.cloud", "exec.sandbox"}, {"openai"}),
    "job": ({"exec.node"}, set()),
    "program": ({"exec.l1"}, set()),
    "human-approval": ({"human.approval"}, set()),
    "human-wait": ({"human.approval"}, set()),
}
SECTIONS = ("discovery", "outputs", "presentation", "policy", "revision", "testing", "compatibility")


def binary_signature(base, body):
    if base == "mp4":
        return len(body) >= 16 and body[4:8] == b"ftyp" and 16 <= int.from_bytes(body[:4], "big") <= len(body)
    return body.startswith({"png": b"\x89PNG\r\n\x1a\n", "zip": b"PK\x03\x04"}[base])


def keys(value, allowed, at):
    value = mapping(value, at)
    unknown = value.keys() - set(allowed.split())
    if unknown:
        raise Invalid(f"{at}: unknown keys: {', '.join(sorted(unknown))}")
    return value


def items(value, at):
    if not isinstance(value, list):
        raise Invalid(f"{at}: expected a list")
    return value


def text(value, at, *, limit=None, label=False):
    if not isinstance(value, str) or (limit is not None and len(value) > limit):
        raise Invalid(f"{at}: expected text" + (f" of at most {limit} characters" if limit else ""))
    if label and (any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value)
                  or re.search(r"[<>]|(?:[a-z][a-z0-9+.-]*://)|(?:javascript|data):", value, re.I)):
        raise Invalid(f"{at}: expected a plain label")
    return value


def label(value, at):
    return text(value, at, limit=40, label=True)


def strings(value, at, allowed=None):
    for item in items(value, at):
        text(item, at)
        if allowed is not None and item not in allowed:
            raise Invalid(f"{at}: unexpected value {item!r}")
    return value


def output_type(ref, nodes, at):
    match = re.fullmatch(r"\$([a-z0-9_]+)\.([a-z0-9_]+)", ref) if isinstance(ref, str) else None
    if not match or match[2] not in nodes.get(match[1], {}).get("out", {}):
        raise Invalid(f"{at}: expected an existing output reference")
    return nodes[match[1]]["out"][match[2]]


def discovery_contract(value):
    value = keys(value, "category tags aliases examples when_to_use when_not_to_use", "discovery")
    for name in ("category", "when_to_use", "when_not_to_use"):
        if name in value:
            text(value[name], f"discovery.{name}", limit=200 if name != "category" else None)
    strings(value.get("tags", []), "discovery.tags")
    for alias in strings(value.get("aliases", []), "discovery.aliases"):
        if not re.fullmatch(r"[a-z0-9/_-]{1,32}", alias):
            raise Invalid("discovery.aliases: invalid alias")
    examples = items(value.get("examples", []), "discovery.examples")
    if len(examples) > 5:
        raise Invalid("discovery.examples: at most five examples")
    for example in examples:
        keys(example, "text inputs", "discovery.example")
        text(example.get("text"), "discovery.example.text")
        mapping(example.get("inputs", {}), "discovery.example.inputs")


def presentation_contract(value, nodes, artifacts):
    keys(value, "icon default_view phases node_labels result", "presentation")
    if "icon" in value:
        strings([value["icon"]], "presentation.icon", {"zap", "file-text", "search", "globe", "pencil", "link", "clock"})
    if "default_view" in value:
        strings([value["default_view"]], "presentation.default_view", {"chat", "canvas", "run"})
    names, assigned = set(), set()
    for phase in items(value.get("phases", []), "presentation.phases"):
        keys(phase, "id label nodes", "presentation.phase")
        name = text(phase.get("id"), "presentation.phase.id")
        members = strings(phase.get("nodes"), "presentation.phase.nodes", nodes)
        if not re.fullmatch(r"[a-z0-9_-]+", name) or name in names:
            raise Invalid("presentation.phases: invalid or repeated phase id")
        if assigned.intersection(members) or len(members) != len(set(members)):
            raise Invalid("presentation.phases: node occurs more than once")
        names.add(name)
        assigned.update(members)
        label(phase.get("label"), "presentation.phase.label")
    for name, value_label in mapping(value.get("node_labels", {}), "presentation.node_labels").items():
        if name not in nodes:
            raise Invalid("presentation.node_labels: unknown node")
        label(value_label, "presentation.node_labels")
    result = keys(value.get("result", {}), "badges", "presentation.result")
    for badge in items(result.get("badges", []), "presentation.result.badges"):
        keys(badge, "from field true_label false_label count_field kind of label", "presentation.badge")
        artifact = artifacts[output_type(badge.get("from"), nodes, "presentation.badge")]
        fields = artifact.get("schema", {}).get("properties", {})
        field = text(badge.get("field"), "presentation.badge.field")
        kind = badge.get("kind", "bool")
        accepted = {"bool": {"boolean"}, "ratio": {"number", "integer"}, "count": {"number", "integer", "array"}}
        if not isinstance(kind, str) or kind not in accepted:
            raise Invalid("presentation.badge.kind: expected bool, ratio or count")
        if artifact["base"] != "json" or fields.get(field, {}).get("type") not in accepted[kind]:
            raise Invalid(f"presentation.badge.field: incompatible field for {kind}")
        if kind != "bool":
            label(badge.get("label"), "presentation.badge.label")
            if kind == "ratio":
                denominator = text(badge.get("of"), "presentation.badge.of")
                if fields.get(denominator, {}).get("type") not in accepted[kind]:
                    raise Invalid("presentation.badge.of: expected a numeric property")
            continue
        if "count_field" in badge:
            count_field = text(badge["count_field"], "presentation.badge.count_field")
            if fields.get(count_field, {}).get("type") != "array":
                raise Invalid("presentation.badge.count_field: expected an array property")
        label(badge.get("true_label"), "presentation.badge.true_label")
        label(badge.get("false_label"), "presentation.badge.false_label")


def policy_contract(value, nodes, inputs, extensions):
    policies = KINDS_POLICY | {kind: entry.policy for kind, entry in extensions.items()}
    kinds = set().union(*(set(node["possible_kinds"]) | {route["worker"]["kind"] for route in node["escalate"]}
                          for node in nodes.values()))
    kinds.update(worker["kind"] for entry in inputs.values() for worker in entry.get("allowed", []))
    capabilities = set().union(*(policies[kind][0] for kind in kinds))
    egress = set().union(*(policies[kind][1] for kind in kinds))
    if value is not None:
        keys(value, "capabilities egress approval budget_note", "policy")
        declared = set(strings(value.get("capabilities", []), "policy.capabilities"))
        if declared - set().union(*(entry[0] for entry in policies.values())):
            raise Invalid("capability_unavailable")
        destinations = set(strings(value.get("egress", []), "policy.egress", {"openai", "anthropic"}))
        if not capabilities <= declared or not egress <= destinations:
            raise Invalid("policy_narrower_than_nodes")
        if "budget_note" in value:
            text(value["budget_note"], "policy.budget_note")
    return sorted(capabilities), sorted(egress)


def policy_gates(value, nodes):
    if "policy" not in value:
        return {}
    policy = keys(value["policy"], "capabilities egress approval budget_note", "policy")
    gates = {}
    for gate in items(policy.get("approval", []), "policy.approval"):
        keys(gate, "on node", "policy.approval")
        node = text(gate.get("node"), "policy.approval.node")
        if gate.get("on") != "node_start" or node not in nodes or node in gates:
            raise Invalid("policy.approval: expected one node_start approval per existing target")
        gates[node] = f"policy_approve_{node}"
        if gates[node] in nodes:
            raise Invalid("policy.approval: generated approval node ID already exists")
    return gates


def compile_contract(raw, nodes, inputs, artifacts, tools, extensions):
    for section in SECTIONS:
        if section in raw and section != "outputs":
            mapping(raw[section], section)
    discovery_contract(raw.get("discovery", {}))
    for output in items(raw.get("outputs", []), "outputs"):
        keys(output, "from label role", "output")
        output_type(output.get("from"), nodes, "output")
        label(output.get("label"), "output.label")
        strings([output.get("role")], "output.role", {"primary", "report", "sources", "intermediate", "thumbnail"})
    presentation_contract(raw.get("presentation", {}), nodes, artifacts)
    capabilities, egress = policy_contract(raw.get("policy"), nodes, inputs, extensions)
    revision = keys(raw.get("revision", {}), "strategies rerunnable_nodes overridable_inputs feedback_propagation", "revision")
    strings([revision.get("feedback_propagation", "origin_only")], "revision.feedback_propagation",
            {"origin_only", "downstream"})
    strings(revision.get("strategies", []), "revision.strategies", {"rerun_from_node", "edit_artifact", "regenerate"})
    strings(revision.get("rerunnable_nodes", []), "revision.rerunnable_nodes", nodes)
    strings(revision.get("overridable_inputs", []), "revision.overridable_inputs", inputs.keys() - {"mode"})
    testing = keys(raw.get("testing", {}), "fixtures quality", "testing")
    for fixture in items(testing.get("fixtures", []), "testing.fixtures"):
        keys(fixture, "name inputs fake expect", "testing.fixture")
        text(fixture.get("name"), "testing.fixture.name")
        entries = mapping(fixture.get("inputs"), "testing.fixture.inputs")
        if entries.keys() - inputs.keys():
            raise Invalid("testing.fixture.inputs: unknown input")
        if "fake" in fixture and not isinstance(fixture["fake"], (bool, dict)):
            raise Invalid("testing.fixture.fake: expected boolean or object")
        expect = keys(fixture.get("expect"), "state outputs", "testing.fixture.expect")
        strings([expect.get("state")], "testing.fixture.expect.state",
                {"queued", "running", "waiting", "succeeded", "failed", "cancelled", "interrupted"})
        if "outputs" in expect and not isinstance(expect["outputs"], (list, dict)):
            raise Invalid("testing.fixture.expect.outputs: expected a list or object")
    for quality in items(testing.get("quality", []), "testing.quality"):
        keys(quality, "output check", "testing.quality")
        output_type(quality.get("output"), nodes, "testing.quality.output")
        check = text(quality.get("check"), "testing.quality.check")
        path = (tools / check).resolve()
        if not path.is_relative_to(tools) or not path.is_file():
            raise Invalid("testing.quality.check: expected a program in tools")
    compatibility = keys(raw.get("compatibility", {}), "requires", "compatibility")
    requires = keys(compatibility.get("requires", {}), "loader adapter_protocol", "compatibility.requires")
    loader = requires.get("loader", 1)
    if type(loader) is not int or loader < 1:
        raise Invalid("compatibility.requires.loader: expected a positive integer")
    if loader > LOADER_VERSION:
        raise Invalid("requires_newer_loader")
    if requires.get("adapter_protocol", PROTOCOL) != PROTOCOL:
        raise Invalid("unsupported_adapter_protocol")
    return {"capabilities_effective": capabilities, "egress_effective": egress}


def contract_view(workflow):
    spec = workflow.spec
    inputs = {name: workflow.inputs[name] for name in spec.get("input_order", workflow.inputs)}
    primary = next((name for name, entry in inputs.items() if entry.get("primary")), None)
    if primary is None:
        primary = ("topic" if inputs.get("topic", {}).get("type") == "text" else
                   next((name for name, entry in inputs.items() if entry["type"] == "text" and entry.get("required")), None))
    presentation = spec.get("presentation", {})
    phases = {name: phase["id"] for phase in presentation.get("phases", []) for name in phase["nodes"]}
    labels = presentation.get("node_labels", {})
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
              "additionalProperties": False, "properties": {}, "required": []}
    for name, entry in inputs.items():
        kind = entry["type"]
        field = {"type": {"text": "string", "int": "integer", "bool": "boolean", "enum": "string",
                          "worker": "object", "artifact": "string", "node_path": "object", "object": "object", "materials": "array"}[kind]}
        field.update({key: entry[key] for key in ("description", "default") if key in entry})
        field.update({dest: entry[src] for src, dest in (("min", "minimum"), ("max", "maximum")) if src in entry})
        if kind == "worker":
            field.update({"x-orch-type": kind, "enum": entry["allowed"]})
        elif kind == "artifact":
            field.pop("default", None)
            field["x-orch-type"] = kind
            if "artifact_type" in entry:
                field["x-orch-artifact-type"] = entry["artifact_type"]
        elif kind == "enum":
            field["enum"] = entry["values"]
        elif kind == "int" and "values" in entry:
            field["enum"] = entry["values"]
        if entry.get("required") and "default" not in entry:
            schema["required"].append(name)
        schema["properties"][name] = field
    nodes = []
    toggles = []
    other_boolean_uses = {
        ref.removeprefix("$inputs.") for node in workflow.nodes.values()
        for ref in (*node["in"].values(), *node["passthrough"].values())
        if ref.startswith("$inputs.")
    } | {node["when"] for node in workflow.nodes.values()
         if node["kind"] not in HUMAN_KINDS and isinstance(node["when"], str)}
    outputs = []
    primary_output = None
    for name, node in workflow.nodes.items():
        kinds = set(node["possible_kinds"]) | {route["worker"]["kind"] for route in node["escalate"]}
        nodes.append({"id": name, "label": labels.get(name, name),
                      **({"kind": node["kind"]} if node["kind"] else {"possible_kinds": sorted(kinds)}),
                      "cloud": any(map(is_cloud, kinds)), "human": bool(HUMAN_KINDS & kinds),
                      "optional": bool(node.get("optional") or node["when"] is not None), "phase": phases.get(name)})
        if (node["kind"] in HUMAN_KINDS and isinstance(node["when"], str)
                and node["when"] not in other_boolean_uses):
            toggles.append({"input": node["when"], "node_id": name})
        for output, kind in node["out"].items():
            entry = {"from": f"${name}.{output}", "label": workflow.artifacts[kind].get("label", output),
                     "role": {"qa_report": "report", "findings": "sources"}.get(kind, "intermediate")}
            outputs.append(entry)
            if workflow.artifacts[kind]["base"] == "markdown":
                primary_output = entry
    if primary_output:
        primary_output["role"] = "primary"
    status, blocking = workflow.secret_status()
    return {
        "id": workflow.id, "title": spec["title"], "description": spec.get("description", ""),
        "secret": status, "blocking": blocking, "notes": workflow.secret_notes(),
        "inputs": {name: entry | ({"allowed": [item | {"cloud": is_cloud(item["kind"])} for item in entry["allowed"]]}
                                  if entry["type"] == "worker" else {}) for name, entry in inputs.items()},
        "input_schema": schema, "primary_input": primary, "approval_toggles": toggles, "nodes": nodes,
        "outputs": spec.get("outputs", outputs), "presentation": presentation, "guards": workflow.guards,
        "discovery": spec.get("discovery", {}), "revision": spec.get("revision", {
            "strategies": ["rerun_from_node", "edit_artifact", "regenerate"],
            "rerunnable_nodes": list(workflow.nodes), "overridable_inputs": [name for name in inputs if name != "mode"]}),
        **({"configurations": {name: {"label": tier.get("label", {}),
                                       "module_defaults": {workflow.configuration["modules"][group]["input"]: value
                                                           for group, value in tier.get("module_defaults", {}).items()
                                                           if workflow.configuration["modules"][group].get("input")}}
                                for name, tier in workflow.configuration["configurations"].items()}}
           if workflow.configuration else {}),
        "testing": spec.get("testing", {}), "compatibility": spec.get("compatibility", {"requires": {"loader": 1}}),
        "policy": spec.get("policy", {"capabilities": spec.get("capabilities_effective", []),
                                    "egress": spec.get("egress_effective", [])}),
        "capabilities_effective": spec.get("capabilities_effective", []),
        "egress_effective": spec.get("egress_effective", []),
    }


def rework_options(workflow, run, contract):
    nodes = run["nodes"]
    if run["state"] != "succeeded":
        return None
    labels = {node["id"]: node["label"] for node in contract["nodes"]}
    choices = []
    for name in workflow.nodes:
        if not workflow.rework_state(name, nodes[name]["state"]):
            continue
        ancestors = workflow.ancestors_of(name)
        upstream = [
            {"node_id": dep, "node_label": labels[dep], "name": output, **entry}
            for dep in workflow.nodes if dep in ancestors
            for output, entry in nodes[dep]["outputs"].items()
        ]
        choices.append({"node_id": name, "label": labels[name], "upstream": upstream}
                       | ({"feedback_optional": True} if workflow.nodes[name].get("optional") else {}))
    if not choices:
        return None

    outputs = [(name, output) for name in workflow.nodes for output in nodes[name]["outputs"]]
    available = {f"${name}.{output}": (name, output) for name, output in outputs}
    primary = next((available[item["from"]] for item in contract["outputs"]
                    if item["role"] == "primary" and item["from"] in available), None)
    if primary is None and outputs:
        markdown = [(name, output) for name, output in outputs
                    if workflow.artifacts[nodes[name]["outputs"][output]["type"]]["base"] == "markdown"]
        primary = ([item for item in markdown if nodes[item[0]]["state"] != "skipped"]
                   or markdown or outputs)[-1]
    candidates = [choice["node_id"] for choice in choices]
    default = candidates[0]
    if primary is not None:
        producer, output = primary
        while nodes[producer]["state"] == "skipped":
            source = workflow.nodes[producer]["passthrough"].get(output)
            if source not in available:
                break
            producer, output = available[source]
        ancestors = workflow.ancestors_of(producer)
        default = producer if producer in candidates else next(
            (name for name in reversed(candidates) if name in ancestors), default)
    return {"default_node": default, "choices": choices}
