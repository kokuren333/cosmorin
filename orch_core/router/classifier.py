# SPDX-License-Identifier: Apache-2.0
"""Run one bounded local inference and validate its proposal."""

from dataclasses import dataclass, field
from http.client import HTTPException
from time import monotonic
from unicodedata import normalize

from ..chat import AdapterError, Cancelled
from .types import ROUTE_SCHEMA, SCHEMA_VERSION, Proposal, Task, parse

SEARCH_FOLLOWUPS = frozenset({
    "検索できないの", "検索できないんですか", "検索できない", "検索して", "検索してください",
    "can you search", "can't you search", "please search",
})


@dataclass(frozen=True)
class Classification:
    status: str
    proposal: Proposal | None = None
    flags: dict = field(default_factory=dict)
    latency_ms: int | None = None
    usage: dict = field(default_factory=dict)


def explicit_search_followup(user_input):
    # The caller verifies that the immediately preceding turn was answered directly.
    wording = normalize("NFKC", user_input).strip().rstrip("?!。").strip().casefold()
    if wording not in SEARCH_FOLLOWUPS:
        return None
    return Classification("ok", Proposal(
        schema_version=SCHEMA_VERSION, intent="explicit_research", evidence_spans=(user_input.strip()[:60],),
        context_sufficient=False, reason_codes=("EXPLICIT_RESEARCH_REQUEST",), necessity="required",
        capability="web_research", decision="delegate", reason="Explicit search follow-up after a direct answer",
        task=Task("Search for sources on the topic of the previous user turn.", (), "primary_preferred",
                  "cited_findings"),
        confidence=1.0,
    ), flags={"evidence_verified": True, "explicit_search_followup": True})


def request_kwargs(settings):
    return {
        "schema": ROUTE_SCHEMA,
        "schema_name": "route",
        "max_tokens": settings.max_output_tokens,
        "temperature": settings.temperature,
        "timeout_s": settings.timeout_ms / 1000,
        "stream": True,
        "thinking": settings.thinking,
        "span_kind": "router",
        "preempt": False,
    }


def classify(host, job, messages, *, trace_turn=None, user_input):
    started = monotonic()
    flags, usage, proposal = {}, {}, None
    settings = host.config.router.classifier
    try:
        raw, usage, finish, _, _ = host.complete(
            job, messages, trace_turn=trace_turn, **request_kwargs(settings),
        )
        status, proposal, flags = parse(raw, finish, user_input)
    except Cancelled:
        status = "preempted"
    except TimeoutError:
        status = "preempted" if job.stop.is_set() else "timeout"
    except (AdapterError, OSError, HTTPException):
        status = "preempted" if job.stop.is_set() else "unavailable"
    except (ValueError, TypeError, AttributeError, RecursionError):
        status = "preempted" if job.stop.is_set() else "invalid_json"
    elapsed_ms = (monotonic() - started) * 1000
    if job.stop.is_set():
        status, proposal, flags = "preempted", None, {}
    elif elapsed_ms >= settings.timeout_ms:
        status, proposal, flags = "timeout", None, {}
    return Classification(status, proposal, flags, round(elapsed_ms), usage)
