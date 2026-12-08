# SPDX-License-Identifier: Apache-2.0
"""Load workflow documents, derive their DAG, and bind validated run inputs."""

from copy import deepcopy
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from pathlib import Path
import re

from . import workflow_configurations as configurations
from .adapter import API_WORKERS, HUMAN_KINDS, CLOUD_MODELS, ESCALATION_ERRORS, LOCAL, LUNA, RETRY_ERRORS, allowed_in_mode, is_cloud, registered_extensions, stored_extension
from .article_style import WORKFLOW as ARTICLE_WORKFLOW, load_pack
from .config import positive, read_document
from .job_contract import capability_key, params_for, placement, reference
from .wasm_program import TOOL_PREFIX, program_arguments, tool_name
from .workflow_contract import BINARY_MEDIA, MEDIA, SECTIONS, binary_signature, compile_contract, keys, label, policy_gates, text
from .schema import Invalid, check_schema, encode, equal_json, mapping, parse_json, validate


NAME = r"[a-z0-9_]+"
REFERENCE = re.compile(rf"\$({NAME})\.({NAME})")
PLACEHOLDER = re.compile(r"\{\{\s*([a-z0-9_]+)\s*\}\}")
REWORK_FEEDBACK = "$rework_feedback"
INPUT_TYPES = {"text", "int", "bool", "enum", "worker", "artifact", "node_path", "object", "materials"}
BASES = {"text", "markdown", "json"}


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def names(value, at, pattern=NAME):
    value = mapping(value, at)
    if any(not re.fullmatch(pattern, key) for key in value):
        raise Invalid(f"{at}: invalid identifier")
    return value


def choice(value, choices, at):
    if not isinstance(value, str) or value not in choices:
        raise Invalid(f"{at}: unexpected value {value!r}")
    return value


def ref_parts(ref, at):
    match = REFERENCE.fullmatch(ref) if isinstance(ref, str) else None
    if not match:
        raise Invalid(f"{at}: unresolved input reference {ref!r}")
    return match.groups()


def worker(value, at, models):
    value = keys(value, "kind model", at)
    kind = choice(value.get("kind"), LOCAL | models.keys() | API_WORKERS.keys(), f"{at}: unknown kind")
    model = value.get("model", LUNA if kind == "codex-search" else None)
    if kind == "codex-search" and model != LUNA:
        raise Invalid(f"{at}: codex-search requires {LUNA}")
    if model is not None and (not isinstance(model, str) or not model):
        raise Invalid(f"{at}: expected a model")
    if kind in models and model not in models[kind]:
        raise Invalid(f"{at}: unsupported model for {kind}")
    return {"kind": kind, "model": model}


def conditions(value, accepted, at):
    if not isinstance(value, list) or any(
        not isinstance(item, str) or item not in accepted for item in value
    ):
        raise Invalid(f"{at}: invalid error classes")
    return value


def retry(value, at):
    value = keys(value, "max on", at)
    maximum = value.get("max", 0)
    if type(maximum) is not int or not 0 <= maximum <= 3:
        raise Invalid(f"{at}.max: expected an integer from 0 to 3")
    return {"max": maximum, "on": conditions(value.get("on", []), RETRY_ERRORS, at)}


def input_value(definition, value, at):
    kind = definition["type"]
    if kind == "materials":
        if not isinstance(value, list) or len(value) > 20:
            raise Invalid(f"{at}: expected at most 20 text materials")
        result = []
        for item in value:
            item = keys(item, "title text", at)
            title = item.get("title", "")
            body = item.get("text")
            if (not isinstance(title, str) or len(title) > 160 or any(ord(char) < 32 for char in title)
                    or not isinstance(body, str) or not body.strip() or len(body.encode()) > 32_768
                    or "\0" in body):
                raise Invalid(f"{at}: expected a title and nonempty UTF-8 text up to 32 KiB")
            result.append({"title": title.strip(), "text": body})
        return result
    if kind == "worker":
        value = keys(value, "kind model", at)
        selected = {"kind": value.get("kind"), "model": value.get("model", LUNA if value.get("kind") == "codex-search" else None)}
        if selected not in definition["allowed"]:
            raise Invalid(f"{at}: worker is outside allowed combinations")
        return selected
    if kind == "enum":
        if not any(equal_json(value, item) for item in definition["values"]):
            raise Invalid(f"{at}: value outside enum")
    elif kind in {"node_path", "object"}:
        if not isinstance(value, dict) or value.get("kind", kind) != kind:
            raise Invalid(f"{at}: expected {kind} reference")
        return reference({"kind": kind} | value, at)
    elif kind == "artifact":
        if "artifact_type" not in definition:
            raw = {"kind": "artifact", "artifact_id": value} if isinstance(value, str) else value
            entry = reference(raw, at)
            if entry["kind"] != "artifact":
                raise Invalid(f"{at}: expected a registered artifact ID")
            return entry
        if isinstance(value, str) and re.fullmatch(r"art_[a-f0-9]{32}", value):
            return {"type": definition["artifact_type"], "artifact_id": value}
        entry = keys(value, "type sha256 artifact_id", at)
        if "artifact_id" in entry:
            identity = entry["artifact_id"]
            if (entry.get("type") != definition["artifact_type"] or not isinstance(identity, str)
                    or not re.fullmatch(r"art_[a-f0-9]{32}", identity)):
                raise Invalid(f"{at}: expected a typed artifact ID")
            return {"type": entry["type"], "artifact_id": identity}
        sha = entry.get("sha256")
        if (entry.get("type") != definition["artifact_type"]
                or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)):
            raise Invalid(f"{at}: expected a typed artifact SHA-256 reference")
        return {"type": entry["type"], "sha256": sha}
    else:
        expected = {"text": str, "int": int, "bool": bool}[kind]
        if type(value) is not expected:
            raise Invalid(f"{at}: expected {kind}")
        if kind == "int" and not definition.get("min", value) <= value <= definition.get("max", value):
            raise Invalid(f"{at}: integer outside allowed bounds")
        if kind == "int" and "values" in definition and value not in definition["values"]:
            raise Invalid(f"{at}: value outside enum")
    if kind == "text":
        if "max_length" in definition and len(value) > definition["max_length"]:
            raise Invalid(f"{at}: text outside allowed length")
        if "pattern" in definition and re.fullmatch(definition["pattern"], value) is None:
            raise Invalid(f"{at}: text outside allowed pattern")
    return value


