"""Scope job center resources (jobs, ad hoc templates, playbooks) by workspace.

A request works in one workspace (`X-JMS-WORKSPACE`, default: personal).
Resources without a workspace (left over by the migration, e.g. without a
creator) are only visible to their creator in the personal workspace.
"""
from typing import TYPE_CHECKING, Any, cast

from django.db.models import Model, Q
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS
from rest_framework.request import Request

from common.permissions import IsValidUser
from ops.models import JobExecution
from ops.workspace_feature import check_quick_run_perm
from workspaces.const import WorkspaceAction
from workspaces.models import Workspace
from workspaces.utils import check_workspace_perm, get_request_workspace, has_workspace_perm
from orgs.utils import current_org

if TYPE_CHECKING:
    from rest_framework.request import Request
    from users.models import User

__all__ = [
    'workspace_scope_q', 'has_resource_perm', 'WorkspaceResourcePermission', 'WorkspaceResourceSerializerMixin',
    'joined_scope_q', 'execution_scope_q', 'can_view_execution', 'can_stop_execution', 'get_object_workspace',
]


def workspace_scope_q(workspace: Workspace, user: 'User') -> Q:
    """Resources visible in the workspace (plus the user's own unmigrated ones in the personal workspace)."""
    q = Q(workspace=workspace)
    if workspace.is_personal:
        q |= Q(workspace__isnull=True, creator=user)
    return q


def get_object_workspace(obj: Model) -> Workspace | None:
    if not getattr(obj, 'workspace_id', None):
        return None
    return cast(Workspace, getattr(obj, 'workspace'))


def has_resource_perm(obj: Model, user: 'User', action: str) -> bool:
    workspace = get_object_workspace(obj)
    if workspace is not None:
        return has_workspace_perm(workspace, user, action)
    # Resources without a workspace belong to their creator (superusers keep access).
    # Public templates are shared through the template market instead.
    return getattr(obj, 'creator_id', None) == user.id or user.is_superuser


class WorkspaceResourcePermission(IsValidUser):
    """Object permission by workspace role: read needs view, write needs edit."""

    def has_object_permission(self, request: 'Request', view: Any, obj: Model) -> bool:
        action = getattr(view, 'workspace_actions', {}).get(getattr(view, 'action', None))
        if action is None:
            action = WorkspaceAction.view if request.method in SAFE_METHODS else WorkspaceAction.edit
        return has_resource_perm(obj, cast('User', request.user), action)


class WorkspaceResourceSerializerMixin(serializers.Serializer):
    """Put new resources in the request workspace and check the workspace role.

    Checks run in `validate` (after field validation), so single, bulk and
    nested writes are covered. Names are unique within a workspace.
    """
    workspace_id = serializers.UUIDField(read_only=True, label=_('Workspace'))
    workspace_unique_fields: tuple[str, ...] = ('name',)

    def get_workspace_user(self) -> 'User':
        return cast('User', self.context['request'].user)

    def get_target_workspace(self) -> Workspace | None:
        workspace = self.context.get('workspace')
        if isinstance(workspace, Workspace):
            return workspace
        request = self.context.get('request')
        if not isinstance(request, Request) or not request.user.is_authenticated:
            return None
        return get_request_workspace(request)

    def is_quick_run(self, attrs: dict) -> bool:
        return False

    def validate_workspace_unique(self, attrs: dict, workspace: Workspace, instance: Model | None) -> None:
        values = {f: attrs[f] if f in attrs else getattr(instance, f, None) for f in self.workspace_unique_fields}
        if instance is not None and not any(f in attrs for f in self.workspace_unique_fields):
            return
        model = cast(type[Model], getattr(self, 'Meta').model)
        queryset = model._default_manager.filter(workspace=workspace, **values)
        if instance is not None:
            queryset = queryset.exclude(pk=instance.pk)
        if queryset.exists():
            raise serializers.ValidationError({
                self.workspace_unique_fields[0]: _('This name already exists in the workspace'),
            })

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        request = self.context.get('request')
        if not isinstance(request, Request):
            return attrs
        user = self.get_workspace_user()
        instance = self.instance if isinstance(self.instance, Model) else None
        if instance is not None:
            if not has_resource_perm(instance, user, WorkspaceAction.edit):
                raise PermissionDenied(_('You do not have the {action} permission in this workspace').format(
                    action=WorkspaceAction.edit.label,
                ))
            workspace = get_object_workspace(instance)
            if workspace is not None:
                self.validate_workspace_unique(attrs, workspace, instance)
            return attrs
        workspace = self.get_target_workspace()
        if workspace is None:
            return attrs
        if workspace.is_team and not current_org.is_root() and workspace.org_id != str(current_org.id):
            raise serializers.ValidationError(_('The workspace belongs to another organization'))
        if self.is_quick_run(attrs):
            check_quick_run_perm(workspace, user)
        else:
            check_workspace_perm(workspace, user, WorkspaceAction.edit)
        self.validate_workspace_unique(attrs, workspace, None)
        attrs['workspace'] = workspace
        return attrs


def joined_scope_q(user: 'User') -> Q:
    """Read-only overview of the personal workspace and active teams this user joined."""
    org_id = None if current_org.is_root() else str(current_org.id)
    joined = Workspace.objects.joined_by(user, org_id).values('pk')
    return Q(workspace_id__in=joined) | Q(workspace_id__isnull=True, creator=user)


def execution_scope_q(workspace: Workspace, user: 'User') -> Q:
    """Executions visible in the workspace."""
    q = Q(workspace_id=workspace.pk)
    if workspace.is_personal:
        q |= Q(workspace_id__isnull=True, creator=user)
    return q


def _team_workspace_of(execution: JobExecution) -> Workspace | None:
    if not execution.workspace_id:
        return None
    return Workspace.objects.team().filter(pk=execution.workspace_id).first()


def can_view_execution(execution: JobExecution, user: 'User') -> bool:
    if execution.creator_id == user.id:
        return True
    workspace = _team_workspace_of(execution)
    return workspace is not None and has_workspace_perm(workspace, user, WorkspaceAction.view)


def can_stop_execution(execution: JobExecution, user: 'User') -> bool:
    if execution.creator_id == user.id or user.has_perm('audits.view_joblog'):
        return True
    workspace = _team_workspace_of(execution)
    return workspace is not None and has_workspace_perm(workspace, user, WorkspaceAction.stop)
