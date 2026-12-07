# SPDX-License-Identifier: Apache-2.0
"""Provider transports and their output formats."""

from copy import deepcopy
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from ipaddress import ip_address, ip_network
import os
from pathlib import Path
import re
import shutil
import subprocess
from time import time_ns
import unicodedata
from urllib.parse import urlsplit

from . import egress, modes
from .adapter import API_WORKERS, CLOUD_MODELS, LUNA, minimal_env, registered_extensions
from .schema import Invalid, encode, finite_number, mapping, parse_json
from .subscriptions import claude_windows
from .workflow_contract import binary_signature


class AdapterError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


class CompletionResponseError(AdapterError):
    """The provider returned an error inside a successful HTTP response."""


class IncompleteCompletionStream(AdapterError):
    """The provider closed the stream before its completion marker."""


PROVIDERS = {
    "local-llm": "strata", "program": "program", "codex-search": "openai-codex",
    **{kind: kind for kind in API_WORKERS},
    "codex-image": "openai-codex", "codex-exec": "openai-codex", "claude-write": "anthropic-claude",
}
PRIVATE_RANGES = ("is_private", "is_loopback", "is_link_local")
TAILSCALE_RANGE = ip_network("100.64.0.0/10")
ADDRESS_CANDIDATES = re.compile(
    r"(?<![\w:])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)|"
    r"(?<![\w:])[0-9a-fA-F:.]*:[0-9a-fA-F:.]*:[0-9a-fA-F:.]*(?![\w:])"
)


def provider_name(kind, config):
    extension = registered_extensions(config).get(kind)
    return extension.provider if extension else PROVIDERS.get(kind)


def egress_pattern(config, payload, *, delegation=False):
    payload = unicodedata.normalize("NFKC", payload)
    for name, pattern in config.egress_deny:
        if pattern.search(payload):
            return name
    for match in ADDRESS_CANDIDATES.finditer(payload):
        try:
            address = ip_address(match[0].rstrip("."))
        except ValueError:
            continue
        address = getattr(address, "ipv4_mapped", None) or address
        if delegation and address.version == 4 and ":" not in match[0]:
            continue
        if address in TAILSCALE_RANGE:
            return "tailscale_ip"
        if any(getattr(address, attribute) for attribute in PRIVATE_RANGES):
            return "internal_ip"
    return None


def output_schema(request):
    schemas = {}
    for entry in request["outputs"]:
        schema = entry.get("schema")
        if schema is None:
            schema = parse_json(Path(entry["schema_path"]).read_text(encoding="utf-8")) if entry["schema_path"] else {}
        schemas[entry["name"]] = schema if entry["base"] == "json" else {"type": "string"}
    if len(schemas) == 1:
        return next(iter(schemas.values())) if request["outputs"][0]["base"] == "json" else None
    if schemas:
        return {"type": "object", "properties": schemas, "required": list(schemas), "additionalProperties": False}
    return None


def structured_prompt(prompt, schema):
    if schema is None:
        return prompt
    return f"{prompt}\n\nReturn only JSON matching this schema, with no Markdown fences:\n{encode(schema)}"


def guarded_prompt(request, extensions=()):
    schema = None if request["kind"] in extensions else output_schema(request)
    prompt = structured_prompt(request["prompt"], schema)
    if codex_wraps(request.get("kind"), schema):
        prompt += '\nWrap your complete answer in the string field "answer". '
        if schema is not None:
            prompt += "The string must contain the serialized JSON requested above."
    return prompt, schema


def codex_wraps(kind, schema):
    if kind not in ("codex-search", "codex-exec") or kind == "codex-exec" and schema is None:
        return False
    return schema is None or schema.get("type") != "object" or not codex_accepts_schema(schema)


def cloud_payload(config, request):
    """The shared launch guard for cloud adapters, including direct invocations."""
    if modes.request_mode(config, request) != "normal":
        raise AdapterError("refused", "secret_mode")
    prompt, schema = guarded_prompt(request, registered_extensions(config))
    delegation = request.get("delegation", False)
    if delegation and request.get("egress_payload_sha") != egress.sha(prompt):
        raise AdapterError("refused", "payload_mismatch")
    pattern = egress_pattern(config, prompt, delegation=delegation)
    if pattern:
        raise AdapterError("refused", pattern)
    return prompt, schema


def counters(source, *, input_key="input_tokens", output_key="output_tokens", cached_key="cached_input_tokens"):
    return {key: source.get(original) for key, original in
            (("in_tok", input_key), ("out_tok", output_key), ("cached_tok", cached_key))}


