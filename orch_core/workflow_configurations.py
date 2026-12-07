# SPDX-License-Identifier: Apache-2.0
"""Compile declarative worker roles and resolve them once at run admission."""

import re
import subprocess
import shutil
import sys
import tomllib
from pathlib import Path
from functools import lru_cache
from hashlib import sha256
from time import monotonic

from .adapter import API_WORKERS, LUNA, allowed_in_mode, minimal_env
from .schema import Invalid, mapping
from .workflow_contract import KINDS_POLICY, keys


CONFIGURATIONS = ("basic", "recommended", "advanced")
INTERNAL = "_configuration_"
with (Path(__file__).resolve().parents[1] / "platform" / "brain-kinds.toml").open("rb") as source:
    PRESETS = tomllib.load(source)

NEEDS = {"web.search": "web", "image.generate": "image"}


def choices(definition):
    value = definition.get("allowed")
    if not isinstance(value, list) or not value:
        raise Invalid("configuration: expected a nonempty worker enumeration")
    return [mapping(item, "worker") for item in value]


def input_defaults(workflow, config):
    if not workflow.configuration or config is None:
        return {}
    defaults = config.profile.data.get("defaults", {})
    result = {key: defaults[key] for key in ("persona_name", "greeting", "character") if key in defaults and key in workflow.inputs}
    tiers = defaults.get("workflow_configurations", {}) | config.workflow_configurations
    if workflow.id in tiers:
        result["configuration"] = tiers[workflow.id]
    if config.default_writer is not None:
        result.update(writer=config.default_writer, brain=config.default_writer)
    return result


