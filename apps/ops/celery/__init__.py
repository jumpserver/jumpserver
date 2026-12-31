# -*- coding: utf-8 -*-

import logging
import os

from celery import Celery
from celery.signals import after_setup_logger, before_task_publish, worker_init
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
DEPLOYMENT_TASKS = (
    'terminal.tasks.run_applet_host_deployment',
    'terminal.tasks.run_app_provider_deployment',
    'terminal.tasks.publish_virtual_app',
    'terminal.tasks.run_app_provider_deployments',
    'terminal.tasks.run_applet_host_deployment_install_applet',
    'terminal.tasks.run_applet_host_deployment_uninstall_applet',
)
# Preserve explicit deployment routes, including routes for other queues.
routes = settings.CELERY_TASK_ROUTES or {}
if not isinstance(routes, (tuple, list)):
    routes = [routes]
configs['CELERY_TASK_ROUTES'] = [
    *routes,
    {name: {'queue': 'notifications'} for name in NOTIFICATION_TASKS},
    {name: {'queue': 'ansible'} for name in DEPLOYMENT_TASKS},
]

# Redis serves lower numbers first across the queues a worker consumes.
# This orders messages still in Redis. ETA tasks already held by the worker
# enter the local pool when their timers fire.
TASK_DEFAULT_PRIORITY = 6
TASK_PRIORITIES = {
    **dict.fromkeys(NOTIFICATION_TASKS, 3),
    'common.utils.verify_code.send_sms_async': 0,
    'common.utils.verify_code.send_verify_mail_async': 0,
    'authentication.tasks.authenticate_radius_push': 0,
}


@before_task_publish.connect(weak=False)
def set_task_priority(
    sender: str | None = None, properties: dict[str, object] | None = None, **kwargs: object,
) -> None:
    # Unlike task_default_priority, this also covers app.send_task(). A caller's
    # explicit priority, including the one kept on retry, still wins.
    if properties is not None and properties.get('priority') is None:
        properties['priority'] = TASK_PRIORITIES.get(sender or '', TASK_DEFAULT_PRIORITY)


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
