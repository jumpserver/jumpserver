# coding: utf-8
import datetime
import os
from typing import Any
from uuid import UUID

from celery import shared_task
from django.core.cache import cache
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _
from django_celery_beat.models import PeriodicTask

from common.const.crontab import CRONTAB_AT_AM_TWO
from common.utils import get_logger, get_object_or_none, get_log_keep_day
from common.utils.lock import DistributedLock
from ops.celery import app
from orgs.utils import tmp_to_root_org
from .celery.decorator import (
    after_app_ready_start,
    get_register_period_tasks,
    register_as_period_task,
)
from .celery.task_logging import TaskLog
from .celery.utils import (
    create_or_update_celery_periodic_tasks,
    delete_celery_periodic_task_if_task_matches,
    get_app_ready_cache_key,
    get_latest_worker_version,
    is_stale_worker_version,
)
from .models import Job, JobExecution
from .notifications import ServerPerformanceCheckUtil

logger = get_logger(__file__)

CLEAN_CELERY_PERIODIC_TASKS_LOCK_NAME = 'ops:clean_celery_periodic_tasks'
CREATE_OR_UPDATE_REGISTERED_PERIODIC_TASKS_LOCK_NAME = 'ops:create_or_update_registered_periodic_tasks'
STARTUP_PERIODIC_TASK_LOCK_EXPIRE = 60
STALE_WORKER_RETRY_COUNTDOWN = 5
STALE_WORKER_MAX_RETRIES = 60


def _retry_or_skip_startup_task(action: str, task_name: str | None, reason: str) -> bool:
    task = app.tasks.get(task_name) if task_name else None
    if (
        task is not None
        and not task.request.called_directly
        and (task.request.retries or 0) < STALE_WORKER_MAX_RETRIES
    ):
        logger.info(
            gettext('Requeuing %(action)s: %(reason)s.'),
            {'action': action, 'reason': reason},
        )
        raise task.retry(
            countdown=STALE_WORKER_RETRY_COUNTDOWN,
            max_retries=STALE_WORKER_MAX_RETRIES,
        )
    logger.info(
        gettext('Skipped %(action)s: %(reason)s.'),
        {'action': action, 'reason': reason},
    )
    return True


def _skip_if_stale_worker_version(action: str, task_name: str | None = None) -> bool:
    if not is_stale_worker_version():
        return False
    latest_version = get_latest_worker_version()
    if latest_version:
        cache.delete(get_app_ready_cache_key(latest_version))
    return _retry_or_skip_startup_task(
        action, task_name, gettext('a newer worker version is active'),
    )


def job_task_activity_callback(self, job_id, *args, **kwargs):
    job = get_object_or_none(Job, id=job_id)
    if not job:
        return
    resource_ids = [job.id]
    org_id = job.org_id
    return resource_ids, org_id


@shared_task(
    soft_time_limit=60,
    queue="ansible",
    verbose_name=_("Run ansible task"),
    activity_callback=job_task_activity_callback,
    description=_(
        "Execute scheduled adhoc and playbooks, periodically invoking the task for execution"
    )
)
def run_ops_job(job_id: str | UUID) -> None:
    from .job_execution import run_scheduled_job

    run_scheduled_job(job_id)


def job_execution_task_activity_callback(self, execution_id, *args, **kwargs):
    execution = get_object_or_none(JobExecution, id=execution_id)
    if not execution:
        return
    resource_ids = [execution.id]
    org_id = execution.org_id
    return resource_ids, org_id


@shared_task(
    soft_time_limit=60,
    queue="ansible",
    verbose_name=_("Run ansible task execution"),
    activity_callback=job_execution_task_activity_callback,
    description=_(
        "Execute the task when manually adhoc or playbooks"
    )
)
def run_ops_job_execution(execution_id: str | UUID, **kwargs: Any) -> None:
    from .job_execution import run_existing_execution

    run_existing_execution(execution_id)


@shared_task(
    verbose_name=_('Clear celery periodic tasks'),
    description=_(
        "At system startup, clean up celery tasks that no longer exist"
    )
)
@after_app_ready_start
def clean_celery_periodic_tasks() -> None:
    """清除celery定时任务"""
    lock = DistributedLock(
        CLEAN_CELERY_PERIODIC_TASKS_LOCK_NAME,
        expire=STARTUP_PERIODIC_TASK_LOCK_EXPIRE,
    )
    if not lock.acquire(blocking=False):
        _retry_or_skip_startup_task(
            'cleaning periodic tasks',
            'ops.tasks.clean_celery_periodic_tasks',
            gettext('another worker is already running this task'),
        )
        return

    try:
        if _skip_if_stale_worker_version(
            'cleaning periodic tasks',
            task_name='ops.tasks.clean_celery_periodic_tasks',
        ):
            return
        logger.info(gettext('Checking periodic tasks; tasks still registered in the worker will be kept.'))
        register_tasks = list(PeriodicTask.objects.all())
        checked = cleaned = kept = failed = 0
        for task in register_tasks:
            if _skip_if_stale_worker_version(
                'cleaning periodic tasks',
                task_name='ops.tasks.clean_celery_periodic_tasks',
            ):
                return
            checked += 1
            if task.task in app.tasks:
                kept += 1
                continue
            if _skip_if_stale_worker_version(
                'cleaning periodic tasks',
                task_name='ops.tasks.clean_celery_periodic_tasks',
            ):
                return

            task_name = task.name
            logger.info(gettext('Removing periodic task %(name)s: its task is no longer registered.'), {
                'name': task_name,
            })
            if delete_celery_periodic_task_if_task_matches(task.pk, task.task):
                cleaned += 1
            elif PeriodicTask.objects.filter(pk=task.pk, task=task.task).exists():
                failed += 1
                logger.warning(gettext('Periodic task %(name)s still exists after cleanup.'), {'name': task_name})
            elif PeriodicTask.objects.filter(pk=task.pk).exists():
                kept += 1
            else:
                cleaned += 1
        logger.info(gettext(
            'Periodic tasks checked: %(checked)s; deleted: %(cleaned)s; '
            'kept because still registered: %(kept)s; cleanup failures: %(failed)s.'
        ), {'checked': checked, 'cleaned': cleaned, 'kept': kept, 'failed': failed})
    finally:
        lock.release()


