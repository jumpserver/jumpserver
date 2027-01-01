"""Job-level actions are opt-in and follow the revision used by this run.

Accepted means the execution request passed validation. Started means the
runner is about to execute. Finished matches all terminal outcomes, including
cancellation and preparation failures which may have no started event.

Example job template field:
    "hooks": [{"event": "failed", "action": "notify",
               "recipients": ["owner"], "channels": ["site_msg", "email"]}]

"""
from collections import defaultdict
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import models, transaction
from django.utils.translation import gettext_lazy as _

from common.utils import get_logger
from ops.const import JobStatus

if TYPE_CHECKING:
    from ops.models import JobExecution

logger = get_logger(__name__)


class JobEvent(models.TextChoices):
    accepted = 'accepted', _('Queued')
    started = 'started', _('Running')
    success = 'success', _('Success')
    failed = 'failed', _('Failed')
    timeout = 'timeout', _('Timeout')
    cancelled = 'cancelled', _('Cancelled')
    finished = 'finished', _('Finished')

    @classmethod
    def terminal(cls, status: str, cancelled: bool) -> 'JobEvent':
        if cancelled:
            return cls.cancelled
        if status == JobStatus.success:
            return cls.success
        if status == JobStatus.timeout:
            return cls.timeout
        return cls.failed


def notify(execution: 'JobExecution', event: JobEvent, rules: list[dict]) -> None:
    from notifications.backends import BACKEND
    from notifications.notifications import publish_task
    from ops.workspace_notifications import JobEventMessage
    from users.utils import activate_user_language
    from workspaces.utils import get_workspace_role

    job = execution.job_template
    if not job or not execution.workspace_id or job.workspace_id != execution.workspace_id:
        return
    recipients = {'owner': job.effective_owner, 'executor': execution.creator}
    channels: dict[UUID, set[str]] = defaultdict(set)
    for rule in rules:
        for role in rule['recipients']:
            user = recipients.get(role)
            if user:
                channels[user.pk].update(rule['channels'])
    # A user may have both roles, and the specific result may also match finished.
    users = {user.pk: user for user in recipients.values() if user}
    for pk, selected in channels.items():
        user = users[pk]
        if not user.is_valid or not get_workspace_role(job.workspace, user):
            continue
        try:
            with activate_user_language(user):
                message = JobEventMessage(user, job.name, execution, event)
                # The shared mapper adds site messages by default. Respect explicit channels.
                payload = message.get_backend_msg_mapper(selected & {BACKEND.EMAIL, BACKEND.SITE_MSG})
                payload = {key: value for key, value in payload.items() if key in selected}
                if payload:
                    publish_task.delay([pk], payload)
        except Exception:
            logger.exception('Could not queue job notification for execution %s', execution.pk)


# Explicit handlers only. Rules never specify a Python path, URL or raw address.
ACTIONS = {'notify': notify}


def _run_actions(execution_id: UUID, org_id: str, event: JobEvent, rules: list[dict]) -> None:
    from ops.models import JobExecution
    from orgs.utils import tmp_to_org

    with tmp_to_org(org_id):
        execution = JobExecution.objects.filter(pk=execution_id, org_id=org_id).defer(
            'secret_parameters', 'parameters', 'draft_snapshot', 'material', 'summary', 'result',
        ).select_related(
            'job_template__workspace', 'job_template__owner', 'job_template__creator', 'creator',
        ).first()
        if not execution:
            return
        for name, handler in ACTIONS.items():
            matching = [rule for rule in rules if rule['action'] == name]
            if matching:
                try:
                    handler(execution, event, matching)
                except Exception:
                    logger.exception('Job action %s failed for execution %s', name, execution_id)


def dispatch_job_event(execution: 'JobExecution', event: JobEvent) -> None:
    """Resolve published or draft rules only, never a later edit to the live job."""
    if not execution.workspace_id:
        return
    revision = execution.template_revision
    content = revision.content if revision else (execution.draft_snapshot or {}).get('template')
    rules = content.get('hooks') if isinstance(content, dict) else None
    if not isinstance(rules, list) or not rules:
        return
    events = {event}
    if event not in (JobEvent.accepted, JobEvent.started):
        events.add(JobEvent.finished)
    matched = [
        rule for rule in rules if isinstance(rule, dict)
        and isinstance(rule.get('event'), str) and rule['event'] in events
        and isinstance(rule.get('action'), str) and rule['action'] in ACTIONS
    ]
    if matched:
        # Do not retain the model (including its secret parameters) until commit.
        pk, org_id = execution.pk, str(execution.org_id)
        transaction.on_commit(lambda: _run_actions(pk, org_id, event, matched), robust=True)
