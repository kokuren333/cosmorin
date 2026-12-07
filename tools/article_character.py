# SPDX-License-Identifier: Apache-2.0
"""Normalize the article character for provider attachment."""

from pathlib import Path

from PIL import Image, ImageOps


def normalize_character(source, destination):
    with Image.open(source, formats=["PNG"]) as opened:
        if not 64 <= min(opened.size) <= max(opened.size) <= 4096:
            raise ValueError("キャラクター画像は縦横64〜4096ピクセルです")
        opened.load()
        image = ImageOps.exif_transpose(opened).convert("RGBA")
    image.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    image.info.clear()
    image.save(destination, "PNG")


if __name__ == "__main__":
    try:
        normalize_character(Path("in/character"), Path("out/png"))
    except (OSError, ValueError, Image.DecompressionBombError):
        # The adapter treats a missing declared output as a schema error.
        pass
