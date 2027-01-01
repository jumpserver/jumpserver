from typing import cast

from django.db.models import Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from common.api.generic import JMSModelViewSet
from common.permissions import IsValidUser
from workspaces.const import WorkspaceAction, WorkspaceRole
from workspaces.models import Workspace, WorkspaceMember
from workspaces.serializers.workspace import WorkspaceMemberSerializer, WorkspaceSerializer
from workspaces.utils import check_workspace_perm, get_request_workspace, get_visible_workspaces
from orgs.models import Organization
from orgs.utils import current_org, tmp_to_org
from users.models import User, UserGroup

__all__ = ['WorkspaceViewSet', 'MyWorkspaceViewSet', 'WorkspaceMemberViewSet']


def request_user(request: Request) -> User:
    # IsValidUser has already rejected anonymous requests.
    return cast(User, request.user)


def ensure_org_selected() -> None:
    if current_org.is_root():
        raise ValidationError(_('Select an organization before creating a team workspace'))


class WorkspaceViewSet(JMSModelViewSet):
    """Organization administration of team workspaces (RBAC: workspaces.*_workspace)."""
    perm_model = Workspace
    serializer_class = WorkspaceSerializer
    search_fields = ('name', 'comment')
    filterset_fields = ('name', 'is_active')

    def get_queryset(self) -> QuerySet[Workspace]:
        queryset = Workspace.objects.team()
        if not current_org.is_root():
            queryset = queryset.in_org(current_org.id)
        return queryset

    def get_serializer_context(self) -> dict:
        context = super().get_serializer_context()
        context['org_id'] = str(current_org.id)
        return context

    def perform_create(self, serializer: WorkspaceSerializer) -> None:
        ensure_org_selected()
        serializer.save()


class MyWorkspaceViewSet(JMSModelViewSet):
    """Workspaces of the current user, managed by workspace roles."""
    serializer_class = WorkspaceSerializer
    permission_classes = (IsValidUser,)
    search_fields = ('name', 'comment')
    filterset_fields = ('name', 'type')

    def get_queryset(self) -> QuerySet[Workspace]:
        user = request_user(self.request)
        if self.action == 'list':
            Workspace.objects.get_or_create_personal(user)
            org_id = None if current_org.is_root() else str(current_org.id)
            return Workspace.objects.joined_by(user, org_id)
        return get_visible_workspaces(user)

    def get_serializer_context(self) -> dict:
        context = super().get_serializer_context()
        context['org_id'] = str(current_org.id)
        return context

    def perform_create(self, serializer: WorkspaceSerializer) -> None:
        if not request_user(self.request).has_perm('workspaces.add_workspace'):
            raise PermissionDenied(_('You do not have permission to create a team workspace'))
        ensure_org_selected()
        self.drop_admin_fields(serializer)
        serializer.save()

    @extend_schema(parameters=[OpenApiParameter('org_id', str, required=False)])
    @action(detail=False, methods=['get'], url_path=r'by-slug/(?P<slug>[a-z0-9-]+)')
    def by_slug(self, request: Request, slug: str) -> Response:
        # Use the same visibility rules as UUID retrieval, including administrator access.
        queryset = self.get_queryset().filter(slug=slug)
        if org_id := request.query_params.get('org_id'):
            queryset = queryset.filter(org_id=org_id)
        try:
            workspace = queryset.get()
        except (Workspace.DoesNotExist, Workspace.MultipleObjectsReturned):
            raise NotFound()
        self.check_object_permissions(request, workspace)
        return Response(self.get_serializer(workspace).data)

    @staticmethod
    def drop_admin_fields(serializer: WorkspaceSerializer) -> None:
        # Inactive workspaces grant no role, so owners could not undo a deactivation.
        # Owners choosing their own approvers would approve their own requests.
        for field in ('is_active', 'asset_approvers'):
            serializer.validated_data.pop(field, None)

    def check_manageable(self, workspace: Workspace) -> None:
        if workspace.is_personal:
            raise PermissionDenied(_('A personal workspace cannot be modified or deleted'))
        check_workspace_perm(workspace, request_user(self.request), WorkspaceAction.manage)

    def perform_update(self, serializer: WorkspaceSerializer) -> None:
        self.check_manageable(cast(Workspace, serializer.instance))
        self.drop_admin_fields(serializer)
        serializer.save()

    def perform_destroy(self, instance: Workspace) -> None:
        self.check_manageable(instance)
        instance.delete()

    @action(methods=['get'], detail=True, url_path='member-candidates')
    def member_candidates(self, request: Request, *args, **kwargs) -> Response:
        """Users or user groups of the workspace organization, for owners adding members.

        `?type=user_group` lists groups; `?search=` filters by name. At most 20 results.
        """
        # Not get_object(): list filters (e.g. ?search=) must not apply to the workspace lookup.
        workspace = get_object_or_404(self.get_queryset(), pk=kwargs['pk'])
        self.check_manageable(workspace)
        org = Organization.get_instance(workspace.org_id)
        if org is None:
            return Response([])
        search = request.query_params.get('search', '').strip()
        if request.query_params.get('type') == 'user_group':
            with tmp_to_org(org):
                groups = UserGroup.objects.filter(org_id=org.id)
                if search:
                    groups = groups.filter(name__icontains=search)
                data = [{'id': str(g.id), 'name': g.name} for g in groups.order_by('name')[:20]]
            return Response(data)
        users = org.get_members().filter(is_active=True)
        if search:
            users = users.filter(Q(name__icontains=search) | Q(username__icontains=search))
        return Response([
            {'id': str(u.id), 'name': u.name, 'username': u.username} for u in users.order_by('name')[:20]
        ])

    @action(methods=['get'], detail=False, url_path='current')
    def current(self, request: Request, *args, **kwargs) -> Response:
        workspace = get_request_workspace(request)
        return Response(self.get_serializer(workspace).data)


class WorkspaceMemberViewSet(JMSModelViewSet):
    serializer_class = WorkspaceMemberSerializer
    permission_classes = (IsValidUser,)
    filterset_fields = ('workspace', 'role', 'user', 'user_group')
    search_fields = ('user__name', 'user__username', 'user_group__name')

    def get_queryset(self) -> QuerySet[WorkspaceMember]:
        workspaces = get_visible_workspaces(request_user(self.request)).values('id')
        return WorkspaceMember.objects \
            .filter(workspace_id__in=workspaces) \
            .select_related('workspace', 'user', 'user_group')

    def check_manage(self, workspace: Workspace) -> None:
        check_workspace_perm(workspace, request_user(self.request), WorkspaceAction.manage)

    @staticmethod
    def check_keeps_owner(member: WorkspaceMember) -> None:
        others = WorkspaceMember.objects \
            .filter(workspace_id=member.workspace_id, role=WorkspaceRole.owner) \
            .exclude(id=member.id)
        if member.role == WorkspaceRole.owner and not others.exists():
            raise ValidationError(_('A team workspace must keep at least one owner'))

    def perform_create(self, serializer: WorkspaceMemberSerializer) -> None:
        self.check_manage(serializer.validated_data['workspace'])
        serializer.save()

    def perform_update(self, serializer: WorkspaceMemberSerializer) -> None:
        member = cast(WorkspaceMember, serializer.instance)
        self.check_manage(member.workspace)
        new_role = serializer.validated_data.get('role', member.role)
        if new_role != WorkspaceRole.owner:
            self.check_keeps_owner(member)
        serializer.save()

    def perform_destroy(self, instance: WorkspaceMember) -> None:
        self.check_manage(instance.workspace)
        self.check_keeps_owner(instance)
        instance.delete()
