# -*- coding: utf-8 -*-
#
import os
from typing import Any

from celery import subtask
from celery.signals import worker_process_init, worker_ready, worker_shutdown
from django.conf import settings
from django.core.cache import cache
from django_celery_beat.models import PeriodicTask

from common.decorators import reset_debouncer_after_fork
from common.utils import get_logger
from common.utils.connection import reinitialize_pubsubs_after_fork
from .decorator import get_after_app_ready_tasks, get_after_app_shutdown_clean_tasks
from .utils import get_app_ready_cache_key, record_worker_version

logger = get_logger(__file__)
safe_str = lambda x: x

CELERY_APP_READY_CACHE_TTL = 60
_startup_tasks_dispatched = False


def startup_tasks_dispatched() -> bool:
    return _startup_tasks_dispatched


def _handles_default_celery_queue(sender: Any) -> bool:
    if sender is None:
        return True
    task_consumer = getattr(sender, 'task_consumer', None)
    queues = getattr(task_consumer, 'queues', None)
    if not queues:
        return True
    return any(getattr(queue, 'name', None) == 'celery' for queue in queues)


@worker_process_init.connect
def on_worker_process_init(**kwargs: object) -> None:
    reset_debouncer_after_fork()
    reinitialize_pubsubs_after_fork()


@worker_ready.connect
def start_beat_publisher(**kwargs: object) -> None:
    fd = os.environ.pop('JMS_BEAT_PUBLISH_FD', None)
    if fd is None:
        return
    import socket
    from threading import Thread

    from . import app
    from .beat_publisher import serve

    channel = socket.socket(fileno=int(fd))
    try:
        channel.set_inheritable(False)
        Thread(target=serve, args=(channel, app), name='beat-publisher', daemon=True).start()
    except BaseException:
        channel.close()
        raise


@worker_ready.connect
def on_app_ready(sender: Any = None, headers: Any = None, **kwargs: Any) -> None:
    global _startup_tasks_dispatched
    # Only workers consuming the default 'celery' queue should trigger
    # cluster-wide startup tasks (ansible/notifications workers must not
    # consume the per-version debounce token before celery_default is ready).
    if not _handles_default_celery_queue(sender):
        return
    if not record_worker_version():
        logger.debug('Skip startup tasks because worker version heartbeat was not recorded: %s', settings.VERSION)
        return
    cache_key = get_app_ready_cache_key()
    if not cache.add(cache_key, 1, CELERY_APP_READY_CACHE_TTL):
        _startup_tasks_dispatched = True
        return
    try:
        tasks = get_after_app_ready_tasks()
        logger.debug("Work ready signal recv")
        logger.debug("Start need start task: [{}]".format(", ".join(tasks)))
        for task in tasks:
            enabled_flags = list(
                PeriodicTask.objects.filter(task=task).values_list('enabled', flat=True)
            )
            if enabled_flags and not any(enabled_flags):
                logger.debug("Periodic task [{}] is disabled!".format(task))
                continue
            subtask(task).delay()
    except Exception:
        try:
            cache.delete(cache_key)
        except Exception:
            logger.warning('Failed to clear app ready cache key %s after dispatch error', cache_key, exc_info=True)
        raise
    _startup_tasks_dispatched = True


@worker_shutdown.connect
def reset_startup_dispatch_flag(sender: Any = None, **kwargs: Any) -> None:
    global _startup_tasks_dispatched
    _startup_tasks_dispatched = False


@worker_shutdown.connect
def after_app_shutdown_periodic_tasks(sender: Any = None, **kwargs: Any) -> None:
    """Intentionally a no-op for DB cleanup.

    Deleting shared PeriodicTask rows on single-worker shutdown breaks
    scheduled tasks across the rest of the cluster during scale-down or rolling
    restarts. Obsolete tasks are cleaned on startup by clean_celery_periodic_tasks.
    """
    tasks = get_after_app_shutdown_clean_tasks()
    logger.debug("Worker shutdown signal recv")
    if tasks:
        logger.debug(
            "Skip cleaning shared periodic tasks on worker shutdown: [%s]",
            ', '.join(tasks),
        )
