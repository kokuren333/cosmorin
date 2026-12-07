# SPDX-License-Identifier: Apache-2.0
"""Non-interactive subscription CLI transport for conversational answers."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, time
from typing import TYPE_CHECKING

from .adapter import minimal_env
from .providers import AdapterError, counters, egress_pattern, provider_error
from .runner import stop_process
from .schema import Invalid, encode, parse_json
from .subscriptions import claude_windows

if TYPE_CHECKING:
    from .config import Config


CONTEXT_BYTES = 24 * 1024
CONTEXT_MESSAGES = 24
PROMPT_HEADER = (
    "Answer the latest user message in the JSON conversation below. "
    "Return only your answer. Do not use tools, files, commands or external lookups.\n"
)
EFFORTS = {
    "claude": {"low", "medium", "high", "xhigh", "max"},
    "agy": {"low", "medium", "high", "xhigh", "max"},
}


def validate_cli(cli, model, effort):
    if cli not in ("codex", "claude", "agy"):
        raise Invalid("CLI provider must use codex, claude or agy")
    if model is not None and (not isinstance(model, str) or not 1 <= len(model.strip()) <= 256
                              or any(ord(char) < 32 or ord(char) == 127 for char in model)
                              or model.lstrip().startswith("-")):
        raise Invalid("invalid CLI model")
    if effort is None:
        return
    if not isinstance(effort, str):
        raise Invalid("unsupported CLI reasoning effort")
    valid = re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", effort) if cli == "codex" else effort in EFFORTS[cli]
    if not valid:
        raise Invalid("unsupported CLI reasoning effort")


@dataclass(frozen=True)
class CliProfile:
    id: str
    display_name: str
    cli: str
    model: str | None = None
    effort: str | None = None
    type: str = "cli"

    def __post_init__(self):
        validate_cli(self.cli, self.model, self.effort)


@dataclass(frozen=True)
class CliOptions:
    config: "Config"
    mode: str
    check_cancelled: Callable[[], None]
    authorize: Callable[[], None]
    workspace: Path
    timeout_s: float
    observe_limits: Callable | None = None


class CliChatBrain:
    def __init__(self, profile, config):
        self.profile = profile
        self.config = config

    def generate(self, messages, options, job, *, authorize_request=None):
        from .chat_brain import CompletionChunk

        if options.schema is not None:
            raise AdapterError("bad_request", "cli_structured_generation_unavailable")
        timeout = options.timeout_s
        if options.deadline is not None:
            timeout = min(timeout, options.deadline - monotonic())
        answer, usage = complete_cli(self.profile, messages, CliOptions(
            self.config, options.mode, job.check, authorize_request or job.check, self.config.data, timeout,
            options.observe_limits,
        ))
        yield CompletionChunk(text=answer, usage=usage, finish_reason="stop")


def conversation_prompt(messages):
    remaining = CONTEXT_BYTES - len(PROMPT_HEADER.encode("utf-8")) - 2  # JSON brackets
    recent = []
    for message in reversed(messages[-CONTEXT_MESSAGES:]):
        record = encode(message)
        size = len(record.encode("utf-8")) + bool(recent)
        if size > remaining:
            if not recent:
                content = message["content"]
                low, high = 0, min(len(content), remaining)
                while low < high:
                    middle = (low + high + 1) // 2
                    excerpt = encode({**message, "content": content[:middle]})
                    if len(excerpt.encode("utf-8")) <= remaining:
                        low = middle
                    else:
                        high = middle - 1
                recent.append(encode({**message, "content": content[:low]}))
            break
        remaining -= size
        recent.append(record)
    return PROMPT_HEADER + "[" + ",".join(reversed(recent)) + "]"


def command_for(profile, scratch, prompt):
    if profile.cli == "codex":
        command = ["codex", "exec", "--json", "--output-last-message", str(scratch / "reply.txt"),
                   "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                   "--sandbox", "read-only", "--disable", "shell_tool", "--disable", "apps",
                   "-c", 'approval_policy="never"', "-c", 'web_search="disabled"']
    elif profile.cli == "claude":
        command = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--safe-mode", "--tools", "",
                   "--strict-mcp-config", "--no-session-persistence", "--permission-prompts", "none",
                   "--system-prompt", "Answer conversationally using the supplied messages."]
    else:
        command = ["agy", "--output-format", "json", "--mode", "plan", "--sandbox", "--disable-slash-commands",
                   "--log-file", str(scratch / "agy.log"), f"-p={prompt}"]
    if profile.model is not None:
        command.extend(["--model", profile.model])
    if profile.effort is not None:
        flag, value = ("-c", f'model_reasoning_effort="{profile.effort}"') if profile.cli == "codex" else (
            "--effort", profile.effort)
        command.extend([flag, value])
    if profile.cli == "codex":
        command.append("-")
    return command


def result_record(line):
    try:
        value = parse_json(line)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def parse_reply(cli, stdout, stderr, returncode, scratch, observe_limits=None):
    usage = {}
    answer = None
    errors = [stderr.decode("utf-8", "replace")]
    failed = returncode != 0
    if cli == "codex":
        for line in stdout.splitlines():
            event = result_record(line)
            if event.get("type") == "turn.completed":
                usage = event.get("usage")
            elif event.get("type") == "turn.failed":
                failed = True
                errors.append(encode(event))
            elif event.get("type") == "error":
                errors.append(encode(event))
        final = scratch / "reply.txt"
        if not failed and final.is_file():
            try:
                answer = final.read_text(encoding="utf-8")
            except UnicodeError as error:
                raise AdapterError("schema_invalid", "cli_invalid_response") from error
    elif cli == "claude":
        result = {}
        readings = {}
        for line in stdout.splitlines():
            event = result_record(line)
            if event.get("type") == "rate_limit_event":
                readings.update(claude_windows(event.get("rate_limit_info")))
            elif event.get("type") == "result" or ("type" not in event and "result" in event):
                result = event
        if readings and observe_limits is not None:
            observe_limits(readings, time())
        answer = result.get("result")
        usage = result.get("usage")
        failed = failed or result.get("is_error") is True
        if failed:
            errors.append(str(result.get("error", answer or "")))
    else:
        result = result_record(stdout)
        if isinstance(result.get("result"), dict):
            result = result["result"]
        answer = result.get("response")
        usage = result.get("usage")
        failed = failed or result.get("is_error") is True or result.get("status") == "ERROR"
        if failed:
            errors.append(str(result.get("error", answer or "")))
    if failed:
        detail = "\n".join(errors)
        if re.search(r"not logged in|login required|authentication (?:required|failed|interrupted)", detail, re.I):
            raise AdapterError("bad_request", "cli_authentication_required")
        kind = provider_error(detail).kind
        raise AdapterError(kind, {
            "bad_request": "cli_rejected_request",
            "provider_limit": "cli_provider_limit",
            "transient": "cli_transport_error",
        }.get(kind, "cli_failed"))
    if not isinstance(answer, str) or not answer.strip():
        raise AdapterError("schema_invalid", "cli_invalid_response")
    cached = {"codex": "cached_input_tokens", "claude": "cache_read_input_tokens", "agy": "cache_read_tokens"}
    counts = counters(usage if isinstance(usage, dict) else {}, cached_key=cached[cli])
    return answer.strip(), {key: value for key, value in counts.items() if type(value) is int and value >= 0}


def complete_cli(profile, messages, options):
    """Return a completed answer and measured usage for a CLI provider profile."""
    return complete_prompt(profile, conversation_prompt(messages), options)


def complete_prompt(profile, prompt, options):
    if options.mode != "normal":
        raise AdapterError("refused", "cli_brain_unavailable_in_secret")
    if not isinstance(profile, CliProfile):
        profile = CliProfile(profile.id, profile.display_name, profile.cli, profile.model, profile.effort)
    config = options.config
    if rule := egress_pattern(config, prompt):
        raise AdapterError("refused", rule)
    env = minimal_env(path=config.adapter_path, home=Path.home(), lang=config.adapter_lang)
    if profile.cli == "claude":
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    with TemporaryDirectory(prefix="brain-cli-", dir=options.workspace) as folder:
        scratch = Path(folder)
        command = command_for(profile, scratch, prompt)
        options.check_cancelled()
        options.authorize()
        options.check_cancelled()
        if options.timeout_s <= 0:
            raise AdapterError("timeout", "cli_timeout")
        stdin = subprocess.DEVNULL if profile.cli == "agy" else subprocess.PIPE
        try:
            child = subprocess.Popen(command, cwd=scratch, env=env, stdin=stdin,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        except OSError as error:
            raise AdapterError("unavailable", "cli_start_failed") from error
        try:
            deadline = monotonic() + options.timeout_s
            input_bytes = None if stdin == subprocess.DEVNULL else prompt.encode("utf-8")
            while True:
                options.check_cancelled()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise AdapterError("timeout", "cli_timeout")
                try:
                    stdout, stderr = child.communicate(input_bytes, timeout=min(0.1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    input_bytes = None
            options.check_cancelled()
        except BaseException:
            stop_process(child, config.terminate_grace_s)
            raise
        return parse_reply(profile.cli, stdout, stderr, child.returncode, scratch, options.observe_limits)
