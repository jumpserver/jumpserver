"""Identity checks for scheduled job runs.

A scheduled job runs as its owner or, in team workspaces, as System.
When the owner can no longer run the job (disabled, or no longer allowed
to run jobs in the workspace) the schedule is paused and the owner and
the workspace owners are notified. The job is not run as someone else.
"""
from collections.abc import Iterable

from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext
from rest_framework.exceptions import ValidationError

from common.utils import get_logger
from ops.celery.utils import disable_celery_periodic_task
from ops.const import JobRunAs
from ops.models import JobTemplate
from workspaces.const import WorkspaceAction, WorkspaceRole
from workspaces.models import Workspace, WorkspaceMember
from workspaces.utils import has_workspace_perm
from orgs.utils import tmp_to_root_org
from users.models import User

__all__ = [
    'validate_schedule', 'schedule_parameters', 'get_schedule_block_reason', 'pause_job_schedule', 'pause_blocked_schedules', 'get_workspace_owners',
]

logger = get_logger(__file__)


def check_team_identity(team: Workspace, user: User, job: JobTemplate | None, run_as: str, owner: User) -> None:
    can_manage = has_workspace_perm(team, user, WorkspaceAction.manage)
    if run_as == JobRunAs.system and (job is None or job.run_as != JobRunAs.system) and not can_manage:
        raise ValidationError({'run_as': gettext('Only workspace owners can make jobs run as System')})
    current_owner = job.effective_owner if job else None
    if owner != current_owner and owner != user and not can_manage:
        raise ValidationError({'owner': gettext('Only workspace owners can hand jobs to other members')})
    if run_as == JobRunAs.owner and not has_workspace_perm(team, owner, WorkspaceAction.run):
        raise ValidationError({'owner': gettext('The owner must be able to run jobs in the workspace')})


def apply_draft_schedule(job: JobTemplate, user: User | None) -> None:
    """Apply a locked job's schedule in the same transaction as its new revision."""
    plan = job.draft_schedule
    if not plan:
        return
    # A draft can be published by another editor, or restored from an older version.
    if 'run_as' in plan:
        team = job.team_workspace
        owner = User.objects.filter(pk=plan['owner']).first()
        if team is None or user is None or owner is None:
            raise ValidationError({'owner': gettext('The job has no owner')})
        check_team_identity(team, user, job, plan['run_as'], owner)
        job.run_as, job.owner = plan['run_as'], owner
    if not plan['is_periodic']:
        job.schedule_paused_reason = ''
    job.is_periodic = plan['is_periodic'] and not job.schedule_paused_reason
    job.crontab, job.interval = plan['crontab'], plan['interval']
    job.draft_schedule = None
    JobTemplate.objects.filter(pk=job.pk).update(
        is_periodic=job.is_periodic, crontab=job.crontab, interval=job.interval,
        run_as=job.run_as, owner=job.owner_id, schedule_paused_reason=job.schedule_paused_reason,
        draft_schedule=None,
    )


def get_schedule_block_reason(job: JobTemplate) -> str | None:
    """Why the next scheduled run must not start, or None."""
    workspace = job.workspace if job.workspace_id else None
    if workspace is not None and not workspace.is_active:
        return gettext('The workspace {workspace} is disabled').format(workspace=workspace)
    team = job.team_workspace
    if job.run_as == JobRunAs.system:
        if team is None:
            return gettext('Only jobs of team workspaces can run as System')
        return None
    owner = job.effective_owner
    if owner is None:
        return gettext('The job has no owner')
    if not owner.is_valid:
        return gettext('The owner {user} is disabled or expired').format(user=owner)
    if team is not None and not has_workspace_perm(team, owner, WorkspaceAction.run):
        return gettext('The owner {user} can no longer run jobs in the workspace {workspace}').format(
            user=owner, workspace=team,
        )
    return None


