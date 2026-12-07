# SPDX-License-Identifier: Apache-2.0
"""Prepare thumbnail copy and fit the generator's image to note dimensions."""

from hashlib import sha256
import json
from pathlib import Path
import sys


SIZE = (1280, 670)


def crop_box(width, height):
    fit_width = min(width, round(height * SIZE[0] / SIZE[1]))
    fit_height = min(height, round(width * SIZE[1] / SIZE[0]))
    x = (width - fit_width) // 2
    y = (height - fit_height) // 2
    return [x, y, x + fit_width, y + fit_height]


def title_instruction(title, enabled):
    if enabled and title:
        return ("Draw this exact article title as part of the image, without the surrounding JSON quotes: "
                + json.dumps(title, ensure_ascii=False)
                + ". Make it large, legible, and high-contrast. Draw no other text.")
    return "Make a text-free illustration. Do not draw a title, letters, or numbers."


def fit_thumbnail(raw, character):
    from PIL import Image

    with Image.open(raw, formats=["PNG"]) as decoded:
        width, height = decoded.size
        crop = crop_box(width, height)
        image = decoded.convert("RGB").crop(crop).resize(SIZE, Image.Resampling.LANCZOS)
    image.info.clear()
    return image, {"width": SIZE[0], "height": SIZE[1], "raw_width": width, "raw_height": height,
                   "crop": crop, "character_sha256": sha256(character.read_bytes()).hexdigest()}


def main():
    incoming = Path("in")
    if sys.argv[1:] == ["--prepare-title"]:
        meta = json.loads((incoming / "meta").read_text(encoding="utf-8"))
        enabled = json.loads((incoming / "title_enabled").read_text(encoding="utf-8"))
        Path("out/copy").write_text(title_instruction(meta["title"], enabled), encoding="utf-8")
        return

    image, details = fit_thumbnail(incoming / "raw", incoming / "character")
    if (incoming / "meta").is_file():
        # Older workflow snapshots still expect these two metadata fields.
        meta = json.loads((incoming / "meta").read_text(encoding="utf-8"))
        details.update(text_overlay="disabled", title=meta["title"])
    image.save("out/thumbnail", "PNG")
    Path("out/meta").write_text(json.dumps(details, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
