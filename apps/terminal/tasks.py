# -*- coding: utf-8 -*-
#

import datetime
from itertools import chain

from celery import shared_task
from celery.utils.log import get_task_logger
from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from common.storage.replay import ReplayStorageHandler
from ops.celery.decorator import (
    register_as_period_task, after_app_ready_start)
from orgs.utils import tmp_to_builtin_org
from orgs.utils import tmp_to_root_org
from .backends import server_replay_storage
from .const import ReplayStorageType, CommandStorageType
from .models import (
    Status, Session, Task, AppletHostDeployment,
    AppletHost, ReplayStorage, CommandStorage
)
from .notifications import StorageConnectivityMessage

CACHE_REFRESH_INTERVAL = 10
RUNNING = False
logger = get_task_logger(__name__)
_DELAYED_CMD_AMOUNT_CACHE_KEY = 'TERMINAL_USE_DELAYED_SESSION_CMD_AMOUNT'
_SCHEDULE_CMD_AMOUNT_KEY = 'TERMINAL_SCHEDULE_SESSION_CMD_AMOUNT_{}'


def use_delayed_session_command_amount():
    """
    External command storages (e.g. Elasticsearch) may lag behind session finish.
    Keep the original sync path when only server/null storages are configured.
    """
    cached = cache.get(_DELAYED_CMD_AMOUNT_CACHE_KEY)
    if cached is not None:
        return cached
    enabled = CommandStorage.objects.exclude(
        type__in=[CommandStorageType.server, CommandStorageType.null]
    ).exists()
    cache.set(_DELAYED_CMD_AMOUNT_CACHE_KEY, enabled, 60)
    return enabled


def schedule_update_session_command_amount(session_id, countdown=None, retry=0):
    if countdown is None:
        countdown = getattr(settings, 'SESSION_COMMAND_AMOUNT_DELAY', 5)
    countdown = max(int(countdown), 0)
    retry = int(retry or 0)

    if retry == 0:
        retry_delay = getattr(settings, 'SESSION_COMMAND_AMOUNT_RETRY_DELAY', 10)
        cache_key = _SCHEDULE_CMD_AMOUNT_KEY.format(session_id)
        timeout = countdown + max(int(retry_delay), 0) + 5
        if not cache.add(cache_key, 1, timeout=max(timeout, 5)):
            return

    update_session_command_amount.apply_async(
        args=(str(session_id), retry),
        countdown=countdown,
    )


@shared_task(
    verbose_name=_('Update session command amount'),
    description=_(
        """Recount command amount for a finished session after a short delay, so external 
        command storages such as Elasticsearch have time to become searchable"""
    )
)
@tmp_to_root_org()
def update_session_command_amount(session_id, retry=0):
    session = Session.objects.filter(id=session_id, is_finished=True).first()
    if not session or session.cmd_amount > 0:
        return

    amount = session.compute_command_amount()
    Session.objects.filter(id=session.id).update(
        cmd_amount=amount,
        has_command=bool(amount > 0) or session.has_command,
    )
    logger.info(
        'Updated session command amount: session=%s amount=%s retry=%s',
        session_id, amount, retry
    )

    retry = int(retry or 0)
    retry_delay = getattr(settings, 'SESSION_COMMAND_AMOUNT_RETRY_DELAY', 10)
    if amount == 0 and retry < 1 and retry_delay > 0:
        schedule_update_session_command_amount(
            session_id, countdown=retry_delay, retry=retry + 1
        )


@shared_task(
    verbose_name=_('Reconcile session command amount'),
    description=_(
        """Periodically recount command amount for recently finished sessions whose cached 
        amount is still pending (-1) or zero, to correct external storage lag"""
    )
)
@register_as_period_task(interval=600)
@after_app_ready_start
@tmp_to_root_org()
def reconcile_session_command_amount():
    if not use_delayed_session_command_amount():
        return

    hours = getattr(settings, 'SESSION_COMMAND_AMOUNT_RECONCILE_HOURS', 24)
    since = timezone.now() - datetime.timedelta(hours=max(int(hours), 1))
    queryset = Session.objects.filter(
        is_finished=True,
        date_end__gte=since,
        cmd_amount__lte=0,
    ).only('id', 'cmd_amount', 'has_command')

    updated = 0
    for session in queryset.iterator(chunk_size=200):
        amount = session.compute_command_amount()
        if amount == session.cmd_amount:
            continue
        Session.objects.filter(id=session.id).update(
            cmd_amount=amount,
            has_command=bool(amount > 0) or session.has_command,
        )
        updated += 1

    if updated:
        logger.info('Reconciled session command amount: updated=%s', updated)


@shared_task(
    verbose_name=_('Periodic delete terminal status'),
    description=_("Unused")
)
@register_as_period_task(interval=3600)
@after_app_ready_start
def delete_terminal_status_period():
    yesterday = timezone.now() - datetime.timedelta(days=7)
    Status.objects.filter(date_created__lt=yesterday).delete()


