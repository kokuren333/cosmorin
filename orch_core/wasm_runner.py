# SPDX-License-Identifier: Apache-2.0
"""Short-lived Wasmtime host for a single WASI Preview 1 command."""

import base64
import ctypes
from hashlib import file_digest, sha256
import json
import mmap
import os
from pathlib import Path
import stat
import sys
from threading import Event, Thread

from .l1_wasm import ASSETS, CPYTHON, OUTPUT_LIMIT, program_settings


TICK_SEC = 0.1
MEMORY_LIMIT_MARKER = b"wasm_memory_limit\n"

# Preview 1 has no cwd field. Set wasi-libc's guest cwd before the entry runs.
PYTHON_START = """\
def _run():
    import os, sys
    os.chdir("/work")
    sys.argv = sys.argv[1:]
    main = sys.modules["__main__"]
    main.__file__ = sys.argv[0]
    del main._run
    with open(main.__file__, "rb") as source:
        code = compile(source.read(), main.__file__, "exec")
    exec(code, main.__dict__)
_run()
"""


def private_cache(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise PermissionError("Wasmtime cache must be a private directory owned by the runner")
    return path


def load_module(wasmtime, engine, source, cache, version, expected):
    with source.open("rb") as file:
        # An existing private AOT entry is already keyed by the verified
        # interpreter hash. The asset verifier can check the ZIP and the
        # unpacked interpreter independently of the cache.
        checksum = expected or file_digest(file, "sha256").hexdigest()
        path = cache / f"{version}-{checksum}.cwasm"
        try:
            metadata = path.lstat()
            if stat.S_ISREG(metadata.st_mode) and metadata.st_uid == os.getuid() and not metadata.st_mode & 0o077:
                try:
                    return wasmtime.Module.deserialize_file(engine, str(path))
                except wasmtime.WasmtimeError:
                    pass  # Wasmtime rejects cache entries from incompatible builds.
        except FileNotFoundError:
            pass
        file.seek(0)
        body = file.read()
    if expected is not None and sha256(body).hexdigest() != expected:
        raise ValueError("CPython WASI interpreter checksum mismatch")
    module = wasmtime.Module(engine, body)
    from tempfile import NamedTemporaryFile

    with NamedTemporaryFile(dir=cache, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(module.serialize())
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return module


class Capture:
    def __init__(self, label, warnings):
        self.body = bytearray()
        self.label = label
        self.warnings = warnings

    def write(self, chunk):
        remaining = OUTPUT_LIMIT - len(self.body)
        self.body.extend(chunk[:remaining])
        message = f"WASI {self.label} exceeded 4 MiB and was truncated"
        if len(chunk) > remaining and message not in self.warnings:
            self.warnings.append(message)
        return len(chunk)


class LinearMemoryLimit:
    """Record Wasmtime's host memory refusals even if the guest handles -1."""

    def __init__(self, config, maximum):
        from wasmtime import _bindings as ffi

        self.maximum = maximum
        self.refused = False
        self.size = 0
        self.mapping = None
        self.address = 0

        def error(message):
            return ctypes.cast(ffi.wasmtime_error_new(message), ctypes.c_void_p).value

        def reject():
            self.refused = True
            return error(MEMORY_LIMIT_MARKER.rstrip())

        @ffi.wasmtime_memory_get_callback_t
        def get(_env, size, capacity):
            size[0], capacity[0] = self.size, self.maximum
            return self.address

        @ffi.wasmtime_memory_grow_callback_t
        def grow(_env, new_size):
            if new_size > self.maximum:
                return reject()
            self.size = new_size
            return 0

        @ctypes.CFUNCTYPE(None, ctypes.c_void_p)
        def release(_env):
            self.mapping.close()
            self.mapping = None

        self.memory = ffi.wasmtime_linear_memory_t(None, get, grow, release)

        @ffi.wasmtime_new_memory_callback_t
        def create(_env, request, output):
            if request.contents.minimum > self.maximum:
                return reject()
            if self.mapping is not None or request.contents.reserved_size_in_bytes or request.contents.guard_size_in_bytes:
                return error(b"unsupported WASI linear memory layout")
            try:
                self.mapping = mmap.mmap(-1, self.maximum, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
            except OSError:
                return error(b"could not map WASI linear memory")
            self.address = ctypes.addressof(ctypes.c_char.from_buffer(self.mapping))
            self.size = request.contents.minimum
            output[0] = self.memory
            return 0

        # The pinned C API has no StoreLimits trap_on_grow_failure setting.
        # Use Wasmtime's explicit software bounds checks against the current
        # length and an anonymous, zero-filled mapping for the allowed capacity.
        config.signals_based_traps = False
        config.memory_reservation = 0
        config.memory_guard_size = 0
        config.memory_init_cow = False
        config.wasm_gc = False
        finalizer = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
        self.creator = ffi.wasmtime_memory_creator_t(None, create, finalizer())
        ffi.wasmtime_config_host_memory_creator_set(config.ptr(), ctypes.byref(self.creator))


def execute(request, stdout, stderr):
    import wasmtime

    entry, args = request["entry"], request["args"]
    runtime, memory, timeout = program_settings(entry, request["runtime"], {
        "memory_mb": request["memory_mb"], "timeout_sec": request["timeout_sec"],
    })
    work, scripts, fonts = (request[key] for key in ("work_dir", "scripts_dir", "fonts_dir"))
    wasi = wasmtime.WasiConfig()
    wasi.stdout_custom = stdout.write
    wasi.stderr_custom = stderr.write
    if request["stdin_path"]:
        wasi.stdin_file = request["stdin_path"]
    wasi.preopen_dir(work, "/work")
    wasi.preopen_dir(work, ".")  # wasi-libc resolves relative paths against this alias.
    wasi.preopen_dir(scripts, "/scripts", fs_mutable=False)
    wasi.preopen_dir(fonts, "/assets/fonts", fs_mutable=False)
    checksum = None
    manifest = json.loads((ASSETS / "manifest.json").read_text(encoding="utf-8"))
    if runtime == "wasm-python":
        distribution = manifest["cpython_wasi"]
        checksum = distribution["python_sha256"]
        # CPython ignores PYTHONHOME under -I. It finds lib/python3.14
        # relative to the guest executable name even on a read-only preopen.
        wasi.argv = ["/stdlib/python.wasm", "-I", "-B", "-S", "-c", PYTHON_START, f"/scripts/{entry}", *args]
        wasi.env = [("PYTHONHOME", "/stdlib"), ("PYTHONDONTWRITEBYTECODE", "1"),
                    ("PYTHONNOUSERSITE", "1"), ("LANG", "C.UTF-8")]
        wasi.preopen_dir(str(CPYTHON), "/stdlib", fs_mutable=False)
        module_path = CPYTHON / "python.wasm"
    else:
        wasi.argv = [entry, *args]
        module_path = Path(scripts) / entry

    config = wasmtime.Config()
    config.epoch_interruption = True
    config.parallel_compilation = False
    config.wasm_threads = False
    config.wasm_multi_memory = False
    config.wasm_memory64 = False
    limit = LinearMemoryLimit(config, memory * 1024 * 1024)
    with wasmtime.Engine(config) as engine, wasmtime.Store(engine) as store, wasmtime.Linker(engine) as linker:
        cache = private_cache(Path(os.environ["COSMORIN_WASM_CACHE"]))
        with load_module(wasmtime, engine, module_path, cache, manifest["wasmtime"]["version"], checksum) as module:
            store.set_limits(memories=1)
            store.set_wasi(wasi)
            linker.define_wasi()
            result = run_command(wasmtime, engine, store, linker, module, timeout, limit, stderr)
    return result


def run_command(wasmtime, engine, store, linker, module, timeout, limit, stderr):
    stopped = Event()

    def tick():
        while not stopped.wait(TICK_SEC):
            engine.increment_epoch()

    store.set_epoch_deadline(timeout * 10)
    ticker = Thread(target=tick, daemon=True)
    ticker.start()
    try:
        instance = linker.instantiate(store, module)
        instance.exports(store)["_start"](store)
        result = 0
    except wasmtime.ExitTrap as error:
        result = error.code
    except wasmtime.Trap as error:
        if error.trap_code == wasmtime.TrapCode.INTERRUPT:
            result = 124
        else:
            stderr.write(f"WASI trap: {error.trap_code}\n".encode())
            result = 1
    except wasmtime.WasmtimeError:
        if not limit.refused:
            stderr.write(b"could not instantiate WASI command\n")
        result = 1
    finally:
        stopped.set()
        ticker.join()
    if limit.refused:
        # Preserve the host marker when the guest filled stderr before refusal.
        stderr.body[:0] = MEMORY_LIMIT_MARKER
        del stderr.body[OUTPUT_LIMIT:]
        return 70
    return result


def main():
    warnings = []
    stdout = Capture("stdout", warnings)
    stderr = Capture("stderr", warnings)
    try:
        result = execute(json.load(sys.stdin), stdout, stderr)
    except (ImportError, OSError, ValueError, KeyError) as error:
        stderr.write(f"WASI setup failed: {error}\n".encode())
        result = 1
    print(json.dumps({"returncode": result, "stdout": base64.b64encode(stdout.body).decode("ascii"),
                      "stderr": base64.b64encode(stderr.body).decode("ascii"), "warnings": warnings}))


if __name__ == "__main__":
    main()
