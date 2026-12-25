"""Execution side of the job tasks. Publishers only need their declarations."""
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings

from common.utils import get_logger, get_object_or_none
from orgs.utils import tmp_to_org, tmp_to_root_org
from .const import JobRunAs, JobTrigger, Types
from .job_schedule import get_schedule_block_reason, pause_job_schedule
from rest_framework.exceptions import ValidationError

from .models import JobTemplate, JobExecution
from .parameters import resolve_run_parameters
from .revisions import resolve_run_revisions, run_parameter_definitions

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
    with tmp_to_root_org():
        job = get_object_or_none(JobTemplate, id=job_id)
    if not job:
        logger.error("Did not get the execution: {}".format(job_id))
        return
    # Beat may already have queued a message when the schedule was paused.
    if not job.is_periodic:
        return
    if not settings.SECURITY_COMMAND_EXECUTION and job.type != Types.upload_file:
        return
    with tmp_to_org(job.org):
        reason = get_schedule_block_reason(job)
        if reason:
            pause_job_schedule(job, reason)
            return
        try:
            # Scheduled runs only run published revisions.
            revisions = resolve_run_revisions(job)
        except ValidationError as e:
            logger.error('Scheduled job %s was not run: %s', job.id, e.detail)
            return
        if job.run_as == JobRunAs.system:
            execution = job.create_execution(trigger=JobTrigger.scheduled, as_system=True, revisions=revisions)
        else:
            execution = job.create_execution(
                creator=job.effective_owner, trigger=JobTrigger.scheduled, revisions=revisions,
            )
        try:
            # Scheduled runs use the parameter defaults, checked like any other run.
            execution.parameters, secrets = resolve_run_parameters(run_parameter_definitions(job, revisions), {})
            execution.secret_parameters = secrets or None
            execution.set_celery_id()
            execution.save()
            execution.check_login_asset_acls()
        except Exception as e:
            execution.set_error(e)
            logger.error("Start adhoc execution error: {}".format(e))
            return
        _run_ops_job_execution(execution)


def run_existing_execution(execution_id: str | UUID) -> None:
    with tmp_to_root_org():
        execution = get_object_or_none(JobExecution, id=execution_id)
    if not execution:
        logger.error("Did not get the execution: {}".format(execution_id))
        return
    if not settings.SECURITY_COMMAND_EXECUTION and execution.job_template.type != Types.upload_file:
        return
    _run_ops_job_execution(execution)
