# -*- coding: utf-8 -*-
#

import datetime
import os
import tempfile
from collections.abc import Callable, Iterable
from itertools import chain
from pathlib import Path
from uuid import UUID

from celery import Task as CeleryTask, shared_task, signals
from celery.exceptions import Ignore
from celery.utils.log import get_task_logger
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy as _

from common.storage.replay import ReplayStorageHandler, SessionPartReplayStorageHandler
from notifications.webhooks import triggers
from ops.celery.decorator import (
    register_as_period_task, after_app_ready_start, cancellable_task)
from ops.celery.task_logging import TaskLog
from orgs.utils import tmp_to_builtin_org
from orgs.utils import tmp_to_root_org
from .backends import server_replay_storage
from .const import ReplayStorageType, CommandStorageType
from .models import (
    Status, Session, Task, AppletHostDeployment,
    AppProviderDeployment, ReplayStorage, CommandStorage
)
from .notifications import StorageConnectivityMessage
from .utils.replay_signature import matches_replay_manifest

CACHE_REFRESH_INTERVAL = 10
ORPHAN_SESSION_BATCH_SIZE = 500
RUNNING = False
logger = get_task_logger(__name__)


class AppProviderDeploymentError(RuntimeError):
    """Deployment failure whose details are already included in the task log."""


@shared_task(
    verbose_name=_('Periodic delete terminal status'),
    description=_("Unused")
)
@register_as_period_task(interval=3600)
@after_app_ready_start
def delete_terminal_status_period():
    logger.info(gettext('Checking terminal status records older than %(days)s days.'), {'days': 7})
    yesterday = timezone.now() - datetime.timedelta(days=7)
    expired = Status.objects.filter(date_created__lt=yesterday)
    checked = expired.count()
    _, deleted = expired.delete()
    logger.info(gettext('Expired records matched: %(checked)s; deleted: %(deleted)s.'), {
        'checked': checked, 'deleted': deleted.get(Status._meta.label, 0),
    })
    if not checked:
        logger.info(gettext('Nothing to clean: no records exceeded the retention period.'))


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
def clean_orphan_session() -> None:
    logger.info(gettext('Checking unfinished sessions; active sessions will be kept.'))
    first_heartbeat_cutoff = timezone.now() - datetime.timedelta(minutes=3)
    sessions = Session.get_active_sessions().order_by('pk').values_list('pk', 'date_start')
    page = sessions
    checked = finished = active = finished_tasks = 0
    while batch := list(page[:ORPHAN_SESSION_BATCH_SIZE]):
        page = sessions.filter(pk__gt=batch[-1][0])
        checked += len(batch)
        ids = [pk for pk, _ in batch]
        finished_tasks += Task.objects.filter(args__in=[str(pk) for pk in ids], is_finished=False).update(
            is_finished=True, date_finished=timezone.now()
        )
        live = Session.get_session_ids_with_heartbeat(ids)
        active += len(live)
        for pk, date_start in batch:
            if pk in live:
                continue
            if date_start > first_heartbeat_cutoff:
                logger.debug('Skipping new session %s while waiting for its first heartbeat', pk)
                continue
            # Another cleanup, terminal completion or heartbeat may have arrived since the batch read.
            with transaction.atomic():
                session = Session.objects.select_for_update().filter(
                    pk=pk, is_finished=False, date_start__lte=first_heartbeat_cutoff,
                ).first()
                if session is None:
                    continue
                if session.is_active():
                    active += 1
                    continue
                session.is_finished = True
                session.date_end = timezone.now()
                session.save(update_fields=['is_finished', 'date_end'])
                triggers.session_finished(session)
                finished += 1
    logger.info(gettext(
        'Sessions checked: %(checked)s; marked finished: %(finished)s; '
        'skipped because still active: %(active)s; related tasks marked finished: %(tasks)s.'
    ), {'checked': checked, 'finished': finished, 'active': active, 'tasks': finished_tasks})
    if not checked:
        logger.info(gettext('Nothing to process: no unfinished sessions.'))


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


