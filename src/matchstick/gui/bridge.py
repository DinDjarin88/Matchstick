"""Run coroutines and blocking calls off the UI thread and deliver results back on it."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future
from typing import Any, Awaitable, Callable, Optional

from PySide6.QtCore import QCoreApplication, QEvent, QObject

Done = Callable[[Any], None]
Failed = Callable[[BaseException], None]


class _Delivery(QEvent):
    """Carries a finished job's result from the worker thread to the UI thread."""

    TYPE = QEvent.Type(QEvent.registerEventType())

    def __init__(self, done: Optional[Done], failed: Optional[Failed], result: Any, error: Optional[BaseException]) -> None:
        super().__init__(_Delivery.TYPE)
        self.done, self.failed, self.result, self.error = done, failed, result, error


class AsyncBridge(QObject):
    """One background thread with an asyncio loop; callbacks always run on the Qt thread.

    Results travel back as posted Qt events rather than a signal: see `events.py` for why.
    """

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="matchstick-async", daemon=True)
        self._closed = False
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def submit(self, coro: Awaitable[Any], done: Optional[Done] = None, failed: Optional[Failed] = None) -> Future:
        """Run ``coro`` in the background; call ``done(result)`` or ``failed(exc)`` on the UI thread."""
        if self._closed:  # the window is closing; nothing new starts
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            cancelled: Future = Future()
            cancelled.cancel()
            return cancelled
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)  # type: ignore[arg-type]

        def relay(finished: Future) -> None:
            if finished.cancelled():
                return
            error = finished.exception()
            result = None if error else finished.result()
            if self._closed:
                return
            try:
                QCoreApplication.postEvent(self, _Delivery(done, failed, result, error))  # thread-safe
            except RuntimeError:
                pass  # the window is gone

        future.add_done_callback(relay)
        return future

    def call(self, function: Callable[[], Any], done: Optional[Done] = None, failed: Optional[Failed] = None) -> Future:
        """Run a blocking function in a worker thread (file walks, systemctl, archive work)."""

        async def runner() -> Any:
            return await asyncio.get_running_loop().run_in_executor(None, function)

        if self._closed:
            return self.submit(asyncio.sleep(0), None, None)
        return self.submit(runner(), done, failed)

    def customEvent(self, event: QEvent) -> None:
        if not isinstance(event, _Delivery) or self._closed:
            return
        if event.error is not None:
            if event.failed is not None:
                event.failed(event.error)
        elif event.done is not None:
            event.done(event.result)

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True

        async def drain() -> None:
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(drain(), self._loop).result(timeout=3)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3)
