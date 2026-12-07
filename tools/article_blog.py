# SPDX-License-Identifier: Apache-2.0
"""Prepare a blog article and publish its table images in reading order."""

import argparse
import json
from pathlib import Path
import re
import sys
from zipfile import ZipFile, ZipInfo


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


def table_tools():
    if __package__:
        from . import article_tables as tables
        from . import check_article_v7 as check
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import article_tables as tables
        import check_article_v7 as check
    return tables, check


def prepare_article(body, plan, findings, *, blog):
    tables_tool, check = table_tools()
    if blog:
        body = remove_markdown_tables(body, check.fence_status)
    materials = None
    if blog and findings.get("research_mode") == "materials":
        body = remove_materials_source_sections(body, check.fence_status)
        materials = findings["materials"]
    selected, dropped, meta = tables_tool.select_tables(body, plan, findings)
    return {"body": body, "blog": blog, "placements": [{"offset": offset, "index": index, "table": table} for offset, index, table in selected],
            "dropped": dropped, "meta": meta, "materials": materials}


def build_article(layout, rendered, archive):
    tables_tool, check = table_tools()
    body, blog = layout["body"], layout["blog"]
    dropped = list(layout["dropped"])
    placed = layout["placements"]
    images, rendered_tables = [], []
    # The PNGs are already compressed, and this CPython WASI build has no zlib.
    with ZipFile(rendered) as source, ZipFile(archive, "w") as bundle:
        errors = json.loads(source.read("errors.json"))
        for position, placement in enumerate(placed, 1):
            error = errors.get(str(placement["index"]))
            if error:
                if blog:
                    dropped.append({"index": placement["index"], "reason": error})
                continue
            rendered_tables.append(placement)
            index = len(rendered_tables) if blog else position
            bundle.writestr(ZipInfo(image_name(index)), source.read(f"proposal-{placement['index']}.png"))
            images.append((placement["offset"], (index, placement["table"])))
        if blog:
            bundle.writestr(ZipInfo("README.txt"), "table-1.png から記事に現れる順に並んでいます。\n")
        else:
            labels = [f"表の数: {len(placed)}", "記事の表を編集した場合、画像は更新されません。"]
            for index, placement in enumerate(placed, 1):
                label = f"表 {index}: {placement['table']['caption']}"
                error = errors.get(str(placement["index"]))
                labels.append(f"{label} ({error})" if error else label)
            bundle.writestr(ZipInfo("README.txt"), "\n".join(labels) + "\n")
    if blog:
        output = tables_tool.insert_tables(body, images, image_markdown)
        selected = rendered_tables
    else:
        output = tables_tool.insert_tables(body, [(item["offset"], item["table"]) for item in placed],
                                          tables_tool.render_markdown)
        selected = placed
    tables = [item["table"] for item in selected]
    meta = layout["meta"] | tables_tool.table_metadata(tables, dropped)
    if layout["materials"] is not None:
        clean = "\n".join(line for line in output.rstrip().splitlines() if line != check.MATERIALS_DISCLOSURE)
        rows = []
        for item in layout["materials"]:
            title = re.sub(r"[\[\]<>*_`]", "", item["title"])
            rows.append(f"- [{item['material_id']}] {title or '利用者の資料'}")
        output = f"{clean.rstrip()}\n\n## {check.MATERIALS_REFERENCE}\n\n" + "\n".join(rows)
        output += f"\n\n{check.MATERIALS_DISCLOSURE}\n"
        meta.update(research_mode="materials", materials_only=True)
    if blog:
        meta.update({f"table_{index}": index <= len(selected) for index in range(1, MAX_TABLES + 1)})
    data = {"tables": tables, "notes": "本文の順に収録。先頭の画像ファイルは table-1.png。"}
    return output, meta, data


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--extract", type=int, choices=range(1, MAX_TABLES + 1))
    mode.add_argument("--prepare", choices=("blog", "markdown"))
    mode.add_argument("--finish", action="store_true")
    parser.add_argument("tools", nargs="*", help="dependencies staged alongside this program")
    args = parser.parse_args()
    incoming, outgoing = Path("in"), Path("out")
    if args.extract:
        with ZipFile(incoming / "images") as bundle:
            (outgoing / "png").write_bytes(bundle.read(image_name(args.extract)))
        return
    if args.prepare:
        body = (incoming / "article").read_bytes().decode("utf-8")
        plan = json.loads((incoming / "plan").read_text(encoding="utf-8"))
        findings = json.loads((incoming / "findings").read_text(encoding="utf-8"))
        layout = prepare_article(body, plan, findings, blog=args.prepare == "blog")
        (outgoing / "layout").write_text(json.dumps(layout, ensure_ascii=False), encoding="utf-8")
        return
    layout = json.loads((incoming / "layout").read_text(encoding="utf-8"))
    article, meta, data = build_article(layout, incoming / "rendered", outgoing / "images")
    (outgoing / "article").write_bytes(article.encode("utf-8"))
    values = {"meta": meta, "data": data} if layout["blog"] else {"meta": meta}
    for name, value in values.items():
        (outgoing / name).write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")
    for warning in meta.get("warnings", []):
        print(warning, file=sys.stderr)


if __name__ == "__main__":
    main()
