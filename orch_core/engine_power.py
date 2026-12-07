# SPDX-License-Identifier: Apache-2.0
"""Power controls declared by the currently selected local model profile."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from threading import Lock

from .brain_profiles import LOCAL
from .router.eval_safety import engine_lease
from .schema import Invalid, parse_json

MODEL_FIELDS = ("repo", "quant", "file")
OPERATIONS = ("status", "start", "stop")
STATES = {"on", "off", "starting", "stopping", "busy", "unknown"}


def read_object(path):
    try:
        value = parse_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class Control:
    profile: str
    commands: dict
    requires: str | None

    @property
    def available(self):
        return self.requires is None or os.access(self.requires, os.X_OK)

    def call(self, operation):
        return subprocess.run(self.commands[operation], check=True, text=True,
                              capture_output=True, timeout=15, stdin=subprocess.DEVNULL)


def current_control(config):
    state = read_object(config.model_state_file)
    identity = state.get("profile")
    if not isinstance(identity, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", identity):
        return None
    path = config.model_profiles_file
    profile = read_object(path).get(identity)
    if not isinstance(profile, dict) or any(
        not isinstance(profile.get(key), str) or not profile[key] or profile[key] != state.get(key)
        for key in MODEL_FIELDS
    ):
        return None
    control = profile.get("control")
    if not isinstance(control, dict) or control.get("endpoint") != config.strata_url.rstrip("/"):
        return None
    requires = control.get("requires")
    if requires is not None and (not isinstance(requires, str) or not requires.startswith("/") or "\0" in requires):
        return None
    commands = {}
    for operation in OPERATIONS:
        argv = control.get(operation)
        if not isinstance(argv, list) or not argv or any(
            not isinstance(arg, str) or not arg or "\0" in arg for arg in argv
        ):
            return None
        # Relative executable paths are rooted at the profile catalog. No shell is used.
        commands[operation] = (str(path.parent / Path(argv[0])), *argv[1:])
    return Control(identity, commands, requires)


def sample(control):
    unknown = {"state": "unknown", "gpu_memory_mib": None}
    try:
        result = parse_json(control.call("status").stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return unknown
    if not isinstance(result, dict):
        return unknown
    state, memory = result.get("state"), result.get("gpu_memory_mib")
    if not isinstance(state, str) or state not in STATES or (memory is not None and
                                                            (type(memory) is not int or memory < 0)):
        return unknown
    return {"state": state, "gpu_memory_mib": memory}


class PowerError(Exception):
    def __init__(self, status, code, **details):
        self.status = status
        self.code = code
        self.details = details


class EnginePower:
    def __init__(self, config, store):
        self.config = config
        self.store = store
        self.operation = Lock()

    def activity(self):
        with self.store.connection() as db:
            db.execute("BEGIN")
            turns = db.execute(
                "SELECT COUNT(*) FROM chat_turns WHERE provider_id = ? AND finished_at IS NULL", (LOCAL,)
            ).fetchone()[0]
            runs = db.execute(
                "SELECT COUNT(*) FROM runs WHERE state IN ('queued', 'running', 'waiting', 'waiting_for_human')"
            ).fetchone()[0]
        return {"local_turns": turns, "workflow_runs": runs}

    def view(self, control):
        if control is None:
            return {"control": None}
        return {"control": {"profile": control.profile, "available": control.available},
                **sample(control), "activity": self.activity()}

    def status(self):
        return self.view(current_control(self.config))

    def change(self, body):
        action = body.get("action")
        confirmed = body.get("confirmed", False)
        if (body.keys() - {"action", "profile", "confirmed"} or action not in ("start", "stop")
                or not isinstance(body.get("profile"), str) or type(confirmed) is not bool):
            raise Invalid("engine power requires a profile, a start or stop action, and optional confirmation")
        if not self.operation.acquire(blocking=False):
            raise PowerError(409, "engine_power_in_progress")
        try:
            control = current_control(self.config)
            if control is None or control.profile != body["profile"]:
                raise PowerError(409, "engine_power_profile_changed")
            if not control.available:
                raise PowerError(503, "engine_power_owner_setup")
            state = sample(control)["state"]
            source, target = ({"off"}, "on") if action == "start" else ({"on", "starting"}, "off")
            if state == target:
                return
            if state not in source:
                raise PowerError(409, "engine_power_state_changed")
            if action == "stop" and not confirmed:
                activity = self.activity()
                if any(activity.values()):
                    raise PowerError(409, "engine_power_confirmation_required", activity=activity)
            try:
                with engine_lease(self.config.strata_url):
                    if control != current_control(self.config):
                        raise PowerError(409, "engine_power_profile_changed")
                    control.call(action)
            except Invalid:
                raise PowerError(409, "engine_power_engine_busy") from None
            except (OSError, subprocess.SubprocessError):
                # Do not log argv or stderr from deployment-specific control commands.
                raise PowerError(503, "engine_power_failed") from None
        finally:
            self.operation.release()
