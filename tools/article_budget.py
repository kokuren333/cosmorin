# SPDX-License-Identifier: Apache-2.0
"""Validate outline sources and allocate the requested number of characters."""

import json
from pathlib import Path
import re


REFERENCES = re.compile(r"(?:出典|参考|参考\s*URL|参考文献)(?:一覧)?", re.IGNORECASE)
MIN_SECTION = 200


def allocate(sections, total):
    weights = [max(0, item["length_chars"]) for item in sections]
    if not any(weights):
        weights = [1] * len(sections)
    pending = list(range(len(sections)))
    result = [MIN_SECTION] * len(sections)
    while pending:
        weight_sum = sum(weights[n] for n in pending)
        if not weight_sum:
            for n in pending:
                weights[n] = 1
            weight_sum = len(pending)
        small = [n for n in pending if total * weights[n] < MIN_SECTION * weight_sum]
        if not small:
            shares = {n: divmod(total * weights[n], weight_sum) for n in pending}
            remainder = total - sum(integer for integer, _ in shares.values())
            bonus = set(sorted(pending, key=lambda n: (-shares[n][1], n))[:remainder])
            for n in pending:
                result[n] = shares[n][0] + (n in bonus)
            return result
        total -= MIN_SECTION * len(small)
        pending = [n for n in pending if n not in small]
    return result


def budget(outline, findings, target):
    sections = [section.copy() for section in outline["sections"] if not REFERENCES.fullmatch(section["heading"].strip())]
    urls = {url for item in findings["claims"] for url in [item["url"], *item.get("support_urls", [])] if url}
    urls.update(item["url"] for item in findings.get("terms", []) if item["url"])
    if outline["hook_source"] not in urls and (urls or outline["hook_source"]):
        raise ValueError("構成案の導入に未登録の URL があります")
    if any(set(section["sources"]) - urls for section in sections):
        raise ValueError("構成案の節に未登録の URL があります")
    core = [n for n, section in enumerate(sections) if section["role"] == "core"]
    if not core:
        raise ValueError("構成案に core の節がありません")
    if len(sections) * MIN_SECTION > target:
        raise ValueError("全セクションに200字を割り当てられません")
    allocation = allocate(sections, target)
    other = [n for n in range(len(sections)) if n not in core]
    core_min = (3 * target + 9) // 10
    if other and sum(allocation[n] for n in core) < core_min and core_min + len(other) * MIN_SECTION <= target:
        for group, total in ((core, core_min), (other, target - core_min)):
            for n, count in zip(group, allocate([sections[n] for n in group], total)):
                allocation[n] = count
    for section, length in zip(sections, allocation):
        section["length_chars"] = length
    limit = max(3, target // 900)
    notes = [f"step 以外の節が目安の {limit} 件を超えています。"] if len(
        [section for section in sections if section["role"] != "step"]) > limit else []
    return outline | {"sections": sections, "budget_notes": notes}


def main():
    def read(name):
        return json.loads((Path("in") / name).read_text(encoding="utf-8"))

    result = budget(read("outline"), read("findings"), read("length_chars"))
    Path("out/outline").write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
