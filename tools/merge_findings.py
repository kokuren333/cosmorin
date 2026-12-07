# SPDX-License-Identifier: Apache-2.0
"""Merge parallel research for drafting, and identify evidence gaps before writing."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
from unicodedata import category, normalize
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


CONFIDENCE = {"low": 0, "medium": 1, "high": 2}
SOURCE = {"tertiary": 0, "secondary": 1, "primary": 2}
TERM_STATUS = {"not_found": 0, "ambiguous": 1, "grounded": 2}
CC_SUFFIX = {"co", "or", "ne", "ac", "go", "ed", "gr", "lg", "com", "net", "org"}
URL_SEPARATOR = re.compile(r"(?:\s*[;,、；]\s*|\s+)(?=https?://)", re.IGNORECASE)


URL_FIELD = re.compile(r"""https?://[^\s<>"'「」『』（）【】。、！？]+""", re.IGNORECASE)


def source_urls(value):
    """Extract bare URLs from a worker's source field, keeping encoded path/query data."""
    for piece in URL_SEPARATOR.split(value.strip()):
        match = URL_FIELD.match(piece.lstrip("""<([「『"'"""))
        if not match:
            continue
        url = match[0]
        annotation = piece[match.end():]
        if "#" in url and re.search(r"(?:アンカー.{0,20}未確認|fragment.{0,20}unverified)", annotation, re.IGNORECASE):
            url = url.split("#", 1)[0]
        # A Markdown closing delimiter is not part of the URL. Balanced path
        # parentheses, IPv6 brackets and URL-valued query parameters are valid.
        while url.endswith((")", "]")) and url.count(url[-1]) > url.count({")": "(", "]": "["}[url[-1]]):
            url = url[:-1]
        if parsed_url(url):
            yield url


def parsed_url(url):
    try:
        result = urlsplit(url)
        return result if result.scheme.lower() in {"https", "http"} and result.hostname and not result.username else None
    except ValueError:
        return None


def canonical_url(url):
    parsed = parsed_url(url)
    if not parsed:
        return ""
    query = [(name, value) for name, value in parse_qsl(parsed.query, keep_blank_values=True)
             if not name.casefold().startswith("utm_") and name.casefold() not in {"fbclid", "gclid", "ref", "ref_src"}]
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower().removeprefix("www."),
                       parsed.path.rstrip("/"), urlencode(sorted(query)), ""))


def domain(url):
    parsed = parsed_url(url)
    labels = parsed.hostname.rstrip(".").split(".") if parsed else []
    size = 3 if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in CC_SUFFIX else 2
    return ".".join(labels[-size:])


def tokens(text):
    text = "".join(ch for ch in normalize("NFKC", text) if not ch.isspace() and not category(ch).startswith("P"))
    return {text[n:n+3] for n in range(len(text)-2)} if len(text) >= 3 else {text}


def similar(left, right):
    return bool(left & right) and len(left & right) * 5 >= len(left | right) * 4


def claim_rank(item):
    return CONFIDENCE[item["confidence"]], SOURCE[item["source_kind"]], len(item["detail"])


def source_records(items):
    # Only split at separators before another URL so URLs nested in query values stay intact.
    for item in items:
        for url in source_urls(item["url"]):
            yield item | {"url": url}


def deduplicate(claims):
    groups = defaultdict(list)
    kept = []
    for candidate in source_records(claims):
        url = canonical_url(candidate["url"])
        if not url or not candidate["claim"].strip():
            continue
        grams = tokens(candidate["claim"])
        if any(similar(grams, saved_grams) for _, saved_grams in groups[url]):
            index = next(n for n, saved in groups[url] if similar(grams, saved))
            previous = kept[index]
            winner = max((previous, candidate), key=claim_rank)
            kept[index] = winner | {"question_ids": list(dict.fromkeys(previous["question_ids"] + candidate["question_ids"]))}
            continue
        groups[url].append((len(kept), grams))
        kept.append(candidate.copy())

    grams = [tokens(item["claim"]) for item in kept]
    for n, item in enumerate(kept):
        supported = [other["url"] for m, other in enumerate(kept)
                     if m != n and canonical_url(item["url"]) != canonical_url(other["url"]) and similar(grams[n], grams[m])]
        supplied = [url for value in item.get("support_urls", []) for url in source_urls(value)]
        item["support_urls"] = list(dict.fromkeys(supplied + supported))
    return kept