@shared_task(
    verbose_name=_('Create or update periodic tasks'),
    description=_(
        """With version iterations, new tasks may be added, or task names and execution times may 
        be modified. Therefore, upon system startup, tasks will be registered or the parameters 
        of scheduled tasks will be updated"""
    )
)
@after_app_ready_start
def create_or_update_registered_periodic_tasks() -> None:
    lock = DistributedLock(
        CREATE_OR_UPDATE_REGISTERED_PERIODIC_TASKS_LOCK_NAME,
        expire=STARTUP_PERIODIC_TASK_LOCK_EXPIRE,
    )
    if not lock.acquire(blocking=False):
        _retry_or_skip_startup_task(
            'periodic task registration',
            'ops.tasks.create_or_update_registered_periodic_tasks',
            gettext('another worker is already running this task'),
        )
        return

    try:
        if _skip_if_stale_worker_version(
            'periodic task registration',
            task_name='ops.tasks.create_or_update_registered_periodic_tasks',
        ):
            return
        logger.info(gettext('Starting periodic task registration.'))
        checked = created = updated = skipped = 0
        for task in get_register_period_tasks():
            if _skip_if_stale_worker_version(
                'periodic task registration',
                task_name='ops.tasks.create_or_update_registered_periodic_tasks',
            ):
                return
            checked += 1
            result = create_or_update_celery_periodic_tasks(task)
            if result is None:
                skipped += 1
            elif result[1]:
                created += 1
            else:
                updated += 1
        logger.info(gettext(
            'Periodic tasks checked: %(checked)s; created: %(created)s; '
            'updated: %(updated)s; skipped: %(skipped)s.'
        ), {'checked': checked, 'created': created, 'updated': updated, 'skipped': skipped})
    finally:
        lock.release()


@shared_task(
    verbose_name=_("Periodic check service performance"),
    description=_(
        "Check component availability, CPU load, memory and disk usage every 5 minutes. "
        "Repeat offline alerts at the configured interval."
    )
)
@register_as_period_task(interval=300)
def check_server_performance_period():
    with TaskLog(logger, gettext('Periodic check service performance')) as log:
        if os.environ.get('SKIP_SERVER_PERFORMANCE_CHECK', False):
            log.skip(gettext('Service performance checks are disabled by configuration.'), 0)
            return
        checker = ServerPerformanceCheckUtil()
        checker.check()
        log.checked = len(checker._terminals) + checker.inactive_count
        log.processed = len(checker._terminals)
        if checker.inactive_count:
            log.skip(gettext('The component is inactive.'), checker.inactive_count)
        log.metric(gettext('Components with health alerts'), len(checker.terms_with_errors))
        checker.publish()
        if not checker.terms_with_errors:
            logger.info(gettext('No health alerts to send.'))


@shared_task(
    verbose_name=_("Clean up unexpected jobs"),
    description=_(
        """Due to exceptions caused by executing adhoc and playbooks in the Job Center, 
        which result in the task status not being updated, the system will clean up abnormal jobs 
        that have not been completed for more than 3 hours every hour and mark these tasks as 
        failed"""
    )
)
@register_as_period_task(interval=3600)
def clean_up_unexpected_jobs():
    logger.info(gettext('Checking running jobs; jobs older than %(hours)s hours will be marked failed.'), {
        'hours': 3,
    })
    with tmp_to_root_org():
        checked, cleaned = JobExecution.clean_unexpected_execution()
    logger.info(gettext(
        'Jobs checked: %(checked)s; marked failed: %(cleaned)s; '
        'skipped because within the time limit: %(skipped)s.'
    ), {'checked': checked, 'cleaned': cleaned, 'skipped': checked - cleaned})
    if not checked:
        logger.info(gettext('Nothing to process: no running jobs.'))


@shared_task(
    verbose_name=_('Clean job_execution db record'),
    description=_(
        """Due to the execution of adhoc and playbooks in the Job Center, execution records will 
        be generated. The system will clean up records that exceed the retention period every day 
        at 2 a.m., based on the configuration of 'System Settings - Tasks - Regular clean-up - 
        Job execution retention days'"""
    )
)
@register_as_period_task(crontab=CRONTAB_AT_AM_TWO)
def clean_job_execution_period():
    now = timezone.now()
    days = get_log_keep_day('JOB_EXECUTION_KEEP_DAYS')
    logger.info(gettext('Checking job execution records older than %(days)s days.'), {'days': days})
    expired_day = now - datetime.timedelta(days=days)
    with tmp_to_root_org():
        expired = JobExecution.objects.filter(date_created__lt=expired_day)
        checked = expired.count()
        _, deleted = expired.delete()
    logger.info(gettext('Expired records matched: %(checked)s; deleted: %(deleted)s.'), {
        'checked': checked, 'deleted': deleted.get(JobExecution._meta.label, 0),
    })
    if not checked:
        logger.info(gettext('Nothing to clean: no records exceeded the retention period.'))

# 测试使用，注释隐藏
# @shared_task
# def longtime_add(x, y):
#     print('long time task begins')
#     time.sleep(50)
#     print('long time task finished')
#     return x + y
