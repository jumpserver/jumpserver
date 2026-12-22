"""Workspace roles and request context for the job center.

Workspace roles decide who may view, edit and run job center resources.
Organization administrators keep an audit/management override through
RBAC (`ops.view_workspace` / `ops.change_workspace`) on team workspaces
of the current organization. Personal workspaces are private to their user.
"""
import uuid
from typing import TYPE_CHECKING, cast

from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.request import Request

from ops.const import (
    WORKSPACE_ROLE_ACTIONS, WORKSPACE_ROLE_PRIORITY, WorkspaceAction, WorkspaceRole, WorkspaceSetting,
)
from ops.models import Workspace, WorkspaceMember
from orgs.utils import current_org

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from users.models import User

__all__ = [
    'WORKSPACE_HEADER', 'get_workspace_role', 'has_workspace_perm', 'check_workspace_perm',
    'get_request_workspace', 'get_visible_workspaces', 'is_org_workspace_admin',
    'can_quick_run', 'check_quick_run_perm', 'get_request_team_workspace',
]

WORKSPACE_HEADER = 'HTTP_X_JMS_WORKSPACE'
WORKSPACE_QUERY_PARAM = 'workspace'
WORKSPACE_REQUEST_ATTR = '_jms_workspace'

_ADMIN_ACTION_PERMS: dict[str, str] = {
    WorkspaceAction.view: 'ops.view_workspace',
    WorkspaceAction.manage: 'ops.change_workspace',
}


def get_workspace_role(workspace: Workspace, user: 'User') -> str | None:
    if not user or not user.is_authenticated or not workspace.is_active:
        return None
    if workspace.is_personal:
        return WorkspaceRole.owner if workspace.user_id == user.id else None
    roles = WorkspaceMember.objects \
        .filter(workspace=workspace) \
        .filter(Q(user=user) | Q(user_group__in=user.groups.all())) \
        .values_list('role', flat=True)
    priorities = {WorkspaceRole(r): WORKSPACE_ROLE_PRIORITY[WorkspaceRole(r)] for r in roles if r in WorkspaceRole.values}
    if not priorities:
        return None
    return max(priorities, key=lambda r: priorities[r])


def is_org_workspace_admin(workspace: Workspace, user: 'User', action: str) -> bool:
    """RBAC override for organization administrators on team workspaces.

    RBAC is evaluated in the current organization, so the override only
    applies to workspaces of that organization (or any from the root org).
    """
    perm = _ADMIN_ACTION_PERMS.get(action)
    if not perm or not workspace.is_team:
        return False
    if not current_org.is_root() and str(current_org.id) != workspace.org_id:
        return False
    return user.has_perm(perm)


def has_workspace_perm(workspace: Workspace, user: 'User', action: str) -> bool:
    role = get_workspace_role(workspace, user)
    if role and action in WORKSPACE_ROLE_ACTIONS[WorkspaceRole(role)]:
        return True
    return is_org_workspace_admin(workspace, user, action)


def check_workspace_perm(workspace: Workspace, user: 'User', action: str) -> None:
    if not has_workspace_perm(workspace, user, action):
        raise PermissionDenied(_('You do not have the {action} permission in this workspace').format(
            action=WorkspaceAction(action).label,
        ))


def get_visible_workspaces(user: 'User') -> 'QuerySet[Workspace]':
    """Workspaces the user can open in the current organization."""
    org_id = None if current_org.is_root() else str(current_org.id)
    queryset = Workspace.objects.joined_by(user, org_id)
    if user.has_perm('ops.view_workspace'):
        team = Workspace.objects.team()
        if org_id is not None:
            team = team.in_org(org_id)
        queryset = queryset | team
    return queryset.distinct()


def get_request_workspace(request: 'Request') -> Workspace:
    """Resolve the workspace named by `X-JMS-WORKSPACE` (or `?workspace=`).

    Without one, fall back to the user's personal workspace. The workspace
    must be visible to the user in the current organization.
    """
    cached = getattr(request, WORKSPACE_REQUEST_ATTR, None)
    if isinstance(cached, Workspace):
        return cached
    workspace = _resolve_request_workspace(request)
    setattr(request, WORKSPACE_REQUEST_ATTR, workspace)
    return workspace


def _resolve_request_workspace(request: 'Request') -> Workspace:
    user = cast('User', request.user)
    raw_id = request.META.get(WORKSPACE_HEADER) or request.query_params.get(WORKSPACE_QUERY_PARAM)
    if not raw_id:
        return Workspace.objects.get_or_create_personal(user)
    try:
        workspace_id = uuid.UUID(str(raw_id))
    except ValueError:
        raise NotFound(_('Workspace not found'))
    workspace = Workspace.objects.filter(id=workspace_id).first()
    if workspace is None or not has_workspace_perm(workspace, user, WorkspaceAction.view):
        raise NotFound(_('Workspace not found'))
    if workspace.is_team and not current_org.is_root() and workspace.org_id != str(current_org.id):
        raise NotFound(_('Workspace not found'))
    return workspace


def get_request_team_workspace(request: 'Request') -> Workspace | None:
    """The team workspace named by the request, if any (never creates a personal one)."""
    meta = getattr(request, 'META', None) or {}
    params = getattr(request, 'query_params', None) or {}
    if not (meta.get(WORKSPACE_HEADER) or params.get(WORKSPACE_QUERY_PARAM)):
        return None
    workspace = get_request_workspace(request)
    return workspace if workspace.is_team else None


def can_quick_run(workspace: Workspace, user: 'User') -> bool:
    """Quick runs (ad hoc commands, file uploads) skip the template review.

    Editors can always quick run; operators only when the workspace allows it.
    """
    if has_workspace_perm(workspace, user, WorkspaceAction.edit):
        return True
    allowed = bool((workspace.settings or {}).get(WorkspaceSetting.allow_operator_quick_run))
    return allowed and has_workspace_perm(workspace, user, WorkspaceAction.run)


def check_quick_run_perm(workspace: Workspace, user: 'User') -> None:
    if not can_quick_run(workspace, user):
        raise PermissionDenied(_('You do not have permission to run quick jobs in this workspace'))
