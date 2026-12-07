# SPDX-License-Identifier: Apache-2.0
"""Check the article's visible length, factual quantities and citation format."""

import argparse
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from unicodedata import normalize


HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
REFERENCE = "参考URL"
MATERIALS_REFERENCE = "使用した資料"
MATERIALS_DISCLOSURE = "この記事は、書き手が用意した資料をもとに作成しました。Web での調査・事実の確認はしていません。"
RESEARCH_CLAIM = re.compile(
    r"調べた(?:ところ|結果)|調査(?:したところ|の結果|結果によれば)|裏付けを取った|事実確認(?:を)?(?:した|済み)|"
    r"(?:web|ウェブ|オンライン|ネット)(?:上|で|を|の|検索|ページ|サイト|の資料|の情報|を使って|での|から|により)*[\s　]*(?:調べ|調査し|検索し|確認し|検証し)|"
    r"検索(?:したところ|の結果)|一次資料(?:を調べ|で確認)|出典を確認した|検証済み", re.IGNORECASE
)
ATTRIBUTION = re.compile(r"(?:出典|引用元|参考文献|参照元)\s*[:：]\s*(.+)")
LIMITS = re.compile(r"未確認|残した事項|記事の限界|Limitations", re.IGNORECASE)
PROCESS = re.compile(r"構成案|調査結果によれば|\b(?:findings|outline|claims?)\b|QA レポート|執筆用のメモ", re.IGNORECASE)
HEDGE = re.compile(r"確認でき(?:ませんでした|ていません|なかった)|分かりません|未確認|定かではありません")
MARKER = re.compile(r"\[(?:[A-Za-z]{0,2})\d+(?:\s*[,，、\-–]\s*(?:[A-Za-z]{0,2})\d+)*\]|\[\^[^\]]+\]|［\d+］|【\d+】|[¹²³⁴⁵⁶⁷⁸⁹⁰]+")
NUMBERED = re.compile(r"\[([1-9][0-9]*)\]")
URL = re.compile(r"https?://[^\s<>\[\]「」『』。、！？]+")
REF_ROW = re.compile(r"^- (?P<label>\S.*?)\s+(?P<url>https?://\S+)$")
REF_NUMBERED = re.compile(r"^- \[(?P<n>[1-9][0-9]*)\] (?P<label>\S.*?)\s+(?P<url>https?://\S+)$")
LINK = re.compile(r"\[([^\]\n]+)\]\(https?://[^\s]+?\)")
PREFIX = re.compile(r"^\s*(?:#{1,6}\s+)?(?:(?:[-*+]|[0-9]+[.)]|>)\s+)?")
INLINE = re.compile(r"(`+)[^`\n]*?\1(?!`)")
FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
QUANTITIES = r"kHz|MHz|Hz|ms|bit|ビット|バイト|KB|MB|GB|℃|°C|°F|%|％|倍|割|度|億|万|千|人|件|曲|点|冊|館|日|時間|分|秒|年|か月|ヶ月|週間|円|ドル|個|台|回|色|階調|ドット|字|文字|行"
NUMBER = re.compile(
    rf"(?<![A-Za-z0-9_.])(?P<hex>0[xX][0-9a-fA-F]+)|"
    rf"(?<![A-Za-z0-9_.])(?P<value>\d{{1,3}}(?:,\d{{3}})+|\d+)(?P<decimal>\.\d+)?(?:\s*(?P<unit>{QUANTITIES}))?"
)
UNIT = {"％": "%", "°C": "℃", "度": "℃"}
KANJI = re.compile(r"[一二三四五六七八九十百千]+(?:割|倍|パーセント|万|億)")
TABLE_DIVIDER = re.compile(r"^\s*\|(?:\s*:?-{3,}:?\s*\|){2,}\s*$")
TABLE_IMAGE = re.compile(r"!\[(?:[^\]\\]|\\.)*\]\(table-[1-9][0-9]*\.png\)")
CODE_URLS = {"example.com", "example.org", "localhost", "127.0.0.1"}


def fence_status(lines):
    fence = ""
    for line in lines:
        match = FENCE.match(line)
        if not fence:
            if match:
                fence = match[1]
                yield line, "fence"
            else:
                yield line, "body"
        elif match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not line[match.end():].strip():
            fence = ""
            yield line, "fence"
        else:
            yield line, "code"


def visible(line):
    line = PREFIX.sub("", line)
    line = LINK.sub(r"\1", line)
    line = MARKER.sub("", line)
    return re.sub(r"\s|\*\*|`", "", line)


