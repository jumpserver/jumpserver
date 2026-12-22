# -*- coding: utf-8 -*-

import logging
import os

from celery import Celery
from celery.signals import after_setup_logger, worker_init
from kombu import Exchange, Queue

# set the default Django settings module for the 'celery' program.
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'jumpserver.settings')
from jumpserver import settings

# from django.conf import settings

app = Celery('jumpserver')

configs = {k: v for k, v in settings.__dict__.items() if k.startswith('CELERY')}
# Using a string here means the worker will not have to
# pickle the object when using Windows.
# app.config_from_object('django.conf:settings', namespace='CELERY')
configs["CELERY_QUEUES"] = [
    Queue("celery", Exchange("celery"), routing_key="celery"),
    Queue("ansible", Exchange("ansible"), routing_key="ansible"),
    Queue("notifications", Exchange("notifications"), routing_key="notifications"),
]

NOTIFICATION_TASKS = (
    'notifications.notifications.publish_task',
    'common.tasks.send_mail_async',
    'common.tasks.send_mail_attachment_async',
    'common.utils.verify_code.send_sms_async',
    'common.utils.verify_code.send_verify_mail_async',
)
# Preserve explicit deployment routes, including routes for other queues.
routes = settings.CELERY_TASK_ROUTES or {}
if not isinstance(routes, (tuple, list)):
    routes = [routes]
configs['CELERY_TASK_ROUTES'] = [
    *routes, {name: {'queue': 'notifications'} for name in NOTIFICATION_TASKS},
]
hard_limit = settings.NOTIFICATION_TASK_TIMEOUT
soft_limit = hard_limit - min(30, max(1, hard_limit // 10))
configs['CELERY_TASK_ANNOTATIONS'] = {
    name: {'time_limit': hard_limit, 'soft_time_limit': soft_limit}
    for name in NOTIFICATION_TASKS
}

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
def register_monitor_control(**kwargs: object) -> None:
    # Register only in workers; web/beat need not import worker internals.
    from . import heatbeat, monitor_control, signal_handler  # noqa: F401
