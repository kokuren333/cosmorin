# SPDX-License-Identifier: Apache-2.0
"""Fail closed if shadow inference reaches an execution boundary."""

from contextlib import contextmanager
from threading import local

_shadow = local()


@contextmanager
def shadow_guard():
    previous = getattr(_shadow, "active", False)
    _shadow.active = True
    try:
        yield
    finally:
        _shadow.active = previous


def require_execution():
    if getattr(_shadow, "active", False):
        raise RuntimeError("shadow_cannot_execute")
