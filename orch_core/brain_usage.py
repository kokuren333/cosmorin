# SPDX-License-Identifier: Apache-2.0
"""Last reported limits and local token counts for chat brain profiles."""

from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
from time import monotonic, time

from .adapter import minimal_env
from .schema import encode, finite_number
from .subscriptions import REFRESH_SECONDS, claude_view, record_claude


SCHEMA = """CREATE TABLE IF NOT EXISTS brain_api_limits (
    provider_id TEXT NOT NULL, profile_key TEXT NOT NULL, unit TEXT NOT NULL,
    observed_at REAL NOT NULL, reading_json TEXT NOT NULL,
    PRIMARY KEY (provider_id, profile_key, unit)
)"""
API_UNITS = ("requests", "tokens")
AGY_STATUS_FILE = "agy-usage-status.json"
AGY_BUCKETS = ("gemini-weekly", "gemini-5h", "3p-weekly", "3p-5h")
LOCAL_COUNTERS = ("in_tok", "out_tok", "cached_tok", "total_tok", "context_limit")
DURATION = re.compile(r"(?:(\d{1,8})d)?(?:(\d{1,8})h)?(?:(\d{1,8})m(?!s))?"
                      r"(?:(\d{1,8}(?:\.\d{1,6})?)s)?(?:(\d{1,8})ms)?")


def reset_timestamp(value, observed_at):
    if value is None:
        return None
    match = DURATION.fullmatch(value)
    if match and value:
        units = (86400, 3600, 60, 1, 0.001)
        timestamp = observed_at + sum(float(amount) * unit for amount, unit in zip(match.groups(), units) if amount)
    else:
        try:
            date = datetime.fromisoformat(value)
            if date.tzinfo is None:
                return None
            timestamp = date.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return timestamp if 0 < timestamp < 253402300800 else None


def api_readings(response, observed_at):
    """Capture explicit OpenAI-compatible rate-limit headers from an ordinary response."""
    readings = {}
    for unit in API_UNITS:
        entry = {}
        for name in ("remaining", "limit"):
            value = response.getheader(f"x-ratelimit-{name}-{unit}", "").strip()
            if re.fullmatch(r"[0-9]{1,18}", value):
                entry[name] = int(value)
        reset = reset_timestamp(response.getheader(f"x-ratelimit-reset-{unit}"), observed_at)
        if reset is not None:
            entry["resets_at"] = reset
        if entry:
            readings[unit] = entry
    return readings


def profile_key(profile):
    # Display name and streaming preferences do not change the quota source.
    source = (profile.base_url, profile.model, profile.credential_env, profile.credential_file)
    return sha256(encode(source).encode()).hexdigest()


def record(db, profile, readings, observed_at):
    if profile.type == "cli" and profile.cli == "claude":
        record_claude(db, readings, observed_at=observed_at)
    elif profile.type == "api":
        key = profile_key(profile)
        db.executemany("""INSERT INTO brain_api_limits VALUES (?,?,?,?,?)
                          ON CONFLICT(provider_id,profile_key,unit) DO UPDATE SET
                          observed_at=excluded.observed_at, reading_json=excluded.reading_json
                          WHERE excluded.observed_at >= brain_api_limits.observed_at""",
                       ((profile.id, key, unit, observed_at, encode(entry)) for unit, entry in readings.items()))


def local_reading(db, profile):
    columns = ", ".join(f"s.{name}" for name in LOCAL_COUNTERS)
    row = db.execute(f"""SELECT {columns}, s.finished_at AS observed_at
                        FROM chat_local_spans s JOIN chat_turns t ON t.id=s.turn_id
                        JOIN chats c ON c.id=t.chat_id
                        WHERE s.provider_id=? AND s.model=? AND s.kind='answer' AND s.outcome='ok'
                          AND t.state='succeeded' AND t.chat_mode <> 'secret'
                          AND c.chat_mode <> 'secret' AND NOT c.secret_latched AND NOT c.private_taint
                          AND (s.in_tok IS NOT NULL OR s.out_tok IS NOT NULL OR s.cached_tok IS NOT NULL
                               OR s.total_tok IS NOT NULL)
                        ORDER BY s.finished_at DESC, s.rowid DESC LIMIT 1""", (profile.id, profile.model or "")).fetchone()
    return {"counters": {name: row[name] for name in LOCAL_COUNTERS if row[name] is not None},
            "observed_at": row["observed_at"]} if row else {"counters": {}}


