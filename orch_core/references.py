# SPDX-License-Identifier: Apache-2.0
"""Typed chat references and the mention picker's indexed entities."""

import re
import unicodedata

from . import artifacts, egress, modes, platform
from .schema import Invalid, encode, parse_json

ART_ID = re.compile(r"art_[a-f0-9]{32}")
REF_TYPES = {"workflow", "run", "artifact", "tool"}
ICONS = {"workflow": "zap", "run": "clock", "artifact": "file-text"}


def parse_refs(value):
    if not isinstance(value, list) or len(value) > 6:
        raise Invalid("refs must be a list of at most six references")
    count = {kind: 0 for kind in REF_TYPES}
    seen = set()
    for entry in value:
        if (not isinstance(entry, dict) or not {"type", "id"} <= entry.keys()
                or not isinstance(entry["type"], str) or entry["type"] not in REF_TYPES
                or not isinstance(entry["id"], str) or not entry["id"]):
            raise Invalid("refs entries require a type and ID")
        allowed = {"type", "id"}
        if entry["type"] == "tool":
            allowed |= {"model", "context_brief"}
            if (entry["id"] not in platform.TOOLS or
                    "model" in entry and not isinstance(entry["model"], str) or
                    "context_brief" in entry and type(entry["context_brief"]) is not bool):
                raise Invalid("invalid tool reference")
        if entry.keys() - allowed:
            raise Invalid("invalid reference options")
        key = entry["type"], entry["id"]
        if key in seen and key[0] != "tool":
            raise Invalid("duplicate reference")
        seen.add(key)
        count[key[0]] += 1
    if count["workflow"] > 1 or count["run"] + count["artifact"] > 5:
        raise Invalid("refs allow one workflow and five runs or artifacts")
    return value


def normalized(value):
    return unicodedata.normalize("NFKC", value).casefold()


def run_label(row):
    return f"{row['title']} · {row['state']}"


def artifact_label(row):
    return f"{row['label']} v{row['version']}"


def run_ref(db, identity):
    return db.execute("""SELECT id,state,mode,workflow_version,template_id,
                         json_extract(template_json,'$.title') title
                         FROM runs WHERE id=?""", (identity,)).fetchone()


def resolve(store, db, refs, mode, search, budget, *, launch=False, tool=False):
    if launch and sum(entry["type"] == "workflow" for entry in refs) != 1:
        raise Invalid("launch requires one workflow reference")
    if search != "off" and any(entry["type"] == "workflow" for entry in refs):
        raise artifacts.ArtifactError("search_unavailable_with_workflow_ref")
    results, context = [], []
    for entry in refs:
        kind, identity = entry["type"], entry["id"]
        body, sensitivity = "", "normal"
        if kind == "tool":
            continue
        if kind == "workflow":
            row = db.execute("""SELECT w.archived,v.spec_json FROM workflow_active a JOIN workflows w ON w.id=a.workflow_id
                                JOIN workflow_versions v ON v.workflow_id=a.workflow_id AND v.version=a.version
                                WHERE a.workflow_id=? AND w.class='user'""", (identity,)).fetchone()
            if row is None or launch and row["archived"]:
                raise artifacts.ArtifactError("ref_not_found")
            label = parse_json(row["spec_json"])["title"]
        elif kind == "run":
            row = run_ref(db, identity)
            if row is None:
                raise artifacts.ArtifactError("ref_not_found")
            sensitivity = modes.run_mode(row)
            check_sensitivity(sensitivity, mode, search, tool=tool)
            restricted = db.execute("""SELECT DISTINCT sensitivity FROM artifact_records WHERE source_run_id=?
                                       AND sensitivity!='normal' AND type NOT IN ('egress_payload','reasoning')""", (identity,)).fetchall()
            for item in restricted:
                check_sensitivity(item["sensitivity"], mode, search, tool=tool)
                if item["sensitivity"] == "private" and sensitivity != "secret":
                    sensitivity = "private"
            outputs = [dict(item) for item in db.execute(
                """SELECT id,type,label,version FROM artifact_records WHERE source_run_id=? AND type NOT IN ('egress_payload','reasoning') ORDER BY created_at,id""",
                (identity,))]
            label = run_label(row)
            body = encode({"title": row["title"], "state": row["state"], "version": row["workflow_version"],
                           "outputs": outputs})
        else:
            row = artifacts.record(db, identity)
            if row is None:
                raise artifacts.ArtifactError("ref_not_found")
            if row["type"] in egress.HIDDEN_TYPES:
                raise artifacts.ArtifactError("ref_type_not_allowed")
            sensitivity = row["sensitivity"]
            check_sensitivity(sensitivity, mode, search, tool=tool)
            label = artifact_label(row)
            if row["media_type"] in {"text/plain", "text/markdown", "application/json"} and not launch:
                body = store.read_artifact(db, row["content_sha"]).decode("utf-8")
        portion = body[:budget]
        budget -= len(portion)
        if portion:
            context.append({"type": kind, "id": identity, "label": label, "content": portion})
        results.append(entry | {"label": label, "chars_included": len(portion), "truncated": len(portion) < len(body),
                                "sensitivity": sensitivity})
    return results, context