def _upload_replay_file(path: str, remote: str) -> None:
    ok, err = server_replay_storage.upload(path, remote)
    if not ok:
        raise OSError(f'Cannot upload replay file {remote}: {err}')


def _manifest_was_published(snapshot: Path, remote: str) -> bool:
    # A timeout can mean that only the response was lost. Never roll back
    # a signature when the new manifest is already visible or cannot be read.
    if not server_replay_storage.exists_strict(remote):
        return False
    current = str(snapshot.parent / 'current.json')
    ok, err = server_replay_storage.download(remote, current)
    if not ok:
        raise OSError(f'Cannot check published replay manifest {remote}: {err}')
    content, _ = SessionPartReplayStorageHandler.read_manifest(current)
    return content == snapshot.read_bytes()


def _publish_signed_pair(snapshot: Path, remote: str) -> None:
    # Object stores replace one object at a time. Preserve the old signature
    # before writing either object, and don't treat a failed probe as absence.
    previous = str(snapshot.parent / 'previous.sig')
    remote_sig = remote + '.sig'
    replacing = server_replay_storage.exists_strict(remote_sig)
    if replacing:
        ok, err = server_replay_storage.download(remote_sig, previous)
        if not ok:
            raise OSError(f'Cannot preserve replay signature {remote_sig}: {err}')
        SessionPartReplayStorageHandler.read_signature_file(previous)
    signature_uploaded = False
    try:
        _upload_replay_file(str(snapshot.with_suffix('.sig')), remote_sig)
        signature_uploaded = True
        _upload_replay_file(str(snapshot), remote + '.json')
    except Exception:
        if signature_uploaded and _manifest_was_published(snapshot, remote + '.json'):
            return
        if replacing:
            _upload_replay_file(previous, remote_sig)
        elif signature_uploaded:
            ok, err = server_replay_storage.delete(remote_sig)
            if not ok:
                raise OSError(f'Cannot remove unpublished replay signature {remote_sig}: {err}')
        raise


def _publish_replay_metadata(local: str, remote: str, raw: bytes, sig: bytes | None) -> None:
    # Downloads may refill the playback cache at any time. Publish exactly
    # the bytes checked under the session lock, including for old queued tasks.
    cache = os.path.join(Session.upload_to, remote)
    suffixes = ('.json', '.sig') if sig is not None else ('.json',)
    with tempfile.TemporaryDirectory(dir=os.path.dirname(default_storage.path(local))) as directory:
        snapshot = Path(directory, 'manifest.json')
        snapshot.write_bytes(raw)
        if sig is not None:
            snapshot.with_suffix('.sig').write_bytes(sig)
        try:
            if sig is None:
                _upload_replay_file(str(snapshot), remote + '.json')
            else:
                _publish_signed_pair(snapshot, remote)
        except Exception as exc:
            # Keep first-time uploads playable during an outage. Never move
            # the only retry copy or overwrite a previously cached recording.
            if local != cache and not default_storage.exists(cache + '.json'):
                for suffix in reversed(suffixes):
                    os.replace(snapshot.with_suffix(suffix), default_storage.path(cache + suffix))
            raise OSError('Recording metadata transfer failed') from exc

    # Invalidate the playback cache before releasing the staged upload.
    for suffix in suffixes:
        default_storage.delete(cache + suffix)
    if local != cache:
        for suffix in suffixes:
            default_storage.delete(local + suffix)


def _signed_replay_exists(local: str, remote: str) -> bool:
    # An older component can finish after a signed upload, even on an empty
    # playback cache. A failed lookup must never authorize a legacy write.
    if default_storage.exists(local + '.sig') or default_storage.exists(os.path.join(Session.upload_to, remote + '.sig')):
        return True
    try:
        return server_replay_storage.exists_strict(remote + '.sig')
    except Exception as exc:
        raise OSError('Cannot check existing replay signature') from exc