def input_options(name, definition, artifacts):
    kind = definition["type"]
    for key in ("ask", "remember"):
        if key in definition and type(definition[key]) is not bool:
            raise Invalid(f"{name}.{key}: expected a boolean")
    typed_artifact = kind == "artifact" and "artifact_type" in definition
    if definition.get("remember") and not typed_artifact and kind not in {"worker", "bool", "enum", "text", "int"}:
        raise Invalid(f"{name}.remember: unsupported input type")
    if "value_labels" in definition:
        labels = mapping(definition["value_labels"], f"{name}.value_labels")
        if kind != "enum" or labels.keys() != set(definition["values"]):
            raise Invalid(f"{name}.value_labels: expected a label for every enum value")
        for value, display in labels.items():
            label(display, f"{name}.value_labels.{value}")
    if "max_length" in definition:
        maximum = definition["max_length"]
        if kind != "text" or type(maximum) is not int or maximum < 1:
            raise Invalid(f"{name}.max_length: expected a positive integer for a text input")
    if "pattern" in definition:
        pattern = definition["pattern"]
        if kind != "text" or not isinstance(pattern, str):
            raise Invalid(f"{name}.pattern: expected a regular expression for a text input")
        try:
            re.compile(pattern)
        except re.error as error:
            raise Invalid(f"{name}.pattern: {error}") from error
    if "upload" in definition and (
        definition["upload"] != "image" or not typed_artifact or artifacts[definition["artifact_type"]]["base"] != "png"
    ):
        raise Invalid(f"{name}.upload: expected image for a PNG artifact input")


def resource(root, value, at):
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise Invalid(f"{at}: expected a relative path")
    path = (root / value).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise Invalid(f"{at}: missing file inside template directory")
    return path


class SecretInfeasible(Invalid):
    def __init__(self, blocking, notes):
        self.blocking = blocking
        self.notes = notes
        first = blocking[0]
        super().__init__(f"{first['node_id']}: {first['kind']} refused in secret mode")


