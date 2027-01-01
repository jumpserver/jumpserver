from typing import Any, cast

from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import mixins, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer

from assets.filters import AssetByNodeFilterBackend
from assets.models import Asset
from common.api.generic import JMSGenericViewSet, JMSModelViewSet
from common.permissions import IsValidUser
from common.utils import is_true
from workspaces.const import WorkspaceAction, WorkspaceAssetAction, WorkspaceAssetRequestStatus
from workspaces.models import (
    Workspace, WorkspaceAssetAutoApprovalRule, WorkspaceAssetGrant, WorkspaceAssetRequest,
)
from workspaces.serializers.asset import (
    WorkspaceAssetAutoApprovalRuleSerializer, WorkspaceAssetGrantCreateSerializer,
    WorkspaceAssetGrantSerializer, WorkspaceAssetRequestProcessSerializer, WorkspaceAssetRequestSerializer,
    WorkspacePoolAssetSerializer,
)
from workspaces.utils import check_workspace_perm, get_request_workspace, get_visible_workspaces, has_workspace_perm
from workspaces.asset_pool import get_workspace_asset_accounts
from workspaces.asset_requests import (
    APPROVE_PERM, approve_request, can_approve_request, cancel_request, check_request_within_permissions,
    get_user_approval_scope, reject_request, submit_request,
)
from orgs.mixins.api import OrgBulkModelViewSet
from orgs.utils import current_org
from users.models import User

__all__ = [
    'WorkspacePoolAssetViewSet', 'WorkspaceAssetGrantViewSet', 'WorkspaceAssetRequestViewSet', 'WorkspaceAssetAutoApprovalRuleViewSet',
]


def request_user(request: Request) -> User:
    # IsValidUser has already rejected anonymous requests.
    return cast(User, request.user)


class WorkspacePoolAssetViewSet(mixins.ListModelMixin, JMSGenericViewSet):
    """Assets that jobs of the current team workspace can target.

    `?action=upload` lists assets granted for file upload instead of execution.
    """
    permission_classes = (IsValidUser,)
    serializer_class = WorkspacePoolAssetSerializer
    extra_filter_backends = [AssetByNodeFilterBackend]
    search_fields = ('name', 'address')
    ordering = ('name',)
    _granted_accounts: dict | None = None

    def get_granted_accounts(self) -> dict:
        if self._granted_accounts is None:
            workspace = get_request_workspace(self.request)
            if not workspace.is_team:
                self._granted_accounts = {}
            else:
                is_upload = self.request.query_params.get('action') == 'upload'
                action = WorkspaceAssetAction.upload if is_upload else WorkspaceAssetAction.execute
                self._granted_accounts = get_workspace_asset_accounts(workspace, action)
        return self._granted_accounts

    def get_queryset(self) -> QuerySet[Asset]:
        if getattr(self, 'swagger_fake_view', False):
            return Asset.objects.none()
        granted = self.get_granted_accounts()
        assets = Asset.objects.filter(id__in=list(granted), is_active=True).select_related('platform')
        for key in ('category', 'type', 'platform'):
            value = self.request.query_params.get(key)
            if value:
                field = 'platform_id' if key == 'platform' else f'platform__{key}'
                if key == 'platform' and not value.isdecimal():
                    return assets.none()
                assets = assets.filter(**{field: value})
        return assets

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        if not getattr(self, 'swagger_fake_view', False) and getattr(self, 'request', None) is not None:
            context['granted_accounts'] = self.get_granted_accounts()
        return context


def check_workspace_in_current_org(workspace: Workspace) -> None:
    if not current_org.is_root() and workspace.org_id != str(current_org.id):
        raise ValidationError({'workspace': _('Workspace not found')})


class WorkspaceAssetGrantViewSet(JMSModelViewSet):
    """Asset pool of team workspaces.

    Members see the pool of their workspaces. Administrators add, change
    and revoke grants through RBAC; workspace owners may also remove them.
    """
    permission_classes = (IsValidUser,)
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']
    filterset_fields = ('workspace', 'asset', 'node', 'origin', 'approve_type', 'is_active')
    search_fields = ('asset__name', 'asset__address', 'node__value', 'comment')

    def get_queryset(self) -> QuerySet[WorkspaceAssetGrant]:
        workspaces = get_visible_workspaces(request_user(self.request)).values('id')
        return WorkspaceAssetGrant.objects \
            .filter(workspace_id__in=workspaces) \
            .select_related('workspace', 'asset', 'node', 'approved_by', 'approved_rule')

    def get_serializer_class(self) -> type[BaseSerializer]:
        if self.action == 'create':
            return WorkspaceAssetGrantCreateSerializer
        return WorkspaceAssetGrantSerializer

    def require_perm(self, perm: str) -> None:
        if not request_user(self.request).has_perm(perm):
            raise PermissionDenied()

    def perform_create(self, serializer: BaseSerializer) -> None:
        self.require_perm('workspaces.add_workspaceassetgrant')
        check_workspace_in_current_org(serializer.validated_data['workspace'])
        serializer.save()

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        data = WorkspaceAssetGrantSerializer(
            serializer.instance, many=True, context=self.get_serializer_context(),
        ).data
        return Response(data, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer: BaseSerializer) -> None:
        self.require_perm('workspaces.change_workspaceassetgrant')
        serializer.save()

    def perform_destroy(self, instance: WorkspaceAssetGrant) -> None:
        user = request_user(self.request)
        if not user.has_perm('workspaces.delete_workspaceassetgrant'):
            check_workspace_perm(instance.workspace, user, WorkspaceAction.manage)
        instance.delete()