def _offload_replay_metadata(session_id: str, local_path: str, remote_path: str) -> None:
    local = os.path.splitext(local_path)[0]
    remote = os.path.splitext(remote_path)[0]
    manifest = local + '.json'
    signature = local + '.sig'
    sig = None
    try:
        raw, data = SessionPartReplayStorageHandler.read_manifest(default_storage.path(manifest))
        if 'signature_version' in data:
            sig = SessionPartReplayStorageHandler.read_signature_file(default_storage.path(signature))
            if data.get('id') != session_id or not matches_replay_manifest(session_id, raw, sig):
                logger.warning('Waiting for matching recording metadata for session %s', session_id)
                return
    except FileNotFoundError:
        return  # Waiting for the other file, or the pair was already transferred.
    except (ValueError, RecursionError):
        logger.exception('Cannot prepare recording metadata for session %s', session_id)
        return
    if sig is None and _signed_replay_exists(local, remote):
        logger.warning('Refusing unsigned replacement of signed recording for session %s', session_id)
        return
    try:
        _publish_replay_metadata(local, remote, raw, sig)
    finally:
        # Invalidate in-flight downloads before releasing the publication lock,
        # even if a failed transfer installed a local playback copy.
        Session.invalidate_replay_metadata(session_id)


@shared_task(
    verbose_name=_('Upload session replay part file to external storage'),
    description=_(
        """If SERVER_REPLAY_STORAGE is configured in the config.txt, session commands and 
        recordings will be uploaded to external storage"""
    ))
def upload_session_replay_file_to_external_storage(session_id: str, local_path: str, remote_path: str) -> None:
    if Session.is_replay_metadata(session_id, remote_path):
        # Both files enqueue a task. Serialize only the metadata, never the media parts.
        try:
            with Session.replay_metadata_lock(session_id):
                _offload_replay_metadata(session_id, local_path, remote_path)
        except BlockingIOError as exc:
            raise upload_session_replay_file_to_external_storage.retry(exc=exc, countdown=5, max_retries=3)
        except OSError as exc:
            raise upload_session_replay_file_to_external_storage.retry(
                args=(session_id, local_path, remote_path), exc=exc, countdown=30, max_retries=3,
            )
        return
    try:
        _upload_replay_file(default_storage.path(local_path), remote_path)
        default_storage.delete(local_path)
    except Exception:
        logger.exception('Retaining local replay after transfer failure: %s', local_path)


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
    verbose_name=_('Run app provider deployment'),
    activity_callback=lambda self, did, *args, **kwargs: ([did],),
    description=_('Deploy the Panda runtime on an application provider host'),
    soft_time_limit=1860, time_limit=1920,
    throws=(AppProviderDeploymentError,),
)
def run_app_provider_deployment(did: UUID | str) -> None:
    _run_app_provider_deployment(did, gettext('Application provider deployment failed; see the Ansible task log'))


@shared_task(
    base=CeleryTask,
    verbose_name=_('Publish virtual app'),
    activity_callback=lambda self, did, *args, **kwargs: ([did],),
    description=_('Publish a virtual app on an application provider'),
    soft_time_limit=1860, time_limit=1920,
    throws=(AppProviderDeploymentError,),
)
def publish_virtual_app(did: UUID | str) -> None:
    _run_app_provider_deployment(did, gettext('Virtual app publication failed. Check the task log for details.'))


def _run_app_provider_deployment(did: UUID | str, failure_message: str) -> None:
    with tmp_to_builtin_org(system=1):
        claimed = AppProviderDeployment.objects.filter(pk=did, status='pending').update(
            status='running', date_start=timezone.now(), date_updated=timezone.now(),
        )
        if not claimed:
            return
        deployment = AppProviderDeployment.objects.get(id=did)
        deployment.start()
        if deployment.status != 'success':
            raise AppProviderDeploymentError(failure_message)