def body_length(lines):
    return sum(len(visible(line)) if kind == "body" else len(re.sub(r"\s", "", line))
               for line, kind in fence_status(lines) if kind != "fence")


def quantity_matches(line):
    text = PREFIX.sub("", line)
    for match in NUMBER.finditer(text):
        if match["hex"]:
            yield match[0], (match["hex"].lower(), "")
            continue
        value = match["value"].replace(",", "")
        unit = match["unit"] or ""
        decimal = match["decimal"] or ""
        if not unit and len(value.lstrip("0")) < 2 and not decimal:
            continue
        if not unit and re.search(r"[A-Za-z][A-Za-z0-9_.]*[ -]$", text[:match.start()]):
            continue
        yield match[0], (value + decimal, UNIT.get(unit, unit))


def evidence_quantities(findings, body=""):
    texts = [body, *(item["text"] for item in findings.get("materials", []))]
    for item in [*findings["claims"], *findings.get("terms", [])]:
        texts.extend(item.get(key, "") for key in ("claim", "definition", "origin", "detail", "source_title", "accessed_on"))
        date = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", item.get("accessed_on", ""))
        if date:
            year, month, day = (int(piece) for piece in date.groups())
            texts.append(f"{year}年{month}月{day}日")
    return {quantity for text in texts for line in text.splitlines() for _, quantity in quantity_matches(line)}


def source_urls(findings):
    return {value for item in findings["claims"] for value in [item["url"], *item.get("support_urls", [])] if value} | {
        item["url"] for item in findings.get("terms", []) if item["url"]
    }


def citations(reference_lines, references, prose, findings, style, issues, warnings):
    available = source_urls(findings)
    markers = MARKER.findall(prose)
    urls = []
    numbers = []
    if style == "none":
        if references:
            issues.append("R0 参考URLの見出しを取り除いてください。")
    else:
        if len(references) > 1 or not references and findings["claims"]:
            issues.append("R1 参考URLの見出しは末尾に一つ置いてください。")
        row = REF_NUMBERED if style == "numbered" else REF_ROW
        for line in reference_lines:
            if not line.strip():
                continue
            match = row.fullmatch(line)
            if not match:
                code = "R2n" if style == "numbered" else "R2"
                issues.append(f"{code} 参考URLの形式を直してください。{line[:120]}")
                continue
            url = match["url"]
            if url not in available:
                issues.append(f"R3 調査資料にない URL です。{url}")
            if url in urls:
                issues.append(f"R4 参考URLに重複があります。{url}")
            urls.append(url)
            if style == "numbered":
                numbers.append(match["n"])
            if match["label"].casefold() == (urlsplit(url).hostname or "").casefold():
                warnings.append(f"W8 発行元と題名を記してください。{url}")
    if style == "numbered":
        body_numbers = {m[1] for marker in markers if (m := NUMBERED.fullmatch(marker))}
        if (any(not NUMBERED.fullmatch(marker) for marker in markers)
                or numbers != [str(n) for n in range(1, len(numbers) + 1)]
                or body_numbers != set(numbers)):
            issues.append("C1n 本文の [n] と参考URLの連番を一致させ、一覧の各番号を本文で使ってください。")
    elif markers:
        issues.append(f"C1 本文の出典記号を取り除いてください。{markers[0]}")
    return urls, markers


def warning_checks(title, prose, headings, count, markers, style, policy):
    limit = 1 if policy == "omit" else max(2, count / 2000)
    hedges = len(HEDGE.findall(prose))
    warnings = []
    if KANJI.search(prose):
        warnings.append("W2 数量はアラビア数字にすると照合できます。")
    if hedges > limit:
        warnings.append("W3 留保が多くなっています。")
    if "おわりに" in headings:
        after = prose.split("## おわりに", 1)[-1]
        ending = re.split(r"\n##\s", after, maxsplit=1)[0]
        if re.search(r"\*\*[^*]*(?:安全|慎重|確かめ|確認|読み分け)[^*]*\*\*", ending):
            warnings.append("W4 結論の太字は主題についての主張にしてください。")
    if len(title.removeprefix("# ").strip()) > 60:
        warnings.append("W5 タイトルが60字を超えています。")
    intro = re.split(r"\n##\s+(?!はじめに(?:\s|$))", prose, maxsplit=1)[0]
    if re.search(r"分けて書きます|読み分け|設計の提案", intro):
        warnings.append("W6 導入は方法の宣言から始めないでください。")
    if len(re.findall(r"\*\*[^*]+\*\*", prose)) > count / 300:
        warnings.append("W7 太字が多くなっています。")
    if style == "numbered" and len(markers) > count / 150:
        warnings.append("W10 本文の出典番号が多くなっています。")
    return hedges, warnings


