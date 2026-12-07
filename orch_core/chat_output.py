# SPDX-License-Identifier: Apache-2.0
"""Keep textual tool calls out of chat deltas and identify safe search candidates."""

from json import JSONDecoder
import re
from typing import NamedTuple

from .schema import parse_json


XML_START = r"<tool_call(?=[\s>]|$)"
FENCE_HEADER = r"```(?:json|xml)[ \t]*\r?"
FENCE = FENCE_HEADER + r"\n"
PENDING_START = re.compile(rf'\{{\s*|{FENCE_HEADER}(?:\n\s*)?', re.IGNORECASE)
STREAM_START = re.compile(
    rf'{XML_START}|\{{(?=\s*(?:"|\Z))|{FENCE}\s*(?=[<{{]|\Z)|{FENCE_HEADER}\Z', re.IGNORECASE,
)
CALL_START = re.compile(rf"(?P<fence>{FENCE}\s*)?(?P<call>{XML_START}|\{{)", re.IGNORECASE)
XML_CLOSE = re.compile(r"</tool_call\s*>", re.IGNORECASE)
XML_FUNCTION = re.compile(r"<tool_call\s*>\s*<function=([\w-]+)\s*>(.*?)</function\s*>\s*",
                          re.IGNORECASE | re.DOTALL)
XML_PARAMETER = re.compile(r"<parameter=([\w-]+)\s*>(.*?)</parameter\s*>", re.IGNORECASE | re.DOTALL)
FENCE_CLOSE = re.compile(r"[ \t]*\r?\n[ \t]*```(?=\s|$)")
PARTIAL_STARTS = {
    marker[:size] for marker in ("<tool_call", "```json", "```xml") for size in range(1, len(marker))
}
JSON_DECODER = JSONDecoder()


class ToolCall(NamedTuple):
    name: str | None
    query: str | None


class AnswerStream:
    """Stream the safe prefix and retain any possible tool tail until completion."""

    def __init__(self):
        self.pending = ""
        self.suffix = []

    def feed(self, text):
        if self.suffix:
            self.suffix.append(text)
            return ""
        text = self.pending + text
        self.pending = ""
        match = STREAM_START.search(text)
        if match:
            candidate = text[match.start():]
            if PENDING_START.fullmatch(candidate):
                self.pending = candidate
            else:
                self.suffix.append(candidate)
            return text[:match.start()]
        for start in range(max(0, len(text) - len("<tool_call") + 1), len(text)):
            candidate = text[start:]
            if candidate.lower() in PARTIAL_STARTS:
                self.pending = candidate
                return text[:start]
        return text

    def finish(self):
        text = "".join(self.suffix) + self.pending
        visible, calls = [], []
        cursor = scan = 0
        while match := CALL_START.search(text, scan):
            start = match.start("call")
            if text[start] == "<":
                call, scan = xml_call(text, start)
            else:
                call, scan = json_call(text, start)
                if call is None:
                    continue
            if match["fence"] and (closing := FENCE_CLOSE.match(text, scan)):
                scan = closing.end()
            visible.append(text[cursor:match.start()])
            cursor = scan
            calls.append(call)
        visible.append(text[cursor:])
        return "".join(visible), calls, not any(part.strip() for part in visible[1:])


def xml_call(text, start):
    closing = XML_CLOSE.search(text, start)
    if closing:
        function = XML_FUNCTION.fullmatch(text, start, closing.start())
        if function:
            name, body = function.groups()
            parameters = XML_PARAMETER.findall(body)
            if not XML_PARAMETER.sub("", body).strip() and len(dict(parameters)) == len(parameters):
                return ToolCall(name, dict(parameters).get("query")), closing.end()
            return ToolCall(name, None), closing.end()
    return ToolCall(None, None), closing.end() if closing else len(text)


def json_call(text, start):
    try:
        value, end = JSON_DECODER.raw_decode(text, start)
    except (ValueError, RecursionError):
        # A generation may stop partway through a tool request. Never dispatch it.
        if re.match(r'\{\s*"(?:name|arguments)"\s*:', text[start:]) and '"arguments"' in text[start:]:
            return ToolCall(None, None), len(text)
        return None, start + 1
    if not isinstance(value, dict) or not {"name", "arguments"} <= value.keys():
        return None, end
    try:
        value = parse_json(text[start:end])
        arguments = value["arguments"]
        if isinstance(arguments, str):
            arguments = parse_json(arguments)
    except (ValueError, RecursionError):
        return ToolCall(None, None), end
    name = value["name"] if isinstance(value["name"], str) else None
    query = arguments.get("query") if isinstance(arguments, dict) else None
    return ToolCall(name, query if isinstance(query, str) else None), end
