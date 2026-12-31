import hashlib
import json
import time
from typing import Any

from celery import Task, signals
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.db.utils import ProgrammingError
from django.dispatch import receiver
from django.utils import translation, timezone
from django.utils.functional import LazyObject
from rest_framework.utils.encoders import JSONEncoder

from common.db.utils import close_old_connections, get_logger
from common.local import thread_local
from common.signals import django_ready
from common.utils.connection import RedisPubSub
from common.utils.lock import DistributedLock
from common.utils.verify_code import VERIFY_CODE_TASKS
from jumpserver.utils import get_current_request
from orgs.utils import get_current_org_id, set_current_org, tmp_to_root_org
from users.models import User
from workspaces.models import Workspace, WorkspaceMember
from .celery import NOTIFICATION_TASKS, app
from .celery.utils import is_stale_worker_version, record_worker_version
from .models import CeleryTaskExecution, CeleryTask, Inventory, JobTemplate, Project, ResourceRevision, Script

logger = get_logger(__name__)

# RUNNING is Core's equivalent of Celery's STARTED.
RUNNABLE_STATES = ('PENDING', 'RECEIVED', 'STARTED', 'RUNNING', 'RETRY')
SYNC_REGISTERED_TASKS_CACHE_KEY = 'synced_registered_tasks_sig'
SYNC_REGISTERED_TASKS_CACHE_TTL = 300
SYNC_REGISTERED_TASKS_LOCK_NAME = 'ops:sync_registered_tasks'
SYNC_REGISTERED_TASKS_LOCK_EXPIRE = 15
SYNC_REGISTERED_TASKS_LOCK_TIMEOUT = 15


@receiver(pre_save, sender=JobTemplate)
def on_account_pre_create(sender, instance, **kwargs):
    # 升级版本号
    instance.version += 1


@signals.worker_ready.connect
def sync_registered_tasks(*args: Any, **kwargs: Any) -> None:
    celery_task_names = sorted(app.tasks)
    registered_signature = hashlib.sha256(','.join(celery_task_names).encode()).hexdigest()
    if cache.get(SYNC_REGISTERED_TASKS_CACHE_KEY) == registered_signature:
        return

    lock = DistributedLock(
        SYNC_REGISTERED_TASKS_LOCK_NAME,
        expire=SYNC_REGISTERED_TASKS_LOCK_EXPIRE,
    )
    if not lock.acquire(blocking=True, timeout=SYNC_REGISTERED_TASKS_LOCK_TIMEOUT):
        logger.warning('Skipped syncing registered tasks: timed out waiting for distributed lock.')
        return

    try:
        if cache.get(SYNC_REGISTERED_TASKS_CACHE_KEY) == registered_signature:
            return
        if not record_worker_version():
            logger.debug('Skipped syncing registered tasks on stale worker version: %s', settings.VERSION)
            return
        with transaction.atomic():
            if is_stale_worker_version():
                logger.debug('Skipped syncing registered tasks on stale worker version: %s', settings.VERSION)
                return
            CeleryTask.objects.exclude(name__in=celery_task_names).delete()

            existing_rows = list(
                CeleryTask.objects.order_by(
                    'name', F('date_last_publish').desc(nulls_last=True), 'id',
                ).values_list('id', 'name')
            )
            seen_names: set[str] = set()
            duplicate_ids: list[Any] = []
            for task_id, task_name in existing_rows:
                if task_name in seen_names:
                    duplicate_ids.append(task_id)
                else:
                    seen_names.add(task_name)
            if duplicate_ids:
                CeleryTask.objects.filter(id__in=duplicate_ids).delete()

            not_in_db_tasks = set(celery_task_names) - seen_names
            if not_in_db_tasks:
                tasks_to_create = [CeleryTask(name=name) for name in sorted(not_in_db_tasks)]
                CeleryTask.objects.bulk_create(tasks_to_create, ignore_conflicts=True)
    except ProgrammingError:
        return
    else:
        cache.set(
            SYNC_REGISTERED_TASKS_CACHE_KEY,
            registered_signature,
            SYNC_REGISTERED_TASKS_CACHE_TTL,
        )
    finally:
        lock.release()


