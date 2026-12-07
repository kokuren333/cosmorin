# SPDX-License-Identifier: Apache-2.0
"""Adapter protocol and isolation requirements shared by the runner and adapters."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache


PROTOCOL = "orch.adapter/1"
CHAT_PROVIDER = "chat-provider"
LUNA = "gpt-6-luna"
CLOUD_MODELS = {
    "codex-search": frozenset({LUNA}),
    "codex-image": frozenset({LUNA, "gpt-6.2-sol"}),
    "codex-exec": frozenset({"gpt-6.2-sol", LUNA}),
    "claude-write": frozenset({"haiku", "sonnet", "opus"}),
}
API_WORKERS = {"openai-api": "api.openai.com", "anthropic-api": "api.anthropic.com"}
HUMAN_KINDS = frozenset({"human-approval", "human-wait"})
LOCAL = frozenset({"local-llm", "program", "job"}) | HUMAN_KINDS
EXIT_ERRORS = {
    10: "schema_invalid", 11: "transient", 12: "provider_limit",
    13: "bad_request", 14: "refused", 124: "timeout",
}
RETRY_ERRORS = frozenset({"timeout", "transient", "schema_invalid"})
ESCALATION_ERRORS = RETRY_ERRORS | {"failed"}


@dataclass(frozen=True)
class Isolation:
    boundary: str
    cli_policy: str


ISOLATION = {
    "local-llm": Isolation("loopback", "configured Strata endpoint"),
    "codex-search": Isolation("outside-l1", "Codex read-only, fixed Luna"),
    "codex-image": Isolation("outside-l1", "Codex workspace-write in scratch, image_generation, network off"),
    "claude-write": Isolation("outside-l1", "Claude tools disabled"),
    "codex-exec": Isolation("outside-l1", "Codex workspace-write in scratch only"),
    "program": Isolation("inside-l1", "WASI subprocess with explicit directory capabilities"),
    "human-approval": Isolation("runner", "no subprocess"),
    "human-wait": Isolation("runner", "no subprocess"),
}


@dataclass(frozen=True)
class CloudExtension:
    models: frozenset[str]
    provider: str
    policy: tuple[frozenset[str], frozenset[str]]
    configure: Callable
    outputs: Callable
    input_media: str


@cache
def extensions(sprite):
    if not sprite:
        return {}
    from .sprite_component import register

    return register()


def registered_extensions(config):
    return extensions(config.profile.enabled("sprite"))


def stored_extension(kind):
    if kind in LOCAL or kind in CLOUD_MODELS or kind in API_WORKERS or kind == CHAT_PROVIDER:
        return None
    try:
        return extensions(True).get(kind)
    except ModuleNotFoundError as error:
        if error.name != f"{__package__}.sprite_component":
            raise
        return None


def enabled_kind(config, kind):
    if kind == CHAT_PROVIDER:
        return config.profile.data["edition"] == "dev"
    return kind in LOCAL or kind in CLOUD_MODELS or kind in API_WORKERS or kind in registered_extensions(config)


def is_cloud(kind):
    # Kind names from normalized workflows are either local or cloud.
    return kind is not None and kind not in LOCAL


def minimal_env(*, path, home, lang):
    return {"PATH": str(path), "HOME": str(home), "LANG": lang}


def allowed_in_mode(mode, kind):
    if kind in LOCAL:
        return mode in {"normal", "secret"}
    return mode == "normal" and (
        kind == CHAT_PROVIDER or kind in CLOUD_MODELS or kind in API_WORKERS or stored_extension(kind) is not None
    )
