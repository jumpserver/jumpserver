"""Celery thread pool that wakes the worker event loop when a thread frees up."""
import os
from concurrent.futures import Future
from typing import Any

from celery.concurrency import thread
from kombu.asynchronous import Hub

__all__ = ['TaskPool']


class TaskPool(thread.TaskPool):
    """Wake the event loop as soon as a task finishes.

    With worker_disable_prefetch, the Redis consumer stops polling for
    messages while every thread is busy. Celery's thread pool never wakes the
    event loop, so a freed thread would otherwise wait for the next timer,
    up to 10 seconds, before the worker fetches the next task.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._wake_reader, self._wake_writer = os.pipe()
        os.set_blocking(self._wake_reader, False)
        os.set_blocking(self._wake_writer, False)

    def register_with_event_loop(self, loop: Hub) -> None:
        # Called again with a reset hub after the consumer reconnects.
        loop.add_reader(self._wake_reader, self._drain)

    def on_apply(self, *args: Any, **kwargs: Any) -> Any:
        result = super().on_apply(*args, **kwargs)
        # Runs after the request callbacks have released the task's slot.
        result.f.add_done_callback(self._wake)
        return result

    def on_stop(self) -> None:
        super().on_stop()
        os.close(self._wake_reader)
        os.close(self._wake_writer)

    def _drain(self) -> None:
        try:
            while os.read(self._wake_reader, 4096):
                pass
        except BlockingIOError:
            pass

    def _wake(self, _future: Future) -> None:
        try:
            os.write(self._wake_writer, b'\0')
        except BlockingIOError:
            pass  # The pipe is full, so a wakeup is already pending.
        except OSError:
            pass  # The pool has stopped.
