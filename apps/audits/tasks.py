# -*- coding: utf-8 -*-
#
import datetime
import os

from celery import shared_task
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import router, transaction
from django.utils import timezone
from django.utils._os import safe_join
from django.utils.translation import gettext_lazy as _
from django.db.models import Min, Q

from chat_ai.const import RUNTIME_STORE_KEY
from chat_ai.models import AuditConversation, AuditMessage, RuntimeStore
from common.const.crontab import CRONTAB_AT_AM_TWO
from common.storage.ftp_file import FTPFileStorageHandler
from common.utils import get_log_keep_day, get_logger
from common.utils.safe import find_and_delete_empty_dirs, find_and_delete_files, truncate_file
from ops.celery.decorator import register_as_period_task
from ops.models import CeleryTaskExecution
from orgs.utils import tmp_to_root_org
from terminal.backends import server_replay_storage
from terminal.models import AgentAction, AgentEvent, AgentSession, Command, Session
from .models import UserLoginLog, OperateLog, FTPLog, ActivityLog, PasswordChangeLog

logger = get_logger(__name__)


def delete_audit_records_in_batches(queryset, batch_size=500):
    # Global delete signals make Django collect full model instances. Limit each
    # collector while retaining the original filters, signals and atomicity.
    using = queryset._db or router.db_for_write(queryset.model, **queryset._hints)
    queryset = queryset.using(using).order_by('pk')
    last_pk = None
    with transaction.atomic(using=using):
        while True:
            page = queryset if last_pk is None else queryset.filter(pk__gt=last_pk)
            pks = list(page.values_list('pk', flat=True)[:batch_size])
            if not pks:
                break
            queryset.filter(pk__in=pks).delete()
            last_pk = pks[-1]


def clean_login_log_period():
    now = timezone.now()
    days = get_log_keep_day('LOGIN_LOG_KEEP_DAYS')
    expired_day = now - datetime.timedelta(days=days)
    delete_audit_records_in_batches(UserLoginLog.objects.filter(datetime__lt=expired_day))


def clean_operation_log_period():
    now = timezone.now()
    days = get_log_keep_day('OPERATE_LOG_KEEP_DAYS')
    expired_day = now - datetime.timedelta(days=days)
    delete_audit_records_in_batches(OperateLog.objects.filter(datetime__lt=expired_day))


def clean_password_change_log_period():
    now = timezone.now()
    days = get_log_keep_day('PASSWORD_CHANGE_LOG_KEEP_DAYS')
    expired_day = now - datetime.timedelta(days=days)
    delete_audit_records_in_batches(PasswordChangeLog.objects.filter(datetime__lt=expired_day))
    logger.info("Clean password change log done")


def clean_activity_log_period():
    now = timezone.now()
    days = get_log_keep_day('ACTIVITY_LOG_KEEP_DAYS')
    expired_day = now - datetime.timedelta(days=days)
    delete_audit_records_in_batches(ActivityLog.objects.filter(datetime__lt=expired_day))


def clean_ftp_log_period():
    now = timezone.now()
    days = get_log_keep_day('FTP_LOG_KEEP_DAYS')
    expired_day = now - datetime.timedelta(days=days)
    file_store_dir = safe_join(default_storage.base_location, FTPLog.upload_to)
    delete_audit_records_in_batches(FTPLog.objects.filter(date_start__lt=expired_day))
    find_and_delete_files(file_store_dir, mtime_days=days)
    find_and_delete_empty_dirs(file_store_dir)
    logger.info("Clean FTP file done")


def clean_celery_tasks_period() -> None:
    logger.debug("Start clean celery task history")
    expire_days = get_log_keep_day('TASK_LOG_KEEP_DAYS')
    days_ago = timezone.now() - timezone.timedelta(days=expire_days)
    tasks = CeleryTaskExecution.objects.filter(date_start__lt=days_ago)
    delete_audit_records_in_batches(tasks)
    # A queued task has no start time. Keep it for the retention window and
    # lock expired candidates while the deletion collector processes each page.
    tasks = CeleryTaskExecution.objects.select_for_update().filter(
        date_start__isnull=True, date_published__lt=days_ago,
    )
    delete_audit_records_in_batches(tasks)
    find_and_delete_files(settings.CELERY_LOG_DIR, name_pattern="*.log", mtime_days=expire_days)
    if os.path.isdir(settings.ANSIBLE_LOG_DIR):
        find_and_delete_files(
            settings.ANSIBLE_LOG_DIR,
            name_pattern="*.log",
            mtime_days=expire_days,
        )
    celery_log_path = safe_join(settings.LOG_DIR, 'celery.log')
    truncate_file(celery_log_path)