class AssetApprovalEnabled(BasePermission):
    """Only direct administrator grants are available in this release."""
    def has_permission(self, request: Request, view: Any) -> bool:
        return bool(getattr(settings, 'WORKSPACE_ASSET_APPROVAL_ENABLED', False))


class WorkspaceAssetRequestViewSet(JMSModelViewSet):
    """Members request assets for a team workspace; administrators process them."""
    serializer_class = WorkspaceAssetRequestSerializer
    permission_classes = (IsValidUser, AssetApprovalEnabled)
    http_method_names = ['get', 'post', 'head', 'options']
    filterset_fields = ('workspace', 'status', 'applicant')
    search_fields = ('applicant_display', 'reason')

    def get_queryset(self) -> QuerySet[WorkspaceAssetRequest]:
        user = request_user(self.request)
        queryset = WorkspaceAssetRequest.objects.select_related('workspace', 'applicant')
        if self.action == 'list' and is_true(self.request.query_params.get('approvable')):
            # Pending requests the current user may approve or reject.
            has_perm, workspace_ids = get_user_approval_scope(user)
            queryset = queryset.filter(status=WorkspaceAssetRequestStatus.pending)
            return queryset if has_perm else queryset.filter(workspace_id__in=workspace_ids)
        if user.has_perm('workspaces.view_workspaceassetrequest') or user.has_perm(APPROVE_PERM):
            return queryset
        workspaces = get_visible_workspaces(user).values('id')
        approving = Workspace.objects.filter(asset_approvers=user).values('id')
        return queryset.filter(
            Q(applicant=user) | Q(workspace_id__in=workspaces) | Q(workspace_id__in=approving)
        )

    def get_serializer_class(self) -> type[BaseSerializer]:
        if self.action in ('approve', 'reject'):
            return WorkspaceAssetRequestProcessSerializer
        return super().get_serializer_class()

    def perform_create(self, serializer: BaseSerializer) -> None:
        user = request_user(self.request)
        data = serializer.validated_data
        workspace: Workspace = data['workspace']
        check_workspace_in_current_org(workspace)
        if not has_workspace_perm(workspace, user, WorkspaceAction.edit):
            raise PermissionDenied(_('Only owners and maintainers can request assets for the workspace'))
        check_request_within_permissions(
            user, data['assets'], data['accounts'], data.get('actions', WorkspaceAssetAction.execute),
        )
        request = serializer.save(applicant=user, applicant_display=str(user))
        submit_request(request)
        request.refresh_from_db()

    def get_approvable_request(self) -> tuple[User, WorkspaceAssetRequest]:
        user = request_user(self.request)
        instance = self.get_object()
        if not can_approve_request(user, instance.workspace):
            raise PermissionDenied()
        return user, instance

    @action(methods=['post'], detail=True)
    def approve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        user, instance = self.get_approvable_request()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        date_expired = serializer.validated_data.get('date_expired', instance.date_expired)
        approve_request(
            instance, user=user, date_expired=date_expired, comment=serializer.validated_data['comment'],
        )
        instance.refresh_from_db()
        return Response(WorkspaceAssetRequestSerializer(instance, context=self.get_serializer_context()).data)

    @action(methods=['post'], detail=True)
    def reject(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        user, instance = self.get_approvable_request()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reject_request(instance, user, serializer.validated_data['comment'])
        return Response(WorkspaceAssetRequestSerializer(instance, context=self.get_serializer_context()).data)

    @action(methods=['post'], detail=True)
    def cancel(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        cancel_request(instance, request_user(request))
        return Response(WorkspaceAssetRequestSerializer(instance, context=self.get_serializer_context()).data)


class WorkspaceAssetAutoApprovalRuleViewSet(OrgBulkModelViewSet):
    permission_classes = (*OrgBulkModelViewSet.permission_classes, AssetApprovalEnabled)
    model = WorkspaceAssetAutoApprovalRule
    serializer_class = WorkspaceAssetAutoApprovalRuleSerializer
    filterset_fields = ('name', 'is_active')
    search_fields = ('name', 'comment')

    def get_serializer_context(self) -> dict:
        context = super().get_serializer_context()
        context['org_id'] = str(current_org.id)
        return context