def local_counters(message, usage):
    values = message.get("usage") or {}
    timings = message.get("timings") or {}
    details = values.get("prompt_tokens_details") or {}
    completion_details = values.get("completion_tokens_details") or {}
    updates = {
        "in_tok": values.get("prompt_tokens", timings.get("prompt_n")),
        "out_tok": values.get("completion_tokens", timings.get("predicted_n")),
        "cached_tok": details.get("cached_tokens", timings.get("cache_n")),
        "reasoning_tok": completion_details.get("reasoning_tokens"),
        "tokens_per_second": timings.get("predicted_per_second"),
    }
    usage.update({name: value for name, value in updates.items()
                  if finite_number(value) and 0 <= value < 2**63})


def strata_reply(response, usage):
    if response.getheader("Content-Type", "").split(";", 1)[0].strip() != "text/event-stream":
        message = parse_json(response.read())
        local_counters(message, usage)
        return message["choices"][0]["message"]["content"]
    parts = []
    for message in strata_events(response, usage):
        for choice in message.get("choices", []):
            delta = choice.get("delta") or {}
            if delta.get("content"):
                parts.append(delta["content"])
    return "".join(parts)


def strata_events(response, usage, *, count=local_counters):
    data = []
    for raw in response:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            event = "\n".join(data)
            data.clear()
            if event == "[DONE]":
                return
            message = parse_json(event)
            if message.get("error"):
                raise CompletionResponseError("transient", "local_unavailable")
            count(message, usage)
            yield message
    raise IncompleteCompletionStream("transient", "local_unavailable")


def local_llm(config, request, usage):
    schema = output_schema(request)
    params = request["params"]
    usage["model"] = params.get("model") or config.strata_model
    endpoint = urlsplit(config.strata_url)
    body = {
        "model": usage["model"], "messages": [{"role": "user", "content": structured_prompt(request["prompt"], schema)}],
        "stream": True, "stream_options": {"include_usage": True},
        "max_tokens": min(params.get("max_tokens", config.generation_cap), config.generation_cap),
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if "temperature" in params:
        body["temperature"] = params["temperature"]
    if schema:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "orch_result", "schema": schema}}
    while True:
        connection = HTTPConnection(endpoint.hostname, endpoint.port, timeout=request["timeout_s"])
        try:
            usage["calls"] += 1
            connection.request("POST", "/v1/chat/completions", encode(body).encode("utf-8"),
                               {"Content-Type": "application/json"})
            with connection.getresponse() as response:
                if response.status == 200:
                    return strata_reply(response, usage)
                if response.status in (400, 422) and "response_format" in body:
                    detail = response.read(8192).decode("utf-8", "replace").lower()
                    if any(word in detail for word in ("response_format", "json_schema", "grammar")):
                        del body["response_format"]
                        continue
                if response.status >= 500 or response.status in (404, 408, 429):
                    raise AdapterError("transient", "local_unavailable")
                raise AdapterError("bad_request", f"Strata HTTP {response.status}")
        except (OSError, HTTPException) as error:
            raise AdapterError("transient", "local_unavailable") from error
        finally:
            connection.close()


def provider_error(detail):
    if re.search(r"rate.limit|usage.limit|quota exceeded|too many requests|\b429\b", detail, re.I):
        return AdapterError("provider_limit", "provider_limit")
    if re.search(r"timed? out|timeout|connection|stream disconnected|overload|\b5\d\d\b", detail, re.I):
        return AdapterError("transient", "provider_transport_error")
    if re.search(r"not logged in|login required|authenticat|unsupported model|model not found|invalid schema|"
                 r"\b(?:400|401|403)\b", detail, re.I):
        return AdapterError("bad_request", "provider_rejected_request")
    return AdapterError("failed", "provider_failed")


def codex_schema(schema):
    """Codex's structured output requires closed objects."""
    schema = deepcopy(schema)
    if "properties" in schema:
        schema["additionalProperties"] = False
        schema["properties"] = {name: codex_schema(value) for name, value in schema["properties"].items()}
    if "items" in schema:
        schema["items"] = codex_schema(schema["items"])
    return schema


def codex_accepts_schema(schema):
    if not any(key in schema for key in ("type", "enum")):
        return False
    if schema.get("type") == "object":
        properties = schema.get("properties", {})
        return (properties.keys() == set(schema.get("required", []))
                and all(codex_accepts_schema(item) for item in properties.values()))
    return schema.get("type") != "array" or codex_accepts_schema(schema.get("items", {}))


THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
MAX_GENERATED_PNG = 32 * 1024 * 1024