def number(identity):
    match = re.fullmatch(r"q(\d+)", identity)
    return int(match[1]) if match else float("inf")


def ranked_claims(items, target):
    items.sort(key=lambda item: (min(map(number, item["question_ids"]), default=float("inf")),
                                 -SOURCE[item["source_kind"]], -CONFIDENCE[item["confidence"]]))
    detail_chars = sum(len(item["detail"]) for item in items)
    cap = max(40000, min(100000, 8 * target + 20000))
    dropped = set()
    if detail_chars > cap:
        for index, item in sorted(enumerate(items), key=lambda pair: (
                CONFIDENCE[pair[1]["confidence"]], SOURCE[pair[1]["source_kind"]], -pair[0])):
            dropped.add(index)
            detail_chars -= len(item["detail"])
            if detail_chars <= cap:
                break
    kept = [item for n, item in enumerate(items) if n not in dropped]
    for n, item in enumerate(kept, 1):
        item["id"] = f"c{n}"
        confidence = item["confidence"]
        cross_source = any(domain(url) != domain(item["url"]) for url in item["support_urls"] if domain(url))
        item["resolution"] = ("verified" if confidence == "high" or confidence == "medium"
                              and (item["source_kind"] == "primary" or cross_source)
                              else "single_source" if confidence == "medium" else "unresolved")
    return kept, len(dropped), detail_chars


def term_results(terms, observations, claims):
    result = []
    source_ranks = {item["url"]: SOURCE[item["source_kind"]] for item in claims}
    grouped = defaultdict(list)
    for item in source_records(observations):
        grouped[item["term_id"]].append(item)
    for term in terms:
        label = term["text"]
        exact = f'"{label}"'
        variants = grouped[term["id"]]
        variants = [item for item in variants if normalize("NFKC", item["term"]) == normalize("NFKC", label)
                    and any(exact in query for query in item["queries"])]
        accepted = []
        for item in variants:
            if item["status"] == "grounded" and not (item["definition"].strip() and parsed_url(item["url"])):
                item = item | {"status": "ambiguous", "definition": ""}
            accepted.append(item)
        if accepted:
            winner = max(accepted, key=lambda item: (TERM_STATUS[item["status"]], source_ranks.get(item["url"], -1)))
            queries = list(dict.fromkeys(query for item in accepted for query in item["queries"]))
        else:
            winner = dict.fromkeys(("definition", "origin", "detail", "url", "source_title", "accessed_on"), "") | {
                "status": "not_found"}
            queries = []
        result.append(winner | {"term": label, "term_id": term["id"], "queries": queries,
                                "in_topic": term.get("in_topic", False),
                                "definition": winner["definition"] if winner["status"] == "grounded" else ""})
    return result


def action(kind, importance, article_type, policy):
    if importance != "core":
        return "omit"
    if kind == "term":
        return "label_only"
    if policy == "omit":
        return "omit"
    return "inference" if article_type in {"考察", "論考"} else "hedge"


def gaps(findings, open_questions):
    claims = findings["claims"]
    core = [q for q in findings["coverage"]["questions"] if q["priority"] == "core"]
    terms = [
        {"id": t["term_id"], "term": t["term"], "text": f"{t['term']}（前回の検索語: {' / '.join(t['queries'])}）",
         "queries": [f'"{t["term"]}"'], "priority": "core" if t["in_topic"] else "support", "in_topic": t["in_topic"]}
        for t in findings["terms"] if t["status"] != "grounded"
    ][:8]
    missing = [q for q in core if not q["claims"]][:3]
    reported = {item["question_id"] for item in open_questions}
    questioned = [q for q in core if q["id"] in reported and q not in missing][:3]
    tentative = []
    core_ids = {q["id"] for q in core}
    for item in claims:
        if item["confidence"] != "low":
            continue
        for identity in sorted(set(item["question_ids"]) & core_ids, key=number):
            tentative.append({"id": identity, "text": f"主張: {item['claim']}（資料: {item['url']}）", "priority": "core"})
    claims_gap = [{k: item[k] for k in ("id", "text", "priority")} for item in missing] + tentative[:5]
    claims_gap.extend({k: item[k] for k in ("id", "text", "priority")} for item in questioned)
    return {
        "gaps_terms": {"slot": "followup_terms", "kind": "followup_terms", "focus": "用語の追加調査",
                       "active": bool(terms), "items": terms},
        "gaps_claims": {"slot": "followup_claims", "kind": "followup_claims", "focus": "問いと主張の追加調査",
                        "active": bool(claims_gap), "items": claims_gap[:8]},
    }


