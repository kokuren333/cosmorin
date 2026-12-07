# SPDX-License-Identifier: Apache-2.0
"""Prepare the text instruction for thumbnail generation."""

import json
from pathlib import Path
import sys


def title_instruction(title, enabled):
    if enabled and title:
        return ("Draw this exact article title as part of the image, without the surrounding JSON quotes: "
                + json.dumps(title, ensure_ascii=False)
                + ". Make it large, legible, and high-contrast. Draw no other text.")
    return "Make a text-free illustration. Do not draw a title, letters, or numbers."


def main():
    incoming = Path("in")
    if sys.argv[1:] != ["--prepare-title"]:
        raise SystemExit("usage: article_thumbnail.py --prepare-title")
    meta = json.loads((incoming / "meta").read_text(encoding="utf-8"))
    enabled = json.loads((incoming / "title_enabled").read_text(encoding="utf-8"))
    Path("out/copy").write_text(title_instruction(meta["title"], enabled), encoding="utf-8")


if __name__ == "__main__":
    main()
