# SPDX-License-Identifier: Apache-2.0
"""Resolve article settings and create the empty research and table artifacts."""

import json
from pathlib import Path


CITATIONS = {
    "refs_end": "本文に出典番号や URL を書かない。記事の最後に「## 参考URL」を置き、本文で使った調査結果の URL を"
                "「- 発行元『ページ名』 URL」の形で並べる。ラベルは source_title を使い、URL は調査結果の値をそのまま使う。",
    "numbered": "主要な事実の句点の前に [n] を付ける。末尾の「## 参考URL」に「- [n] 発行元『題名』 URL」の形で"
                "1 から連番に並べる。各項目は本文で使う。意見の文には番号を付けない。",
    "none": "出典番号と URL を書かず、参考URLの一覧も作らない。主要な事実には、文の中で出典の名前を書く。",
}
ACTIONS = (
    "omit は書かない。hedge は関係する段落に一文の留保を書く。"
    "inference は根拠を添えて筆者の推論と明示する。"
    "label_only は括弧つきの呼び名と、裏付けのある使用例だけを使い、定義を書かない。"
)
UNVERIFIED = {
    "integrate": "未確認の章は設けない。用語の出典が見つからなかった旨は一文まで。留保は最大 max(2, 本文字数/2000) 回。",
    "omit": "未確認の事項や確認できなかった旨の章は書かない。label_only の呼び名は許す。留保は最大一回。",
    "appendix": "未解決の core があれば「## 確認できなかったこと」を「## おわりに」の後、参考URLの前に置く。"
                "core だけを各80字以下、最大5件の箇条書きにする。用語の出典が見つからなかった旨は一文まで。"
                "留保は最大 max(2, 本文字数/2000) 回。",
}


def prepare(values):
    length = values["length_chars"]
    persona = values["persona_name"]
    greeting = values["greeting"].replace("{name}", persona)
    return {
        "length_chars": length, "max_tracks": 2 if length < 3000 else 3,
        "persona_name": persona, "greeting_line": greeting,
        **{key: values[key] for key in ("citation_style", "unverified_policy", "tables", "thumbnail", "thumbnail_title")},
        "instructions": {
            "greeting": f"タイトルの次の空でない行は「{greeting}」。名義は {persona}。",
            "citation": CITATIONS[values["citation_style"]],
            "unverified": ACTIONS + UNVERIFIED[values["unverified_policy"]],
        },
    }


def main():
    def read_input(name):
        return (Path("in") / name).read_text(encoding="utf-8")

    values = {name: read_input(name) for name in ("persona_name", "greeting", "citation_style", "unverified_policy")}
    values.update({name: json.loads(read_input(name)) for name in ("length_chars", "tables", "thumbnail", "thumbnail_title")})
    options = prepare(values)
    if (Path("in") / "mode").is_file():
        options["research_mode"] = read_input("mode")
        options["max_tracks"] = min(options["max_tracks"], json.loads(read_input("research_slots")))
    for name, value in {
        "options": options, "empty_findings": {"claims": [], "terms": [], "open_questions": []},
        "empty_table_plan": {"tables": [], "notes": "skipped"},
    }.items():
        (Path("out") / name).write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