def batch_delete(queryset, batch_size=3000):
    model = queryset.model
    count = queryset.count()
    with transaction.atomic():
        for _ in range(0, count, batch_size):
            pks = queryset[:batch_size].values_list('id', flat=True)
            model.objects.filter(id__in=list(pks)).delete()


def delete_expired_commands_by_day(keep_days, direct_delete_limit=10000, batch_size=3000):
    ''' Delete expired commands by day. '''
    expire_timestamp = (timezone.now() - timezone.timedelta(days=keep_days)).timestamp()
    expired_queryset = Command.objects.order_by().filter(timestamp__lt=expire_timestamp)
    min_timestamp = expired_queryset.aggregate(min_ts=Min('timestamp')).get('min_ts')
    if min_timestamp is None:
        return
    logger.info('Min date for expired commands: %s', datetime.datetime.fromtimestamp(min_timestamp))

    tz = timezone.get_current_timezone()
    current_day = datetime.datetime.fromtimestamp(min_timestamp, tz=tz).date()
    expire_datetime = datetime.datetime.fromtimestamp(expire_timestamp, tz=tz)
    expire_day = expire_datetime.date()
    logger.info('Start clean expired session command by day, expire day: %s', expire_day)

    while current_day <= expire_day:
        day_start = datetime.datetime.combine(current_day, datetime.time.min, tzinfo=tz)
        next_day = day_start + datetime.timedelta(days=1)

        day_start_ts = day_start.timestamp()
        day_end_ts = min(next_day.timestamp(), expire_timestamp)
        if day_start_ts >= day_end_ts:
            current_day += datetime.timedelta(days=1)
            continue

        logger.info('Clean session command for day: %s', current_day)
        day_queryset = Command.objects.order_by().filter(timestamp__gte=day_start_ts, timestamp__lt=day_end_ts)
        day_count = day_queryset.count()
        logger.info('Start clean session command for %s, count=%s', current_day, day_count)
        if day_count == 0:
            current_day += datetime.timedelta(days=1)
            continue

        if day_count <= direct_delete_limit:
            logger.info('Direct delete session command for %s, count=%s', current_day, day_count)
            day_queryset.delete()
        else:
            logger.info('Batch delete session command for %s, count=%s', current_day, day_count)
            batch_delete(day_queryset, batch_size=batch_size)

        logger.info(
            "Clean session command done for %s, count=%s, mode=%s",
            current_day,
            day_count,
            'direct' if day_count <= direct_delete_limit else 'batch',
        )
        current_day += datetime.timedelta(days=1)


def remove_files_by_days(root_path, days, file_types=None):
    if file_types is None:
        file_types = ['.json', '.tar', '.gz', '.mp4']
    expire_date = timezone.now() - timezone.timedelta(days=days)
    timestamp = expire_date.timestamp()
    for root, dirs, files in os.walk(root_path):
        rm_files = []
        for file in files:
            if any(file.endswith(file_type) for file_type in file_types):
                file_path = os.path.join(root, file)
                if os.path.getmtime(file_path) <= timestamp:
                    rm_files.append(file_path)
        for file in rm_files:
            try:
                os.remove(file)
            except Exception as e:
                logger.error(f"Remove file {file} error: {e}")


def clean_expired_agent_sessions(expire_date, batch_size=100):
    sessions = AgentSession.objects.filter(
        Q(date_closed__lt=expire_date)
        | Q(date_closed__isnull=True, date_expires__lt=expire_date),
    ).exclude(
        terminal_session_id__in=Session.objects.filter(is_finished=False).values('pk'),
    ).order_by('pk')
    last_pk = None
    while True:
        page = sessions if last_pk is None else sessions.filter(pk__gt=last_pk)
        pks = list(page.values_list('pk', flat=True)[:batch_size])
        if not pks:
            break
        for pk in pks:
            with transaction.atomic():
                session = sessions.select_for_update().filter(pk=pk).first()
                if session is None:
                    continue
                actions = AgentAction.objects.filter(session=session)
                # Serialize late evidence without loading request/result JSON.
                for _action_id in (
                    actions.select_for_update()
                    .values_list('pk', flat=True)
                    .iterator(chunk_size=batch_size)
                ):
                    pass
                events = AgentEvent.objects.filter(action__session=session)
                recent_actions = actions.filter(
                    Q(date_created__gte=expire_date) | Q(date_started__gte=expire_date)
                    | Q(date_finished__gte=expire_date),
                )
                if (
                    recent_actions.exists()
                    or actions.filter(interactive_session__is_finished=False).exists()
                    or events.filter(date_received__gte=expire_date).exists()
                ):
                    continue
                delete_audit_records_in_batches(events, batch_size=batch_size)
                delete_audit_records_in_batches(actions, batch_size=batch_size)
                session.delete()
        last_pk = pks[-1]