class Workflow:
    def __init__(self, spec, *, internal=False):
        self.spec = spec
        self.internal = internal
        self.id = spec["id"]
        self.sha = digest(spec)
        self.nodes = {node["id"]: node for node in spec["nodes"]}
        self.inputs = spec["inputs"]
        self.configuration = spec.get("configuration_plan")
        self.artifacts = spec["artifact_types"]
        self.guards = spec["guards"]

    def reworkable(self, name):
        return self.nodes[name]["in"].get("feedback") == REWORK_FEEDBACK

    def rework_state(self, name, state):
        return self.reworkable(name) and (state in {"succeeded", "failed", "blocked", "skipped"}
            if self.nodes[name].get("optional") else state == "succeeded")

    def ancestors_of(self, name):
        ancestors = set(self.nodes[name]["deps"])
        for node_id in reversed(self.nodes):
            if node_id in ancestors:
                ancestors.update(self.nodes[node_id]["deps"])
        return ancestors

    def descendants_from(self, name):
        if name not in self.nodes:
            raise Invalid(f"unknown rerun node {name}")
        affected = {name}
        for node_id, node in self.nodes.items():
            if affected.intersection(node["deps"]):
                affected.add(node_id)
        return affected

    def secret_notes(self, values=None):
        return [f"escalate_disabled:{node['id']}" for node in self.nodes.values()
                if (values is None or self.enabled(node, values))
                and any(is_cloud(route["worker"]["kind"]) for route in node["escalate"])]

    def secret_status(self):
        depends = False
        blocking = []
        for node in self.nodes.values():
            if self.configuration and node["id"] in self.configuration["owners"]:
                depends = True
                continue
            if node["kind"] == "job":
                try:
                    placement(node["job"]["definition"], "secret")
                except Invalid:
                    if isinstance(node["when"], str):
                        depends = True
                    else:
                        blocking.append({"node_id": node["id"], "kind": "job", "reason": "placement_unavailable"})
                continue
            cloud = set(filter(is_cloud, node["possible_kinds"]))
            if not cloud:
                continue
            if not isinstance(node["when"], str) and cloud == set(node["possible_kinds"]):
                blocking.extend({"node_id": node["id"], "kind": kind, "reason": "cloud_kind"}
                                for kind in sorted(cloud))
            else:
                depends = True
        if blocking:
            return "infeasible", blocking
        return ("depends" if depends else "feasible"), []

    def validate_mode(self, mode):
        choice(mode, {"normal", "secret"}, "mode")
        if mode == "secret":
            _, blocking = self.secret_status()
            if blocking:
                if blocking[0]["kind"] == "job":
                    raise Invalid("placement_unavailable")
                raise Invalid(f"{blocking[0]['node_id']}: secret mode requires a cloud-free workflow")

    def bind(self, values, mode, *, config=None, fake=False, frozen=None, preflight=False):
        choice(mode, {"normal", "secret"}, "mode")
        result = {}
        unknown = values.keys() - self.inputs.keys()
        if self.configuration:
            unknown |= {name for name in values if name.startswith(configurations.INTERNAL)}
        if unknown:
            raise Invalid(f"unknown run inputs: {', '.join(sorted(unknown))}")
        defaults = configurations.input_defaults(self, config) if self.configuration else {}
        for name, definition in self.inputs.items():
            if self.configuration and name.startswith(configurations.INTERNAL):
                continue
            if name in values:
                result[name] = input_value(definition, values[name], name)
            elif name in defaults:
                result[name] = input_value(definition, defaults[name], name)
            elif "default" in definition:
                result[name] = definition["default"]
            elif definition.get("required"):
                raise Invalid(f"missing required input {name}")
            else:
                result[name] = None
        if self.configuration:
            configurations.resolve(self, result, values, config, mode, fake=fake, frozen=frozen, preflight=preflight)
            if preflight and not fake and not configurations.available_programs(config):
                raise Invalid("E_EXEC_L1_UNAVAILABLE")
        selections = [(node, self.selection(node, result) if self.enabled(node, result) else None)
                      for node in self.nodes.values()]
        blocking = [{"node_id": node["id"], "kind": selected["kind"], "reason": "cloud_kind"}
                    for node, selected in selections if selected and not allowed_in_mode(mode, selected["kind"])]
        if blocking:
            raise SecretInfeasible(blocking, self.secret_notes(result))
        for node, selected in selections:
            refs = list(active_refs(node, selected is not None, selected["kind"] if selected else None).values())
            if isinstance(node["when"], dict) or node.get("on_failure"):
                refs.extend(node["passthrough"].values())
            for source in refs:
                if source == REWORK_FEEDBACK:
                    continue
                owner, name = ref_parts(source, node["id"])
                if owner == "inputs" and result[name] is None and not (
                    selected and stored_extension(selected["kind"]) and self.inputs[name]["type"] == "artifact"
                    and not self.inputs[name].get("required")
                ):
                    raise Invalid(f"{node['id']}: input {name} has no value")
        return result

    def enabled(self, node, inputs):
        if self.configuration:
            name = node["id"]
            group = self.configuration["gates"].get(name)
            if group and not inputs[configurations.INTERNAL + "module_" + group]:
                return False
            role = self.configuration["owners"].get(name)
            if role:
                if (inputs[configurations.INTERNAL + "mode"] == "materials"
                        and self.configuration["roles"][role].get("without") == "materials"):
                    return False
                if inputs[configurations.INTERNAL + role] is None:
                    return False
        # Artifact conditions are evaluated when their producer finishes.
        when = node["when"]
        return not isinstance(when, str) or inputs[when] is True

    @staticmethod
    def selection(node, inputs):
        name = node["worker_input"]
        if name is None:
            return {"kind": node["kind"], "model": node["params"].get("model")}
        if inputs[name] is None:
            raise Invalid(f"{node['id']}: missing worker input {name}")
        return inputs[name]

    def validate_artifact(self, kind, body):
        definition = self.artifacts[kind]
        if definition["base"] in BINARY_MEDIA:
            if not binary_signature(definition["base"], body):
                raise Invalid(f"{kind} artifact: invalid binary signature")
            return body
        try:
            value = body.decode("utf-8")
            if definition["base"] == "json":
                value = parse_json(value)
                validate(value, definition.get("schema", {}))
            return value
        except (ValueError, RecursionError) as error:
            raise Invalid(f"{kind} artifact: {error}") from error


