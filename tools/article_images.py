# SPDX-License-Identifier: Apache-2.0
"""Japanese text layout for the article's image artifacts."""

from pathlib import Path


FONTS = Path("/usr/share/fonts/opentype/noto")
NO_LINE_START = frozenset("、。，．・：；？！ー」』）】〉》’”ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮヵヶ")
NO_LINE_END = frozenset("「『（【〈《‘“")


def japanese_font(weight, size):
    from PIL import ImageFont

    name = f"NotoSansCJK-{weight}.ttc"
    staged = Path(__file__).with_name("fonts") / name
    path = staged if staged.is_file() else FONTS / name
    for index in range(10):
        try:
            font = ImageFont.truetype(str(path), size, index=index)
        except OSError:
            break
        if font.getname()[0] == "Noto Sans CJK JP":
            return font
    return None


def wrap_text(text, font, width, max_lines=None):
    lines = []
    start = 0
    while start < len(text):
        end = start + 1
        while end < len(text) and font.getlength(text[start:end + 1]) <= width:
            end += 1
        split = end
        while split > start + 1 and split < len(text) and (
            text[split] in NO_LINE_START or text[split - 1] in NO_LINE_END
        ):
            split -= 1
        lines.append(text[start:split].strip())
        start = split
        if max_lines is not None and len(lines) == max_lines and start < len(text):
            last = lines[-1]
            while last and font.getlength(last + "…") > width:
                last = last[:-1]
            lines[-1] = last.rstrip() + "…"
            break
    return lines