def validate_schedule(job: JobTemplate) -> None:
    """Check the published inputs, even if the current draft is different."""
    from ops.revisions import resolve_run_revisions

    reason = get_schedule_block_reason(job)
    if reason:
        raise ValidationError({'detail': reason})
    schedule_parameters(job, resolve_run_revisions(job))


def schedule_parameters(job: JobTemplate, revisions: dict) -> tuple[dict, dict]:
    from ops.credentials import resolve_bindings
    from ops.job_inputs import input_resources
    from ops.parameters import ParameterError, resolve_run_parameters
    from ops.revisions import revision_job, run_parameter_definitions
    from ops.serializers.inventory import check_target_group
    from ops.targets import definition_var_names

    view = revision_job(job, revisions)
    targets = view.get_target_definition()
    check_target_group(targets, view.target_group)
    try:
        parameters, secrets = resolve_run_parameters(run_parameter_definitions(job, revisions), {})
        _, sets, credentials, _ = input_resources(job, revisions)
        resolve_bindings(sets, credentials, workspace_id=job.workspace_id, job_type=view.type,
                         parameter_names=parameters.keys(), target_var_names=definition_var_names(targets))
        return parameters, secrets
    except ParameterError as exc:
        raise ValidationError({'detail': str(exc)}) from exc


def get_workspace_owners(workspace: Workspace) -> list[User]:
    members = WorkspaceMember.objects.filter(workspace=workspace, role=WorkspaceRole.owner)
    users = User.objects.filter(
        Q(id__in=members.values('user_id')) | Q(groups__in=members.values('user_group_id'))
    ).distinct()
    return [user for user in users if user.is_valid]


def notify_schedule_paused(job: JobTemplate, reason: str) -> None:
    from ops.workspace_notifications import JobSchedulePausedMsg

    with tmp_to_root_org():
        if not JobTemplate.objects.filter(id=job.id).exists():
            # Deleted in the same transaction, e.g. with its workspace.
            return
    recipients: dict = {}
    owner = job.effective_owner
    if owner is not None and owner.is_valid and User.objects.filter(pk=owner.pk).exists():
        recipients[owner.id] = owner
    team = job.team_workspace
    if team is not None:
        recipients.update({user.id: user for user in get_workspace_owners(team)})
    for user in recipients.values():
        JobSchedulePausedMsg(user, job, reason).publish_async()


def pause_job_schedule(job: JobTemplate, reason: str) -> None:
    # Update the row directly: pausing is not an edit, so the version stays.
    JobTemplate.objects.filter(id=job.id).update(is_periodic=False, schedule_paused_reason=reason[:512])
    job.is_periodic = False
    job.schedule_paused_reason = reason[:512]
    disable_celery_periodic_task(job.get_register_task()[0])
    logger.warning('Paused the schedule of job %s: %s', job.id, reason)
    transaction.on_commit(lambda: notify_schedule_paused(job, reason))


def pause_blocked_schedules(jobs: Iterable[JobTemplate]) -> list[JobTemplate]:
    """Pause the scheduled jobs whose next run would be blocked."""
    paused = []
    for job in jobs:
        if not job.is_periodic:
            continue
        reason = get_schedule_block_reason(job)
        if reason:
            pause_job_schedule(job, reason)
            paused.append(job)
    return paused


def scheduled_jobs_owned_by(user: User) -> list[JobTemplate]:
    with tmp_to_root_org():
        return list(
            JobTemplate.objects.filter(is_periodic=True, run_as=JobRunAs.owner)
            .filter(Q(owner=user) | Q(owner__isnull=True, creator=user))
            .select_related('workspace', 'owner', 'creator')
        )


def scheduled_jobs_of_workspace(workspace: Workspace) -> list[JobTemplate]:
    with tmp_to_root_org():
        return list(
            JobTemplate.objects.filter(is_periodic=True, workspace=workspace)
            .select_related('workspace', 'owner', 'creator')
        )
