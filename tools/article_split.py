# SPDX-License-Identifier: Apache-2.0
"""Assign planned research to fixed slots, including a mandatory term slot."""

import json
from pathlib import Path
import re
from unicodedata import normalize


QUOTED = re.compile(r'「([^」]{1,30})」|『([^』]{1,30})』|"([^"]{1,30})"|“([^”]{1,30})”')
INFLECTED = re.compile(r"([ァ-ヴー]{1,8})([ぁ-ん]{1,5})")
PARTICLES = {"は", "が", "を", "に", "で", "と", "の", "へ", "も", "や", "から", "まで", "より"}
WORDS = re.compile(r"[ァ-ヴー]{3,}|[A-Za-z][A-Za-z0-9.\-+]{1,}")
INFLECTION_SUFFIX = re.compile(r"(?:という|とは|って|について|の意味).*$")


def research_slot(slot, kind, focus, items):
    return {"slot": slot, "active": bool(items), "kind": kind, "focus": focus, "items": items}


def term_items(plan, topic):
    terms = {}

    def add(term, in_topic):
        term = term.strip()
        if term:
            terms.setdefault(normalize("NFKC", term), (term, in_topic))

    for item in plan["key_terms"]:
        add(item["term"], item["in_topic"])
    for match in QUOTED.finditer(topic):
        add(next(group for group in match.groups() if group is not None), True)
    for match in INFLECTED.finditer(topic):
        suffix = INFLECTION_SUFFIX.sub("", match[2])
        if suffix and suffix not in PARTICLES:
            add(match[1] + suffix, True)
    for match in WORDS.finditer(topic):
        add(match[0].rstrip(".-"), True)

    return [
        {"id": f"k{n}", "text": term, "in_topic": in_topic,
         "priority": "core" if in_topic else "support", "queries": [f'"{term}"']}
        for n, (term, in_topic) in enumerate(list(terms.values())[:8], 1)
    ]


def track_slots(plan, length_chars, max_tracks=3):
    tracks = [item | {"questions": list(item["questions"])} for item in plan["tracks"]]
    limit = min(max_tracks, 2 if length_chars < 3000 else 3)
    while len(tracks) > limit:
        index = min(range(1, len(tracks)), key=lambda n: (len(tracks[n]["questions"]), n))
        origin = tracks.pop(index)
        target = tracks[index - 1]
        target["questions"].extend(origin["questions"])
        target["focus"] += f"・{origin['focus']}"
    series = 0
    slots = {}
    for index in range(1, 4):
        name = f"slot_{index}"
        track = tracks[index - 1] if index <= len(tracks) else {"focus": "", "questions": []}
        items = []
        for question in track["questions"]:
            series += 1
            items.append({"id": f"q{series}", "text": question["text"], "priority": question["priority"]})
        slots[name] = research_slot(name, "track", track["focus"], items)
    return slots


def split(plan, topic, length_chars, max_tracks=3):
    items = term_items(plan, topic)
    if not items:
        items = [{"id": "k1", "text": topic, "priority": "core", "in_topic": True, "queries": [f'"{topic}"']}]
    return {
        "terms": research_slot("terms", "terms", "固有名詞と言葉の確認", items),
        **track_slots(plan, length_chars, max_tracks),
    }


def main():
    incoming = Path("in")
    topic = (incoming / "topic").read_text(encoding="utf-8")
    plan = json.loads((incoming / "plan").read_text(encoding="utf-8"))
    length = json.loads((incoming / "length_chars").read_text(encoding="utf-8"))
    options = incoming / "options"
    max_tracks = json.loads(options.read_text(encoding="utf-8"))["max_tracks"] if options.is_file() else 3
    for name, value in split(plan, topic, length, max_tracks).items():
        (Path("out") / name).write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
