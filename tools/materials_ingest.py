# SPDX-License-Identifier: Apache-2.0
"""Convert supplied text into provenance-bearing article findings without network access."""

from hashlib import sha256
import json
from pathlib import Path


def ingest(materials, mode):
    result = {"research_mode": mode, "claims": [], "terms": [], "unresolved": [],
              "coverage": {"questions": [], "key_terms_total": 0, "key_terms_grounded": 0},
              "stats": dict.fromkeys(("workers", "followups", "claims_before_dedupe", "claims_after",
                                     "dropped_for_budget", "detail_chars", "unresolved_core"), 0),
              "materials": []}
    if mode == "materials":
        result["materials"] = [
            {"material_id": f"M{index}", "title": item["title"], "text": item["text"],
             "sha256": sha256(item["text"].encode()).hexdigest(),
             "origin": "user_material", "status": "provided"}
            for index, item in enumerate(materials, 1)
        ]
    return result


if __name__ == "__main__":
    incoming = Path("in")
    findings = ingest(json.loads((incoming / "materials").read_text()), (incoming / "mode").read_text())
    Path("out/findings").write_text(json.dumps(findings, ensure_ascii=False) + "\n", encoding="utf-8")
