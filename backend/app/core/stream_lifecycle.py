"""Explicit request-owned stream cleanup; no finalizer, background thread, or queue."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

logger = logging.getLogger(__name__)
_current: ContextVar[StreamLifecycle | None] = ContextVar("stream_lifecycle", default=None)


class StreamLifecycle:
    def __init__(self):
        self._lock = Lock()
        self._callbacks = []
        self._closed = False
        self._reason = "GeneratorExit"

    def register(self, callback):
        with self._lock:
            if not self._closed:
                self._callbacks.append(callback)
                return
            reason = self._reason
        callback(reason)

    def finish(self, reason="GeneratorExit"):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._reason = reason
            callbacks, self._callbacks = self._callbacks, []
        # Never hold a lifecycle lock while invoking DB/trace code.
        for callback in callbacks:
            try:
                callback(reason)
            except Exception as exc:
                logger.error("Explicit stream cleanup failed: %s", type(exc).__name__)


def current_stream_lifecycle():
    return _current.get()


@contextmanager
def stream_lifecycle_scope():
    lifecycle = StreamLifecycle()
    token = _current.set(lifecycle)
    try:
        yield lifecycle
    finally:
        lifecycle.finish()
        _current.reset(token)
