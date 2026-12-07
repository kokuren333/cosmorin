# SPDX-License-Identifier: Apache-2.0
"""Prepare a blog article and publish its table images in reading order."""

import argparse
import json
from pathlib import Path
import re
import sys
from zipfile import ZIP_DEFLATED, ZipFile


PIPE = re.compile(r"(?<!\\)\|")
DELIMITER = re.compile(r":?-{3,}:?")
MAX_TABLES = 10  # The table proposal schema and the workflow both provide ten slots.


def table_cells(line):
    line = line.strip().removeprefix("|").rstrip()
    if line.endswith("|") and not line.endswith(r"\|"):
        line = line[:-1]
    return [cell.strip() for cell in PIPE.split(line)]


def remove_markdown_tables(article, fence_status):
    lines = article.splitlines(keepends=True)
    typed = list(fence_status([line.rstrip("\r\n") for line in lines]))
    kept = []
    index = 0
    while index < len(lines):
        header, kind = typed[index]
        if kind == "body" and PIPE.search(header) and index + 1 < len(lines):
            divider, following = typed[index + 1]
            cells = table_cells(divider)
            if following == "body" and PIPE.search(divider) and len(cells) == len(table_cells(header)) and all(
                DELIMITER.fullmatch(cell) for cell in cells
            ):
                index += 2
                while index < len(lines) and typed[index][1] == "body" and PIPE.search(typed[index][0]):
                    index += 1
                continue
        kept.append(lines[index])
        index += 1
    return "".join(kept)


def image_name(index):
    return f"table-{index}.png"


def image_markdown(content, _newline):
    index, table = content
    alt = re.sub(r"([\\\[\]])", r"\\\1", table["caption"])
    return f"![{alt}]({image_name(index)})"


MATERIALS_SOURCE_HEADING = re.compile(r"(?:参考\s*URL|参考資料|参考文献|出典(?:一覧)?|使用した資料)", re.IGNORECASE)


def remove_materials_source_sections(article, fence_status):
    kept = []
    source_level = None
    for line, kind in fence_status(article.splitlines(keepends=True)):
        heading = re.match(r"^(#{1,6})[ \t]+(.+?)\s*#*\s*$", line) if kind == "body" else None
        if heading:
            level = len(heading[1])
            if MATERIALS_SOURCE_HEADING.fullmatch(heading[2]):
                if source_level is None:
                    source_level = level
                continue
            if source_level is not None and level <= source_level:
                source_level = None
        if source_level is None:
            kept.append(line)
    return "".join(kept)


def build_article(body, plan, findings, archive):
    if __package__:
        from . import article_tables as tables_tool
        from .check_article_v7 import MATERIALS_DISCLOSURE, MATERIALS_REFERENCE, fence_status
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import article_tables as tables_tool
        from check_article_v7 import MATERIALS_DISCLOSURE, MATERIALS_REFERENCE, fence_status

    body = remove_markdown_tables(body, fence_status)
    if findings.get("research_mode") == "materials":
        body = remove_materials_source_sections(body, fence_status)
    selected, dropped, meta = tables_tool.select_tables(body, plan, findings)
    images, tables = [], []
    with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
        for offset, original_index, table in selected:
            try:
                image, error = tables_tool.render_image(table)
            except ImportError:
                image, error = None, "fonts_missing"
            if error:
                dropped.append({"index": original_index, "reason": error})
                continue
            tables.append(table)
            index = len(tables)
            bundle.writestr(image_name(index), image)
            images.append((offset, (index, table)))
        bundle.writestr("README.txt", "table-1.png から記事に現れる順に並んでいます。\n")
    article = tables_tool.insert_tables(body, images, image_markdown)
    if findings.get("research_mode") == "materials":
        # The finalizer owns this section and never turns supplied URLs into verified citations.
        clean = "\n".join(line for line in article.rstrip().splitlines() if line != MATERIALS_DISCLOSURE)
        rows = []
        for item in findings["materials"]:
            title = re.sub(r"[\[\]<>*_`]", "", item["title"])
            rows.append(f"- [{item['material_id']}] {title or '利用者の資料'}")
        article = f"{clean.rstrip()}\n\n## {MATERIALS_REFERENCE}\n\n" + "\n".join(rows)
        article += f"\n\n{MATERIALS_DISCLOSURE}\n"
        meta.update(research_mode="materials", materials_only=True)
    slots = {f"table_{index}": index <= len(tables) for index in range(1, MAX_TABLES + 1)}
    data = {"tables": tables, "notes": "本文の順に収録。先頭の画像ファイルは table-1.png。"}
    return article, meta | tables_tool.table_metadata(tables, dropped) | slots, data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--extract", type=int, choices=range(1, MAX_TABLES + 1))
    parser.add_argument("tools", nargs="*", help="dependencies staged alongside this program")
    args = parser.parse_args()
    incoming, outgoing = Path("in"), Path("out")
    if args.extract:
        with ZipFile(incoming / "images") as bundle:
            (outgoing / "png").write_bytes(bundle.read(image_name(args.extract)))
        return

    body = (incoming / "article").read_bytes().decode("utf-8")
    plan = json.loads((incoming / "plan").read_text(encoding="utf-8"))
    findings = json.loads((incoming / "findings").read_text(encoding="utf-8"))
    article, meta, data = build_article(body, plan, findings, outgoing / "images")
    (outgoing / "article").write_bytes(article.encode("utf-8"))
    for name, value in [("meta", meta), ("data", data)]:
        (outgoing / name).write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