def agy_window(fraction, resets_at):
    if not finite_number(fraction) or not 0 <= fraction <= 1:
        return None
    return {"remaining_fraction": fraction,
            "resets_at": resets_at if finite_number(resets_at) and 0 < resets_at < 253402300800 else None}


def agy_windows(payload, observed_at):
    if payload["status"] != "SUCCESS" or payload["command"]["name"] != "usage":
        return {}
    windows = {}
    for group in payload["command"]["data"]["groups"]:
        for bucket in group["buckets"]:
            bucket_id = bucket.get("id")
            if bucket_id not in AGY_BUCKETS:
                continue
            reset = bucket.get("reset_time")
            # This CLI field is a timestamp. The epoch is returned for an unset reset.
            resets_at = reset_timestamp(reset, observed_at) if isinstance(reset, str) and "T" in reset else None
            entry = agy_window(bucket.get("remaining_fraction"), resets_at)
            if entry is not None:
                windows[bucket_id] = entry
    return {key: windows[key] for key in AGY_BUCKETS if key in windows}


def agy_view(data):
    result = {"windows": {}}
    try:
        status = json.loads((data / AGY_STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    if isinstance(status, dict) and status.get("status") in ("authenticated", "unauthenticated"):
        observed_at = status.get("observed_at")
        if finite_number(observed_at) and 0 < observed_at < 253402300800:
            result.update(status=status["status"], observed_at=observed_at)
            windows = status.get("windows")
            if status["status"] == "authenticated" and isinstance(windows, dict):
                for key in AGY_BUCKETS:
                    item = windows.get(key)
                    if isinstance(item, dict):
                        entry = agy_window(item.get("remaining_fraction"), item.get("resets_at"))
                        if entry is not None:
                            result["windows"][key] = entry
    return result


class AgyUsage:
    def __init__(self, config):
        self.config = config
        self.lock = Lock()
        self.next_refresh = 0
        self.last_refresh_succeeded = False

    def refresh(self):
        with self.lock:
            if monotonic() < self.next_refresh:
                return agy_view(self.config.data) if self.last_refresh_succeeded else None
            self.next_refresh = monotonic() + REFRESH_SECONDS
            self.last_refresh_succeeded = False
            try:
                env = minimal_env(path=self.config.adapter_path, home=Path.home(), lang=self.config.adapter_lang)
                with TemporaryDirectory(prefix="agy-usage-", dir=self.config.data) as scratch:
                    result = subprocess.run(["agy", "usage", "--json"], env=env, cwd=scratch,
                                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, check=True, timeout=12)
                observed_at = time()
                windows = agy_windows(json.loads(result.stdout), observed_at)
                if not windows:
                    return None
                reading = {"status": "authenticated", "observed_at": observed_at, "windows": windows}
                with NamedTemporaryFile(dir=self.config.data, delete=False) as file:
                    tmp = Path(file.name)
                    try:
                        file.write(encode(reading).encode("utf-8"))
                        file.close()
                        tmp.replace(self.config.data / AGY_STATUS_FILE)
                    finally:
                        tmp.unlink(missing_ok=True)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                return None
            self.last_refresh_succeeded = True
            return reading


def view(db, profiles, codex, agy, readers=("codex", "agy", "claude")):
    from .brain_profiles import LOCAL

    claude = claude_view(db) if "claude" in readers else {"windows": {}}
    cli_readings = {"codex": codex, "claude": claude, "agy": agy}
    results = {}
    for profile in profiles:
        if profile.id == LOCAL:
            entry = {"type": "local"} | local_reading(db, profile)
        elif profile.type == "api":
            rows = db.execute("""SELECT unit, observed_at, reading_json FROM brain_api_limits
                                 WHERE provider_id=? AND profile_key=?""", (profile.id, profile_key(profile)))
            entry = {"type": "api", "windows": {
                row["unit"]: json.loads(row["reading_json"]) | {"observed_at": row["observed_at"]} for row in rows
            }}
        else:
            entry = {"type": "cli"} | cli_readings.get(profile.cli, {"windows": {}})
        results[profile.id] = entry
    return results