def term_checks(findings, prose, issues, warnings):
    found = []
    for item in findings.get("unresolved", []):
        if item["kind"] != "term":
            continue
        term = item["text"]
        first = re.escape(term) + r"[」』]?"
        if item["action"] == "label_only":
            pattern = first + (r"(?:とは|というのは|って|は[^。！？\n]{0,30}"
                               r"(?:という意味|を意味|のこと(?:です|だ|を指)|を指す|を表す))")
            code = "T1"
        elif item["action"] == "omit":
            pattern, code = re.escape(term), "U1"
        else:
            continue
        for sentence in re.split(r"[。！？\n]", prose):
            if re.search(pattern, sentence):
                found.append({"term": term, "rule": code, "sentence": sentence.strip()})
                issues.append(f"{code} 用語「{term}」の扱いを見直してください。")
                break
    for term in findings.get("terms", []):
        if term["in_topic"] and term["status"] == "grounded" and term["term"] not in prose:
            warnings.append(f"W11 根拠を確認した用語「{term['term']}」が本文にありません。")
    return found


def check_appendix(lines, headings, references, findings, issues):
    positions = [n for n, name in headings.items() if name == "確認できなかったこと"]
    if not positions:
        return
    position = positions[0]
    ending = next((n for n, heading in headings.items() if heading == "おわりに"), -1)
    end = references[0] if references else len(lines)
    core = findings.get("stats", {}).get("unresolved_core", 0)
    rows = [line for line in lines[position + 1:end] if line.strip()]
    if (len(positions) != 1 or not 0 <= ending < position < end or not core
            or not 1 <= len(rows) <= min(5, core)
            or any(not row.startswith("- ") or len(row.removeprefix("- ").strip()) > 80 for row in rows)):
        issues.append("A1 未解決の core の項目を、指定位置に各80字以下・5件以下で並べてください。")


def check_materials(lines, body, findings, final, issues):
    materials = findings.get("materials", [])
    markers = MARKER.findall(body)
    allowed_ids = {f"[{item['material_id']}]" for item in materials}
    titles = {item["title"] for item in materials if item["title"]}
    allowed_urls = {url for item in materials for url in URL.findall(item["text"])}
    urls = set(URL.findall(body))
    authored_sources = {match[1].strip() for match in ATTRIBUTION.finditer(body)}
    if (set(markers) - allowed_ids or urls - allowed_urls
            or authored_sources - (titles | allowed_ids | allowed_urls)
            or re.search(r"^#{1,6}\s+(?:参考\s*URL|参考文献|出典|使用した資料)\s*$", body, re.MULTILINE)):
        issues.append("M2 利用者の資料の ID を使い、資料にない URL や出典名を書かないでください。")
    if any(RESEARCH_CLAIM.search(re.sub(r"[ \t　]+", "", normalize("NFKC", line))) for line in body.splitlines()):
        issues.append("M3 Web 調査や事実確認をしたように読める表現を取り除いてください。")
    if final and (not lines or lines[-1].strip() != MATERIALS_DISCLOSURE or lines.count(MATERIALS_DISCLOSURE) != 1):
        issues.append("M1 記事の末尾に、利用者の資料だけを使った旨の開示が必要です。")
    return sorted(urls), markers


