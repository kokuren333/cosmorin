# SPDX-License-Identifier: Apache-2.0
"""Power controls for the local inference server."""

from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import re
import stat
import subprocess
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from .brain_profiles import LOCAL
from .profile import ROOT
from .router.eval_safety import engine_lease
from .schema import Invalid, mapping, parse_json

MODEL_FIELDS = ("repo", "quant", "file")
OPERATIONS = ("status", "start", "stop")
STATES = {"on", "off", "starting", "stopping", "busy", "unknown"}
UNKNOWN = {"state": "unknown", "gpu_memory_mib": None}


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


@dataclass(frozen=True)
class LocalControl:
    profile = LOCAL
    directory: Path
    commands: dict[str, tuple[str, ...]] = field(repr=False)
    health_url: str = field(repr=False)
    timeout_s: int

    @classmethod
    def read(cls, raw, directory, settings, endpoint):
        if (not stat.S_ISREG(settings.st_mode) or settings.st_uid != os.geteuid()
                or settings.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise Invalid("engine_power requires a config/local.toml owned and writable only by the runtime user")
        raw = mapping(raw, "engine_power")
        if raw.keys() - {"start", "stop", "process", "health_url", "timeout_s"}:
            raise Invalid("engine_power: unknown setting")
        commands = {}
        for operation in ("start", "stop", "process"):
            if operation == "process" and operation not in raw:
                continue
            argv = raw.get(operation)
            if (not isinstance(argv, list) or not argv
                    or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
                    or not Path(argv[0]).is_absolute()):
                raise Invalid(f"engine_power.{operation}: expected an argv array with an absolute executable")
            commands[operation] = tuple(argv)
        default_health = f"{endpoint.removesuffix('/v1')}/health" if "process" in commands else None
        url = raw.get("health_url", default_health)
        if not isinstance(url, str) or re.search(r"[^\x21-\x7e]", url):
            raise Invalid("engine_power.health_url: expected an HTTP URL on server.strata_url")
        try:
            address = urlsplit(url)
        except ValueError:
            raise Invalid("engine_power.health_url: expected an HTTP URL on server.strata_url") from None
        if address.scheme != "http" or address.netloc != urlsplit(endpoint).netloc or "#" in url:
            raise Invalid("engine_power.health_url: expected an HTTP URL on server.strata_url")
        timeout = raw.get("timeout_s", 120)
        if type(timeout) is not int or not 1 <= timeout <= 900:
            raise Invalid("engine_power.timeout_s: expected an integer from 1 to 900")
        return cls(directory, commands, url, timeout)

    @property
    def available(self):
        return os.geteuid() != 0 and all(os.access(argv[0], os.X_OK) for argv in self.commands.values())

    def call(self, operation):
        return subprocess.run(self.commands[operation], check=operation != "process",
                              cwd=self.directory, timeout=2 if operation == "process" else 15,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def state(self):
        process = None
        if "process" in self.commands:
            try:
                process = self.call("process").returncode
            except (OSError, subprocess.SubprocessError):
                return "unknown"
            if process not in (0, 1):
                return "unknown"

        url = urlsplit(self.health_url)
        connection = HTTPConnection(url.hostname, url.port, timeout=2)
        try:
            path = url.path or "/"
            connection.request("GET", f"{path}?{url.query}" if url.query else path)
            with connection.getresponse() as response:
                if 200 <= response.status < 300 and process != 1:
                    return "on"
                if response.status == 503 and process == 0:
                    return "starting"
        except ConnectionRefusedError:
            return "starting" if process == 0 else "off"
        except (OSError, HTTPException):
            pass
        finally:
            connection.close()
        return "unknown"


def current_control(config):
    if config.profile.data["edition"] == "public":
        return config.local_engine_power
    if not (ROOT / "profiles/dev.profile.toml").is_file():
        return None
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
    try:
        result = parse_json(control.call("status").stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return UNKNOWN
    if not isinstance(result, dict):
        return UNKNOWN
    state, memory = result.get("state"), result.get("gpu_memory_mib")
    if not isinstance(state, str) or state not in STATES or (memory is not None and
                                                            (type(memory) is not int or memory < 0)):
        return UNKNOWN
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
        self.local_state_lock = Lock()
        self.transition = None
        self.unverified_target = None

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
        observed = self.sample_local(control) if isinstance(control, LocalControl) else sample(control)
        return {"control": {"profile": control.profile, "available": control.available},
                **observed, "activity": self.activity()}

    def sample_local(self, control):
        if not control.available:
            return UNKNOWN
        with self.local_state_lock:
            target, deadline = self.transition or (None, None)
            if target is not None and deadline is None:
                return self.transition_view(target)
            state = control.state()
            if target is not None:
                if state != target and monotonic() < deadline:
                    return self.transition_view(target)
                self.transition = None
                self.unverified_target = target if state != target else None
            if state == self.unverified_target:
                self.unverified_target = None
            observed = UNKNOWN | {"state": state}
            if self.unverified_target is not None:
                observed["error"] = "engine_power_unverified"
            return observed

    @staticmethod
    def transition_view(target):
        return UNKNOWN | {"state": "starting" if target == "on" else "stopping", "in_progress": True}

    def call_local(self, control, action, target):
        with self.local_state_lock:
            self.transition = (target, None)
            self.unverified_target = None
        deadline = None
        try:
            control.call(action)
            deadline = monotonic() + control.timeout_s
        finally:
            with self.local_state_lock:
                self.transition = (target, deadline) if deadline is not None else None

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
            local = isinstance(control, LocalControl)
            observed = self.sample_local(control) if local else sample(control)
            if observed.get("in_progress"):
                raise PowerError(409, "engine_power_in_progress")
            state = observed["state"]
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
                    if local:
                        self.call_local(control, action, target)
                    else:
                        control.call(action)
            except Invalid:
                raise PowerError(409, "engine_power_engine_busy") from None
            except (OSError, subprocess.SubprocessError):
                # Do not log argv or stderr from deployment-specific control commands.
                code = "engine_power_command_failed" if local else "engine_power_failed"
                raise PowerError(503, code) from None
        finally:
            self.operation.release()