@receiver(django_ready)
def check_registered_tasks(*args, **kwargs):
    attrs = ['verbose_name', 'activity_callback']
    ignores = [
        'users.tasks.check_user_expired_periodic', 'ops.tasks.clean_celery_periodic_tasks',
        'terminal.tasks.delete_terminal_status_period', 'ops.tasks.check_server_performance_period',
        'settings.tasks.ldap.import_ldap_user', 'users.tasks.check_password_expired',
        'notifications.notifications.publish_task',
        'perms.tasks.check_asset_permission_will_expired',
        'ops.tasks.create_or_update_registered_periodic_tasks',
        'settings.tasks.ldap.import_ldap_user_periodic', 'users.tasks.check_password_expired_periodic',
        'common.utils.verify_code.send_sms_async',
        'common.utils.verify_code.send_verify_mail_async',
        'users.tasks.check_user_expired', 'orgs.tasks.refresh_org_cache_task',
        'terminal.tasks.upload_session_replay_to_external_storage', 'terminal.tasks.clean_orphan_session',
        'terminal.tasks.upload_session_replay_file_to_external_storage',
        'audits.tasks.clean_audits_log_period', 'authentication.tasks.clean_django_sessions'
    ]

    for name, task in app.tasks.items():
        if name.startswith('celery.'):
            continue
        if name in ignores:
            continue
        for attr in attrs:
            if not hasattr(task, attr):
                # print('>>> Task {} has no attribute {}'.format(name, attr))
                pass


@signals.before_task_publish.connect
def before_task_publish(body=None, **kwargs):
    current_lang = translation.get_language()
    current_org_id = get_current_org_id()
    args, kwargs = body[:2]
    kwargs['__current_lang'] = current_lang
    kwargs['__current_org_id'] = current_org_id


@signals.task_prerun.connect
def on_celery_task_pre_run(
    task_id: str = '', kwargs: dict[str, Any] | None = None, task: Task | None = None, **others: Any,
) -> None:
    if task is not None and not task.request.is_eager:
        # A pool thread runs many tasks. Clear the previous request's context
        # before applying this message's context.
        thread_local.delete('current_org_id')
        translation.deactivate()

    qs = CeleryTaskExecution.objects.filter(id=task_id)
    # The publisher may still be committing the execution. Give it five seconds.
    for delay in (0, 0.1, 0.4, 1, 1.5, 2):
        if delay:
            time.sleep(delay)
        started_at = timezone.now()
        if qs.filter(state__in=RUNNABLE_STATES).update(
            state='RUNNING', date_start=started_at, date_finished=None, is_finished=False,
        ):
            if task is not None:
                task.request.update(jms_execution_started_at=started_at)
            break
        if not delay and qs.exclude(state__in=RUNNABLE_STATES).exists():
            break

    # 关闭之前的数据库连接
    close_old_connections()

    # 设置语言的一些上下文
    lang = kwargs.pop('__current_lang', None) if kwargs else None
    org_id = kwargs.pop('__current_org_id', None) if kwargs else None
    if lang:
        print('>> Set language to {}'.format(lang))
        translation.activate(lang)
    if org_id:
        print('>> Set org to {}'.format(org_id))
        set_current_org(org_id)


@signals.task_postrun.connect
def on_celery_task_post_run(
    task_id: str = '', state: str = '', task: Task | None = None, **kwargs: Any,
) -> None:
    qs = CeleryTaskExecution.objects.filter(id=task_id, state__in=RUNNABLE_STATES)
    # A retry can start on a different worker before this attempt's postrun.
    started_at = task.request.get('jms_execution_started_at') if task is not None else None
    if started_at is not None:
        qs = qs.filter(date_start=started_at)
    retrying = state == 'RETRY'
    qs.update(state=state, date_finished=None if retrying else timezone.now(), is_finished=not retrying)
    close_old_connections()


