# SPDX-License-Identifier: Apache-2.0
"""Implementation of the orch.adapter/1 stdin/stdout boundary."""

import argparse
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

from .adapter import (
    API_WORKERS, CHAT_PROVIDER, EXIT_ERRORS, PROTOCOL, allowed_in_mode, is_cloud, registered_extensions,
)
from .config import DEFAULT_CONFIG, load_config
from .providers import AdapterError, cloud_cli, local_llm, provider_name, workflow_api
from .schema import Invalid, encode, mapping, parse_json
from .template import NAME


NOTO_FONTS = Path("/usr/share/fonts/opentype/noto")
TABLE_FONTS = {"NotoSansCJK-Bold.ttc", "NotoSansCJK-Medium.ttc"}


def output_bytes(entry, value):
    if entry["base"] == "json":
        return encode(value).encode("utf-8")
    if not isinstance(value, str):
        raise Invalid("expected a text output")
    return value.encode("utf-8")


def model_outputs(request, answer):
    entries = request["outputs"]
    if isinstance(answer, str):
        if len(entries) == 1:
            entry = entries[0]
            value = parse_json(answer) if entry["base"] == "json" else answer
            return {entry["name"]: output_bytes(entry, value)}
        if entries:
            values = mapping(parse_json(answer), "named outputs")
            if values.keys() != {entry["name"] for entry in entries}:
                raise Invalid("missing or undeclared named output")
            return {entry["name"]: output_bytes(entry, values[entry["name"]]) for entry in entries}
    if entries:
        raise Invalid("adapter answer was missing")
    return {}


def program(config, request, usage):
    argv = request["params"].get("argv")
    if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or "\0" in arg for arg in argv):
        raise AdapterError("bad_request", "program requires an argv array")
    if not argv[0]:
        raise AdapterError("bad_request", "program requires an executable")
    scratch = Path(request["scratch_dir"])
    incoming = scratch / "in"
    incoming.mkdir()
    outgoing = scratch / "out"
    outgoing.mkdir()
    for entry in request["inputs"]:
        name = entry["name"]
        if not re.fullmatch(NAME, name):
            raise AdapterError("bad_request", "invalid program input name")
        path = incoming / name
        if "path" in entry:
            shutil.copyfile(entry["path"], path)
        else:
            value = entry["value"]
            path.write_text(value if isinstance(value, str) else encode(value), encoding="utf-8")
    # Stage explicitly requested tools and the allowlisted table fonts for L1.
    staged = []
    for arg in argv:
        if arg.startswith("{{orch_font}}/"):
            name = arg.removeprefix("{{orch_font}}/")
            if name not in TABLE_FONTS:
                raise AdapterError("bad_request", "unsupported program font")
            source = NOTO_FONTS / name
            path = scratch / "tools" / "fonts" / name
            if source.is_file() and source.resolve().parent == NOTO_FONTS.resolve():
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, path)
            arg = str(path)
        elif arg.startswith("{{orch_tools}}/"):
            name = arg.removeprefix("{{orch_tools}}/")
            source = (config.orch_tools / name).resolve()
            if not source.is_relative_to(config.orch_tools) or not source.is_file():
                raise AdapterError("bad_request", "configured program tool does not exist")
            tools = scratch / "tools"
            tools.mkdir(exist_ok=True)
            path = tools / source.relative_to(config.orch_tools)
            path.parent.mkdir(parents=True, exist_ok=True)
            expected = request["params"].get("program_hashes")
            if expected is None:
                shutil.copy2(source, path)
            else:
                content = source.read_bytes()
                if sha256(content).hexdigest() != expected.get(name):
                    raise AdapterError("refused", "workflow program hash mismatch")
                path.write_bytes(content)
            arg = str(path)
        staged.append(arg)
    if request["mode"] == "secret" or request["params"].get("offline") is True:
        filter_script = scratch / ".orch-program-offline.py"
        shutil.copyfile(Path(__file__).with_name("program_offline.py"), filter_script)
        staged = ["python3", "-I", str(filter_script), *staged]
    command = [str(config.l1), str(scratch), "--", *staged]
    try:
        child = subprocess.Popen(command, cwd=scratch, stdin=subprocess.DEVNULL, stdout=sys.stderr)
    except OSError as error:
        raise AdapterError("bad_request", "L1 could not start") from error
    usage["calls"] = 1
    returncode = child.wait()
    if returncode:
        raise AdapterError("failed", f"L1 program exited with status {returncode}")
    if not outgoing.is_dir() or outgoing.is_symlink():
        raise AdapterError("schema_invalid", "program output directory is missing or invalid")
    outputs = {}
    for entry in request["outputs"]:
        name = entry["name"]
        path = outgoing / name
        if not path.exists() or not stat.S_ISREG(path.lstat().st_mode):
            raise AdapterError("schema_invalid", "program output is missing or is not a regular file")
        outputs[name] = path.read_bytes()
    return outputs


