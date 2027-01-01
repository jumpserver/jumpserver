"""Constants of workspaces: roles, actions and the asset pool."""
from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.fields import BitChoices
from common.utils.integer import bit

# Request context: `X-JMS-WORKSPACE` header or `?workspace=` parameter.
WORKSPACE_HEADER = 'HTTP_X_JMS_WORKSPACE'
WORKSPACE_QUERY_PARAM = 'workspace'


class WorkspaceType(models.TextChoices):
    personal = 'personal', _('Personal')
    team = 'team', _('Team')


class WorkspaceRole(models.TextChoices):
    owner = 'owner', _('Owner')
    maintainer = 'maintainer', _('Maintainer')
    operator = 'operator', _('Operator')
    viewer = 'viewer', _('Viewer')


class WorkspaceAction(models.TextChoices):
    view = 'view', _('View')
    run = 'run', _('Run')
    edit = 'edit', _('Edit')
    stop = 'stop', _('Stop')
    manage = 'manage', _('Manage')


WORKSPACE_ROLE_PRIORITY = {
    WorkspaceRole.viewer: 1,
    WorkspaceRole.operator: 2,
    WorkspaceRole.maintainer: 3,
    WorkspaceRole.owner: 4,
}

WORKSPACE_ROLE_ACTIONS = {
    WorkspaceRole.viewer: {WorkspaceAction.view},
    WorkspaceRole.operator: {WorkspaceAction.view, WorkspaceAction.run},
    WorkspaceRole.maintainer: {
        WorkspaceAction.view, WorkspaceAction.run, WorkspaceAction.edit, WorkspaceAction.stop,
    },
    WorkspaceRole.owner: set(WorkspaceAction),
}


class WorkspaceAssetAction(BitChoices):
    execute = bit(1), _('Execute (commands and playbooks)')
    upload = bit(2), _('Upload files')

    @classmethod
    def is_tree(cls) -> bool:
        return True

    @classmethod
    def all(cls) -> int:
        return cls.execute | cls.upload


class WorkspaceAssetGrantOrigin(models.TextChoices):
    admin = 'admin', _('Added by administrator')
    request = 'request', _('Approved request')


class WorkspaceAssetApproveType(models.TextChoices):
    manual = 'manual', _('Manual approval')
    auto = 'auto', _('Automatic approval')


class WorkspaceAssetRequestStatus(models.TextChoices):
    pending = 'pending', _('Pending')
    approved = 'approved', _('Approved')
    rejected = 'rejected', _('Rejected')
    canceled = 'canceled', _('Canceled')


WORKSPACE_ALL_ACCOUNTS = '@ALL'
WORKSPACE_ASSET_REQUEST_MAX_ASSETS = 500
