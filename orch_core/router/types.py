# SPDX-License-Identifier: Apache-2.0
"""The versioned route schema and validation shared by inference and evaluation."""

from dataclasses import dataclass
import json
from unicodedata import normalize

from ..schema import Invalid, check_schema, finite_number, parse_json, validate
from .capabilities import CAPABILITIES

SCHEMA_VERSION = "cosmorin.route/1"
INTENTS = (
    "stable_knowledge", "advice", "transformation", "casual", "context_followup",
    "current_info", "fact_check", "explicit_research", "resource_fetch",
    "code_change", "artifact_production", "workflow_request", "other",
)
REASON_CODES = (
    "EXPLICIT_RESEARCH_REQUEST", "CURRENT_INFORMATION", "EXTERNAL_VERIFICATION_REQUIRED",
    "EXTERNAL_RESOURCE_REQUIRED", "CODE_ARTIFACT_REQUESTED", "SPECIALIZED_ARTIFACT_REQUESTED",
    "STABLE_KNOWLEDGE", "CONTEXT_SUFFICIENT", "ADVICE_OR_OPINION", "TRANSFORMATION_ONLY",
    "CASUAL_CONVERSATION", "NO_MATERIAL_BENEFIT",
)
STATUSES = frozenset({
    "ok", "unavailable", "timeout", "preempted", "invalid_json", "schema_invalid", "incoherent",
    "mode_secret", "snapshot_changed",
})
DECISIONS = ("direct", "delegate")
NECESSITIES = ("none", "beneficial", "required")


def enum(values):
    return {"type": "string", "enum": list(values)}


def object_schema(properties):
    return {"type": "object", "additionalProperties": False, "required": list(properties),
            "properties": properties}


EMPTY_TASK = {"objective": "", "queries": [], "source_policy": "none", "expected_output": "none"}
TASK_SCHEMA = object_schema({
    "objective": {"type": "string", "maxLength": 160},
    "queries": {"type": "array", "maxItems": 2, "items": {"type": "string", "maxLength": 120}},
    "source_policy": enum(("none", "any", "primary_preferred")),
    "expected_output": enum(("none", "cited_findings", "report", "draft", "workflow_run")),
})
ROUTE_SCHEMA = object_schema({
    "schema_version": enum((SCHEMA_VERSION,)),
    "intent": enum(INTENTS),
    "evidence_spans": {"type": "array", "maxItems": 2, "items": {"type": "string", "maxLength": 60}},
    "context_sufficient": {"type": "boolean"},
    "reason_codes": {"type": "array", "minItems": 1, "maxItems": 3, "items": enum(REASON_CODES)},
    "necessity": enum(NECESSITIES),
    "capability": enum(CAPABILITIES),
    "decision": enum(DECISIONS),
    "reason": {"type": "string", "maxLength": 80},
    "task": TASK_SCHEMA,
    "confidence": {"type": "number"},
})
check_schema(ROUTE_SCHEMA)


@dataclass(frozen=True)
class Task:
    objective: str
    queries: tuple[str, ...]
    source_policy: str
    expected_output: str


@dataclass(frozen=True)
class PolicyProposal:
    context_sufficient: bool
    reason_codes: tuple[str, ...]
    necessity: str
    capability: str
    decision: str


@dataclass(frozen=True)
class Proposal(PolicyProposal):
    schema_version: str
    intent: str
    evidence_spans: tuple[str, ...]
    reason: str
    task: Task
    confidence: float

    def for_policy(self):
        return PolicyProposal(self.context_sufficient, self.reason_codes,
                              self.necessity, self.capability, self.decision)


def parse(text, finish_reason, user_input):
    if finish_reason != "stop":
        return "invalid_json", None, {}
    try:
        value = parse_json(text)
    except Invalid as error:
        # parse_json rejects NaN and Infinity before schema validation. Preserve
        # the schema failure classification when the number is confidence.
        if str(error).startswith("invalid JSON number "):
            try:
                value = json.loads(text)
            except (ValueError, RecursionError):
                return "invalid_json", None, {}
            if isinstance(value, dict) and type(value.get("confidence")) is float \
                    and not finite_number(value["confidence"]):
                return "schema_invalid", None, {}
        return "invalid_json", None, {}
    except (ValueError, TypeError, RecursionError):
        return "invalid_json", None, {}
    flags = {"field_order": list(value), "field_order_retained": list(value) == ROUTE_SCHEMA["required"]} \
        if isinstance(value, dict) else {}
    try:
        validate(value, ROUTE_SCHEMA)
        if not 0 <= value["confidence"] <= 1:
            raise Invalid("confidence outside [0, 1]")
    except Invalid:
        return "schema_invalid", None, flags
    delegate = value["decision"] == "delegate"
    if delegate != (value["capability"] != "none") or delegate and value["necessity"] == "none":
        return "incoherent", None, flags
    user_input = normalize("NFKC", user_input)
    flags.update({
        "evidence_verified": all(normalize("NFKC", span) in user_input for span in value["evidence_spans"]),
        "task_ignored": not delegate and value["task"] != EMPTY_TASK,
    })
    value["evidence_spans"] = tuple(value["evidence_spans"])
    value["reason_codes"] = tuple(value["reason_codes"])
    value["task"] = Task(**(value["task"] | {"queries": tuple(value["task"]["queries"])}))
    return "ok", Proposal(**value), flags
