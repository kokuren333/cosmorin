# SPDX-License-Identifier: Apache-2.0
"""Routing capabilities and their existing delegation entry points."""

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Capability:
    tool: str | None = None
    launch_workflow: bool = False
    auto_fire_supported: bool = False


CAPABILITIES = MappingProxyType({
    "none": Capability(),
    "web_research": Capability(tool="search", auto_fire_supported=True),
    "code_execution": Capability(tool="codex"),
    "longform_writing": Capability(tool="write"),
    "workflow_execution": Capability(launch_workflow=True),
})


def auto_fire_supported():
    return frozenset(key for key, capability in CAPABILITIES.items() if capability.auto_fire_supported)