def compile_configurations(raw):
    sections = ("roles", "modules", "configurations")
    if not any(name in raw for name in sections):
        return None
    roles, modules, configurations = (mapping(raw.get(name), name) for name in sections)
    inputs = mapping(raw.get("inputs"), "inputs")
    if set(configurations) != set(CONFIGURATIONS) or not roles:
        raise Invalid("configurations: expected basic, recommended and advanced")
    if any(name.startswith(INTERNAL) for name in inputs):
        raise Invalid("inputs: reserved configuration prefix")
    for name, expected in (("configuration", {"auto", *CONFIGURATIONS}),
                           ("research_mode", {"auto", "web", "materials"})):
        definition = inputs.get(name, {})
        if definition.get("type") != "enum" or set(definition.get("values", [])) != expected:
            raise Invalid(f"configurations: invalid input {name}")
    if inputs.get("materials", {}).get("type") != "materials":
        raise Invalid("configurations: materials input required")
    if set(raw.get("revision", {}).get("overridable_inputs", [])) & {"configuration", "research_mode", "materials", "brain", "writer"}:
        raise Invalid("revision: configuration and research inputs are fixed")

    items = raw.get("nodes")
    if not isinstance(items, list):
        raise Invalid("nodes: expected a list")
    nodes = {mapping(node, "node").get("id"): node for node in items}

    def members(definition, name):
        value = definition.get("nodes", [])
        if not isinstance(value, list) or any(not isinstance(node, str) or node not in nodes for node in value):
            raise Invalid(f"{name}: invalid nodes")
        if len(value) != len(set(value)):
            raise Invalid(f"{name}: duplicate nodes")
        return value

    owners = {}
    for name, definition in roles.items():
        keys(definition, "nodes needs without", f"roles.{name}")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or not members(definition, name):
            raise Invalid(f"roles.{name}: invalid role")
        if definition.get("needs") not in (None, *NEEDS):
            raise Invalid(f"roles.{name}: unknown capability")
        if definition.get("without") not in (None, "materials") or (
                definition.get("without") == "materials" and definition.get("needs") != "web.search"):
            raise Invalid(f"roles.{name}: invalid alternative")
        for node in members(definition, name):
            if node in owners or nodes[node].get("worker") != f"$role.{name}":
                raise Invalid(f"{node}: invalid or duplicate role")
            owners[node] = name
            if definition.get("without") and not skippable(nodes[node]):
                raise Invalid(f"{node}: a disabled research node needs passthrough")

    gates = {}
    for name, definition in modules.items():
        keys(definition, "nodes input", f"modules.{name}")
        source = definition.get("input")
        if source is not None and inputs.get(source, {}).get("type") != "bool":
            raise Invalid(f"modules.{name}: expected a boolean input")
        if source is None and not members(definition, name):
            raise Invalid(f"modules.{name}: empty module")
        for node in members(definition, name):
            if node in gates:
                raise Invalid(f"{node}: duplicate module membership")
            gates[node] = name

    for name, entry in configurations.items():
        keys(entry, "label single_brain brains modules module_defaults values", f"configurations.{name}")
        if "label" in entry:
            keys(entry["label"], "ja en", f"configurations.{name}.label")
        states = mapping(entry.get("modules"), f"configurations.{name}.modules")
        defaults = mapping(entry.get("module_defaults", {}), "module_defaults")
        values = keys(entry.get("values", {}), "research_slots", "configuration values")
        slots = values.get("research_slots")
        if type(slots) is not int or not 1 <= slots <= 3:
            raise Invalid("configurations: research_slots must be 1–3")
        if states.keys() != modules.keys() or any(value not in ("on", "off", "optional") for value in states.values()):
            raise Invalid("configurations: every module needs a valid state")
        if any(states.get(key) != "optional" or type(value) is not bool for key, value in defaults.items()):
            raise Invalid("configurations: invalid module default")
        for node, group in gates.items():
            if states[group] != "on" and not skippable(nodes[node]):
                raise Invalid(f"{node}: a disabled module node needs passthrough")
        if name == "basic":
            if "brains" in entry or entry.get("single_brain") != "$inputs.brain" or inputs.get("brain", {}).get("type") != "worker":
                raise Invalid("basic: expected one brain input")
            if any(node not in owners and item.get("kind") not in ("program", "human-approval", "human-wait")
                   for node, item in nodes.items()):
                raise Invalid("basic: all model nodes must use roles")
        elif "single_brain" in entry or mapping(entry.get("brains"), f"configurations.{name}.brains").keys() != roles.keys():
            raise Invalid(f"{name}: expected one binding for every role")

    def role_choices(role, entry, trail=()):
        if role in trail:
            raise Invalid("configurations: cyclic role reference")
        if "single_brain" in entry:
            workers = choices(inputs["brain"])
            if any(not isinstance(item.get("kind"), str) or not PRESETS.get(item["kind"], {}).get("preset")
                   for item in workers):
                raise Invalid("basic: only text brain presets can be selected")
            needs = NEEDS.get(roles[role].get("needs"))
            if needs:
                return [{"kind": PRESETS[item["kind"]][needs], "model": LUNA} for item in workers
                        if item.get("kind") in PRESETS and needs in PRESETS[item["kind"]]]
            return workers
        value = entry["brains"][role]
        if value == "$brains.default_writer":
            return choices(inputs["writer"])
        if isinstance(value, str) and value.startswith("$role.") and value[6:] in roles:
            return role_choices(value[6:], entry, (*trail, role))
        value = keys(value, "kind model allowed", f"configurations.brains.{role}")
        alternates = value.get("allowed", [])
        if not isinstance(alternates, list) or any(not isinstance(item, str) or not item.startswith("$role.")
                                                   or item[6:] not in roles for item in alternates):
            raise Invalid(f"{role}: invalid role alternatives")
        return [{key: value[key] for key in ("kind", "model") if key in value},
                *(item for ref in alternates for item in role_choices(ref[6:], entry, (*trail, role)))]

    for role, definition in roles.items():
        possible = []
        for entry in configurations.values():
            for item in role_choices(role, entry):
                kind = item.get("kind")
                need = definition.get("needs")
                if kind not in KINDS_POLICY or need and need not in KINDS_POLICY[kind][0]:
                    raise Invalid(f"roles.{role}: incompatible worker")
                if item not in possible:
                    possible.append(item)
        if not possible:
            raise Invalid(f"roles.{role}: no available worker kinds")
        inputs[INTERNAL + role] = {"type": "worker", "allowed": possible}
        for node in definition["nodes"]:
            nodes[node]["worker"] = f"$inputs.{INTERNAL}{role}"

    inputs[INTERNAL + "mode"] = {"type": "enum", "values": ["web", "materials"]}
    inputs[INTERNAL + "slots"] = {"type": "int", "min": 1, "max": 3}
    return {"roles": roles, "modules": modules, "configurations": configurations, "gates": gates, "owners": owners}


