# SPDX-License-Identifier: Apache-2.0
"""Resolve the development edition's chat planner assignment at run launch."""

from pathlib import Path
from threading import Event, Thread
from time import monotonic

from .adapter import CHAT_PROVIDER
from .brain_profiles import LOCAL, ProfileSettings
from .engine_power import current_control, sample
from .providers import AdapterError, cloud_payload
from .schema import Invalid
from .template import digest


class LocalEngineOff(Invalid):
    def __init__(self, node_id):
        self.node_id = node_id
        super().__init__(f"{node_id}: ローカルエンジンがオフです。ローカルエンジンを起動してから実行してください。")


def resolve(config, workflow, values, chat, mode, *, existing=None, force=None, fake=False):
    if config is None or config.profile.data["edition"] != "dev" or fake:
        return {}
    enabled = {name: workflow.selection(node, values) for name, node in workflow.nodes.items()
               if workflow.enabled(node, values)}
    assignments = existing if existing is not None else {}
    if existing is None and chat is not None and mode == "normal":
        # Fixed local text workers are the generic roles in development templates.
        # Worker inputs, specialist kinds and escalation routes retain their own bindings.
        generic = [name for name, node in workflow.nodes.items() if node["kind"] == "local-llm"]
        if any(name in enabled for name in generic):
            from .chat import ChatService

            catalog = ProfileSettings(config).read()
            brain = ChatService.check_brain(catalog.get(ChatService.selected_brain(chat, catalog)),
                                            mode, private=chat["private_taint"])
            if brain.id != LOCAL:
                worker = {"kind": CHAT_PROVIDER, "provider": brain.id, "model": brain.model,
                          "effort": brain.effort, "profile_sha": digest(brain.settings())}
                assignments = dict.fromkeys(generic, worker)
    local = next((name for name, worker in enabled.items() if name not in assignments
                  and worker["kind"] == "local-llm" and (force is None or name in force)), None)
    if local and (control := current_control(config)) and sample(control)["state"] == "off":
        raise LocalEngineOff(local)
    return assignments


def complete(config, request, usage, stop):
    from .brain_cli import CliOptions, complete_prompt
    from .chat import Cancelled, TurnJob
    from .chat_brain import CompletionHTTPError, GenerationOptions, adapter_for

    selected = request["brain"]
    try:
        profile = ProfileSettings(config).read().get(selected["provider"])
    except (OSError, ValueError):
        raise AdapterError("bad_request", "workflow_provider_unavailable") from None
    if digest(profile.settings()) != selected["profile_sha"]:
        raise AdapterError("bad_request", "workflow_provider_changed")
    job = TurnJob()
    finished = Event()

    def watch_cancel():
        while not finished.wait(0.1):
            if stop.is_set():
                job.cancel()
                break

    def authorize():
        if stop.is_set():
            job.cancel()
        job.check()
        cloud_payload(config, request)
        usage["calls"] += 1

    # Reuse the workflow's complete prompt and artifact contract, including the output schema.
    prompt, _ = cloud_payload(config, request)
    timeout = request["timeout_s"]
    watcher = Thread(target=watch_cancel, daemon=True)
    watcher.start()
    try:
        if profile.type == "cli":
            answer, counts = complete_prompt(profile, prompt, CliOptions(
                config, request["mode"], job.check, authorize, Path(request["scratch_dir"]), timeout,
            ))
            usage.update(counts)
            return answer
        options = GenerationOptions(
            max_tokens=request["params"].get("max_tokens", config.generation_cap),
            timeout_s=min(config.default_timeout_s, timeout), stream=False,
            temperature=request["params"].get("temperature"),
            deadline=monotonic() + timeout, mode=request["mode"],
        )
        parts = []
        for chunk in adapter_for(profile, config).generate(
            [{"role": "user", "content": prompt}], options, job, authorize_request=authorize,
        ):
            if chunk.tool_call:
                raise AdapterError("schema_invalid", "unexpected_tool_call")
            usage.update(chunk.usage)
            parts.append(chunk.text)
        job.check()
        return "".join(parts).strip()
    except Cancelled:
        raise AdapterError("interrupted", "interrupted") from None
    except TimeoutError:
        raise AdapterError("timeout", "workflow_provider_timeout") from None
    except CompletionHTTPError as error:
        if error.status == 429:
            raise AdapterError("provider_limit", "provider_limit") from None
        raise
    finally:
        finished.set()
        watcher.join()