@signals.task_failure.connect
def on_notification_failure(
    sender: Any = None, task_id: str | None = None, exception: BaseException | None = None, **kwargs: Any,
) -> None:
    name = getattr(sender, 'name', None)
    if name not in NOTIFICATION_TASKS or not task_id:
        return
    logger.error('Notification task failed: task=%s id=%s error=%s', name, task_id, type(exception).__name__)


@signals.task_revoked.connect
def close_revoked_queued_job(sender: Task, request: Any, **kwargs: Any) -> None:
    # A revoke from the worker monitor skips the job task entirely.
    if sender.name not in ('ops.tasks.run_ops_job', 'ops.tasks.run_ops_job_execution'):
        return
    from .models import JobExecution
    from orgs.utils import tmp_to_org

    with tmp_to_root_org(), transaction.atomic():
        queued = JobExecution.objects.select_for_update().filter(
            pk=request.id, task_id=request.id, date_start__isnull=True, date_finished__isnull=True,
        ).first()
        if queued:
            with tmp_to_org(queued.org):
                queued.set_error('Task revoked', cancelled=True)


@receiver(signals.task_revoked)
def on_celery_task_revoked(request=None, **kwargs):
    task_id = getattr(request, 'id', None)
    if not task_id:
        return

    date_finished = timezone.now()
    CeleryTaskExecution.objects.filter(id=task_id).update(
        state='REVOKED',
        date_finished=date_finished,
        is_finished=True,
    )

    # Automation executions use the Celery task id as their primary key.
    # Besides the execution itself, close pending secret records and release
    # account queue locks that normal post_run cleanup can no longer handle.
    try:
        from accounts.automations.recovery import (
            finalize_interrupted_executions_for_task,
        )
        finalize_interrupted_executions_for_task(
            task_id,
            'Task was forcibly terminated before completion; '
            'the remote secret state may be unknown.',
        )
    except Exception:
        logger.exception(
            'Finalize revoked account automation failed: task=%s', task_id
        )
    close_old_connections()


@signals.after_task_publish.connect
def task_sent_handler(headers: dict[str, Any] | None = None, body: Any = None, **kwargs: Any) -> None:
    info = headers if headers and 'task' in headers else body
    task = info.get('task')
    i = info.get('id')
    if not i or not task:
        logger.error("Not found task id or name: {}".format(info))
        return

    args, kwargs, __ = body

    if task in VERIFY_CODE_TASKS:
        # 仅清空执行记录参数，保留原始 body 供活动回调使用。
        args = []
        kwargs = {}

    try:
        args = json.loads(json.dumps(list(args), cls=JSONEncoder))
        kwargs = json.loads(json.dumps(kwargs, cls=JSONEncoder))
    except Exception as e:
        logger.warning('Parse task args or kwargs error (Need handle): {}'.format(e))
        args = []
        kwargs = {}

    # 不要保存__current_lang和__current_org_id参数,防止系统任务中点击再次执行报错
    kwargs.pop('__current_lang', None)
    kwargs.pop('__current_org_id', None)
    data = {
        'id': i,
        'name': task,
        'state': 'PENDING',
        'is_finished': False,
        'args': args,
        'kwargs': kwargs
    }
    request = get_current_request()
    if request and request.user.is_authenticated:
        data['creator'] = request.user

    task_definition = CeleryTask.objects.filter(name=task)
    try:
        with transaction.atomic():
            task_execution = CeleryTaskExecution.objects.create(**data)
            task_execution.set_creator_if_need()
            task_definition.update(date_last_publish=timezone.now())
    except IntegrityError:
        # Retries use the original task ID. Preserve its state and replay arguments.
        if not CeleryTaskExecution.objects.filter(pk=i).exists():
            raise
        task_definition.update(date_last_publish=timezone.now())
        return

    if task == 'ops.tasks.run_ops_job' and args:
        # Both embedded and standalone Beat publish here. A worker can race this
        # callback, so both paths serialize creation on the template.
        from .job_execution import _prepare_scheduled_execution
        _prepare_scheduled_execution(args[0], published_id=str(i))


