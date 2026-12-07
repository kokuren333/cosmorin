# SPDX-License-Identifier: Apache-2.0
"""Persist and validate workflow input defaults against the selected version."""

import re
from time import time

from .schema import Invalid, encode, parse_json
from .template import input_value


LENGTH_REQUEST = re.compile(r"([1-9])\s*万\s*(?:字|文字)|([0-9]{1,2},[0-9]{3}|(?<![0-9,])[0-9]{3,5})\s*(?:字|文字)")


def key(workflow_id):
    return f"workflow_defaults:{workflow_id}"


def get(db, workflow_id):
    row = db.execute("SELECT value_json,updated_at FROM settings WHERE key=?", (key(workflow_id),)).fetchone()
    if row is None:
        return {"values": {}}
    return {"values": parse_json(row["value_json"])["values"], "updated_at": row["updated_at"]}


def put(db, workflow, values):
    values = {name: input_value(workflow.inputs[name], value, name) for name, value in values.items()}
    updated_at = time()
    saved = {"values": values, "template_version": workflow.spec["version"]}
    db.execute("""INSERT INTO settings VALUES (?,?,?)
                  ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at""",
               (key(workflow.id), encode(saved), updated_at))
    return {"values": values, "updated_at": updated_at}


def delete(db, workflow_id):
    db.execute("DELETE FROM settings WHERE key=?", (key(workflow_id),))


def remembered(db, workflow_id, definitions, supplied):
    if not any(spec.get("remember") for spec in definitions.values()):
        return {}, []
    result = {}
    notes = []
    for name, value in get(db, workflow_id)["values"].items():
        if name in supplied:
            continue
        definition = definitions.get(name, {})
        if definition.get("remember"):
            try:
                result[name] = input_value(definition, value, name)
                continue
            except Invalid:
                pass
        notes.append(f"remembered_default_ignored:{name}")
    if result:
        notes.append(f"remembered:{','.join(result)}")
    return result, notes


def bind_inputs(db, workflow, supplied, *, config=None):
    result, notes = remembered(db, workflow.id, workflow.inputs, supplied)
    length = workflow.inputs.get("length_chars", {})
    if workflow.id == "research-article-ja" and length.get("ask"):
        topic = supplied.get("topic")
        match = LENGTH_REQUEST.search(topic) if isinstance(topic, str) else None
        if match:
            requested = int(match[1]) * 10000 if match[1] else int(match[2].replace(",", ""))
            if "length_chars" not in supplied:
                result["length_chars"] = min(length["max"], max(length["min"], requested))
            selected = supplied.get("length_chars", result.get("length_chars"))
            if type(selected) is int and 5 * abs(selected - requested) >= requested:
                notes.append(f"length_mismatch:{requested}")
    if workflow.configuration:
        from .workflow_configurations import input_defaults

        defaults = input_defaults(workflow, config)
        if (defaults | result | supplied).get("configuration") == "basic":
            result.pop("writer", None)
    return result | supplied, notes


def view(db, workflow, inputs):
    values, _ = remembered(db, workflow.id, workflow.inputs, {})
    return {
        name: spec | ({"template_default": spec.get("default")} if spec.get("remember") else {})
        | ({"default": values[name], **({"remembered": True} if workflow.configuration else {})} if name in values else {})
        for name, spec in inputs.items()
    }
