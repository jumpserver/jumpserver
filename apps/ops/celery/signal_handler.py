# -*- coding: utf-8 -*-
#
import os

from celery import subtask
from celery.signals import worker_process_init, worker_ready, worker_shutdown
from django.core.cache import cache
from django_celery_beat.models import PeriodicTask

from common.decorators import reset_debouncer_after_fork
from common.utils import get_logger
from common.utils.connection import reinitialize_pubsubs_after_fork
from .decorator import get_after_app_ready_tasks, get_after_app_shutdown_clean_tasks

logger = get_logger(__file__)
safe_str = lambda x: x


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
def on_app_ready(sender=None, headers=None, **kwargs):
    if not cache.add("CELERY_APP_READY", 1, 10):
        return
    tasks = get_after_app_ready_tasks()
    logger.debug("Work ready signal recv")
    logger.debug("Start need start task: [{}]".format(", ".join(tasks)))
    for task in tasks:
        periodic_task = PeriodicTask.objects.filter(task=task).first()
        if periodic_task and not periodic_task.enabled:
            logger.debug("Periodic task [{}] is disabled!".format(task))
            continue
        subtask(task).delay()


@worker_shutdown.connect
def after_app_shutdown_periodic_tasks(sender=None, **kwargs):
    if cache.get("CELERY_APP_SHUTDOWN", 0) == 1:
        return
    cache.set("CELERY_APP_SHUTDOWN", 1, 10)
    tasks = get_after_app_shutdown_clean_tasks()
    logger.debug("Worker shutdown signal recv")
    logger.debug("Clean period tasks: [{}]".format(', '.join(tasks)))
    PeriodicTask.objects.filter(name__in=tasks).delete()