def execute(config, kind, request, *, stop=None):
    started = monotonic()
    params = mapping(request.get("params", {}), "params")
    usage = {"provider": provider_name(kind, config), "model": params.get("model"), "calls": 0,
             "in_tok": None, "out_tok": None, "cached_tok": None}
    response = {"status": "ok", "outputs": [], "usage": usage, "error": None}
    try:
        if request.get("protocol") != PROTOCOL or request.get("kind") != kind:
            raise AdapterError("bad_request", "adapter protocol or kind mismatch")
        if kind == CHAT_PROVIDER and stop is not None:
            from . import workflow_brain

            usage["provider"] = request["brain"]["provider"]
            outputs = model_outputs(request, workflow_brain.complete(config, request, usage, stop))
        elif usage["provider"] is None:
            raise AdapterError("bad_request", "adapter kind is not registered")
        elif is_cloud(kind):
            answer = workflow_api(config, request, usage) if kind in API_WORKERS else cloud_cli(config, request, usage)
            extension = registered_extensions(config).get(kind)
            if extension is not None:
                outputs = extension.outputs(request)
            elif kind == "codex-image":
                outputs = {request["outputs"][0]["name"]: answer}
            else:
                outputs = model_outputs(request, answer)
        else:
            if not allowed_in_mode(request.get("mode"), kind):
                raise AdapterError("bad_request", "invalid run mode")
            if kind == "local-llm":
                outputs = model_outputs(request, local_llm(config, request, usage))
            else:
                outputs = program(config, request, usage)
        out = Path(request["out_dir"])
        for name, body in outputs.items():
            if not re.fullmatch(NAME, name):
                raise AdapterError("bad_request", "invalid adapter output name")
            (out / name).write_bytes(body)
            response["outputs"].append({"name": name, "path": f"out/{name}"})
    except AdapterError as error:
        response.update(status="error", error={"class": error.kind, "message": str(error)})
    except (Invalid, TypeError, KeyError, UnicodeError):
        category = "schema_invalid" if usage["calls"] else "bad_request"
        response.update(status="error", error={"class": category, "message": category})
    except OSError:
        response.update(status="error", error={"class": "bad_request", "message": "adapter file operation failed"})
    usage["wall_ms"] = round((monotonic() - started) * 1000)
    error = response["error"]
    code = next((code for code, kind in EXIT_ERRORS.items() if error and error["class"] == kind), 1 if error else 0)
    return response, code


def watch_parent(parent):
    while os.getppid() == parent:
        sleep(0.1)
    os.killpg(os.getpgrp(), signal.SIGKILL)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="orch-adapter")
    parser.add_argument("kind")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--profile")
    args = parser.parse_args(argv)
    try:
        request = mapping(parse_json(sys.stdin.buffer.read()), "request")
        parent = request.get("runner_pid")
        if type(parent) is int and os.getpgrp() == os.getpid():
            Thread(target=watch_parent, args=(parent,), daemon=True).start()
        response, code = execute(load_config(args.config, profile=args.profile), args.kind, request)
    except (ValueError, OSError):
        response = {"status": "error", "outputs": [], "usage": {"calls": 0},
                    "error": {"class": "bad_request", "message": "invalid adapter request or config"}}
        code = 13
    print(encode(response))
    return code


if __name__ == "__main__":
    sys.exit(main())