def image_attachments(request, scratch):
    outputs = request["outputs"]
    if len(outputs) != 1 or outputs[0]["base"] != "png":
        raise AdapterError("bad_request", "codex-image requires one PNG output")
    images = [item for item in request["inputs"] if "path" in item and item["type"] == "character-ref"]
    if len(images) != 1:
        raise AdapterError("bad_request", "codex-image requires one character image")
    item = images[0]
    if not re.fullmatch(r"[a-z0-9_]+", item["name"]):
        raise AdapterError("bad_request", "invalid image attachment name")
    source = Path(item["path"])
    if not source.is_file() or source.stat().st_size > MAX_GENERATED_PNG:
        raise AdapterError("bad_request", "invalid image attachment")
    with source.open("rb") as data:
        if not binary_signature("png", data.read(8)):
            raise AdapterError("schema_invalid", "invalid image attachment")
    incoming = scratch / "in"
    incoming.mkdir()
    (scratch / "out").mkdir()
    output = incoming / f"{item['name']}.png"
    shutil.copyfile(source, output)
    return ["-i", str(output)]


def generated_png(scratch, codex_home, thread, started_ns):
    folders = []
    if isinstance(thread, str) and THREAD_ID.fullmatch(thread):
        folders.append(codex_home / "generated_images" / thread)
    folders.append(scratch / "out")
    for folder in folders:
        if folder.is_symlink() or not folder.is_dir():
            continue
        candidates = []
        for path in folder.glob("*.png"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            if info.st_mtime_ns >= started_ns and info.st_size <= MAX_GENERATED_PNG:
                candidates.append((info.st_mtime_ns, path))
        for _, path in sorted(candidates, reverse=True):
            try:
                with path.open("rb") as data:
                    body = data.read(MAX_GENERATED_PNG + 1)
            except OSError:
                continue
            if len(body) <= MAX_GENERATED_PNG and binary_signature("png", body):
                return body
    raise AdapterError("failed", "no_image_generated")


def workflow_api(config, request, usage):
    from .brain_profiles import workflow_api_profile

    prompt, schema = cloud_payload(config, request)
    kind = request["kind"]
    profile = workflow_api_profile(config, kind)
    credential = profile.credentials(config.source)
    model = request["params"].get("model")
    if model != profile.model:
        raise AdapterError("bad_request", "workflow API model changed since admission")
    usage["model"] = model
    tokens = min(request["params"].get("max_tokens", config.generation_cap), config.generation_cap)
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": tokens}
    headers = {"Content-Type": "application/json"}
    if kind == "openai-api":
        path = "/v1/chat/completions"
        headers["Authorization"] = f"Bearer {credential}"
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "orch_result", "schema": schema}}
    else:
        path = "/v1/messages"
        headers.update({"x-api-key": credential, "anthropic-version": "2023-06-01"})
        if schema is not None:
            # The only declared tool captures the output JSON. No tool is executed.
            body.update(tools=[{"name": "orch_result", "input_schema": schema}],
                        tool_choice={"type": "tool", "name": "orch_result", "disable_parallel_tool_use": True})
    connection = HTTPSConnection(API_WORKERS[kind], timeout=request["timeout_s"])
    try:
        if modes.request_mode(config, request) != "normal":
            raise AdapterError("refused", "secret_mode")
        usage["calls"] += 1
        connection.request("POST", path, encode(body).encode("utf-8"), headers)
        with connection.getresponse() as reply:
            status = reply.status
            if status == 429:
                raise AdapterError("provider_limit", "provider_limit")
            if status != 200:
                raise AdapterError("transient" if status >= 500 or status == 408 else "bad_request",
                                   f"workflow API HTTP {status}")
            raw = reply.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise AdapterError("schema_invalid", "workflow API response too large")
        answer = mapping(parse_json(raw), "workflow API result")
        if kind == "openai-api":
            usage.update(counters(answer.get("usage", {}), input_key="prompt_tokens", output_key="completion_tokens"))
            choices = answer.get("choices", [])
            if choices:
                return choices[0].get("message", {}).get("content")
        else:
            usage.update(counters(answer.get("usage", {})))
            contents = answer.get("content", [])
            if schema is None:
                return "".join(block["text"] for block in contents if block.get("type") == "text")
            captures = [block["input"] for block in contents
                        if block.get("type") == "tool_use" and block.get("name") == "orch_result"]
            if len(captures) == 1:
                return encode(captures[0])
        raise AdapterError("schema_invalid", "workflow API response is missing its output")
    except (OSError, HTTPException) as error:
        raise AdapterError("transient", "workflow API unavailable") from error
    finally:
        connection.close()


