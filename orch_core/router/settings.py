# SPDX-License-Identifier: Apache-2.0
"""Router configuration, dynamic policy ceiling, and evaluation evidence."""

from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
import logging
from pathlib import Path
import re
import tomllib

from ..schema import Invalid, encode, finite_number, mapping, parse_json
from .capabilities import auto_fire_supported
from .prompt import prompt_sha
from .types import REASON_CODES, SCHEMA_VERSION

MODES = ("off", "shadow", "active")
AUTO_FIRE_NECESSITIES = ("required", "beneficial")
REQUIRE_ANY = (
    "EXPLICIT_RESEARCH_REQUEST", "CURRENT_INFORMATION",
    "EXTERNAL_VERIFICATION_REQUIRED", "EXTERNAL_RESOURCE_REQUIRED",
)
FORBID = (
    "STABLE_KNOWLEDGE", "CONTEXT_SUFFICIENT", "TRANSFORMATION_ONLY",
    "CASUAL_CONVERSATION", "NO_MATERIAL_BENEFIT",
)


@dataclass(frozen=True)
class ClassifierSettings:
    max_output_tokens: int = 384
    timeout_ms: int = 8000
    temperature: float = 0.0
    thinking: str = "off"
    history_messages: int = 6
    max_context_chars: int = 4500
    provider_id: str = "local"


@dataclass(frozen=True)
class PolicySettings:
    auto_fire_capabilities: tuple[str, ...] = ()
    auto_fire_necessity: tuple[str, ...] = ("required",)
    auto_fire_chat_modes: tuple[str, ...] = ("auto",)
    require_any_reason_codes: tuple[str, ...] = REQUIRE_ANY
    forbid_reason_codes: tuple[str, ...] = FORBID
    max_auto_per_turn: int = 1
    max_concurrent_auto: int = 1
    eval_report: str = ""
    eval_report_sha256: str = ""
    eval_owner_override: str = ""


@dataclass(frozen=True)
class QuotaSettings:
    auto_per_hour: int = 6
    auto_per_day: int = 20
    manual_reserve: int = 10
    codex_window_max_percent: float = 80


@dataclass(frozen=True)
class ShadowSettings:
    max_attempts: int = 5


@dataclass(frozen=True)
class AuditSettings:
    retention_days: int = 30


@dataclass(frozen=True)
class RouterSettings:
    mode: str = "off"
    classifier: ClassifierSettings = ClassifierSettings()
    policy: PolicySettings = PolicySettings()
    quota: QuotaSettings = QuotaSettings()
    shadow: ShadowSettings = ShadowSettings()
    audit: AuditSettings = AuditSettings()


def _choices(value, allowed, at, *, message="unexpected value"):
    if not isinstance(value, list) or any(not isinstance(item, str) or item not in allowed for item in value):
        raise Invalid(f"{at}: {message}")
    return tuple(value)


def _integer(value, at, maximum=None, *, minimum=1):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        limit = f" up to {maximum}" if maximum is not None else ""
        kind = "positive" if minimum else "nonnegative"
        raise Invalid(f"{at}: expected a {kind} integer{limit}")
    return value


def _section(raw, name, defaults):
    values = mapping(raw.get(name, {}), f"router.{name}")
    unknown = values.keys() - defaults.__dataclass_fields__.keys()
    if unknown:
        raise Invalid(f"router.{name}: unknown key {min(unknown)}")
    return values


def valid_owner_decision_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value) is not None