def check_sensitivity(sensitivity, mode, search, *, tool=False):
    if sensitivity in ("private", "secret") and tool:
        raise artifacts.ArtifactError("ref_private_to_cloud")
    if sensitivity == "secret" and mode == "normal":
        raise artifacts.ArtifactError("ref_sensitivity")
    if sensitivity in ("private", "secret") and search != "off":
        raise artifacts.ArtifactError("search_unavailable_with_private_refs")


def workflow_rank(row, query):
    discovery = row["discovery"]
    title = normalized(row["title"])
    aliases = [normalized(item) for item in discovery.get("aliases", [])]
    if not query or any(item.startswith(query) for item in [title, *aliases]):
        return 0
    if any(query in normalized(tag) for tag in discovery.get("tags", [])):
        return 1
    if query in normalized(row["description"]):
        return 2
    if any(query in item for item in [title, *aliases]) or query in row["id"]:
        return 3
    return None


def mentions(store, registry, query, types, mode, limit, *, chat_id=None):
    query = normalized(query.strip())
    prefix, separator, rest = query.partition(":")
    prefix = "tool" if prefix == "ツール" else prefix
    if separator and prefix in REF_TYPES:
        types = types & {prefix}
        query = rest.strip()
    result = []
    with store.connection() as db:
        if chat_id is not None:
            chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if chat is None:
                from .registry import RegistryError
                raise RegistryError(404, "chat_not_found")
            mode = modes.exec_mode(registry.config, chat)
        elif modes.floor(registry.config) == "secret":
            mode = "secret"
        if "tool" in types:
            for entry in platform.tool_view(registry.config, registry, db):
                if query and not any(query in normalized(entry[key]) for key in ("id", "label", "alias")):
                    continue
                if mode == "secret":
                    entry.update(available=False, disabled_reason="delegation_unavailable_in_secret",
                                 sublabel="シークレットでは使えません（外部へ送るため）")
                result.append(entry)
    if "workflow" in types:
        candidates = []
        for row in registry.list():
            if row["active_version"] is None:
                continue
            rank = workflow_rank(row, query)
            if rank is None:
                continue
            item = {"type": "workflow", "id": row["id"], "label": row["title"],
                    "sublabel": row["description"], "version": row["active_version"],
                    "icon": row["presentation"].get("icon", ICONS["workflow"])}
            if mode == "secret" and row["secret"] == "infeasible":
                item["disabled_reason"] = "secret_mode_infeasible"
            candidates.append((rank, -(row["last_used_at"] or 0), row["id"], item))
        result.extend(item for _, _, _, item in sorted(candidates))
    with store.connection() as db:
        if "run" in types:
            for row in db.execute("""SELECT id,state,workflow_version,json_extract(template_json,'$.title') title
                                     FROM runs WHERE mode='normal' OR ?='secret' ORDER BY created_at DESC,id""", (mode,)):
                if query in normalized(run_label(row)) or query in row["id"]:
                    result.append({"type": "run", "id": row["id"], "label": run_label(row), "sublabel": row["id"],
                                   "version": row["workflow_version"], "icon": ICONS["run"]})
        if "artifact" in types:
            for row in db.execute("""SELECT * FROM artifact_records WHERE (sensitivity!='secret' OR ?='secret')
                                     AND type NOT IN ('egress_payload','reasoning')
                                     ORDER BY created_at DESC,id""", (mode,)):
                label = artifact_label(row)
                if query in normalized(label) or query in row["id"] or query in normalized(row["type"]):
                    result.append({"type": "artifact", "id": row["id"], "label": label, "sublabel": row["type"],
                                   "version": row["version"], "icon": ICONS["artifact"], "sensitivity": row["sensitivity"]})
    return result[:limit]
