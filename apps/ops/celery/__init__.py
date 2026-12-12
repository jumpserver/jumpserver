# -*- coding: utf-8 -*-

import logging
import os
from typing import TYPE_CHECKING

from celery import Celery
from celery.signals import after_setup_logger, worker_init
from kombu import Exchange, Queue

# set the default Django settings module for the 'celery' program.
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'jumpserver.settings')
from jumpserver import settings
from .const import QUEUE_THREAD_POOL

if TYPE_CHECKING:
    from celery.worker.worker import WorkController

# from django.conf import settings

app = Celery('jumpserver')

configs = {k: v for k, v in settings.__dict__.items() if k.startswith('CELERY')}
# Using a string here means the worker will not have to
# pickle the object when using Windows.
# app.config_from_object('django.conf:settings', namespace='CELERY')
configs["CELERY_QUEUES"] = [
    Queue("celery", Exchange("celery"), routing_key="celery"),
    Queue("ansible", Exchange("ansible"), routing_key="ansible"),
]

app.namespace = 'CELERY'
app.conf.update(configs)
app.autodiscover_tasks(lambda: [app_config.split('.')[0] for app_config in settings.INSTALLED_APPS])


@after_setup_logger.connect
def add_celery_logger_handler(
    logger: logging.Logger | None = None, loglevel: int = logging.INFO,
    format: str | None = None, **kwargs: object,
) -> None:
    if logger is None:
        return
    from ops.celery.logger import CeleryThreadTaskFileHandler

    task_handler = CeleryThreadTaskFileHandler()
    task_handler.setLevel(loglevel)
    task_handler.setFormatter(logging.Formatter(format))
    logger.addHandler(task_handler)


@worker_init.connect(weak=False)
def register_monitor_control(sender: 'WorkController', **kwargs: object) -> None:
    # Register only in workers; web/beat need not import worker internals.
    from . import heatbeat, monitor_control, signal_handler  # noqa: F401

    from celery.concurrency import get_implementation

    pool_cls = get_implementation(getattr(sender, 'pool_cls'))
    if f'{pool_cls.__module__}:{pool_cls.__name__}' == QUEUE_THREAD_POOL:
        sender.app.steps['consumer'].add('ops.celery.queue_consumer:QueueConsumerStep')