def read(raw, quota):
    defaults = RouterSettings()
    if raw is None:
        return defaults
    raw = mapping(raw, "router")
    if raw.keys() - defaults.__dataclass_fields__.keys():
        raise Invalid("router: unknown key")
    mode = raw.get("mode", defaults.mode)
    if mode not in MODES:
        raise Invalid("router.mode: expected off, shadow, or active")

    classifier = ClassifierSettings(**_section(raw, "classifier", defaults.classifier))
    for key, maximum in (("max_output_tokens", 1024), ("timeout_ms", 15000),
                         ("history_messages", None), ("max_context_chars", None)):
        _integer(getattr(classifier, key), f"router.classifier.{key}", maximum)
    if not finite_number(classifier.temperature) or not 0 <= classifier.temperature <= 1:
        raise Invalid("router.classifier.temperature: expected a number from 0 to 1")
    if not isinstance(classifier.provider_id, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", classifier.provider_id):
        raise Invalid("router.classifier.provider_id: expected a provider id")
    if classifier.thinking not in ("off", "low"):
        raise Invalid("router.classifier.thinking: expected off or low")

    policy_raw = _section(raw, "policy", defaults.policy)
    policy = PolicySettings(**policy_raw)
    capabilities = _choices(policy_raw.get("auto_fire_capabilities", []), auto_fire_supported(),
                            "router.policy.auto_fire_capabilities", message="capability_not_supported_in_this_release")
    necessity = _choices(policy_raw.get("auto_fire_necessity", ["required"]), AUTO_FIRE_NECESSITIES,
                         "router.policy.auto_fire_necessity")
    if "required" not in necessity or len(set(necessity)) != len(necessity):
        raise Invalid("router.policy.auto_fire_necessity: include required and optionally beneficial once")
    if policy_raw.get("auto_fire_chat_modes", ["auto"]) != ["auto"]:
        raise Invalid("router.policy.auto_fire_chat_modes: expected [auto]")
    for key in ("max_auto_per_turn", "max_concurrent_auto"):
        if type(getattr(policy, key)) is not int or getattr(policy, key) != 1:
            raise Invalid(f"router.policy.{key}: expected 1")
    require_any = _choices(list(REQUIRE_ANY) if "require_any_reason_codes" not in policy_raw
                           else policy.require_any_reason_codes, REASON_CODES, "router.policy.require_any_reason_codes")
    forbid = _choices(list(FORBID) if "forbid_reason_codes" not in policy_raw
                      else policy.forbid_reason_codes, REASON_CODES, "router.policy.forbid_reason_codes")
    if set(require_any).intersection(forbid):
        raise Invalid("router.policy: required and forbidden reasons overlap")
    if not isinstance(policy.eval_report, str) or not isinstance(policy.eval_report_sha256, str):
        raise Invalid("router.policy: expected strings for evaluation evidence")
    if policy.eval_report_sha256 and not re.fullmatch(r"[0-9A-Fa-f]{64}", policy.eval_report_sha256):
        raise Invalid("router.policy.eval_report_sha256: expected a SHA-256 hex digest")
    if policy.eval_owner_override != "" and not valid_owner_decision_id(policy.eval_owner_override):
        raise Invalid("router.policy.eval_owner_override: expected an owner decision ID")
    if mode == "active" and not (capabilities and policy.eval_report.strip() and policy.eval_report_sha256):
        raise Invalid("router.policy: active requires a capability and evaluation evidence")
    policy = PolicySettings(auto_fire_capabilities=capabilities, auto_fire_necessity=necessity,
                            require_any_reason_codes=require_any,
                            forbid_reason_codes=forbid, eval_report=policy.eval_report,
                            eval_report_sha256=policy.eval_report_sha256.lower(),
                            eval_owner_override=policy.eval_owner_override)

    limits = QuotaSettings(**_section(raw, "quota", defaults.quota))
    for key in ("auto_per_hour", "auto_per_day", "manual_reserve"):
        _integer(getattr(limits, key), f"router.quota.{key}", minimum=0)
    if not finite_number(limits.codex_window_max_percent) or not 0 < limits.codex_window_max_percent <= 100:
        raise Invalid("router.quota.codex_window_max_percent: expected a number above 0 and at most 100")
    daily_calls = quota.get("delegation", quota.get("chat", {})).get("daily_calls", 40)
    if limits.manual_reserve >= daily_calls or limits.auto_per_day > daily_calls - limits.manual_reserve:
        raise Invalid("router.quota: daily limits exceed delegation quota after manual reserve")

    shadow = ShadowSettings(**_section(raw, "shadow", defaults.shadow))
    audit = AuditSettings(**_section(raw, "audit", defaults.audit))
    _integer(shadow.max_attempts, "router.shadow.max_attempts")
    _integer(audit.retention_days, "router.audit.retention_days")
    return RouterSettings(mode, classifier, policy, limits, shadow, audit)


def ceiling(config):
    try:
        with config.policy_path.open("rb") as file:
            stage = tomllib.load(file).get("router_stage")
    except (AttributeError, OSError, ValueError):
        return "off"
    return MODES[min(stage, 2)] if type(stage) is int and stage >= 0 else "off"


def model_fingerprint(config, *, provider=None):
    if provider is not None and provider.id != "local":
        identity = {"provider_id": provider.id, "model": provider.model, "base_url": provider.base_url}
        return sha256(encode(identity).encode("utf-8")).hexdigest()
    identity = {"strata_model": config.strata_model}
    try:
        state = mapping(parse_json(config.model_state_file.read_text(encoding="utf-8")), "model state")
        identity.update({key: state.get(key) for key in ("profile", "repo", "quant", "file")})
    except (OSError, ValueError, RecursionError):
        pass
    return sha256(encode(identity).encode("utf-8")).hexdigest()


@lru_cache(maxsize=8)
def _read_report(path, file_version):
    body = path.read_bytes()
    return sha256(body).hexdigest(), mapping(parse_json(body), "report")


def _approved_override(report, decision_id):
    if (not decision_id or report.get("owner_override") is not True
            or report.get("owner_override_decision_id") != decision_id):
        return False
    try:
        return datetime.fromisoformat(report["owner_override_at"]).utcoffset() is not None
    except (KeyError, TypeError, ValueError):
        return False


def _evidence_issue(config, *, provider=None):
    policy = config.router.policy
    if not policy.eval_report or not policy.eval_report_sha256:
        return "missing_evidence"
    try:
        path = (config.source.parent / Path(policy.eval_report).expanduser()).resolve()
        stat = path.stat()
        digest, report = _read_report(path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        if digest != policy.eval_report_sha256:
            return "report_sha_mismatch"
        passed = mapping(report.get("gates"), "report.gates").get("pass")
        if passed is not True and not (passed is False and _approved_override(report, policy.eval_owner_override)):
            return "gates_failed"
        if report.get("schema_version") != SCHEMA_VERSION or report.get("prompt_sha") != prompt_sha():
            return "schema_or_prompt_mismatch"
        if report.get("model_fingerprint") != model_fingerprint(config, provider=provider):
            return "model_mismatch"
        capabilities = mapping(report.get("profile"), "report.profile").get("capabilities")
        if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
            return "invalid_report_capabilities"
        if not set(policy.auto_fire_capabilities).issubset(capabilities):
            return "capability_mismatch"
    except (OSError, ValueError, RecursionError, RuntimeError):
        return "unreadable_evidence"
    return None


def evidence_ok(config):
    return _evidence_issue(config) is None


@lru_cache(maxsize=16)
def _log_unready(reason):
    logging.getLogger(__name__).warning("router_active_unready reason=%s", reason)


def effective_mode(config, *, provider=None):
    desired = config.router.mode
    limit = ceiling(config)
    if MODES.index(desired) > MODES.index(limit):
        return limit, "policy_ceiling"
    if desired == "active":
        issue = _evidence_issue(config, provider=provider)
        if issue is not None:
            _log_unready(issue)
            return "shadow", issue
    return desired, "configured"
