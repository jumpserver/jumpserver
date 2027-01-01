"""Workspace notifications for job schedules and executions."""
from typing import TYPE_CHECKING

from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext

from workspaces.notifications import WorkspaceSiteMessage, link_html

if TYPE_CHECKING:
    from ops.job_hooks import JobEvent
    from ops.models import JobExecution, JobTemplate
    from users.models import User

__all__ = ['JobSchedulePausedMsg', 'JobEventMessage']


class JobSchedulePausedMsg(WorkspaceSiteMessage):
    def __init__(self, user: 'User', job: 'JobTemplate', reason: str) -> None:
        super().__init__(user)
        self.job = job
        self.reason = reason

    def get_html_msg(self) -> dict:
        job = self.job
        subject = gettext('Scheduled job paused: %(job)s') % {'job': job.name}
        workspace = job.workspace if job.workspace_id else None
        rows = [
            (gettext('Job'), job.name),
            (gettext('Workspace'), str(workspace) if workspace else '-'),
            (gettext('Owner'), str(job.effective_owner or '-')),
            (gettext('Reason'), self.reason),
        ]
        message = format_html(
            '<p>{}</p><p>{}</p><p>{}</p>{}',
            gettext('The schedule of a job was paused because its next run could not start.'),
            format_html_join('', '{}: {}<br/>', rows),
            gettext('Fix the reported issue, then enable the schedule again.'),
            link_html(
                f'/jobs/job/{job.id}?workspace={job.workspace_id or "personal"}', job.org_id, gettext('Open the job'),
            ),
        )
        return {'subject': subject, 'message': message}

    @classmethod
    def gen_test_msg(cls) -> 'JobSchedulePausedMsg':
        from ops.models import JobTemplate
        job = JobTemplate.objects.filter(creator__isnull=False).first()
        if job is None or job.creator is None:
            raise NotImplementedError
        return cls(job.creator, job, gettext('The job has no owner'))


class JobEventMessage(WorkspaceSiteMessage):
    def __init__(self, user: 'User', name: str, execution: 'JobExecution', event: 'JobEvent') -> None:
        super().__init__(user)
        self.name = ' '.join(name.splitlines())
        self.execution_id = execution.pk
        self.workspace_id = execution.workspace_id
        self.org_id = str(execution.org_id)
        self.event = event
        self.partial = event == 'success' and bool(execution.summary.get('excludes'))

    def get_html_msg(self) -> dict:
        label = gettext('Partial success') if self.partial else self.event.label
        subject = f'{gettext("Job")} · {self.name} · {label}'
        message = format_html(
            '<p>{}</p>{}', subject,
            link_html(f'/jobs/executions/{self.execution_id}?workspace={self.workspace_id}',
                      self.org_id, gettext('Job Execution')),
        )
        return {'subject': subject, 'message': message}
