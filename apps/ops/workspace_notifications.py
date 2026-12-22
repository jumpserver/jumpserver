"""Site messages about asset requests of team workspaces.

There is no approval workflow: approvers and applicants follow requests
through these messages. The site message backend is always included so
the request shows up in the product even when other channels are off.
"""
from typing import TYPE_CHECKING

from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext

from notifications.backends import BACKEND
from notifications.webhooks.emit import ui_url
from notifications.models import UserMsgSubscription
from notifications.notifications import UserMessage, publish_task
from users.utils import activate_user_language

if TYPE_CHECKING:
    from ops.models import Job, WorkspaceAssetRequest
    from users.models import User

__all__ = ['WorkspaceAssetRequestPendingMsg', 'WorkspaceAssetRequestProcessedMsg', 'JobSchedulePausedMsg']

MAX_LISTED_ASSETS = 20


def link_html(path: str, org_id: str, text: str) -> str:
    """A link to a job center page, or nothing when the site URL is not configured."""
    url = ui_url(path, org_id)
    return format_html('<p><a href="{}">{}</a></p>', url, text) if url else ''


class WorkspaceSiteMessage(UserMessage):
    def publish(self, is_async: bool = False) -> None:
        sub = UserMsgSubscription.objects.filter(user=self.user).first()
        backends = list(sub.receive_backends) if sub else []
        if BACKEND.SITE_MSG not in backends:
            backends.append(BACKEND.SITE_MSG)
        with activate_user_language(self.user):
            backends_msg_mapper = self.get_backend_msg_mapper(backends)
            if is_async:
                publish_task.delay([self.user.id], backends_msg_mapper)
            else:
                self.send_msg([self.user.id], backends_msg_mapper)


def request_details(request: 'WorkspaceAssetRequest') -> str:
    assets = [str(a) for a in request.assets.all()[:MAX_LISTED_ASSETS + 1]]
    more = len(assets) > MAX_LISTED_ASSETS
    rows = [
        (gettext('Workspace'), str(request.workspace)),
        (gettext('Applicant'), request.applicant_display),
        (gettext('Assets'), ', '.join(assets[:MAX_LISTED_ASSETS]) + (' ...' if more else '')),
        (gettext('Accounts'), ', '.join(request.accounts)),
        (gettext('Reason'), request.reason or '-'),
    ]
    return format_html('<p>{}</p>', format_html_join('', '{}: {}<br/>', rows))


class WorkspaceAssetRequestPendingMsg(WorkspaceSiteMessage):
    def __init__(self, user: 'User', request: 'WorkspaceAssetRequest') -> None:
        super().__init__(user)
        self.request = request

    def get_html_msg(self) -> dict:
        subject = gettext('Workspace asset request to approve: %(workspace)s') % {
            'workspace': self.request.workspace,
        }
        message = format_html(
            '<p>{}</p>{}<p>{}</p>{}',
            gettext('A member requested assets for a team workspace.'),
            request_details(self.request),
            gettext('Approve or reject it in Job center > Asset approvals.'),
            link_html('/workbench/ops?tab=approvals', self.request.workspace.org_id, gettext('Open asset approvals')),
        )
        return {'subject': subject, 'message': message}

    @classmethod
    def gen_test_msg(cls) -> 'WorkspaceAssetRequestPendingMsg':
        from ops.models import WorkspaceAssetRequest
        request = WorkspaceAssetRequest.objects.filter(applicant__isnull=False).first()
        if request is None or request.applicant is None:
            raise NotImplementedError
        return cls(request.applicant, request)


class WorkspaceAssetRequestProcessedMsg(WorkspaceSiteMessage):
    def __init__(self, user: 'User', request: 'WorkspaceAssetRequest') -> None:
        super().__init__(user)
        self.request = request

    def get_html_msg(self) -> dict:
        request = self.request
        if request.status == 'approved':
            subject = gettext('Workspace asset request approved: %(workspace)s')
        else:
            subject = gettext('Workspace asset request rejected: %(workspace)s')
        subject = subject % {'workspace': request.workspace}
        processor = str(request.processed_by or request.processed_rule or '-')
        message = format_html(
            '{}<p>{}: {}<br/>{}: {}</p>',
            request_details(request),
            gettext('Processed by'), processor,
            gettext('Process comment'), request.process_comment or '-',
        )
        return {'subject': subject, 'message': message}

    @classmethod
    def gen_test_msg(cls) -> 'WorkspaceAssetRequestProcessedMsg':
        from ops.models import WorkspaceAssetRequest
        request = WorkspaceAssetRequest.objects.filter(applicant__isnull=False).exclude(status='pending').first()
        if request is None or request.applicant is None:
            raise NotImplementedError
        return cls(request.applicant, request)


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
