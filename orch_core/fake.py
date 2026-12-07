# SPDX-License-Identifier: Apache-2.0
"""Deterministic subprocess adapter for local tests and workflow dry runs."""

import json
import os
from pathlib import Path
from struct import pack
import sys
import time
from zlib import compress, crc32

from orch_core.adapter import EXIT_ERRORS, PROTOCOL
from orch_core.schema import encode


def solid_png(width, height):
    def chunk(kind, body):
        return pack(">I", len(body)) + kind + body + pack(">I", crc32(kind + body))

    header = pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = (b"\x00" + b"\x60\x73\x91" * width) * height
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", compress(pixels)) + chunk(b"IEND", b"")


def main():
    request = json.load(sys.stdin)
    if request["protocol"] != PROTOCOL:
        return 13
    plan = request["fake"]
    parent = request["runner_pid"]
    deadline = time.monotonic() + plan.get("delay_s", 0)
    while os.getppid() == parent and time.monotonic() < deadline:
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    if os.getppid() != parent:
        return 13
    error = plan.get("error")
    result = {"status": "error" if error else "ok", "outputs": [],
              "usage": {"provider": "fake", "model": request["params"].get("model"),
                        **plan.get("usage", {})},
              "error": {"class": error, "message": f"fake {error}"} if error else None}
    if not error:
        for output in request["outputs"]:
            name, base = output["name"], output["base"]
            values = plan.get("outputs", {})
            raw = plan.get("raw_outputs", {})
            value = values.get(name, {} if base == "json" else request["node_id"])
            body = raw[name] if name in raw else encode(value) if base == "json" else str(value)
            path = Path(request["out_dir"]) / name
            if request["kind"] == "codex-image" and base == "png" and name not in raw and name not in values:
                path.write_bytes(solid_png(1672, 941))
            else:
                path.write_text(body, encoding="utf-8")
            result["outputs"].append({"name": name, "path": f"out/{name}"})
    print(encode(result))
    return next((code for code, kind in EXIT_ERRORS.items() if kind == error), 1 if error else 0)


if __name__ == "__main__":
    sys.exit(main())
