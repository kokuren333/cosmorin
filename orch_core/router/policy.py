# SPDX-License-Identifier: Apache-2.0
"""Deterministic policy evaluation with no execution or persistence."""

from dataclasses import dataclass

from .capabilities import auto_fire_supported
from .settings import AUTO_FIRE_NECESSITIES, FORBID, REQUIRE_ANY
from .types import PolicyProposal


EXPLICIT_RESEARCH_REASONS = frozenset({"EXTERNAL_VERIFICATION_REQUIRED", "EXPLICIT_RESEARCH_REQUEST"})
EXPLICIT_REQUEST_REASONS = EXPLICIT_RESEARCH_REASONS | {"CURRENT_INFORMATION"}
TRANSFORMATION_VETOES = frozenset({"CONTEXT_SUFFICIENT", "TRANSFORMATION_ONLY"})


@dataclass(frozen=True)
class Profile:
    chat_modes: tuple[str, ...] = ("auto",)
    capabilities: tuple[str, ...] = ("web_research",)
    necessity: tuple[str, ...] = ("required",)
    require_any: tuple[str, ...] = REQUIRE_ANY
    forbid: tuple[str, ...] = FORBID
    simulate: bool = False
    auto_per_hour: int = 6
    auto_per_day: int = 20
    manual_reserve: int = 10
    codex_window_max_percent: float = 80


SIMULATED_PHASE2 = Profile(simulate=True)


@dataclass(frozen=True)
class Context:
    status: str = "ok"
    origin: str = "user_turn"
    chat_mode: str = "auto"
    explicit_tool: str | None = None
    explicit_search: str = "off"
    explicit_workflow: bool = False
    private_taint: bool = False
    ref_conf_max: str = "normal"
    delegate_run_id: str | None = None
    concurrent_auto: int = 0
    auto_calls_hour: int = 0
    auto_calls_day: int = 0
    daily_calls: int = 0
    daily_limit: int = 40
    codex_used_percent: float | None = None


@dataclass(frozen=True)
class PolicyResult:
    would_fire: bool
    denied_by: str | None
    checks: dict[str, bool]


def profile_from_config(config):
    policy = config.router.policy
    limits = config.router.quota
    return Profile(policy.auto_fire_chat_modes, policy.auto_fire_capabilities, policy.auto_fire_necessity,
                   policy.require_any_reason_codes, policy.forbid_reason_codes,
                   auto_per_hour=limits.auto_per_hour, auto_per_day=limits.auto_per_day,
                   manual_reserve=limits.manual_reserve, codex_window_max_percent=limits.codex_window_max_percent)


def within_auto_fire_limits(hour, day, hourly_limit, daily_limit):
    return (hourly_limit == 0 or hour < hourly_limit) and (daily_limit == 0 or day < daily_limit)


def evaluate(proposal: PolicyProposal | None, ctx: Context, profile: Profile) -> PolicyResult:
    if ctx.status != "ok" or proposal is None:
        return PolicyResult(False, "G0", {"G0": False})
    reasons = set(proposal.reason_codes)
    forbidden = reasons.intersection(profile.forbid)
    if (proposal.decision == "delegate" and proposal.necessity == "required"
            and reasons.intersection(EXPLICIT_REQUEST_REASONS)):
        forbidden.discard("STABLE_KNOWLEDGE")
    explicit_research_conflict = (
        proposal.decision == "delegate" and proposal.capability == "web_research"
        and proposal.necessity == "required" and bool(reasons & EXPLICIT_RESEARCH_REASONS)
        and bool(reasons & TRANSFORMATION_VETOES)
    )
    if explicit_research_conflict:
        forbidden.difference_update(TRANSFORMATION_VETOES)
    checks = {"G0": True, "G1": ctx.origin == "user_turn"}
    if not profile.simulate:
        checks["G2"] = ctx.chat_mode == "auto" and ctx.chat_mode in profile.chat_modes
    checks.update({
        "G3": ctx.explicit_tool is None and ctx.explicit_search == "off" and not ctx.explicit_workflow,
        "G4": not ctx.private_taint and ctx.ref_conf_max == "normal",
        "G5": (proposal.decision == "delegate" and proposal.capability in profile.capabilities
               and proposal.capability in auto_fire_supported() and proposal.necessity in AUTO_FIRE_NECESSITIES
               and proposal.necessity in profile.necessity
               and (not proposal.context_sufficient or explicit_research_conflict)),
        "G6": bool(reasons.intersection(profile.require_any)) and not forbidden,
    })
    if not profile.simulate:
        checks.update({
            "G7": ctx.delegate_run_id is None,
            "G8": ctx.concurrent_auto == 0,
            "G9": within_auto_fire_limits(ctx.auto_calls_hour, ctx.auto_calls_day,
                                          profile.auto_per_hour, profile.auto_per_day),
            "G10": ctx.daily_calls < ctx.daily_limit - profile.manual_reserve,
            "G11": (ctx.codex_used_percent is None or ctx.codex_used_percent < profile.codex_window_max_percent),
        })
    denied_by = next((rule for rule, allowed in checks.items() if not allowed), None)
    return PolicyResult(denied_by is None, denied_by, checks)
