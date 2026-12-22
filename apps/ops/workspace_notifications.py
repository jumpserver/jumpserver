"""Site messages of the job center about workspaces."""
from typing import TYPE_CHECKING

from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext

from workspaces.notifications import WorkspaceSiteMessage, link_html

if TYPE_CHECKING:
    from ops.models import Job
    from users.models import User

__all__ = ['JobSchedulePausedMsg']


class JobSchedulePausedMsg(WorkspaceSiteMessage):
    def __init__(self, user: 'User', job: 'Job', reason: str) -> None:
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
            gettext('Fix the owner or the run identity of the job, then enable the schedule again.'),
            link_html(
                f'/workbench/ops/w/{job.workspace_id or "personal"}/job/{job.id}', job.org_id, gettext('Open the job'),
            ),
        )
        return {'subject': subject, 'message': message}

    @classmethod
    def gen_test_msg(cls) -> 'JobSchedulePausedMsg':
        from ops.models import Job
        job = Job.objects.filter(creator__isnull=False).first()
        if job is None or job.creator is None:
            raise NotImplementedError
        return cls(job.creator, job, gettext('The job has no owner'))
