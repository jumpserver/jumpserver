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
    'get_schedule_block_reason', 'pause_job_schedule', 'pause_blocked_schedules', 'get_workspace_owners',
]

logger = get_logger(__file__)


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
