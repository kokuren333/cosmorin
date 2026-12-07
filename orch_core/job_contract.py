# SPDX-License-Identifier: Apache-2.0
"""Shared JSON contracts for capability definitions and Runner messages."""

from hashlib import sha256
import re

from .schema import Invalid, check_schema, encode, finite_number, mapping, validate
from .workflow_contract import keys

JOB_SCHEMA = "cosmorin.job/1"
RESULT_SCHEMA = "cosmorin.result/1"
MANIFEST_SCHEMA = "cosmorin.manifest/1"
CAPABILITY_PART = r"[a-z][a-z0-9_]*(?:-[a-z0-9_]+)*"
CAPABILITY_ID = rf"{CAPABILITY_PART}(?:\.{CAPABILITY_PART})*"
NODE_NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}"
ARTIFACT_ID = r"art_[a-f0-9]{32}"
HASH = r"[a-f0-9]{64}"
SCOPES = {"local-host", "trusted-node"}
REFERENCE_KINDS = {"node_path", "object", "artifact"}
TRANSIENT = {"transient", "input_fetch_failed"}
ERRORS = TRANSIENT | {"node_lost", "tool_failed", "bad_request", "policy_refused",
                      "input_unavailable", "timeout"}
RESOURCE_CLASSES = {"control", "cpu.light", "cpu.heavy", "gpu.codec", "gpu.compute", "gpu.exclusive"}
CPU_CLASSES = {"control", "cpu.light", "cpu.heavy"}
MAX_TRANSFER = 50 * 1024 * 1024


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def integer(value, at, *, lower=0, upper=2**63 - 1):
    if type(value) is not int or not lower <= value <= upper:
        raise Invalid(f"{at}: integer outside allowed bounds")
    return value


def member(value, choices, at):
    if not isinstance(value, str) or value not in choices:
        raise Invalid(f"{at}: unsupported value")
    return value


def string_set(value, choices, at):
    if (not isinstance(value, list) or not value
            or any(not isinstance(item, str) or item not in choices for item in value)
            or len(value) != len(set(value))):
        raise Invalid(f"{at}: expected a nonempty list of distinct supported values")
    return value


def bounded_text(value, at, limit):
    if not isinstance(value, str) or not value or len(value) > limit or "\0" in value:
        raise Invalid(f"{at}: invalid text")
    return value


def digest(value):
    return sha256(encode(value).encode("utf-8")).hexdigest()


def capability_key(value):
    if not matches(value, rf"{CAPABILITY_ID}@[1-9][0-9]{{0,18}}"):
        raise Invalid("expected capability id@version")
    name, version = value.split("@")
    return name, integer(int(version), "version", lower=1)


def definition(raw):
    spec = keys(raw, "id version summary params_schema inputs outputs effects placements secret_ok resources retry",
                "capability")
    if not matches(spec.get("id"), CAPABILITY_ID):
        raise Invalid("invalid capability ID")
    integer(spec.get("version"), "version", lower=1)
    bounded_text(spec.get("summary"), "summary", 500)
    schema = spec.get("params_schema")
    check_schema(schema)
    if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
        raise Invalid("capability parameters must be a closed object schema")
    if schema.get("properties", {}).keys() & {"policy", "resources", "idempotency_key", "argv"}:
        raise Invalid("reserved capability parameter")
    inputs = mapping(spec.get("inputs"), "inputs")
    outputs = spec.get("outputs")
    if (not isinstance(outputs, dict) or not outputs
            or any(not matches(name, r"[a-z0-9_]+") for name in (*inputs, *outputs))):
        raise Invalid("invalid capability input or output names")
    for name, item in inputs.items():
        item = keys(item, "accept media_types", name)
        string_set(item.get("accept"), REFERENCE_KINDS, name)
        media_types = item.get("media_types", [])
        if not isinstance(media_types, list) or any(not matches(media, r"[a-z0-9.-]+/[a-z0-9.+*-]+")
                                                     for media in media_types):
            raise Invalid(f"{name}: invalid media type patterns")
    for kind in outputs.values():
        if not matches(kind, r"[a-z][a-z0-9_-]*"):
            raise Invalid("invalid output artifact type")
    member(spec.get("effects"), {"none", "local_files"}, "effects")
    string_set(spec.get("placements"), SCOPES, "placements")
    if type(spec.get("secret_ok")) is not bool:
        raise Invalid("secret_ok must be boolean")
    resources = keys(spec.get("resources"),
                     "timeout_s slot max_upload_bytes class max_concurrency cpu_fallback production", "resources")
    integer(resources.get("timeout_s"), "timeout_s", lower=1, upper=86400)
    if "slot" in resources or "class" not in resources:
        member(resources.get("slot"), {"cpu", "gpu"}, "slot")
    if "class" in resources:
        resource_class = member(resources["class"], RESOURCE_CLASSES, "class")
        if resources.get("slot", resource_slot(resource_class)) != resource_slot(resource_class):
            raise Invalid("resource class does not match the slot")
    integer(resources.get("max_concurrency", 64), "max_concurrency", lower=1, upper=64)
    if "production" in resources and type(resources["production"]) is not bool:
        raise Invalid("production must be boolean")
    if "cpu_fallback" in resources:
        if resource_class_for(resources) not in {"gpu.codec", "gpu.compute"}:
            raise Invalid("CPU fallback requires a codec or compute capability")
        member(resources["cpu_fallback"], {"cpu.light", "cpu.heavy"}, "cpu_fallback")
    if is_production(resources) and "local-host" not in spec["placements"]:
        raise Invalid("production capabilities require local-host placement")
    integer(resources.get("max_upload_bytes"), "max_upload_bytes", upper=MAX_TRANSFER)
    retry = keys(spec.get("retry"), "max_attempts backoff_s", "retry")
    maximum = integer(retry.get("max_attempts"), "max_attempts", lower=1, upper=10)
    backoff = retry.get("backoff_s")
    if not isinstance(backoff, list) or len(backoff) != maximum - 1:
        raise Invalid("retry needs a backoff per retry")
    for seconds in backoff:
        integer(seconds, "backoff_s", upper=86400)
    digest(spec)
    return spec


