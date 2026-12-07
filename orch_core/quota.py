# SPDX-License-Identifier: Apache-2.0
"""Quota accounting shared by the workflow scheduler and chat."""

from time import time

from . import egress
from .schema import Invalid
from .subscriptions import claude_view


def daily_usage(db, now):
    return db.execute("""SELECT COALESCE(SUM(calls),0) FROM usage WHERE origin='chat' AND ts>?""",
                      (now - 86400,)).fetchone()[0]


def active_calls(db, pool):
    return db.execute("SELECT COUNT(*) FROM usage WHERE pool=? AND outcome IS NULL", (pool,)).fetchone()[0]


def quota_view(db, config, codex):
    now = time()
    used = egress.daily_calls(db, now)
    return {
        "pools": {name: {"concurrency": pool.concurrency, "active": active_calls(db, name)}
                  for name, pool in config.pools.items()},
        "subscriptions": {"codex": codex, "claude": claude_view(db)},
        "chat": {"daily_calls": config.chat_daily_calls, "used": used,
                 "remaining": max(0, config.chat_daily_calls - used)},
    }


def workflow_wait(db, config, pool):
    definition = config.pools.get(pool)
    if definition is None:
        raise Invalid(f"missing quota pool {pool}")
    if active_calls(db, pool) >= definition.concurrency:
        return "concurrency"
    if pool == "codex" and db.execute("SELECT 1 FROM chat_tool_calls WHERE state='queued' LIMIT 1").fetchone():
        return "chat_priority"
    return None