@tmp_to_root_org()
def clean_expired_ai_conversations(expire_date: datetime.datetime, batch_size: int = 100) -> None:
    expired = (
        AuditConversation.objects.filter(date_updated__lt=expire_date)
        .exclude(messages__date_created__gte=expire_date)
        .order_by('date_created', 'pk')
    )
    while True:
        with transaction.atomic():
            # Serialize each batch with Kael commits without modifying the runtime journal.
            RuntimeStore.objects.select_for_update().filter(key=RUNTIME_STORE_KEY).first()
            ids = list(expired.select_for_update().values_list('pk', flat=True)[:batch_size])
            if not ids:
                return
            delete_audit_records_in_batches(AuditMessage.objects.filter(conversation_id__in=ids))
            AuditConversation.objects.filter(pk__in=ids).delete()


def clean_expired_session_period() -> None:
    logger.info("Start clean expired session record, commands and replay")
    days = get_log_keep_day('TERMINAL_SESSION_KEEP_DURATION')

    expire_date = timezone.now() - timezone.timedelta(days=days)
    clean_expired_agent_sessions(expire_date)
    clean_expired_ai_conversations(expire_date)
    expired_sessions = Session.objects.filter(date_start__lt=expire_date)

    logger.info("Start clean session item")
    batch_delete(expired_sessions)
    logger.info("Clean session item done")

    logger.info("Start clean session command")
    delete_expired_commands_by_day(keep_days=days)
    logger.info("Clean session command done")

    logger.info("Start clean session replay")
    replay_dir = safe_join(default_storage.base_location, 'replay')
    remove_files_by_days(replay_dir, days)
    logger.info("Clean session replay files done")

    find_and_delete_empty_dirs(replay_dir)
    logger.info("Clean session replay done")


@shared_task(
    verbose_name=_('Clean audits session task log'),
    description=_(
        """Since the system generates login logs, operation logs, file upload logs, activity 
        logs, Celery execution logs, session recordings, command records, and password change 
        logs, it will perform cleanup of records that exceed the time limit according to the 
        'Tasks - Regular clean-up' in the system settings at 2 a.m daily"""
    )
)
@register_as_period_task(crontab=CRONTAB_AT_AM_TWO)
def clean_audits_log_period():
    print("Start clean audit session task log")
    with tmp_to_root_org():
        clean_login_log_period()
        clean_operation_log_period()
        clean_ftp_log_period()
        clean_activity_log_period()
        clean_celery_tasks_period()
        clean_expired_session_period()
        clean_password_change_log_period()


@shared_task(
    verbose_name=_('Upload FTP file to external storage'),
    description=_(
        """If SERVER_REPLAY_STORAGE is configured, files uploaded through file management will be 
        synchronized to external storage"""
    )
)
def upload_ftp_file_to_external_storage(ftp_log_id, file_name):
    logger.info(f'Start upload FTP file record to external storage: {ftp_log_id} - {file_name}')
    with tmp_to_root_org():
        ftp_log = FTPLog.objects.filter(id=ftp_log_id).first()
    if not ftp_log:
        logger.error(f'FTP db item not found: {ftp_log_id}')
        return
    ftp_storage = FTPFileStorageHandler(ftp_log)
    local_path, url = ftp_storage.find_local()
    if not local_path:
        logger.error(f'FTP file record not found, may be upload error. file name: {file_name}')
        return
    abs_path = default_storage.path(local_path)
    ok, err = server_replay_storage.upload(abs_path, ftp_log.filepath)
    if not ok:
        logger.error(f'Session file record upload to external error: {err}')
        return
    try:
        default_storage.delete(local_path)
    except:
        pass
    return
