"""Two small pure helpers ported from upstream Phosphor: the backup queue and the Wi-Fi grace cache."""

from __future__ import annotations

from typing import Generic, Iterable, Optional, TypeVar

STARTED = "started"
QUEUED = "queued"
DUPLICATE = "duplicate"

REMOVED_QUEUED = "removed_queued"
CANCEL_RUNNING = "cancel_running"
NOT_FOUND = "not_found"


class BackupJobQueue:
    """Bounded concurrency with at most one job per device.

    Two devices can back up side by side, but one device never has two writers, and anything
    past the limit waits its turn in order.
    """

    def __init__(self, max_concurrent: int = 2) -> None:
        self.max_concurrent = max(1, max_concurrent)
        self.running: set[str] = set()
        self.queued: list[str] = []

    def enqueue(self, udid: str) -> str:
        if udid in self.running or udid in self.queued:
            return DUPLICATE
        if len(self.running) < self.max_concurrent:
            self.running.add(udid)
            return STARTED
        self.queued.append(udid)
        return QUEUED

    def finish(self, udid: str) -> Optional[str]:
        """Mark a running job done and promote the next queued device, returning it if any."""
        if udid not in self.running:
            return None
        self.running.discard(udid)
        if not self.queued:
            return None
        following = self.queued.pop(0)
        self.running.add(following)
        return following

    def cancel(self, udid: str) -> str:
        if udid in self.queued:
            self.queued.remove(udid)
            return REMOVED_QUEUED
        if udid in self.running:
            return CANCEL_RUNNING
        return NOT_FOUND


T = TypeVar("T")


class GraceCache(Generic[T]):
    """Keep briefly-missing values visible for a few scans.

    A device on Wi-Fi can miss one discovery scan while iOS changes power or network state.
    Callers pass what the current scan saw; values seen recently are returned too until they
    have been missing for more than ``max_missed_scans`` scans.
    """

    def __init__(self, max_missed_scans: int = 1) -> None:
        if max_missed_scans < 0:
            raise ValueError("max_missed_scans must not be negative")
        self.max_missed_scans = max_missed_scans
        self._entries: dict[str, tuple[T, int]] = {}

    def merge(self, current: Iterable[tuple[str, T]]) -> list[T]:
        seen: set[str] = set()
        for key, value in current:
            seen.add(key)
            self._entries[key] = (value, 0)  # dicts keep first-seen order when a value is replaced
        for key in [k for k in self._entries if k not in seen]:
            value, missed = self._entries[key]
            if missed + 1 > self.max_missed_scans:
                del self._entries[key]
            else:
                self._entries[key] = (value, missed + 1)
        return [value for value, _missed in self._entries.values()]

    def remove(self, keys: Iterable[str]) -> None:
        for key in keys:
            self._entries.pop(key, None)

    def reset(self) -> None:
        self._entries.clear()