@shared_task(
    verbose_name=_('Clean orphan session'),
    description=_(
        """Check every 10 minutes for asset connection sessions that have been inactive for 3 
        minutes and mark these sessions as completed"""
    )
)
@register_as_period_task(interval=600)
@after_app_ready_start
@tmp_to_root_org()
def clean_orphan_session():
    active_sessions = Session.objects.filter(is_finished=False)
    for session in active_sessions:
        # finished task
        Task.objects.filter(args=str(session.id), is_finished=False).update(
            is_finished=True, date_finished=timezone.now()
        )
        # finished session
        if session.is_active():
            continue
        session.is_finished = True
        session.date_end = timezone.now()
        session.save()


@shared_task(
    verbose_name=_('Upload session replay to external storage'),
    description=_(
        """If SERVER_REPLAY_STORAGE is configured in the config.txt, session commands and 
        recordings will be uploaded to external storage"""
    )
)
def upload_session_replay_to_external_storage(session_id):
    logger.info(f'Start upload session to external storage: {session_id}')
    session = Session.objects.filter(id=session_id).first()
    if not session:
        logger.error(f'Session db item not found: {session_id}')
        return

    replay_storage = ReplayStorageHandler(session)
    local_path, url = replay_storage.find_local()
    if not local_path:
        logger.error(f'Session replay not found, may be upload error: {local_path}')
        return

    abs_path = default_storage.path(local_path)
    remote_path = session.get_relative_path_by_local_path(abs_path)
    ok, err = server_replay_storage.upload(abs_path, remote_path)
    if not ok:
        logger.error(f'Session replay upload to external error: {err}')
        return

    try:
        default_storage.delete(local_path)
    except:
        pass
    return


@shared_task(
    verbose_name=_('Upload session replay part file to external storage'),
    description=_(
        """If SERVER_REPLAY_STORAGE is configured in the config.txt, session commands and 
        recordings will be uploaded to external storage"""
    ))
def upload_session_replay_file_to_external_storage(session_id, local_path, remote_path):
    abs_path = default_storage.path(local_path)
    ok, err = server_replay_storage.upload(abs_path, remote_path)
    if not ok:
        logger.error(f'Session replay file {local_path} upload to external error: {err}')
        return

    try:
        default_storage.delete(local_path)
    except:
        pass
    return



@shared_task(
    verbose_name=_('Run applet host deployment'),
    activity_callback=lambda self, did, *args, **kwargs: ([did],),
    description=_(
        """When deploying from the remote application publisher details page, and the 'Deploy' 
        button is clicked, this task will be executed"""
    )
)
def run_applet_host_deployment(did, install_applets):
    with tmp_to_builtin_org(system=1):
        deployment = AppletHostDeployment.objects.get(id=did)
        deployment.start(install_applets=install_applets)


@shared_task(
    verbose_name=_('Install applet'),
    activity_callback=lambda self, ids, applet_id, *args, **kwargs: (ids,),
    description=_(
        """When the 'Deploy' button is clicked in the 'Remote Application' section of the remote 
        application publisher details page, this task will be executed"""
    )
)
def run_applet_host_deployment_install_applet(ids, applet_id):
    with tmp_to_builtin_org(system=1):
        for did in ids:
            deployment = AppletHostDeployment.objects.get(id=did)
            deployment.install_applet(applet_id)


@shared_task(
    verbose_name=_('Uninstall applet'),
    activity_callback=lambda self, ids, applet_id, *args, **kwargs: (ids,),
    description=_(
        """When the 'Uninstall' button is clicked in the 'Remote Application' section of the 
        remote application publisher details page, this task will be executed"""
    )
)
def run_applet_host_deployment_uninstall_applet(ids, applet_id):
    with tmp_to_builtin_org(system=1):
        for did in ids:
            deployment = AppletHostDeployment.objects.get(id=did)
            deployment.uninstall_applet(applet_id)


@shared_task(
    verbose_name=_('Generate applet host accounts'),
    activity_callback=lambda self, host_id, *args, **kwargs: ([host_id],),
    description=_(
        """When a remote publishing server is created and an account needs to be created 
        automatically, this task will be executed"""
    )
)
def applet_host_generate_accounts(host_id):
    applet_host = AppletHost.objects.filter(id=host_id).first()
    if not applet_host:
        return

    with tmp_to_builtin_org(system=1):
        applet_host.generate_accounts()


@shared_task(
    verbose_name=_('Check command replay storage connectivity'),
    description=_(
        """Check every day at midnight whether the external storage for commands and recordings 
        is accessible. If it is not accessible, send a notification to the recipients specified 
        in 'System Settings - Notifications - Subscription - Storage - Connectivity'"""
    )
)
@register_as_period_task(crontab='0 0 * * *')
@tmp_to_root_org()
def check_command_replay_storage_connectivity():
    errors = []
    replays = ReplayStorage.objects.exclude(
        type__in=[ReplayStorageType.server, ReplayStorageType.null]
    )
    commands = CommandStorage.objects.exclude(
        type__in=[CommandStorageType.server, CommandStorageType.null]
    )

    for instance in chain(replays, commands):
        msg = None
        try:
            is_valid = instance.is_valid()
        except Exception as e:
            is_valid = False
            msg = _("Test failure: {}".format(str(e)))
        if is_valid:
            continue
        errors.append({
            'msg': msg or _("Test failure: Account invalid"),
            'type': instance.get_type_display(),
            'name': instance.name
        })

    if not errors:
        return

    StorageConnectivityMessage(errors).publish_async()
