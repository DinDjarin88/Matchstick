"""Notifications between our own objects.

Same-thread events (a device list changed, a backup made progress) are plain Python callbacks:
nothing about them needs Qt's signal machinery. Results coming back from the worker thread are
posted to the UI thread as Qt events (see `bridge.py`). Signals that Qt itself emits, such as a
button's ``clicked`` or a process's ``finished``, are used as normal.
"""

from __future__ import annotations

import sys
from typing import Any, Callable


class Callbacks:
    """Call every subscriber, in order, on the caller's thread. Same shape as a Qt signal."""

    def __init__(self) -> None:
        self._subscribers: list[Callable[..., Any]] = []

    def connect(self, subscriber: Callable[..., Any]) -> None:
        self._subscribers.append(subscriber)

    def emit(self, *args: Any) -> None:
        for subscriber in list(self._subscribers):
            subscriber(*args)


def binding_loses_references(calls: int = 400) -> bool:
    """True when this PySide6 build drops a reference to ``None`` on every call returning it.

    PySide6 6.12.0 does this on Python 3.10 and 3.11 (6.8 to 6.11 do not, and Python 3.12+ is
    immune because ``None`` is immortal there). Nothing looks wrong at first; then, once the
    count runs out, the interpreter aborts with "Fatal Python error: none_dealloc", which for
    this app could be in the middle of a backup. So the window checks before it opens.
    """
    if sys.version_info >= (3, 12):
        return False
    from PySide6.QtCore import QObject

    probe = QObject()
    before = sys.getrefcount(None)
    for _ in range(calls):
        probe.setObjectName("probe")
    return sys.getrefcount(None) - before <= -(calls // 2)
