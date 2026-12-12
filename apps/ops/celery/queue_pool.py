"""Celery thread pool with separate execution capacity for the two Core queues."""
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from typing import Any

from celery.concurrency.base import BasePool
from celery.concurrency.thread import TaskPool

logger = logging.getLogger(__name__)


class _Lane(TaskPool):
    # Celery's thread pool owns this executor and submits via apply_target.
    executor: ThreadPoolExecutor


class QueueThreadPool(BasePool):
    body_can_be_buffer = True
    signal_safe = False

    def __init__(self, limit: int, *args: Any, **options: Any) -> None:
        if limit < 2 or limit % 2:
            raise ValueError('The combined worker requires an even concurrency of at least 2')
        super().__init__(limit, *args, **options)
        self._lanes = {name: _Lane(limit=limit // 2) for name in ('celery', 'ansible')}
        self._outstanding = dict.fromkeys(self._lanes, 0)
        self._counts_lock = Lock()
        self.on_slot_available: Callable[[], None] | None = None

    @property
    def queue_limits(self) -> dict[str, int]:
        return {name: lane.limit for name, lane in self._lanes.items()}

    @property
    def queue_outstanding(self) -> dict[str, int]:
        with self._counts_lock:
            return self._outstanding.copy()

    def _finished(self, name: str) -> None:
        with self._counts_lock:
            self._outstanding[name] -= 1
            notify = self.on_slot_available
            if notify is None or self._outstanding[name] != self._lanes[name].limit - 1:
                return
        try:
            notify()
        except Exception:
            logger.exception('Could not wake the Celery consumer after a queue slot became available')

    def on_apply(
        self, target: Callable[..., Any], args: Sequence[Any] | None = None,
        kwargs: dict[str, Any] | None = None, callback: Callable[..., Any] | None = None,
        accept_callback: Callable[..., Any] | None = None, **options: Any,
    ) -> Any:
        # Both Celery 5.6 trace call signatures carry Request.request_dict at
        # index 2. Celery sets delivery_info from the broker's message envelope.
        request = args[2] if args and len(args) > 2 else None
        delivery = request.get('delivery_info') if isinstance(request, dict) else None
        key = delivery.get('routing_key') if isinstance(delivery, dict) else None
        name = 'ansible' if key == 'ansible' else 'celery'
        with self._counts_lock:
            self._outstanding[name] += 1
        try:
            result = self._lanes[name].on_apply(
                target, tuple(args or ()), kwargs, callback, accept_callback, **options,
            )
        except BaseException:
            self._finished(name)
            raise
        result.f.add_done_callback(lambda _: self._finished(name))
        return result

    def on_stop(self) -> None:
        self.on_slot_available = None
        # Stop admission to both executors before waiting for accepted work.
        for lane in self._lanes.values():
            lane.executor.shutdown(wait=False)
        for lane in self._lanes.values():
            lane.stop()

    def on_terminate(self) -> None:
        self.on_slot_available = None
        # A running Python thread must finish cooperatively. Jobs still waiting
        # in the executors have not called Celery's on_accepted/acknowledge.
        for lane in self._lanes.values():
            lane.executor.shutdown(wait=False, cancel_futures=True)

    @property
    def info(self) -> dict[str, Any]:
        threads = {name: lane.info['threads'] for name, lane in self._lanes.items()}
        return {
            **super().info,
            'threads': sum(threads.values()),
            'queue-limits': self.queue_limits,
            'queue-threads': threads,
            'queue-outstanding': self.queue_outstanding,
        }
