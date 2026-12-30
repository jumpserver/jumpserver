"""Execution side of the job tasks. Publishers only need their declarations."""
from uuid import UUID

from celery import current_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import transaction

from common.utils import get_logger, get_object_or_none
from orgs.utils import tmp_to_org, tmp_to_root_org
from .const import JobRunAs, JobTrigger, Types
from .job_hooks import JobEvent, dispatch_job_event
from .job_schedule import get_schedule_block_reason, pause_job_schedule, schedule_parameters
from rest_framework.exceptions import ValidationError

from .models import JobTemplate, JobExecution
from .revisions import resolve_run_revisions

logger = get_logger(__file__)


def _run_ops_job_execution(execution: JobExecution) -> None:
    try:
        with tmp_to_org(execution.org):
            execution.start()
    except SoftTimeLimitExceeded:
        execution.set_error('Run timeout')
        logger.error("Run adhoc timeout")
    except Exception as e:
        execution.set_error(e)
        logger.error("Start adhoc execution error: {}".format(e))


def run_scheduled_job(job_id: str | UUID) -> None:
    execution = _prepare_scheduled_execution(job_id)
    if execution is not None:
        _run_ops_job_execution(execution)


@transaction.atomic
def _prepare_scheduled_execution(job_id: str | UUID, *, published_id: str | None = None) -> JobExecution | None:
    # Serialize creation only. Distinct dispatches can run concurrently after commit.
    with tmp_to_root_org():
        job = JobTemplate.objects.select_for_update().filter(pk=job_id).first()
        message_id = published_id or (current_task.request.id if current_task else None)
        queued = None
        if message_id:
            queued = JobExecution.objects.select_for_update().filter(
                job_template=job, trigger=JobTrigger.scheduled, task_id=message_id,
            ).first()
            if queued and (published_id or queued.date_start or queued.is_finished or str(queued.pk) != message_id):
                # Older deliveries created the row inside the worker with an independent id.
                return None
    if not job:
        if queued:
            with tmp_to_org(queued.org):
                queued.set_error('Scheduled job deleted', cancelled=True)
        return None
    with tmp_to_org(job.org):
        enabled = job.is_periodic and (settings.SECURITY_COMMAND_EXECUTION or job.type == Types.upload_file)
        reason = get_schedule_block_reason(job) if enabled else None
        if reason:
            pause_job_schedule(job, reason)
        if not enabled or reason:
            if queued:
                queued.set_error(reason or 'Schedule disabled', cancelled=True)
            return None
        if queued:
            owner = None if job.run_as == JobRunAs.system else job.effective_owner
            if queued.workspace_id != job.workspace_id or queued.creator_id != getattr(owner, 'pk', None):
                queued.set_error('Scheduled job identity changed', cancelled=True)
                return None
            try:
                queued.check_login_asset_acls()
            except Exception as e:
                queued.set_error(e)
                return None
            return queued
        execution = None
        try:
            # Scheduled runs only run published revisions.
            revisions = resolve_run_revisions(job)
            execution = job.create_execution(
                creator=job.effective_owner, trigger=JobTrigger.scheduled, as_system=job.run_as == JobRunAs.system,
                revisions=revisions, published_id=published_id,
            )
            if not published_id:
                execution.set_celery_id()
            execution.parameters, secrets = schedule_parameters(job, revisions)
            execution.secret_parameters = secrets or None
            execution.save(update_fields=['task_id', 'parameters', 'secret_parameters'])
        except ValidationError as exc:
            messages = exc.detail.values() if isinstance(exc.detail, dict) else exc.detail
            reason = ' '.join(map(str, messages))
            if execution is not None:
                execution.set_error(reason)
            pause_job_schedule(job, reason)
            return None
        try:
            execution.check_login_asset_acls()
        except Exception as e:
            execution.set_error(e)
            logger.error("Start adhoc execution error: {}".format(e))
            return None
        dispatch_job_event(execution, JobEvent.accepted)
        return execution


def run_existing_execution(execution_id: str | UUID) -> None:
    with tmp_to_root_org():
        execution = get_object_or_none(JobExecution, id=execution_id)
    if not execution:
        logger.error("Did not get the execution: {}".format(execution_id))
        return
    if execution.date_start or execution.is_finished:
        return
    if not settings.SECURITY_COMMAND_EXECUTION and execution.job_type != Types.upload_file:
        with tmp_to_org(execution.org):
            execution.set_error('Command execution disabled')
        return
    _run_ops_job_execution(execution)