def skippable(node):
    return node.get("optional") or node.get("passthrough", {}).keys() == node.get("out", {}).keys()


@lru_cache(maxsize=16)
def cli_ready(executable, path, home, lang, interval):
    status = ["auth", "status"] if executable == "claude" else ["login", "status"]
    command = shutil.which(executable, path=path)
    if command is None:
        return False
    try:
        return subprocess.run([command, *status], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=3, check=False,
                              env=minimal_env(path=path, home=home, lang=lang)).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def available(config, worker, mode, *, fake=False):
    if worker is None or not allowed_in_mode(mode, worker["kind"]):
        return False
    if fake or config is None:
        return True
    kind = worker["kind"]
    if kind in API_WORKERS:
        from .brain_profiles import workflow_api_profile

        try:
            return bool(workflow_api_profile(config, kind).credentials(config.source))
        except (OSError, ValueError):
            return False
    if kind == "local-llm":
        return config.local_workflow_ready
    executable = PRESETS.get(kind, {}).get("executable")
    return not executable or cli_ready(executable, config.adapter_path, Path.home(), config.adapter_lang,
                                      int(monotonic() // 30))


def available_programs(config):
    return config is None or (sys.platform == "linux" and bool(shutil.which("bwrap", path=config.adapter_path))
                              and config.l1.is_file() and bool(shutil.which(str(config.l1))))


def assignment(workflow, name, values, config, mode, *, fake=False, worker_ready=None):
    definition = workflow.configuration
    entry = definition["configurations"][name]
    if worker_ready is None:
        def worker_ready(worker):
            if worker and worker["kind"] == "local-llm":
                return config.local_workflow_ready
            return available(config, worker, mode)

    def select(role):
        if "single_brain" in entry:
            brain = values["brain"]
            if brain is None:
                return None
            needs = NEEDS.get(definition["roles"][role].get("needs"))
            if needs:
                kind = PRESETS.get(brain["kind"], {}).get(needs)
                return {"kind": kind, "model": LUNA} if kind else None
            return brain
        declared = entry["brains"][role]
        if declared == "$brains.default_writer":
            return values["writer"]
        if isinstance(declared, str):
            return select(declared[6:])
        result = {"kind": declared["kind"], "model": declared.get("model")}
        if result["kind"] == "local-llm" and config is not None and not fake and not worker_ready(result):
            for alternative in declared.get("allowed", []):
                candidate = select(alternative[6:])
                if worker_ready(candidate):
                    return candidate
        return result

    resolved = {}
    for role in definition["roles"]:
        worker = select(role)
        if worker and not fake and config is not None and worker["kind"] in API_WORKERS:
            from .brain_profiles import workflow_api_profile

            try:
                profile = workflow_api_profile(config, worker["kind"])
            except (OSError, ValueError):
                pass
            else:
                worker = worker | {"model": profile.model}
        resolved[role] = worker
    return resolved


def resolve(workflow, values, supplied, config, mode, *, fake=False, frozen=None, preflight=False):
    requested = values["configuration"]
    tier = requested
    definition = workflow.configuration
    if tier == "auto":
        recommended = readiness(workflow, values, config, mode, fake=fake, names=("recommended",))
        tier = automatic_configuration(recommended)
    entry = definition["configurations"][tier]
    if requested == "basic" and "writer" in supplied:
        raise Invalid("basic: select a single brain using brain")
    workers = frozen["roles"] if frozen else assignment(workflow, tier, values, config, mode, fake=fake)
    search = workers.get("research")
    if workers.get("writer") is None:
        raise Invalid("E_BRAIN_REQUIRED")
    research_mode = values["research_mode"]
    if research_mode == "auto":
        research_mode = "web" if search is not None else "materials"
    if research_mode == "web" and search is None:
        raise Invalid("E_RESEARCH_NO_WEB")
    if research_mode == "materials" and not values["materials"]:
        raise Invalid("E_RESEARCH_NEEDS_MATERIALS")
    enabled = {}
    for name, state in entry["modules"].items():
        module = definition["modules"][name]
        source = module.get("input")
        default = entry.get("module_defaults", {}).get(name, values.get(source, False))
        if name == "thumbnail" and workers.get("image") is None:
            if source in supplied and supplied[source] is True:
                raise Invalid("E_IMAGE_UNAVAILABLE")
            default = False
        enabled[name] = state == "on" or state == "optional" and supplied.get(source, default) is True
        if name == "thumbnail" and "character" in values and values["character"] is None:
            if supplied.get(source) is True:
                raise Invalid("E_IMAGE_NEEDS_CHARACTER")
            enabled[name] = False
        if source:
            values[source] = enabled[name]
    if preflight and not fake and frozen is None and mode == "normal":
        required = {"planner", "writer"}
        if research_mode == "web":
            required.add("research")
        if enabled.get("tables"):
            required.add("tables")
        if enabled.get("thumbnail"):
            required.add("image")
        if any(not available(config, workers.get(role), mode) for role in required & workers.keys()):
            raise Invalid("E_BRAIN_UNAVAILABLE")
    if research_mode == "materials":
        for name in ("research_expansion", "claim_followup"):
            if name in enabled:
                enabled[name] = False
    values.update(configuration=tier, research_mode=research_mode, materials=values["materials"] or [])
    values.update({INTERNAL + role: value for role, value in workers.items()})
    values.update({INTERNAL + "mode": research_mode, INTERNAL + "slots": entry["values"]["research_slots"]})
    values.update({INTERNAL + "module_" + name: value for name, value in enabled.items()})
    return values


def snapshot(workflow, values):
    definition = workflow.configuration
    return {"configuration": values["configuration"], "research_mode": values["research_mode"],
            "roles": {role: values[INTERNAL + role] for role in definition["roles"]},
            "modules": {name: values[INTERNAL + "module_" + name] for name in definition["modules"]},
            "materials_sha256": [sha256(item["text"].encode()).hexdigest() for item in values["materials"]]}


def automatic_configuration(statuses):
    return "recommended" if statuses["recommended"]["ok"] else "basic"


def readiness(workflow, values, config, mode, *, fake=False, names=CONFIGURATIONS,
              worker_ready=None, programs_ready=None, check_modules=False, supplied=None):
    def ready(worker):
        return worker_ready(worker) if worker_ready is not None else available(config, worker, mode, fake=fake)

    result = {}
    for name in names:
        roles = assignment(workflow, name, values, config, mode, fake=fake, worker_ready=worker_ready)
        needed = {"planner", "writer"} & roles.keys()
        research = values["research_mode"]
        if research != "materials" and (name != "basic" or roles.get("research") is not None
                                        or check_modules and research == "web"):
            needed.add("research")
        missing = []
        if check_modules:
            entry = workflow.configuration["configurations"][name]
            defaults = entry.get("module_defaults", {})
            supplied = supplied or {}
            if supplied.get("tables", defaults.get("tables", values.get("tables"))):
                needed.add("tables")
            thumbnail = supplied.get("thumbnail", defaults.get("thumbnail", values.get("thumbnail")))
            if thumbnail and roles.get("image") is not None and values.get("character") is not None:
                needed.add("image")
            elif supplied.get("thumbnail"):
                missing.append("image" if roles.get("image") is None else "character")
        missing.extend(role for role in sorted(needed) if not ready(roles.get(role)))
        if not fake and not (available_programs(config) if programs_ready is None else programs_ready):
            missing.append("exec.l1")
        result[name] = {"ok": not missing, "missing": missing}
    for entry in result.values():
        if not entry["ok"]:
            entry["alternatives"] = [{"type": "configuration", "configuration": name}
                                     for name, option in result.items() if option["ok"]]
    return result
