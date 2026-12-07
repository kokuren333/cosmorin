# SPDX-License-Identifier: Apache-2.0
"""Host-side entry point for the isolated WASI program runner."""

import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "third_party" / "wasm"
CPYTHON = ASSETS / "cpython"
FONTS = ROOT / "assets" / "fonts"
DEFAULT_MEMORY_MB, MAX_MEMORY_MB = 512, 1024
DEFAULT_TIMEOUT_SEC, MAX_TIMEOUT_SEC = 60, 120
OUTPUT_LIMIT = 4 * 1024 * 1024
RUNTIMES = {".py": "wasm-python", ".wasm": "wasm-native"}


@dataclass(frozen=True)
class ProgramResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""
    warnings: tuple[str, ...] = ()


def program_settings(entry, runtime=None, limits=None):
    path = PurePosixPath(entry)
    if path.is_absolute() or ".." in path.parts or "\0" in entry or "\\" in entry:
        raise ValueError("program entry must be relative to the scripts directory")
    inferred = RUNTIMES.get(path.suffix)
    if inferred is None or (runtime is not None and runtime != inferred):
        raise ValueError("program runtime must match its .py or .wasm entry")
    if limits is None:
        limits = {}
    if not isinstance(limits, dict) or limits.keys() - {"memory_mb", "timeout_sec"}:
        raise ValueError("invalid program limits")
    memory = limits.get("memory_mb", DEFAULT_MEMORY_MB)
    timeout = limits.get("timeout_sec", DEFAULT_TIMEOUT_SEC)
    if type(memory) is not int or not 1 <= memory <= MAX_MEMORY_MB:
        raise ValueError(f"program memory_mb must be within 1–{MAX_MEMORY_MB}")
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_SEC:
        raise ValueError(f"program timeout_sec must be within 1–{MAX_TIMEOUT_SEC}")
    return inferred, memory, timeout


def cache_path():
    return Path.home() / ".cache" / "cosmorin" / "cwasm"


def python_ready():
    return (CPYTHON / "python.wasm").is_file() and (CPYTHON / "lib").is_dir()


def run_program(entry, args, *, work_dir, scripts_dir, fonts_dir=FONTS,
                runtime=None, limits=None, stdin_path=None):
    runtime, memory, timeout = program_settings(entry, runtime, limits)
    directories = [Path(path).resolve(strict=True) for path in (work_dir, scripts_dir, fonts_dir)]
    work, scripts, fonts = directories
    if any(not path.is_dir() for path in directories):
        raise ValueError("WASI preopens must be directories")
    if any(path.is_relative_to(work) or work.is_relative_to(path) for path in (scripts, fonts, ASSETS)):
        raise ValueError("WASI work directory overlaps a read-only preopen")
    source = (scripts / entry).resolve(strict=True)
    if not source.is_file() or not source.is_relative_to(scripts):
        raise ValueError("WASI program entry is outside its scripts directory")
    if any(not isinstance(arg, str) or "\0" in arg for arg in args):
        raise ValueError("invalid WASI program argument")
    stdin = Path(stdin_path).resolve(strict=True) if stdin_path else None
    if stdin and (not stdin.is_file() or not stdin.is_relative_to(work)):
        raise ValueError("WASI stdin must be a regular file in its work directory")
    request = dict(runtime=runtime, entry=entry, args=args, work_dir=str(work), scripts_dir=str(scripts),
                   fonts_dir=str(fonts), memory_mb=memory, timeout_sec=timeout,
                   stdin_path=str(stdin) if stdin else None)
    # Keep the host's installed Python search path in the runner only. WASI
    # receives an entirely separate, explicitly configured environment.
    host_paths = [str(ROOT), str(ASSETS / "host"), *(str(Path(path).resolve()) for path in sys.path if path)]
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-P", "-S", "-m", "orch_core.wasm_runner"], cwd=ROOT,
            env={"PYTHONPATH": os.pathsep.join(host_paths),
                 "COSMORIN_WASM_CACHE": str(cache_path())},
            input=json.dumps(request).encode(), capture_output=True, timeout=timeout + 5, check=False,
        )
    except subprocess.TimeoutExpired:
        return ProgramResult(124, stderr=b"WASI subprocess timeout")
    if result.returncode:
        return ProgramResult(1, stderr=b"WASI runner could not start or terminated unexpectedly")
    payload = json.loads(result.stdout)
    return ProgramResult(payload["returncode"], base64.b64decode(payload["stdout"]),
                         base64.b64decode(payload["stderr"]), tuple(payload["warnings"]))
