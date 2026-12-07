# SPDX-License-Identifier: Apache-2.0
"""Read subscription measurements emitted by the providers' own CLIs."""

from datetime import datetime
import json
from pathlib import Path
from threading import Lock, Thread
from time import monotonic, time

from .schema import encode, finite_number

WINDOWS = {300: "5h", 10080: "7d"}
CLAUDE_WINDOWS = {"five_hour": "5h", "seven_day": "7d"}
REFRESH_SECONDS = 180
SCHEMA = """CREATE TABLE IF NOT EXISTS claude_subscription (
    window TEXT PRIMARY KEY, observed_at REAL NOT NULL, reading_json TEXT NOT NULL
)"""


def reading(percent, resets_at):
    if not finite_number(percent) or not 0 <= percent <= 10000:
        return None
    if type(resets_at) is not int or not 0 < resets_at < 253402300800:
        resets_at = None
    return {"used_percent": round(percent, 2), "resets_at": resets_at}


def codex_snapshot(line):
    try:
        event = json.loads(line)
        limits = event["payload"]["rate_limits"]
        if limits is None or limits.get("limit_id") not in (None, "codex"):
            return None
        timestamp = datetime.fromisoformat(event["timestamp"])
        if timestamp.tzinfo is None:
            return None
        windows = {}
        for key in ("primary", "secondary"):
            value = limits.get(key)
            if isinstance(value, dict):
                window = WINDOWS.get(value.get("window_minutes"))
                entry = reading(value.get("used_percent"), value.get("resets_at"))
                if window and entry:
                    windows[window] = entry
        return (timestamp.timestamp(), windows) if windows else None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def last_codex_snapshot(path):
    # Session logs are append-only. Search from the tail and avoid parsing prompts.
    with path.open("rb") as file:
        end = file.seek(0, 2)
        remainder = b""
        while end:
            start = max(0, end - 65536)
            file.seek(start)
            lines = (file.read(end - start) + remainder).split(b"\n")
            remainder = lines[0] if start else b""
            for line in reversed(lines[bool(start):]):
                if b'"rate_limits"' in line:
                    snapshot = codex_snapshot(line)
                    if snapshot:
                        return snapshot
            end = start
    return None


def read_codex(root):
    sessions = []
    for path in root.rglob("*.jsonl"):
        try:
            sessions.append((path.stat().st_mtime, path))
        except OSError:
            continue
    best = None
    for modified, path in sorted(sessions, reverse=True):
        # A session's mtime bounds timestamps of the events the CLI wrote to it.
        if best and modified < best[0]:
            break
        try:
            snapshot = last_codex_snapshot(path)
        except OSError:
            continue
        if snapshot and (best is None or snapshot[0] > best[0]):
            best = snapshot
    return best


class CodexSubscription:
    def __init__(self, root=None):
        self.root = root if root is not None else Path.home() / ".codex" / "sessions"
        self.lock = Lock()
        self.next_refresh = 0
        self.refreshing = False
        self.snapshot = None

    def view(self):
        with self.lock:
            now = monotonic()
            if not self.refreshing and now >= self.next_refresh:
                self.refreshing = True
                self.next_refresh = now + REFRESH_SECONDS
                Thread(target=self.refresh, name="codex-subscription", daemon=True).start()
            observed_at, windows = self.snapshot or (None, {})
            return {"observed_at": observed_at, "windows": windows,
                    "loading": self.refreshing and observed_at is None}

    def refresh(self):
        snapshot = None
        try:
            snapshot = read_codex(self.root)
        except OSError:
            pass
        finally:
            with self.lock:
                if snapshot and (self.snapshot is None or snapshot[0] >= self.snapshot[0]):
                    self.snapshot = snapshot
                self.refreshing = False


def claude_windows(info):
    if not isinstance(info, dict):
        return {}
    unified = info.get("unifiedWindows")
    windows = unified.copy() if isinstance(unified, dict) else {}
    kind = info.get("rateLimitType")
    if isinstance(kind, str) and kind in CLAUDE_WINDOWS:
        windows.setdefault(kind, info)
    result = {}
    for name, label in CLAUDE_WINDOWS.items():
        data = windows.get(name)
        if isinstance(data, dict):
            fraction = data.get("utilization")
            entry = reading(fraction * 100, data.get("resetsAt")) if finite_number(fraction) and 0 <= fraction <= 100 else None
            if entry:
                result[label] = entry
    return result


def record_claude(db, windows, *, observed_at=None):
    if not isinstance(windows, dict):
        return
    if observed_at is None:
        observed_at = time()
    for window, value in windows.items():
        if window not in WINDOWS.values() or not isinstance(value, dict):
            continue
        entry = reading(value.get("used_percent"), value.get("resets_at"))
        if entry:
            db.execute("""INSERT INTO claude_subscription VALUES (?,?,?)
                          ON CONFLICT(window) DO UPDATE SET observed_at=excluded.observed_at,
                          reading_json=excluded.reading_json
                          WHERE excluded.observed_at >= claude_subscription.observed_at""",
                       (window, observed_at, encode(entry)))


def claude_view(db):
    return {"windows": {row["window"]: json.loads(row["reading_json"]) | {"observed_at": row["observed_at"]}
                        for row in db.execute("SELECT * FROM claude_subscription")}}
