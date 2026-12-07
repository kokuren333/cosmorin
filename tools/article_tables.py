# SPDX-License-Identifier: Apache-2.0
"""Insert verified table proposals without editing any original article bytes."""

from pathlib import Path
import re
import sys

if __package__:
    from .check_article_v7 import HEADING, TABLE_DIVIDER, URL, body_length, evidence_quantities, fence_status, quantity_matches
else:
    # The adapter stages these two configured tools beside this script.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from check_article_v7 import HEADING, TABLE_DIVIDER, URL, body_length, evidence_quantities, fence_status, quantity_matches


EXCLUDED = {"おわりに", "確認できなかったこと", "参考URL"}
MARKDOWN_LINK = re.compile(r"\[[^\]\n]+\]\([^\n)]*\)")
NOT_PARAGRAPH = re.compile(r"^\s*(?:[-*+]\s|[0-9]+[.)]\s|[>#|]|(?:`{3,}|~{3,}))")


def locate_paragraphs(article):
    raw_lines = article.splitlines(keepends=True)
    typed = list(fence_status([line.rstrip("\r\n") for line in raw_lines]))
    paragraphs = []
    present_tables = []
    offset = 0
    current = []
    page_title = ""
    section = None
    before_appendix = True
    references = False
    body = []

    def flush():
        if current and all(kind == "body" and not NOT_PARAGRAPH.match(line) for line, kind in current):
            text = "\n".join(line for line, _ in current).rstrip()
            paragraphs.append((text, offset, body_length(body), before_appendix and section not in EXCLUDED | {None}))
        current.clear()

    for raw, (line, kind) in zip(raw_lines, typed):
        if not line.strip() or kind != "body" or HEADING.fullmatch(line):
            flush()
        if kind == "body" and line.startswith("# ") and not page_title:
            page_title = line[2:].strip()
        elif kind == "body" and line.startswith("## ") and (head := HEADING.fullmatch(line)):
            section = head[1]
            if section in {"確認できなかったこと", "参考URL"}:
                before_appendix = False
            if section == "参考URL":
                references = True
            if not references:
                body.append(line)
        elif not references:
            if kind == "body" and line.strip():
                current.append((line, kind))
            if kind == "body" and TABLE_DIVIDER.fullmatch(line):
                present_tables.append(body_length(body))
            body.append(line)
        offset += len(raw)
    flush()
    return paragraphs, present_tables, body_length(body), page_title


def validate_table(table, paragraphs, evidence, term_names):
    header, rows, caption = [cell.strip() for cell in table["header"]], table["rows"], table["caption"]
    if not 2 <= len(header) <= 5 or not 2 <= len(rows) <= 12 or len(set(header)) != len(header):
        return "invalid_shape", None
    if any(len(row) != len(header) for row in rows):
        return "invalid_shape", None
    cells = [*header, *(cell for row in rows for cell in row)]
    if any(not 1 <= len(re.sub(r"\s+", "", cell)) <= 40 for cell in cells) or any(
        "\n" in cell or "\r" in cell or URL.search(cell) or MARKDOWN_LINK.search(cell) for cell in [caption, *cells]
    ):
        return "invalid_cell", None
    anchor = table["anchor"].strip()
    compact = re.sub(r"\s+", "", anchor)
    matches = [candidate for candidate in paragraphs if len(anchor) >= 12 and compact
               and re.sub(r"\s+", "", candidate[0]).endswith(compact)]
    if len(matches) != 1:
        return ("anchor_ambiguous" if matches else "anchor_not_found"), None
    if not matches[0][3]:
        return "anchor_position", None
    if any(number not in evidence for cell in [caption, *cells] for _, number in quantity_matches(cell)):
        return "ungrounded_number", None
    if any(term in cell for term in term_names for cell in [caption, *cells]):
        return "unresolved_term", None
    return None, matches[0]


def render_markdown(table, newline):
    def row(cells):
        return "| " + " | ".join(cell.replace("|", r"\|") for cell in cells) + " |"

    return newline.join([table["caption"], "", row(table["header"]), row(["---"] * len(table["header"])),
                         *(row(cells) for cells in table["rows"])])


def select_tables(article, plan, findings):
    paragraphs, present, count, page_title = locate_paragraphs(article)
    evidence = evidence_quantities(findings, article)
    terms = [item["text"] for item in findings.get("unresolved", [])
             if item["kind"] == "term" and item["action"] in {"omit", "label_only"} and item["text"]]
    proposals, dropped = [], []
    for index, table in enumerate(plan["tables"], 1):
        reason, anchor = validate_table(table, paragraphs, evidence, terms)
        if reason:
            dropped.append({"index": index, "reason": reason})
        else:
            proposals.append((anchor[2], index, anchor[1], table))
    selected = []
    occupied = list(present)
    for position, index, offset, table in sorted(proposals):
        if position < 800 or any(abs(position - previous) < 1000 for previous in occupied):
            dropped.append({"index": index, "reason": "too_close"})
        elif len(occupied) >= count // 1000:
            dropped.append({"index": index, "reason": "too_many"})
        else:
            selected.append((offset, index, table))
            occupied.append(position)
    title, _, subtitle = page_title.partition("――")
    return selected, dropped, {"title": title.strip(), "subtitle": subtitle.strip(), "body_chars": count}


def insert_tables(article, selected, render):
    newline = "\r\n" if "\r\n" in article else "\n"
    for offset, content in reversed(selected):
        before, after = article[:offset], article[offset:]
        leading = newline if before.endswith(newline) else newline * 2
        trailing = newline if after.startswith(newline) else newline * 2
        article = before + leading + render(content, newline) + trailing + after
    return article


def table_metadata(selected, dropped):
    return {"table_count": len(selected), "tables_dropped": sorted(dropped, key=lambda item: item["index"]),
            "table_kinds": [table["kind"] for table in selected]}


def apply_tables(article, plan, findings):
    selected, dropped, meta = select_tables(article, plan, findings)
    article = insert_tables(article, [(offset, table) for offset, _, table in selected], render_markdown)
    tables = [table for _, _, table in selected]
    return article, meta | table_metadata(tables, dropped), tables