@shared_task(
    verbose_name=_('Publish all virtual apps'),
    activity_callback=lambda self, ids, *args, **kwargs: (ids,),
    description=_('Publish all virtual applications on an application provider'),
    throws=(AppProviderDeploymentError,),
)
def run_app_provider_deployments(ids: list[str]) -> None:
    with tmp_to_builtin_org(system=1):
        deployments = AppProviderDeployment.objects.filter(id__in=ids).select_related(
            'provider', 'publication', 'publication__app'
        )
        deployments_by_id = {str(item.id): item for item in deployments}
        failed = []
        for deployment_id in ids:
            deployment = deployments_by_id.get(str(deployment_id))
            if not deployment:
                continue
            claimed = AppProviderDeployment.objects.filter(pk=deployment.pk, status='pending').update(
                status='running', date_start=timezone.now(), date_updated=timezone.now(),
            )
            if not claimed:
                continue
            deployment.start()
            if deployment.status != 'success':
                failed.append(str(deployment.pk))
        if failed:
            raise AppProviderDeploymentError(
                gettext('Virtual app publication failed for deployments: %(ids)s') % {'ids': ', '.join(failed)}
            )


def _run_applet_deployments(
    task: CeleryTask, ids: Iterable[str | UUID], applet_id: str | UUID, operation: Callable[..., None],
) -> None:
    from celery.worker import state as worker_state

    task_id = task.request.id

    def stop_requested() -> bool:
        return task_id in worker_state.revoked

    with tmp_to_builtin_org(system=1), cancellable_task():
        for did in ids:
            if stop_requested():
                break
            deployment = AppletHostDeployment.objects.get(id=did)
            operation(deployment, applet_id, cancel_callback=stop_requested)
            if deployment.status == 'canceled' and stop_requested():
                break
        else:
            return

        if task_id is None:
            return
        AppletHostDeployment.objects.filter(task=task_id, status='pending').update(
            status='canceled', date_finished=timezone.now(),
        )
    task.backend.mark_as_revoked(task_id, 'Task revoked', request=task.request)
    signals.task_revoked.send(sender=task, request=task.request, terminated=False, signum=None, expired=False)
    raise Ignore()


@shared_task(
    bind=True, verbose_name=_('Install applet'),
    activity_callback=lambda self, ids, applet_id, *args, **kwargs: (ids,),
    description=_(
        """When the 'Deploy' button is clicked in the 'Remote Application' section of the remote 
        application publisher details page, this task will be executed"""
    )
)
def run_applet_host_deployment_install_applet(self, ids, applet_id):
    _run_applet_deployments(self, ids, applet_id, AppletHostDeployment.install_applet)


@shared_task(
    bind=True, verbose_name=_('Uninstall applet'),
    activity_callback=lambda self, ids, applet_id, *args, **kwargs: (ids,),
    description=_(
        """When the 'Uninstall' button is clicked in the 'Remote Application' section of the 
        remote application publisher details page, this task will be executed"""
    )
)
def run_applet_host_deployment_uninstall_applet(self, ids, applet_id):
    _run_applet_deployments(self, ids, applet_id, AppletHostDeployment.uninstall_applet)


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
    with TaskLog(logger, gettext('Check command replay storage connectivity')) as log:
        errors = []
        failed_storages = []
        replays = ReplayStorage.objects.exclude(
            type__in=[ReplayStorageType.server, ReplayStorageType.null]
        )
        commands = CommandStorage.objects.exclude(
            type__in=[CommandStorageType.server, CommandStorageType.null]
        )

        for instance in chain(replays, commands):
            log.checked += 1
            msg = None
            try:
                is_valid = instance.is_valid()
            except Exception as e:
                is_valid = False
                # Notification content is rendered in each recipient's language.
                msg = format_lazy(_('Test failure: {error}'), error=str(e))
            if is_valid:
                log.processed += 1
                continue
            log.fail(gettext('Storage connectivity or credential validation failed.'))
            logger.warning(gettext('Storage check failed: %(name)s (%(type)s).'), {
                'name': instance.name, 'type': instance.get_type_display(),
            })
            failed_storages.append((instance, msg or _("Test failure: Account invalid")))
            errors.append({
                'msg': msg or _("Test failure: Account invalid"),
                'type': instance.get_type_display(),
                'name': instance.name
            })

        if not errors:
            return

        StorageConnectivityMessage(errors).publish_async()
        for storage, error in failed_storages:
            triggers.storage_connectivity_failed(storage, error)
        log.metric(gettext('Alert notifications queued'), 1)