def apply_style_assets(spec, config):
    for node in spec["nodes"]:
        params = node["params"]
        if "style_pack" not in params:
            continue
        if (spec["id"], node["id"]) != (ARTICLE_WORKFLOW, "draft"):
            raise Invalid("style_pack is reserved for the research-article-ja draft")
        if "style" in node["in"] or "style" not in PLACEHOLDER.findall(node["prompt"] or ""):
            raise Invalid("article draft requires a dedicated {{style}} placeholder")
        identity = params["style_pack"]
        if identity == "$article_style":
            identity = config.profile.data.get("defaults", {}).get("article.style_pack", "starter@1")
        pack = load_pack(config.styles, identity)
        # Snapshot only renderings the node can use, including approved escalation routes.
        kinds = set(node["possible_kinds"]) | {route["worker"]["kind"] for route in node["escalate"]}
        variants = {"cloud" if is_cloud(kind) else "local" for kind in kinds}
        node["style"] = {name: pack[name] for name in variants}
    return spec


def load_workflow(path, config, mode="normal", *, render_style=True, sources=None, capabilities=None,
                  platform=False, upload=None):
    from . import platform as delegations

    extensions = registered_extensions(config)
    models = CLOUD_MODELS | {kind: extension.models for kind, extension in extensions.items()}
    path = Path(path)
    if upload is None:
        path = path.resolve()
        body = path.read_bytes().decode("utf-8")
        root = path.parent
        if sources is not None:
            sources[path.name] = body
    else:
        body = upload
        root = config.templates
    raw = keys(read_document(path, body=body, max_yaml_size=4 * 1024 ** 2 if upload is not None else None), "schema id title version description internal inputs artifact_types guards defaults nodes "
               + " ".join(SECTIONS) + " delegation roles modules configurations", "workflow")
    name = raw.get("id")
    if isinstance(name, str) and not config.profile.workflow_enabled(name):
        raise Invalid("workflow is disabled by the profile")
    # Reject YAML-specific values, recursive aliases, and nonfinite numbers.
    try:
        encode(raw)
    except (TypeError, ValueError, RecursionError) as error:
        raise Invalid(f"workflow is not JSON-compatible: {error}") from error
    if raw.get("schema") != "orch.workflow/1":
        raise Invalid("expected schema orch.workflow/1")
    workflow_id = raw.get("id")
    if not isinstance(workflow_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", workflow_id):
        raise Invalid("workflow.id: invalid identifier")
    if not isinstance(raw.get("title"), str) or not raw["title"]:
        raise Invalid("workflow.title: expected a title")
    if "description" in raw and not isinstance(raw["description"], str):
        raise Invalid("workflow.description: expected text")
    internal = raw.get("internal", False)
    if type(internal) is not bool:
        raise Invalid("workflow.internal: expected a boolean")
    if positive(raw.get("version"), "workflow.version", integer=True) >= 2**63:
        raise Invalid("workflow.version: integer exceeds registry bounds")
    guards = keys(raw.get("guards"), "max_wall_minutes max_cloud_calls max_local_tokens", "guards")
    positive(guards.get("max_wall_minutes"), "guards.max_wall_minutes")
    for key in ("max_cloud_calls", "max_local_tokens"):
        if key not in guards and key == "max_local_tokens":
            continue
        if type(guards.get(key)) is not int or guards[key] < 0:
            raise Invalid(f"guards.{key}: expected a nonnegative integer")

    artifacts = {base: {"base": base} for base in BASES}
    for name, definition in names(raw.get("artifact_types", {}), "artifact_types", r"[a-z0-9_-]+").items():
        if name in BASES:
            raise Invalid(f"artifact type {name}: reserved built-in type")
        definition = keys(definition, "base schema media_type label", name)
        base = choice(definition.get("base"), MEDIA, name)
        artifacts[name] = {"base": base}
        if "media_type" in definition:
            if definition["media_type"] != MEDIA[base]:
                raise Invalid(f"{name}.media_type: incompatible with {base}")
            artifacts[name]["media_type"] = definition["media_type"]
        if "label" in definition:
            artifacts[name]["label"] = label(definition["label"], name)
        if "schema" in definition:
            if base != "json":
                raise Invalid(f"{name}: schemas require a JSON artifact")
            schema_path = resource(root, definition["schema"], name)
            body = schema_path.read_bytes().decode("utf-8")
            if sources is not None:
                sources[definition["schema"]] = body
            schema = parse_json(body)
            check_schema(schema, name)
            artifacts[name]["schema"] = schema

    configuration_plan = configurations.compile_configurations(raw)
    inputs = deepcopy(names(raw.get("inputs"), "inputs"))
    primary_count = 0
    for name, definition in inputs.items():
        definition = keys(definition, "type required label default allowed values artifact_type min max description primary "
                          "ask remember value_labels max_length pattern upload", name)
        if "primary" in definition:
            if type(definition["primary"]) is not bool:
                raise Invalid(f"{name}.primary: expected boolean")
            primary_count += definition["primary"]
        if "description" in definition:
            text(definition["description"], f"{name}.description")
        kind = choice(definition.get("type"), INPUT_TYPES, name)
        if "required" in definition and type(definition["required"]) is not bool:
            raise Invalid(f"{name}.required: expected a boolean")
        if kind == "enum":
            values = definition.get("values")
            if not isinstance(values, list) or not values or any(not isinstance(item, str) for item in values):
                raise Invalid(f"{name}.values: expected a nonempty list of strings")
        if kind == "worker":
            allowed = definition.get("allowed")
            if not isinstance(allowed, list) or not allowed:
                raise Invalid(f"{name}.allowed: expected a nonempty list of workers")
            definition["allowed"] = [worker(item, name, models) for item in allowed]
            if any(item["kind"] == "job" for item in definition["allowed"]):
                raise Invalid(f"{name}: job must be declared as a fixed kind")
        if kind == "artifact" and "artifact_type" in definition:
            choice(definition["artifact_type"], artifacts, f"{name}.artifact_type")
        if kind == "int":
            for key in ("min", "max"):
                if key in definition and type(definition[key]) is not int:
                    raise Invalid(f"{name}.{key}: expected an integer")
            if "min" in definition and "max" in definition and definition["min"] > definition["max"]:
                raise Invalid(f"{name}: min exceeds max")
            if "values" in definition:
                values = definition["values"]
                if not isinstance(values, list) or not values or any(type(value) is not int for value in values):
                    raise Invalid(f"{name}: values must be a nonempty list of integers")
                for value in values:
                    input_value(definition, value, name)
        input_options(name, definition, artifacts)
        if "default" in definition:
            definition["default"] = input_value(definition, definition["default"], name)

    if primary_count > 1:
        raise Invalid("inputs: at most one primary input")
    defaults = keys(raw.get("defaults", {}), "timeout_s retry", "defaults")
    timeout = positive(defaults.get("timeout_s", config.default_timeout_s), "defaults.timeout_s")
    retries = retry(defaults.get("retry", {}), "defaults.retry")
    items = raw.get("nodes")
    if not isinstance(items, list) or not items:
        raise Invalid("nodes: expected a nonempty list")
    nodes = {}
    for item in items:
        node = normalize_node(mapping(item, "node"), inputs, artifacts, config, root,
                              timeout, retries, sources, capabilities, models=models)
        if node["id"] in nodes:
            raise Invalid(f"duplicate node {node['id']}")
        if configuration_plan and node["kind"] == "program":
            try:
                entry, args = program_arguments(node["params"])
            except ValueError as error:
                raise Invalid(f"{node['id']}: {error}") from error
            helpers = [entry, *(tool_name(arg) for arg in args if arg.startswith(TOOL_PREFIX))]
            if any(not re.fullmatch(r"(?:bin/)?[a-z0-9_]+\.(?:py|wasm)", name) for name in helpers):
                raise Invalid(f"{node['id']}: configuration programs must use shipped WASI helpers")
            node["params"]["program_hashes"] = {name: sha256(resource(config.orch_tools, name, node["id"]).read_bytes()).hexdigest()
                                               for name in helpers}
        nodes[node["id"]] = node

    delegations.validate(raw, nodes, inputs, platform=platform)
    effective = compile_contract(raw, nodes, inputs, artifacts, config.orch_tools, extensions)
    gates = policy_gates(raw, nodes)
    if platform and gates:
        raise Invalid("delegation gates must use the egress approval pipeline")
    for target, gate in gates.items():
        node = nodes[target]
        inserted = normalize_node({"id": gate, "kind": "human-approval", "optional": node.get("optional", False)},
                                  inputs, artifacts, config,
                                  root, timeout, retries, models=models)
        # Preserve the target's original prerequisites and conditional behavior.
        inserted["after"] = check_edges(node, nodes, inputs, artifacts, extensions)
        inserted["when"] = node["when"]
        node["after"] = [*node["after"], gate]
        nodes[gate] = inserted
    if any(node["kind"] in HUMAN_KINDS for node in nodes.values()):
        if "policy" in raw and "human.approval" not in raw["policy"].get("capabilities", []):
            raise Invalid("policy_narrower_than_nodes")
        effective["capabilities_effective"] = sorted(set(effective["capabilities_effective"]) | {"human.approval"})
    graph = {}
    for node in nodes.values():
        graph[node["id"]] = check_edges(node, nodes, inputs, artifacts, extensions)
        for dep in graph[node["id"]]:
            if nodes[dep].get("optional") and not node.get("optional"):
                raise Invalid(f"{node['id']}: depends on optional node {dep} and must be optional")
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as error:
        raise Invalid(f"dependency cycle: {' → '.join(error.args[1])}") from error
    spec = {key: raw[key] for key in ("schema", "id", "title", "version", "description") if key in raw}
    spec.update(inputs=inputs, input_order=[name for name in inputs if not configuration_plan or not name.startswith(configurations.INTERNAL)], artifact_types=artifacts, guards=guards,
                nodes=[nodes[name] for name in order])
    spec.update({key: raw[key] for key in SECTIONS if key in raw})
    if platform:
        spec["delegation"] = raw["delegation"]
    spec.update(effective)
    if configuration_plan is not None:
        spec["configuration_plan"] = configuration_plan
    workflow = Workflow(apply_style_assets(spec, config) if render_style else spec, internal=internal)
    workflow.validate_mode(mode)
    return workflow


def normalize_node(item, inputs, artifacts, config, root, timeout, retries, sources=None, capabilities=None, *, models):
    keys(item, "id kind worker worker_from when in in_types out passthrough prompt params after escalate quota "
         "timeout_s retry max_attempts model capability optional on_failure", "node")
    name = item.get("id")
    if not isinstance(name, str) or not re.fullmatch(NAME, name) or name == "inputs":
        raise Invalid(f"node: invalid identifier {name!r}")
    if ("kind" in item) == ("worker" in item):
        raise Invalid(f"{name}: specify exactly one of kind and worker")
    if "model" in item:
        raise Invalid(f"{name}: specify a fixed model in params.model")
    params = deepcopy(mapping(item.get("params", {}), f"{name}.params"))
    if "max_tokens" in params:
        positive(params["max_tokens"], f"{name}.params.max_tokens", integer=True)
    kind = worker_input = None
    if "kind" in item:
        definition = {"kind": item["kind"]}
        if "model" in params:
            definition["model"] = params["model"]
        selected = worker(definition, name, models)
        kind = selected["kind"]
        if selected["model"] is not None:
            params["model"] = selected["model"]
        possibilities = [selected]
    else:
        source, worker_input = ref_parts(item["worker"], name)
        if source != "inputs" or inputs.get(worker_input, {}).get("type") != "worker":
            raise Invalid(f"{name}: worker must reference a worker input")
        if "model" in params:
            raise Invalid(f"{name}: worker input determines the model")
        possibilities = inputs[worker_input]["allowed"]

    when = item.get("when")
    if isinstance(when, dict):
        if (when.keys() != {"artifact", "field", "equals"} or not isinstance(when["field"], str)
                or type(when["equals"]) is not bool):
            raise Invalid(f"{name}: when requires an artifact reference, field and boolean equals")
        ref_parts(when["artifact"], name)
    elif "when" in item:
        source, when = ref_parts(item["when"], name)
        if source != "inputs" or inputs.get(when, {}).get("type") != "bool":
            raise Invalid(f"{name}: when must reference a boolean input")
    incoming = names(item.get("in", {}), f"{name}.in")
    in_types = names(item.get("in_types", {}), f"{name}.in_types")
    if not in_types.keys() <= incoming.keys():
        raise Invalid(f"{name}: in_types contains an unknown input name")
    outputs = names(item.get("out", {}), f"{name}.out")
    for output, kind_name in outputs.items():
        choice(kind_name, artifacts, f"{name}.out.{output}")
    passthrough = names(item.get("passthrough", {}), f"{name}.passthrough")
    if not passthrough.keys() <= outputs.keys():
        raise Invalid(f"{name}: passthrough contains an unknown output")
    if any(selected["kind"] == "codex-image" for selected in possibilities) and (
        len(outputs) != 1 or any(artifacts[kind_name]["base"] != "png" for kind_name in outputs.values())
    ):
        raise Invalid(f"{name}: codex-image requires one PNG output")
    optional = item.get("optional", False)
    if type(optional) is not bool:
        raise Invalid(f"{name}.optional: expected a boolean")
    fallback = item.get("on_failure")
    if "on_failure" in item:
        choice(fallback, {"passthrough"}, f"{name}.on_failure")
        if passthrough.keys() != outputs.keys():
            raise Invalid(f"{name}: on_failure requires a passthrough for every output")
    if when is not None and not optional and passthrough.keys() != outputs.keys():
        raise Invalid(f"{name}: conditional nodes need a passthrough for every output")
    prompt = None
    if "prompt" in item:
        prompt_source = resource(root, item["prompt"], f"{name}.prompt").read_bytes().decode("utf-8")
        if sources is not None:
            sources[item["prompt"]] = prompt_source
        prompt = prompt_source.replace("\r\n", "\n").replace("\r", "\n")
        placeholders = incoming.keys() | ({"style"} if "style_pack" in params else set())
        if set(PLACEHOLDER.findall(prompt)) - placeholders:
            raise Invalid(f"{name}: prompt references an undeclared input")
    after = item.get("after", [])
    if not isinstance(after, list) or any(not isinstance(dep, str) for dep in after):
        raise Invalid(f"{name}.after: expected a list of node IDs")

    escalation = item.get("escalate", [])
    if not isinstance(escalation, list):
        raise Invalid(f"{name}.escalate: expected a list")
    routes = []
    for route in escalation:
        route = keys(route, "worker approval on", f"{name}.escalate")
        target = worker(route.get("worker"), f"{name}.escalate", models)
        if target["kind"] == "job":
            raise Invalid(f"{name}: job cannot be an escalation target")
        approval = choice(route.get("approval"), {"required", "none"}, f"{name}.escalate.approval")
        on = conditions(route.get("on"), ESCALATION_ERRORS, f"{name}.escalate.on")
        if is_cloud(target["kind"]) and approval != "required" and (
            config.escalation_approval_required
            or any(not is_cloud(entry["kind"]) for entry in possibilities)
            or any(not is_cloud(entry["worker"]["kind"]) for entry in routes)
        ):
            raise Invalid(f"{name}: local-to-cloud escalation requires approval")
        routes.append({"worker": target, "approval": approval, "on": on})
    choices = possibilities + [route["worker"] for route in routes]
    if fallback and any(selected["kind"] in HUMAN_KINDS | {"job"} for selected in choices):
        raise Invalid(f"{name}: on_failure is only supported for program or model nodes")
    if any(selected["kind"] in HUMAN_KINDS for selected in choices):
        for output in outputs:
            if output not in passthrough and output not in incoming:
                raise Invalid(f"{name}: approval output {output} needs an input or passthrough")
    quota = item.get("quota")
    if quota is None and any(is_cloud(entry["kind"]) for entry in choices):
        raise Invalid(f"{name}: cloud node requires quota guards")
    if quota is not None:
        quota = keys(quota, "pool calls", f"{name}.quota")
        pool = choice(quota.get("pool"), config.pools.keys() | {"auto"}, f"{name}.quota.pool")
        calls = positive(quota.get("calls"), f"{name}.quota.calls", integer=True)
        for selected in choices:
            selected_pool = quota_pool(pool, selected)
            if selected_pool is not None and selected_pool not in config.pools:
                raise Invalid(f"{name}: no quota pool {selected_pool}")
        quota = {"pool": pool, "calls": calls}
    if kind == "program" and ("runtime" in params or "limits" in params):
        try:
            program_arguments(params)
        except ValueError as error:
            raise Invalid(f"{name}: {error}") from error
    node = dict(id=name, kind=kind, worker_input=worker_input, when=when, params=params,
                possible_kinds=sorted({item["kind"] for item in possibilities}),
                prompt=prompt, after=after, passthrough=passthrough, out=outputs,
                in_types=in_types, quota=quota, escalate=routes,
                timeout_s=positive(item.get("timeout_s", timeout), f"{name}.timeout_s"),
                retry=retry(item.get("retry", retries), f"{name}.retry"), **{"in": incoming})
    if optional:
        node["optional"] = True
    if fallback:
        node["on_failure"] = fallback
    if kind == "job":
        if any(key in item for key in ("prompt", "escalate", "quota", "worker_from", "timeout_s", "retry")):
            raise Invalid(f"{name}: job execution settings come from the capability")
        identity = capability_key(item.get("capability"))
        if capabilities is None:
            raise Invalid(f"{name}: capability registry is required")
        published = capabilities(*identity)
        spec = published["definition"]
        if not config.capability_enabled(spec["id"], spec["resources"]):
            raise Invalid(f"{name}: capability is disabled by the profile")
        if incoming.keys() != spec["inputs"].keys() or outputs != spec["outputs"]:
            raise Invalid(f"{name}: job input and output names must match the capability")
        schema = spec["params_schema"]
        static = {}
        for param, value in params.items():
            if param not in schema.get("properties", {}):
                raise Invalid(f"{name}: undeclared capability parameter")
            if isinstance(value, str) and value.startswith("$"):
                owner, input_name = ref_parts(value, name)
                if (owner != "inputs" or input_name not in inputs
                        or inputs[input_name]["type"] in {"worker", "artifact", "node_path", "object"}):
                    raise Invalid(f"{name}: capability params must reference workflow inputs")
            else:
                static[param] = value
        if set(schema.get("required", ())) - params.keys() - {
                param for param, schema in schema.get("properties", {}).items() if "default" in schema}:
            raise Invalid(f"{name}: missing required capability parameter")
        if len(params) == len(static):
            params_for(spec, static)
        else:
            for param, value in static.items():
                validate(value, schema["properties"][param], f"{name}.params.{param}")
        node["job"] = published
        objects = {}
        for input_name, source in incoming.items():
            if isinstance(source, dict):
                selector = keys(source, "from object", f"{name}.in.{input_name}")
                index = selector.get("object")
                if not ((type(index) is int and index >= 0) or isinstance(index, str) and index):
                    raise Invalid(f"{name}: expected an object index or name")
                in_types[input_name] = "media-manifest"
                objects[input_name] = index
                incoming[input_name] = selector.get("from")
            owner, key = ref_parts(incoming[input_name], name)
            input_kind = ("object" if input_name in objects else inputs.get(key, {}).get("type")
                          if owner == "inputs" else "artifact")
            if input_kind not in spec["inputs"][input_name]["accept"]:
                raise Invalid(f"{name}: unsupported job input reference")
        if objects:
            node["job_objects"] = objects
    elif "capability" in item:
        raise Invalid(f"{name}: capability requires kind job")
    if "worker_from" in item:
        source = item["worker_from"]
        if not isinstance(source, str) or worker_input is None or routes:
            raise Invalid(f"{name}: worker_from requires a node ID, worker input and no escalation")
        node["worker_from"] = source
    if "max_attempts" in item:
        node["max_attempts"] = positive(item["max_attempts"], f"{name}.max_attempts", integer=True)
    return node


def quota_pool(pool, selection):
    if pool != "auto":
        return pool
    kind, model = selection["kind"], selection["model"]
    if kind == "claude-write" or stored_extension(kind):
        return f"claude-{model}"
    if kind == "codex-search":
        return "codex"
    if kind in {"codex-exec", "codex-image"}:
        return "codex-sol" if model == "gpt-6.2-sol" else "codex"
    return "local" if kind == "local-llm" else None


def check_edges(node, nodes, inputs, artifacts, extensions):
    name = node["id"]
    dependencies = dict.fromkeys(node["after"])
    for dep in dependencies:
        if dep not in nodes:
            raise Invalid(f"{name}: unknown dependency {dep}")

    if "worker_from" in node:
        source = node["worker_from"]
        producer = nodes.get(source)
        allowed = inputs[node["worker_input"]]["allowed"]
        if (producer is None or producer["worker_input"] != node["worker_input"]
                or producer["when"] is not None
                or any(route["worker"] not in allowed for route in producer["escalate"])):
            raise Invalid(f"{name}: worker_from requires an unconditional node with the same worker input")
        dependencies[source] = None

    when = node["when"]
    if isinstance(when, dict):
        source, output = ref_parts(when["artifact"], name)
        kind = nodes.get(source, {}).get("out", {}).get(output)
        schema = artifacts.get(kind, {}).get("schema", {})
        field = when["field"]
        if (schema.get("type") != "object" or field not in schema.get("required", [])
                or schema.get("properties", {}).get(field, {}).get("type") != "boolean"):
            raise Invalid(f"{name}: when must reference a required boolean field of a node's JSON output")
        dependencies[source] = None

    def check(source, expected, *, artifact=False):
        owner, key = ref_parts(source, name)
        if owner == "inputs" and key in inputs:
            definition = inputs[key]
            actual = definition.get("artifact_type", definition["type"])
            if actual in {"node_path", "object", "artifact"} and node["kind"] != "job":
                raise Invalid(f"{name}: node media references require a gateway job")
            extension = extensions.get(node["kind"])
            media = extension.input_media if extension else None
            if media and definition["type"] == "artifact" and artifacts.get(actual, {}).get("base") != media:
                raise Invalid(f"{name}: the sprite reference must be a typed {media.upper()} artifact")
            if artifact and definition["type"] != "artifact":
                raise Invalid(f"{name}: artifact type mismatch for {source}: expected an artifact reference")
        elif owner in nodes and key in nodes[owner]["out"]:
            dependencies[owner] = None
            actual = nodes[owner]["out"][key]
        else:
            raise Invalid(f"{name}: unresolved input reference {source}")
        if expected is not None and expected != actual:
            raise Invalid(f"{name}: artifact type mismatch for {source}: expected {expected}, got {actual}")

    has_approval = HUMAN_KINDS.intersection(node["possible_kinds"]) or any(
        route["worker"]["kind"] in HUMAN_KINDS for route in node["escalate"]
    )
    for key, source in node["in"].items():
        expected = node["in_types"].get(key)
        if source == REWORK_FEEDBACK:
            if (key != "feedback" or "feedback" in inputs or has_approval or node["kind"] == "job"
                    or expected not in (None, "text")):
                raise Invalid(f"{name}: {REWORK_FEEDBACK} requires a dedicated text input named feedback")
            continue
        approval_output = has_approval and key in node["out"]
        if approval_output:
            if expected is not None and expected != node["out"][key]:
                raise Invalid(f"{name}: artifact type mismatch for approval output {key}")
            expected = node["out"][key]
        check(source, expected, artifact=approval_output)
    for key, source in node["passthrough"].items():
        check(source, node["out"][key], artifact=True)
    node["deps"] = sorted(dependencies)
    return node["deps"]


def active_refs(node, enabled, kind):
    if not enabled:
        return node["passthrough"]
    if kind in HUMAN_KINDS:
        return node["in"] | {f"out:{name}": ref for name, ref in node["passthrough"].items()
                             if name not in node["in"]}
    return node["in"]
