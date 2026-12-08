# SPDX-License-Identifier: Apache-2.0
"""Adapt program node parameters to the WASI filesystem and entry point."""

from hashlib import sha256
from pathlib import Path, PurePosixPath
from shutil import copyfile

from .l1_wasm import program_settings


TOOL_PREFIX = "{{orch_tools}}/"


def tool_name(arg):
    return arg.removeprefix(TOOL_PREFIX)


def program_arguments(params):
    argv = params.get("argv")
    if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or "\0" in arg for arg in argv):
        raise ValueError("program requires an argv array")
    legacy_python = argv[:2] in (["python3", "-I"], ["/usr/bin/python3", "-I"])
    if legacy_python:
        argv = argv[2:]
    if not argv:
        raise ValueError("program requires a .py or .wasm entry")
    entry = tool_name(argv[0])
    runtime, _, _ = program_settings(entry, params.get("runtime"), params.get("limits"))
    if legacy_python and runtime != "wasm-python":
        raise ValueError("Python invocation requires a .py entry")
    return entry, argv[1:]


def program_tool(tools_dir, name):
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in name:
        raise ValueError("invalid program dependency path")
    tools_dir = tools_dir.resolve()
    source = (tools_dir / name).resolve()
    if not source.is_relative_to(tools_dir) or not source.is_file():
        raise ValueError("configured program tool does not exist")
    return source


def stage_program(params, tools_dir, scratch, readonly):
    from .providers import AdapterError

    entry, arguments = program_arguments(params)
    expected = params.get("program_hashes")

    def stage(name):
        try:
            source = program_tool(tools_dir, name)
        except ValueError as error:
            raise AdapterError("bad_request", str(error)) from error
        target = readonly / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if expected is None:
            copyfile(source, target)
        else:
            content = source.read_bytes()
            if sha256(content).hexdigest() != expected.get(name):
                raise AdapterError("refused", "workflow program hash mismatch")
            target.write_bytes(content)

    stage(entry)
    guest_args = []
    for arg in arguments:
        if arg.startswith(TOOL_PREFIX):
            name = tool_name(arg)
            stage(name)
            arg = f"/scripts/{name}"
        elif arg.startswith("{{orch_font}}/"):
            name = arg.removeprefix("{{orch_font}}/")
            if name not in {"Koruri-Regular.ttf", "Koruri-Bold.ttf"}:
                raise AdapterError("bad_request", "unsupported WASI font")
            arg = f"/assets/fonts/{name}"
        else:
            flag, equals, value = arg.partition("=") if arg.startswith("-") else ("", "", arg)
            path = Path(value)
            if path.is_absolute():
                resolved = path.resolve()
                if resolved.is_relative_to(scratch):
                    value = f"/work/{resolved.relative_to(scratch).as_posix()}"
                elif path.parts[:2] != ("/", "work") or ".." in path.parts:
                    raise AdapterError("bad_request", "program argument is outside its work directory")
                arg = flag + equals + value
        guest_args.append(arg)
    return entry, guest_args
