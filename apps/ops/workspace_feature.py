"""The job center as a feature of workspaces.

Registers the job center's workspace settings (`settings.ops`) and
capabilities (`capabilities.ops`), and decides who may run quick jobs.
"""
from typing import TYPE_CHECKING, Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from workspaces.const import WorkspaceAction
from workspaces.features import get_workspace_setting, register_workspace_feature
from workspaces.utils import has_workspace_perm

if TYPE_CHECKING:
    from users.models import User
    from workspaces.models import Workspace

__all__ = ['FEATURE_KEY', 'OpsWorkspaceSettingsSerializer', 'can_quick_run', 'check_quick_run_perm', 'register']

FEATURE_KEY = 'ops'
ALLOW_OPERATOR_QUICK_RUN = 'allow_operator_quick_run'


class OpsWorkspaceSettingsSerializer(serializers.Serializer):
    allow_operator_quick_run = serializers.BooleanField(
        default=False, label=_('Operators can run quick jobs'),
        help_text=_('Let operators run ad hoc commands and upload files, not only saved jobs'),
    )


def can_quick_run(workspace: 'Workspace', user: 'User') -> bool:
    """Quick runs (ad hoc commands, file uploads) skip the template review.

    Editors can always quick run; operators only when the workspace allows it.
    """
    if has_workspace_perm(workspace, user, WorkspaceAction.edit):
        return True
    allowed = bool(get_workspace_setting(workspace, FEATURE_KEY, ALLOW_OPERATOR_QUICK_RUN, False))
    return allowed and has_workspace_perm(workspace, user, WorkspaceAction.run)


def check_quick_run_perm(workspace: 'Workspace', user: 'User') -> None:
    if not can_quick_run(workspace, user):
        raise PermissionDenied(_('You do not have permission to run quick jobs in this workspace'))


def get_capabilities(workspace: 'Workspace', user: 'User') -> dict[str, Any]:
    return {'quick_run': can_quick_run(workspace, user)}


def register() -> None:
    register_workspace_feature(
        FEATURE_KEY, settings_serializer=OpsWorkspaceSettingsSerializer, capabilities=get_capabilities,
    )