def cloud_cli(config, request, usage):
    prompt, schema = cloud_payload(config, request)
    kind = request["kind"]
    model = request["params"].get("model", LUNA if kind == "codex-search" else None)
    extension = registered_extensions(config).get(kind)
    models = extension.models if extension else CLOUD_MODELS.get(kind, ())
    if not isinstance(model, str) or model not in models:
        raise AdapterError("bad_request", f"unsupported model for {kind}")
    usage["model"] = model
    claude = kind == "claude-write" or extension is not None
    imagegen = kind == "codex-image"
    effort = request["params"].get("effort", "medium")
    efforts = {"low", "medium", "high", "xhigh", "max"} if claude else {
        "minimal", "low", "medium", "high", "xhigh"}
    if not isinstance(effort, str) or effort not in efforts:
        raise AdapterError("bad_request", "unsupported provider effort")
    scratch = Path(request["scratch_dir"])
    wrapped = False
    web = request["params"].get("web", False)
    if web and (kind != "codex-exec" or not request.get("delegation")):
        raise AdapterError("bad_request", "web is only available for the research delegation")
    if any(scratch.iterdir()):
        raise AdapterError("bad_request", "cloud scratch directory must be empty")
    env = minimal_env(path=config.adapter_path, home=Path.home(), lang=config.adapter_lang)
    if claude:
        command = ["claude", "-p", "--model", model, "--effort", effort, "--output-format", "stream-json", "--verbose",
                   "--tools", "", "--no-session-persistence", "--strict-mcp-config"]
        if extension is not None:
            extension.configure(config, request, command, env)
        else:
            command.extend(["--safe-mode", "--system-prompt", "Write the requested response."])
            if schema:
                command.extend(["--json-schema", encode(schema)])
    else:
        search = kind == "codex-search"
        final = scratch.parent / "provider-result"
        command = ["codex", "exec", "-m", model, "-c", 'approval_policy="never"',
                   "-c", f'model_reasoning_effort="{effort}"',
                   "-c", 'web_search="live"' if search or web else 'web_search="disabled"',
                   "-s", "read-only" if search else "workspace-write",
                   "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", "--json", "-o", str(final)]
        if not imagegen:
            command.append("--ephemeral")
        if not search:
            command.extend(["-C", str(scratch), "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                            "-c", "sandbox_workspace_write.network_access=false"])
        if imagegen:
            command.extend(["--enable", "image_generation", *image_attachments(request, scratch)])
            codex_home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
            if os.getenv("CODEX_HOME"):
                env["CODEX_HOME"] = str(codex_home)
        if search or schema:
            wrapped = codex_wraps(kind, schema)
            if wrapped:
                schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
            schema_path = scratch.parent / "provider.schema.json"
            schema_path.write_text(encode(codex_schema(schema or {})), encoding="utf-8")
            command.extend(["--output-schema", str(schema_path)])
        command.append("-")
    if modes.request_mode(config, request) != "normal":
        raise AdapterError("refused", "secret_mode")
    launched_ns = time_ns()
    try:
        child = subprocess.Popen(command, cwd=scratch, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as error:
        raise AdapterError("bad_request", f"{kind} CLI could not start") from error
    usage["calls"] = 1
    stdout, stderr = child.communicate(prompt.encode("utf-8"))
    detail = stderr.decode("utf-8", "replace")
    if claude:
        message = None
        for line in stdout.splitlines():
            try:
                event = mapping(parse_json(line), "Claude event")
            except Invalid:
                continue
            if event.get("type") == "rate_limit_event":
                usage.setdefault("subscription", {}).update(claude_windows(event.get("rate_limit_info")))
            elif event.get("type") == "result":
                message = event
        if message is None:
            if child.returncode:
                raise provider_error(detail) from None
            raise AdapterError("schema_invalid", "invalid Claude response") from None
        usage.update(counters(message.get("usage") or {}, cached_key="cache_read_input_tokens"))
        if child.returncode or message.get("is_error"):
            raise provider_error(f"{detail}\n{message.get('result', '')}")
        if schema and message.get("structured_output") is not None:
            return encode(message["structured_output"])
        return message.get("result")
    errors = []
    answer = None
    thread = None
    for line in stdout.splitlines():
        try:
            event = mapping(parse_json(line), "Codex event")
        except Invalid:
            continue
        event_type = event.get("type")
        if event_type == "turn.completed":
            usage.update(counters(event.get("usage") or {}))
        elif event_type == "thread.started":
            thread = event.get("thread_id")
        elif event_type in {"error", "turn.failed"}:
            errors.append(encode(event))
        elif event_type == "item.completed" and event.get("item", {}).get("type") == "agent_message":
            answer = event["item"].get("text")
    if child.returncode:
        raise provider_error("\n".join([detail, *errors]))
    if imagegen:
        return generated_png(scratch, codex_home, thread, launched_ns)
    answer = final.read_text(encoding="utf-8") if final.is_file() else answer
    if wrapped:
        return mapping(parse_json(answer), "Codex response")["answer"]
    return answer
