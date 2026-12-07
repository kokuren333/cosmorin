# SPDX-License-Identifier: Apache-2.0
"""Validation for the JSON Schema keywords used in workflow artifacts."""

import json
import math


class Invalid(ValueError):
    """Invalid workflow, schema, or artifact."""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def parse_json(text):
    def invalid_constant(value):
        raise Invalid(f"invalid JSON number {value}")

    def finite_float(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            invalid_constant(value)
        return parsed

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise Invalid(f"duplicate JSON key {key!r}")
            result[key] = value
        return result

    return json.loads(text, parse_constant=invalid_constant, parse_float=finite_float,
                      object_pairs_hook=unique_object)


def mapping(value, at):
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise Invalid(f"{at}: expected a mapping with string keys")
    return value


def equal_json(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            equal_json(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(equal_json, left, right))
    return left == right


def finite_number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: finite_number(value) and value % 1 == 0,
    "number": finite_number,
    "boolean": lambda value: type(value) is bool,
    "null": lambda value: value is None,
}
KEYWORDS = {"type", "properties", "required", "items", "enum", "minItems", "maxItems", "maxLength",
            "additionalProperties", "default"}


def check_schema(schema, at="$schema"):
    mapping(schema, at)
    unknown = schema.keys() - KEYWORDS
    if unknown:
        raise Invalid(f"{at}: unsupported keyword {sorted(unknown)[0]}")
    if "type" in schema:
        types = schema["type"]
        types = types if isinstance(types, list) else [types]
        if not types or any(not isinstance(item, str) or item not in TYPES for item in types):
            raise Invalid(f"{at}.type: invalid JSON type")
        if len(set(types)) != len(types):
            raise Invalid(f"{at}.type: duplicate JSON type")
    if "properties" in schema:
        for key, child in mapping(schema["properties"], f"{at}.properties").items():
            check_schema(child, f"{at}.properties.{key}")
    if "items" in schema:
        check_schema(schema["items"], f"{at}.items")
    if "required" in schema:
        fields = schema["required"]
        if (not isinstance(fields, list) or any(not isinstance(field, str) for field in fields)
                or len(set(fields)) != len(fields)):
            raise Invalid(f"{at}.required: expected unique strings")
    if "enum" in schema:
        choices = schema["enum"]
        if not isinstance(choices, list) or not choices:
            raise Invalid(f"{at}.enum: expected a nonempty array")
    if "additionalProperties" in schema and type(schema["additionalProperties"]) is not bool:
        raise Invalid(f"{at}.additionalProperties: expected a boolean")
    for key in ("minItems", "maxItems", "maxLength"):
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            raise Invalid(f"{at}.{key}: expected a nonnegative integer")
    if "maxItems" in schema and schema.get("minItems", 0) > schema["maxItems"]:
        raise Invalid(f"{at}: minItems exceeds maxItems")
    if "default" in schema:
        validate(schema["default"], schema, f"{at}.default")


def validate(value, schema, at="$"):
    if "type" in schema:
        types = schema["type"]
        types = types if isinstance(types, list) else [types]
        if not any(TYPES[kind](value) for kind in types):
            raise Invalid(f"{at}: expected {' or '.join(types)}")
    if "enum" in schema and not any(equal_json(value, item) for item in schema["enum"]):
        raise Invalid(f"{at}: value outside enum")
    if isinstance(value, dict):
        if schema.get("additionalProperties") is False and value.keys() - schema.get("properties", {}).keys():
            raise Invalid(f"{at}: unexpected property")
        for key in schema.get("required", ()):
            if key not in value:
                raise Invalid(f"{at}: missing property {key}")
        for key, child in schema.get("properties", {}).items():
            if key in value:
                validate(value[key], child, f"{at}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise Invalid(f"{at}: expected at least {schema['minItems']} items")
        if len(value) > schema.get("maxItems", len(value)):
            raise Invalid(f"{at}: expected at most {schema['maxItems']} items")
        if "items" in schema:
            for index, item in enumerate(value):
                validate(item, schema["items"], f"{at}[{index}]")
    if isinstance(value, str) and len(value) > schema.get("maxLength", len(value)):
        raise Invalid(f"{at}: expected at most {schema['maxLength']} characters")
