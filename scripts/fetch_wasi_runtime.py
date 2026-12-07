#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Fetch or verify pinned WASI runtime assets and the host Wasmtime wheel."""

from argparse import ArgumentParser
from compileall import compile_dir
from hashlib import file_digest, sha256
import json
from pathlib import Path, PurePosixPath
import platform
import stat
from shutil import copyfileobj
import sys
from tempfile import TemporaryDirectory
from urllib.request import HTTPRedirectHandler, build_opener
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "third_party" / "wasm"
MANIFEST = ASSETS / "manifest.json"
RUNTIME = ASSETS / "cpython"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def digest(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def verify_file(path, expected):
    if not path.is_file() or path.is_symlink() or digest(path) != expected:
        raise ValueError(f"missing or invalid WASI asset: {path.name}")


def verify_python(spec, runtime=RUNTIME):
    verify_file(runtime / "python.wasm", spec["python_sha256"])
    verify_file(runtime / "LICENSE", spec["license_sha256"])
    stdlib = runtime / "lib"
    entries = sorted(stdlib.rglob("*"))
    if not stdlib.is_dir() or stdlib.is_symlink() or any(path.is_symlink() for path in entries):
        raise ValueError("missing or invalid CPython WASI standard library")
    tree = sha256()
    for path in entries:
        if path.is_file():
            tree.update(f"{path.relative_to(runtime).as_posix()}\0{digest(path)}\n".encode("utf-8"))
    if tree.hexdigest() != spec["stdlib_sha256"]:
        raise ValueError("CPython WASI standard library checksum mismatch")


def download(spec, destination):
    if not spec["url"].startswith("https://"):
        raise ValueError("WASI downloads require HTTPS")
    size = spec["size"]
    with build_opener(NoRedirect()).open(spec["url"], timeout=60) as response, destination.open("wb") as output:
        remaining = size
        while chunk := response.read(min(remaining + 1, 1024 * 1024)):
            if len(chunk) > remaining:
                raise ValueError("pinned download exceeded its declared size")
            output.write(chunk)
            remaining -= len(chunk)
    if remaining or digest(destination) != spec["sha256"]:
        raise ValueError("pinned download did not match its size or SHA-256")


def verify_archive(spec, archive):
    if archive.stat().st_size != spec["size"]:
        raise ValueError("CPython WASI archive size mismatch")
    verify_file(archive, spec["sha256"])


def install_python(spec, archive):
    verify_archive(spec, archive)
    if RUNTIME.exists():
        verify_python(spec)
        return
    with TemporaryDirectory(dir=ASSETS) as temporary:
        stage = Path(temporary) / "cpython"
        stage.mkdir()
        with ZipFile(archive) as source:
            for member in source.infolist():
                path = PurePosixPath(member.filename)
                if (path.is_absolute() or ".." in path.parts
                        or stat.S_ISLNK(member.external_attr >> 16)
                        or (path.parts[0] != "lib" and path.as_posix() not in {"python.wasm", "LICENSE"})):
                    raise ValueError("invalid CPython WASI archive entry")
                target = stage / path
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source.open(member) as body, target.open("xb") as output:
                        copyfileobj(body, output)
        verify_python(spec, stage)
        try:
            stage.rename(RUNTIME)
        except OSError:
            # Another installer may have published the same verified tree.
            if not RUNTIME.is_dir():
                raise
            verify_python(spec)


def install_wasmtime(manifest, destination, wheel):
    key = f"{platform.system()}-{platform.machine()}"
    if key not in manifest["wheels"]:
        raise ValueError(f"no pinned Wasmtime wheel for {key}")
    spec = manifest["wheels"][key]
    with TemporaryDirectory() as temporary:
        if wheel is None:
            wheel = Path(temporary) / spec["filename"]
            download(spec, wheel)
        if wheel.stat().st_size != spec["size"] or digest(wheel) != spec["sha256"]:
            raise ValueError("Wasmtime wheel checksum mismatch")
        with ZipFile(wheel) as source:
            source.extractall(destination)
        if not compile_dir(destination / "wasmtime", quiet=1):
            raise ValueError("could not compile the host Wasmtime Python bindings")


def main():
    parser = ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--verify", action="store_true")
    action.add_argument("--install-wasmtime", type=Path, metavar="DIRECTORY")
    parser.add_argument("--wheel", type=Path, help="install an already downloaded pinned wheel")
    parser.add_argument("--archive", type=Path, help="use a local copy of the pinned CPython WASI ZIP")
    options = parser.parse_args()
    if options.wheel and not options.install_wasmtime:
        parser.error("--wheel requires --install-wasmtime")
    if options.archive and options.install_wasmtime:
        parser.error("--archive applies to the CPython runtime")
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        if options.install_wasmtime:
            install_wasmtime(manifest["wasmtime"], options.install_wasmtime, options.wheel)
        else:
            for path, checksum in manifest["files"].items():
                verify_file(ROOT / path, checksum)
            spec = manifest["cpython_wasi"]
            archive = options.archive or ASSETS / spec["filename"]
            if options.verify:
                verify_archive(spec, archive)
                verify_python(spec)
            else:
                install_python(spec, archive)
    except (KeyError, OSError, ValueError) as error:
        print(f"WASI setup: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
