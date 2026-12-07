# SPDX-License-Identifier: Apache-2.0
"""Check the installed WASI assets, runtime and real program launch."""

from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from .l1_wasm import ASSETS, ROOT, run_program


REPAIR = "python3 scripts/fetch_wasi_runtime.py を実行し、同梱物と固定版 Wasmtime を確認してください。"


def check_wasm():
    def fail(message):
        return {"id": "exec.l1", "status": "fail", "state": "needs_setup",
                "code": "E_CAP_L1_PROBE_FAILED", "message": message, "action": REPAIR}

    try:
        manifest = json.loads((ASSETS / "manifest.json").read_text(encoding="utf-8"))
        expected = manifest["wasmtime"]["version"]
        site = ASSETS / "host"
        installed = version("wasmtime") if not site.is_dir() else read_bundled_wasmtime_version(site)
        if installed != expected:
            return fail(f"Wasmtime {expected} が必要です。検出した版は {installed} です。")
        with TemporaryDirectory(dir=cache_directory(), prefix=".probe-"):
            pass
        verification = subprocess.run(
            [sys.executable, "-I", str(ROOT / "scripts/fetch_wasi_runtime.py"), "--verify"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if verification.returncode:
            return fail(verification.stderr.strip() or "WASI 資産の検証に失敗しました。")
        with TemporaryDirectory(prefix="orch-wasi-doctor-") as temporary:
            work, scripts = (Path(temporary) / name for name in ("work", "scripts"))
            work.mkdir()
            scripts.mkdir()
            (scripts / "probe.py").write_text('import json; print(json.dumps("wasi-ok"))\n', encoding="utf-8")
            result = run_program("probe.py", [], work_dir=work, scripts_dir=scripts,
                                 limits={"timeout_sec": 5})
            if result.returncode or result.stdout.strip() != b'"wasi-ok"':
                return fail("CPython WASI の起動試験に失敗しました。")
    except (OSError, KeyError, ValueError, subprocess.TimeoutExpired, PackageNotFoundError):
        return fail("Wasmtime の導入、WASI マニフェスト、AOT キャッシュの権限を確認してください。")
    return {"id": "exec.l1", "status": "ok", "state": "ok",
            "message": f"Wasmtime {installed} で WASI 資産の検証と起動試験が成功しました。"}


def cache_directory():
    from .wasm_runner import private_cache
    from .l1_wasm import cache_path

    return private_cache(cache_path())


def read_bundled_wasmtime_version(site):
    from importlib.metadata import distributions

    return next((dist.version for dist in distributions(path=[str(site)])
                 if dist.metadata["Name"] == "wasmtime"), "unknown")