@receiver(django_ready)
def subscribe_stop_job_execution(sender: object, **kwargs: Any) -> None:
    logger.info("Start subscribe for stop job execution")

    def on_stop(pid: int | dict) -> None:
        from .ansible.interface import interface

        logger.info(f"Stop job execution {pid} start")
        interface.kill_process(pid)

    job_execution_stop_pub_sub.subscribe(on_stop)


class JobExecutionPubSub(LazyObject):
    def _setup(self):
        self._wrapped = RedisPubSub('fm.job_execution_stop')


job_execution_stop_pub_sub = JobExecutionPubSub()


@receiver(pre_delete, sender=Workspace)
def delete_workspace_job_schedules(sender: type[Workspace], instance: Workspace, **kwargs: Any) -> None:
    # Jobs are deleted by cascade, which skips Job.delete() and its schedule cleanup.
    from .celery.utils import delete_celery_periodic_task

    with tmp_to_root_org():
        jobs = list(JobTemplate.objects.filter(workspace=instance, is_periodic=True))
    for job in jobs:
        delete_celery_periodic_task(job.get_register_task()[0])


@receiver(post_save, sender=WorkspaceMember)
@receiver(post_delete, sender=WorkspaceMember)
def pause_schedules_on_member_change(sender: type[WorkspaceMember], instance: WorkspaceMember, **kwargs: Any) -> None:
    """Owners who can no longer run jobs in the workspace stop their schedules."""
    from .job_schedule import pause_blocked_schedules, scheduled_jobs_of_workspace

    workspace = Workspace.objects.filter(id=instance.workspace_id).first()
    if workspace is not None:
        pause_blocked_schedules(scheduled_jobs_of_workspace(workspace))


@receiver(post_save, sender=Workspace)
def pause_schedules_on_workspace_disable(sender: type[Workspace], instance: Workspace, **kwargs: Any) -> None:
    if instance.is_active:
        return
    from .job_schedule import pause_blocked_schedules, scheduled_jobs_of_workspace

    pause_blocked_schedules(scheduled_jobs_of_workspace(instance))


@receiver(post_save, sender=User)
def pause_schedules_on_user_disable(sender: type[User], instance: User, **kwargs: Any) -> None:
    if instance.is_valid:
        return
    from .job_schedule import pause_blocked_schedules, scheduled_jobs_owned_by

    pause_blocked_schedules(scheduled_jobs_owned_by(instance))


@receiver(pre_delete, sender=User)
def pause_schedules_on_owner_delete(sender: type[User], instance: User, **kwargs: Any) -> None:
    # SET_NULL would otherwise make an assigned owner indistinguishable from a legacy job.
    from .job_schedule import pause_job_schedule, scheduled_jobs_owned_by

    with tmp_to_root_org():
        for job in scheduled_jobs_owned_by(instance):
            pause_job_schedule(job, translation.gettext('The job has no owner'))


@receiver(post_delete, sender=Inventory)
@receiver(post_delete, sender=Script)
@receiver(post_delete, sender=Project)
@receiver(post_delete, sender=JobTemplate)
def delete_resource_revisions(sender: type, instance: Any, **kwargs: Any) -> None:
    """Revisions go with their resource; executions keep their other records."""
    import os
    import shutil
    from django.conf import settings

    ResourceRevision.objects.filter(resource_type=instance.revision_type, resource_id=instance.pk).delete()
    if sender is Project:
        directory = os.path.join(settings.DATA_DIR, 'ops', 'projects', str(instance.pk))
        if os.path.isdir(directory) and not os.path.islink(directory):
            transaction.on_commit(lambda: shutil.rmtree(directory, ignore_errors=True))