def merge(*, workers, term_sheet, questions, target, previous=None, policy="integrate", article_type="解説"):
    observations = [item for worker in workers for item in worker["terms"]]
    claims_in = [item for worker in workers for item in worker["claims"]]
    if previous is not None:
        observations = previous["terms"] + observations
        claims_in = previous["claims"] + claims_in
    claims, dropped, detail_chars = ranked_claims(deduplicate(claims_in), target)
    terms = term_results(term_sheet, observations, claims)
    by_question = defaultdict(list)
    for item in claims:
        for identity in item["question_ids"]:
            by_question[identity].append(item)
    core = {item["id"] for item in questions if item["priority"] == "core"}
    unresolved = []

    def gap(identity, kind, text, importance, reason, ref=None):
        entry = {"id": identity, "kind": kind, "text": text, "importance": importance,
                 "action": action(kind, importance, article_type, policy), "reason": reason}
        if ref:
            entry["ref"] = ref
        unresolved.append(entry)

    for term in terms:
        if term["status"] != "grounded":
            gap(term["term_id"], "term", term["term"], "core" if term["in_topic"] else "support", term["status"])
    for claim in claims:
        if claim["resolution"] == "unresolved":
            priority = "core" if core.intersection(claim["question_ids"]) else "support"
            gap(claim["id"], "claim", claim["claim"], priority, "low_confidence", claim["url"])
    for question in questions:
        if not by_question[question["id"]]:
            gap(question["id"], "question", question["text"], question["priority"], "no_evidence")
    coverage = {
        "questions": [item | {"claims": [claim["id"] for claim in by_question[item["id"]]]} for item in questions],
        "key_terms_total": len(terms), "key_terms_grounded": sum(term["status"] == "grounded" for term in terms),
    }
    original = previous["stats"] if previous else {}
    return {
        "claims": claims, "terms": terms, "unresolved": unresolved, "coverage": coverage,
        "stats": {"workers": original.get("workers", len(workers)), "followups": len(workers) if previous else 0,
                  "claims_before_dedupe": original.get("claims_before_dedupe", 0) + sum(len(w["claims"]) for w in workers),
                  "claims_after": len(claims), "dropped_for_budget": original.get("dropped_for_budget", 0) + dropped,
                  "detail_chars": detail_chars, "unresolved_core": sum(item["importance"] == "core" for item in unresolved)},
    }


def digest(findings):
    fields = ("id", "claim", "url", "source_title", "resolution", "question_ids")
    return {
        "claims": [{name: item[name] for name in fields} for item in findings["claims"]],
        "terms": [{"term": item["term"], "status": item["status"], "definition": item["definition"][:200]}
                  for item in findings["terms"]],
        "unresolved": findings["unresolved"], "coverage": findings["coverage"],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", required=True, choices=["initial", "final"])
    args = parser.parse_args()

    def read(name):
        return json.loads((Path("in") / name).read_text(encoding="utf-8"))

    plan = read("plan")
    target = read("length_chars")
    if args.stage == "initial":
        workers = [read("terms")]
        questions = []
        for n in range(1, 4):
            slot = read(f"slot_{n}")
            if slot["active"]:
                workers.append(read(f"r{n}"))
                questions.extend(slot["items"])
        findings = merge(workers=workers, term_sheet=read("term_sheet")["items"], questions=questions, target=target,
                         article_type=plan["article_type"])
        result = {"findings": findings, **gaps(findings, [item for worker in workers for item in worker["open_questions"]])}
    elif (Path("in") / "materials").is_file() and read("options")["research_mode"] == "materials":
        findings = read("materials")
        result = {"findings": findings, "digest": findings}
    else:
        previous = read("findings")
        term_sheet = [dict(id=item["term_id"], text=item["term"], in_topic=item["in_topic"]) for item in previous["terms"]]
        workers = [read(f"f{n}") for n in (1, 2) if read(f"followup_{n}_slot")["active"]]
        findings = merge(workers=workers, term_sheet=term_sheet, questions=previous["coverage"]["questions"],
                         target=target, previous=previous, policy=read("options")["unverified_policy"],
                         article_type=plan["article_type"])
        result = {"findings": findings, "digest": digest(findings)}
    for name, value in result.items():
        (Path("out") / name).write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
