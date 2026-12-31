import logging
import os
import time
from pathlib import Path
from typing import Any

from celery import signals

from .utils import (
    WORKER_VERSION_HEARTBEAT_INTERVAL,
    clear_worker_version_heartbeat,
    is_stale_worker_version,
    record_worker_version,
)

logger = logging.getLogger(__name__)
_runtime_terminal = None
_last_worker_version_heartbeat_at: float | None = None
_owns_default_celery_queue = False


def _refresh_worker_version_heartbeat(force: bool = False) -> None:
    global _last_worker_version_heartbeat_at
    now = time.monotonic()
    if (
        not force
        and _last_worker_version_heartbeat_at is not None
        and now - _last_worker_version_heartbeat_at < WORKER_VERSION_HEARTBEAT_INTERVAL
    ):
        return
    try:
        recorded = record_worker_version()
        if not recorded and not is_stale_worker_version():
            # Lock timeout or cache write failure: retry on the next tick instead
            # of waiting a full heartbeat interval without a persisted version.
            return
    except Exception:
        # The heartbeat is retried on the next tick; never break the worker
        # event heartbeat because of a cache outage.
        return
    _last_worker_version_heartbeat_at = now
    if recorded:
        _maybe_dispatch_startup_tasks()


def _maybe_dispatch_startup_tasks() -> None:
    if not _owns_default_celery_queue:
        return
    from .signal_handler import on_app_ready, startup_tasks_dispatched

    try:
        if startup_tasks_dispatched():
            return
        on_app_ready()
    except Exception:
        logger.warning('Failed to dispatch startup tasks from worker heartbeat', exc_info=True)


@signals.heartbeat_sent.connect
def heartbeat(sender: Any, **kwargs: Any) -> None:
    worker_name = sender.eventer.hostname.split('@')[0]
    heartbeat_path = Path('/tmp/worker_heartbeat_{}'.format(worker_name))
    heartbeat_path.touch()
    _refresh_worker_version_heartbeat()


@signals.worker_ready.connect
def worker_ready(sender: Any, **kwargs: Any) -> None:
    global _owns_default_celery_queue
    worker_name = sender.hostname.split('@')[0]
    ready_path = Path('/tmp/worker_ready_{}'.format(worker_name))
    ready_path.touch()
    queues = sender.task_consumer.queues
    _owns_default_celery_queue = any(queue.name == 'celery' for queue in queues)
    _refresh_worker_version_heartbeat(force=True)
    # The default service owns the Celery component heartbeat. An
    # ansible-only worker must not advertise that component as online.
    if _owns_default_celery_queue:
        from terminal.startup import CeleryTerminal
        global _runtime_terminal
        _runtime_terminal = (os.getpid(), CeleryTerminal())
        _runtime_terminal[1].start_runtime_heartbeat()


@signals.worker_shutdown.connect
def worker_shutdown(sender: Any, **kwargs: Any) -> None:
    global _runtime_terminal, _last_worker_version_heartbeat_at, _owns_default_celery_queue
    if _runtime_terminal is not None and _runtime_terminal[0] == os.getpid():
        _runtime_terminal[1].stop_runtime_heartbeat()
        _runtime_terminal = None
    _last_worker_version_heartbeat_at = None
    _owns_default_celery_queue = False
    worker_name = sender.hostname.split('@')[0]
    for signal in ['ready', 'heartbeat']:
        path = Path('/tmp/worker_{}_{}'.format(signal, worker_name))
        path.unlink(missing_ok=True)
    try:
        clear_worker_version_heartbeat()
    except Exception:
        # Expiry of the heartbeat still allows a rollback; shutdown must not fail.
        pass
