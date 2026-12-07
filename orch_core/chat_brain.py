# SPDX-License-Identifier: Apache-2.0
"""Chat completion adapter contract and OpenAI-compatible transport."""

from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import json
import socket
from threading import Timer
from time import monotonic, time
from urllib.parse import urlsplit

from .brain_cli import CliChatBrain
from .brain_profiles import LOCAL, ProfileError
from .brain_usage import api_readings
from .providers import AdapterError, CompletionResponseError, local_counters, strata_events
from .schema import encode, parse_json


@dataclass(frozen=True)
class GenerationOptions:
    max_tokens: int
    timeout_s: float
    stream: bool = True
    temperature: float | None = None
    schema: dict | None = None
    schema_name: str = "query"
    thinking: str | None = None
    deadline: float | None = None
    timings: bool = False
    mode: str = "normal"
    observe_limits: Callable | None = None
    observe_failure: Callable | None = None


@dataclass(frozen=True)
class CompletionChunk:
    text: str = ""
    reasoning: str = ""
    tool_call: bool = False
    finish_reason: str | None = None
    usage: dict = field(default_factory=dict)


class CompletionHTTPError(AdapterError):
    def __init__(self, status, code):
        super().__init__("transient", code)
        self.status = status


def adapter_for(profile, config):
    if profile.type == "cli":
        return CliChatBrain(profile, config)
    if profile.type == "api":
        return OpenAIChatBrain(profile, config.source)
    raise AdapterError("unavailable", "provider_unavailable")


class OpenAIChatBrain:
    def __init__(self, profile, config_path):
        self.profile = profile
        self.config_path = config_path

    def request_body(self, messages, options):
        stream = options.stream and self.profile.stream is not False
        body = {"model": self.profile.model, "messages": messages, "stream": stream}
        body["max_tokens"] = options.max_tokens
        if self.profile.id == LOCAL:
            think = options.thinking not in (None, "off")
            body["chat_template_kwargs"] = {"enable_thinking": think}
            if think:
                body["chat_template_kwargs"]["reasoning_effort"] = options.thinking
            if options.timings:
                body["timings_per_token"] = True
        if options.schema is not None:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": options.schema_name, "schema": options.schema}}
        if stream:
            body["stream_options"] = {"include_usage": True}
        if options.temperature is not None:
            body["temperature"] = options.temperature
        return body

    def generate(self, messages, options, job, *, authorize_request=None):
        body = self.request_body(messages, options)
        endpoint = urlsplit(self.profile.base_url)
        path = endpoint.path.rstrip("/")
        if self.profile.id == LOCAL:
            path = "/v1"
        target = path if path.endswith("/chat/completions") else path + "/chat/completions"
        error_code = "local_unavailable" if self.profile.id == LOCAL else "provider_unavailable"
        headers = {"Content-Type": "application/json"}
        try:
            credential = self.profile.credentials(self.config_path)
        except ProfileError as error:
            raise AdapterError("refused", error.code) from None
        if credential is not None:
            headers["Authorization"] = f"Bearer {credential}"

        def remaining():
            if options.deadline is None:
                return options.timeout_s
            seconds = options.deadline - monotonic()
            if seconds <= 0:
                raise TimeoutError(error_code)
            return min(seconds, options.timeout_s)

        def interrupt_request():
            # Stop this request without cancelling the entire turn.
            with job.lock:
                if job.socket is not None:
                    try:
                        job.socket.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        connection_type = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        # Custom loopback profiles may use credential-bearing path segments.
        safe_endpoint = f"{endpoint.scheme}://{endpoint.netloc}"
        if self.profile.id == LOCAL:
            safe_endpoint += target

        def report_failure(error=None):
            if options.observe_failure is not None and not job.stop.is_set():
                options.observe_failure({
                    "endpoint": safe_endpoint, "http_status": status, "stage": stage,
                    "exception_class": type(error).__name__ if error is not None else None,
                    "latency_ms": round((monotonic() - started) * 1000), "stream": body["stream"],
                })

        while True:
            started = monotonic()
            connection = connection_type(endpoint.hostname, endpoint.port, timeout=remaining())
            watchdog = None
            stage, status = "connect", None
            try:
                job.check()
                job.connect(connection)
                if options.deadline is not None:
                    watchdog = Timer(remaining(), interrupt_request)
                    watchdog.daemon = True
                    watchdog.start()
                job.check()
                if authorize_request is not None:
                    authorize_request()
                wire = json.dumps(body, ensure_ascii=False, allow_nan=False) if options.schema_name == "route" else encode(body)
                stage = "request"
                connection.request("POST", target, wire.encode("utf-8"), headers)
                stage = "response_headers"
                with connection.getresponse() as response:
                    status = response.status
                    if options.observe_limits is not None and response.status in (200, 429):
                        observed_at = time()
                        readings = api_readings(response, observed_at)
                        if readings:
                            options.observe_limits(readings, observed_at)
                    if response.status != 200:
                        if response.status in (400, 422) and self.profile.id != LOCAL:
                            if self.retry_options(body, response.read(4096).lower()):
                                report_failure()
                                continue
                        report_failure()
                        raise CompletionHTTPError(status, error_code)
                    stage = "response_body"
                    try:
                        yield from self.response_chunks(response, job, error_code, remaining)
                    except AdapterError as error:
                        report_failure(error)
                        raise AdapterError("transient", error_code) from None
                    return
            except ProfileError:
                raise
            except (OSError, HTTPException, ValueError, TypeError, AttributeError, RecursionError) as error:
                report_failure(error)
                if isinstance(error, TimeoutError) or (options.deadline is not None and monotonic() >= options.deadline):
                    raise TimeoutError(error_code) from None
                raise AdapterError("transient", error_code) from None
            finally:
                if watchdog is not None:
                    watchdog.cancel()
                    watchdog.join()
                job.disconnect()
                connection.close()

    @staticmethod
    def retry_options(body, detail):
        if b"max_completion_tokens" in detail and b"max_tokens" in detail and "max_tokens" in body:
            body["max_completion_tokens"] = body.pop("max_tokens")
            return True
        if b"stream_options" in detail and "stream_options" in body:
            del body["stream_options"]
            return True
        if body["stream"] and b"stream" in detail and any(word in detail for word in (b"unsupported", b"not support")):
            body["stream"] = False
            body.pop("stream_options", None)
            return True
        return False

    def count(self, event, usage):
        reported = event.get("usage") or {}
        local_counters(event if self.profile.id == LOCAL else {"usage": reported}, usage)
        total = reported.get("total_tokens")
        if type(total) is int and 0 <= total < 2**63:
            usage["total_tok"] = total

    def response_chunks(self, response, job, error_code, remaining):
        streaming = response.getheader("Content-Type", "").split(";", 1)[0].strip() == "text/event-stream"
        usage = {}
        events = strata_events(response, usage, count=self.count) if streaming else [parse_json(response.read())]
        for event in events:
            job.check()
            remaining()
            if event.get("error"):
                raise CompletionResponseError("transient", error_code)
            if not streaming:
                self.count(event, usage)
            for choice in event.get("choices", []):
                delta = choice.get("delta") or choice.get("message") or {}
                content = delta.get("content")
                thought = delta.get("reasoning_content") if streaming else None
                finish = choice.get("finish_reason")
                yield CompletionChunk(
                    text=content if isinstance(content, str) else "",
                    reasoning=thought if isinstance(thought, str) else "",
                    tool_call=bool(delta.get("tool_calls")) or finish == "tool_calls",
                    finish_reason=finish, usage=usage.copy(),
                )
        if usage:
            yield CompletionChunk(usage=usage.copy())