def resource_class_for(resources):
    return resources.get("class", "gpu.compute" if resources.get("slot") == "gpu" else "cpu.light")


def resource_slot(resource_class):
    return "cpu" if resource_class in CPU_CLASSES else "gpu"


def is_production(resources):
    return resources.get("production", "class" in resources
                         and resource_class_for(resources) not in {"control", "cpu.light"})


def execution_class(envelope):
    return envelope.get("execution_class", resource_class_for(envelope["resources"]))


def params_for(spec, values):
    schema = spec["params_schema"]
    params = {name: child["default"] for name, child in schema.get("properties", {}).items()
              if "default" in child} | values
    validate(params, schema, "params")
    return params


def reference(value, at, *, envelope=False):
    if not isinstance(value, dict):
        raise Invalid(f"{at}: expected an input reference")
    kind = member(value.get("kind"), REFERENCE_KINDS, at)
    if kind == "artifact":
        allowed = "kind artifact_id sha256 bytes fetch" if envelope else "kind artifact_id"
        keys(value, allowed, at)
        if not matches(value.get("artifact_id"), ARTIFACT_ID):
            raise Invalid(f"{at}: invalid artifact ID")
        if not envelope:
            return value
        bounded_text(value.get("fetch"), "fetch", 200)
    else:
        keys(value, "kind node path sha256 bytes" if kind == "object" else "kind node path", at)
        if not matches(value.get("node"), NODE_NAME):
            raise Invalid(f"{at}: invalid execution node")
        bounded_text(value.get("path"), "path", 4096)
        if kind == "node_path":
            return value
    if not matches(value.get("sha256"), HASH):
        raise Invalid(f"{at}: invalid checksum")
    integer(value.get("bytes"), "bytes")
    return value


def placement(spec, sensitivity):
    scopes = set(spec["placements"])
    if is_production(spec["resources"]) or resource_slot(resource_class_for(spec["resources"])) == "gpu":
        scopes &= {"local-host"}
    if sensitivity == "secret":
        scopes &= {"local-host"} if spec["secret_ok"] else set()
    if not scopes:
        raise Invalid("placement_unavailable")
    return scopes


def media_matches(media, patterns):
    return not patterns or any(
        media == pattern or pattern.endswith("/*") and media.startswith(pattern[:-1]) for pattern in patterns
    )


def elapsed_usage(value):
    usage = keys(value, "wall_ms exit_code", "usage")
    integer(usage.get("wall_ms"), "wall_ms")
    if usage.get("exit_code") is not None:
        integer(usage["exit_code"], "exit_code", lower=-255, upper=255)
    return usage


def progress_value(value):
    if not finite_number(value) or not 0 <= value <= 1:
        raise Invalid("progress must be between 0 and 1")
    return value