def check_article(draft, findings, target, options, *, final=False, blog=False):
    if type(target) is not int or target <= 0:
        raise ValueError("length_chars must be a positive integer")
    lines = draft.splitlines()
    if blog:
        # Captions and cell text are validated when selecting the table. Its image link is layout.
        lines = ["" if kind == "body" and TABLE_IMAGE.fullmatch(line) else line for line, kind in fence_status(lines)]
    headings = {n: match[1] for n, (line, kind) in enumerate(fence_status(lines))
                if kind == "body" and (match := HEADING.fullmatch(line))}
    materials = findings.get("research_mode") == "materials"
    reference_heading = MATERIALS_REFERENCE if materials and final else REFERENCE
    references = [n for n, heading in headings.items() if heading == reference_heading and lines[n].startswith("## ")]
    end = (references[-1] if materials else references[0]) if references else len(lines)
    title_at = next((n for n in headings if lines[n].startswith("# ")), None)
    title = lines[title_at] if title_at is not None else ""
    body = [line for n, line in enumerate(lines[:end]) if n != title_at]
    typed = list(fence_status(body))
    plain = [INLINE.sub("", line) if kind == "body" else "" for line, kind in typed]
    prose = "\n".join(plain)
    count = body_length(body)
    minimum, maximum = (4 * target + 4) // 5, 6 * target // 5
    issues = []
    warnings = []
    if not minimum <= count <= maximum:
        issues.append(f"L1 本文は {count} 字です。許容範囲は {minimum}〜{maximum} 字です。")
    if not 9 * target <= 10 * count <= 11 * target:
        warnings.append("W1 本文が目安の90〜110%の範囲外です。")

    style = options["citation_style"]
    policy = options["unverified_policy"]
    if materials:
        checked_body = "\n".join(lines[:end]) if final and references else draft
        urls, markers = check_materials(lines, checked_body, findings, final, issues)
    else:
        urls, markers = citations(lines[end + 1:], references, prose, findings, style, issues, warnings)
    code = [line for line, kind in typed if kind == "code"]
    if not materials and (URL.search(prose) or any((urlsplit(match).hostname or "") not in CODE_URLS
                                 for line, kind in typed for match in URL.findall(line) if kind != "body")
            or any(URL.search(match[0]) for line, kind in typed if kind == "body" for match in INLINE.finditer(line))):
        issues.append("C2 URL は参考URLの一覧だけに書いてください。")
    headings_in_body = [heading for n, heading in headings.items() if n < end]
    if policy == "appendix":
        check_appendix(lines, headings, references, findings, issues)
    if any(LIMITS.search(heading) or heading == "確認できなかったこと" and policy != "appendix"
           for heading in headings_in_body):
        issues.append("S1 未確認の事項だけを並べる章を取り除いてください。")
    if match := PROCESS.search(prose):
        issues.append(f"S2 工程の用語「{match[0]}」を本文から取り除いてください。")

    after_title = lines[title_at + 1:end] if title_at is not None else []
    greeting_ok = next((line.strip() for line in after_title if line.strip()), "") == options["greeting_line"]
    if not greeting_ok:
        issues.append(f"G1 最初の行を「{options['greeting_line']}」にしてください。")
    first_line = next((line.strip() for line in after_title if line.strip()), "")
    if not greeting_ok and first_line.endswith("です。") and options["persona_name"] not in first_line:
        issues.append("P1 本文には設定の話し手の名前を使ってください。")

    evidence = evidence_quantities(findings)
    ungrounded = []
    paragraph = 0
    open_paragraph = False
    for line in [title, "", *plain]:
        if not line.strip():
            open_paragraph = False
            continue
        if not open_paragraph or HEADING.match(line):
            paragraph += 1
        open_paragraph = True
        text = URL.sub("", MARKER.sub("", line))
        for raw, quantity in quantity_matches(text):
            if quantity not in evidence:
                ungrounded.append({"text": raw, "paragraph": paragraph})
                issues.append(f"N1 調査資料に見当たらない数値です。「{raw}」（{paragraph} 段落目）")
    hedges, other_warnings = warning_checks(title, prose, headings_in_body, count, markers, style, policy)
    warnings.extend(other_warnings)
    tables = sum(TABLE_DIVIDER.fullmatch(line) is not None for line in plain)
    if tables and not final:
        warnings.append("W9 表は後の工程で入れます。")
    term_issues = term_checks(findings, "\n".join([title, prose]), issues, warnings)
    return {
        "pass": not issues, "issues": issues, "warnings": warnings, "body_chars": count,
        "char_count": len(draft), "target_chars": target, "min_chars": minimum, "max_chars": maximum,
        "length_ratio": count / target, "reference_urls": urls, "cited_urls": urls,
        "ungrounded_numbers": ungrounded, "marker_count": len(markers), "greeting_ok": greeting_ok,
        "term_issues": term_issues, "citation_style": style, "unverified_policy": policy, "table_count": tables if final else 0,
        "unresolved_core": findings.get("stats", {}).get("unresolved_core", 0), "hedge_count": hedges,
        "code_chars": sum(len(re.sub(r"\s", "", line)) for line in code),
        "code_numbers_unchecked": sum(1 for line in code for _ in quantity_matches(line)),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--final", action="store_true")
    parser.add_argument("--blog", action="store_true")
    args = parser.parse_args()

    def read(name):
        return (Path("in") / name).read_text(encoding="utf-8")

    report = check_article(read("draft"), json.loads(read("findings")), json.loads(read("length_chars")),
                           json.loads(read("options")), final=args.final, blog=args.blog)
    Path("out/report").write_text(json.dumps(report, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
