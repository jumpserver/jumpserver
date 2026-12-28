"""Inventories of a workspace, and previews of what targets would run on.

Workspace roles: view lists inventories and previews saved ones, edit manages them and
previews unsaved definitions. Running a template that uses an inventory needs no access
to it. Bound inventories cannot be deleted while a template draft uses them.
"""
import tempfile
from typing import Any, cast

from django.db.models import QuerySet
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework_bulk.mixins import BulkDestroyModelMixin

from assets.models import Asset
from orgs.mixins.api import OrgModelViewSet
from rbac.permissions import RBACPermission
from users.models import User
from workspaces.const import WorkspaceAction
from workspaces.models import Workspace
from workspaces.utils import check_workspace_perm, get_request_workspace
from .credential import BoundResourceViewSetMixin
from .revision import RevisionViewSetMixin, revision_rbac_perms
from ..credentials import BindingError, inventory_resources
from ..const import JobModules, Types
from ..models import Inventory, JobTemplate
from ..workspace_feature import check_quick_run_perm
from ..serializers.credential import binding_error
from ..revisions import DRAFT, get_revision, inventory_definition, publish
from ..serializers.inventory import InventorySerializer, TargetPreviewSerializer, environment_summary
from ..targets import preview_targets
from ..workspace_scope import WorkspaceResourcePermission

__all__ = ['InventoryViewSet', 'preview_in_request_workspace', 'PREVIEW_PARAMETERS']

PREVIEW_PARAMETERS = [
    OpenApiParameter('revision', str, description='`draft` (the default), `latest` or a version number'),
]


def preview_in_request_workspace(request: Request, definition: dict, data: dict) -> dict:
    """Preview an unsaved definition in the request workspace; needs the edit role."""
    user = cast(User, request.user)
    workspace = get_request_workspace(request)
    check_workspace_perm(workspace, user, WorkspaceAction.edit)
    team = workspace if workspace.is_team else None
    return preview_targets(
        definition, workspace=team, user=user, account_policy=data.get('runas_policy') or 'privileged_first',
        account_prefer=data.get('runas', 'root,Administrator'), module=data.get('module'),
        account_mode=data.get('account_mode', 'inherit'), account_overrides=data.get('account_overrides'),
        target_group=data.get('target_group', ''),
    )


def team_workspace_of(resource: Any) -> Workspace | None:
    workspace = resource.workspace if getattr(resource, 'workspace_id', None) else None
    if workspace is None or not workspace.is_team or workspace.org_id != str(resource.org_id):
        return None
    return workspace


class InventoryViewSet(RevisionViewSetMixin, BoundResourceViewSetMixin, BulkDestroyModelMixin, OrgModelViewSet):
    model = Inventory
    queryset = Inventory.objects.all()
    serializer_class = InventorySerializer
    permission_classes = (RBACPermission, WorkspaceResourcePermission)
    search_fields = ('name', 'comment')
    filterset_fields = ('id', 'name')
    ordering_fields = ('name', 'date_created', 'date_updated')  # pyright: ignore[reportAssignmentType]
    rbac_perms = {
        **revision_rbac_perms('inventory'),
        'bindings': 'ops.view_inventory',
        'preview': 'ops.view_inventory',
        'quick_targets': 'ops.view_inventory',
        'preview_definition': 'ops.view_inventory',
    }
    workspace_actions = {
        **RevisionViewSetMixin.workspace_actions,
        'preview': WorkspaceAction.view,
    }

    def get_queryset(self) -> QuerySet:
        return super().get_queryset().select_related('latest_revision').prefetch_related(
            'variable_set_links__variable_set', 'credential_links__credential', 'variable_sets', 'credentials',
        )

    @extend_schema(parameters=[OpenApiParameter('revision', str)], responses=OpenApiTypes.OBJECT)
    @action(methods=['get'], detail=True)
    def bindings(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        inventory = self.get_object()
        revision = get_revision(inventory, request.query_params.get('revision') or 'latest')
        if revision is None:
            raise NotFound()
        content = revision.content or {}
        try:
            groups, credentials = inventory_resources(inventory, content)
        except BindingError as exc:
            raise binding_error(exc)
        data = environment_summary(groups, credentials)
        for record, group in zip(data['variable_sets'], groups):
            record['variables'] = [{'name': item['name']} for item in group.variables if item.get('name')]
        data['variable_names'] = sorted((content.get('vars') or {}).keys())
        data['groups'] = [group['name'] for group in content.get('groups', [])]
        return Response(data)

    def perform_create(self, serializer):
        instances = serializer.save()
        # New inventories start published, so templates can use them right away.
        for instance in instances if isinstance(instances, list) else [instances]:
            publish(instance, cast(User, self.request.user), gettext('Initial revision'))

    @extend_schema(parameters=[
        OpenApiParameter('module', str, enum=JobModules.values),
        OpenApiParameter('action', str, enum=['execute', 'upload']),
    ], responses=OpenApiTypes.OBJECT)
    @action(methods=['get'], detail=True, url_path='quick-targets')
    def quick_targets(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Resolve the latest published assets and usernames, without binding the inventory environment."""
        workspace = get_request_workspace(request)
        user = cast(User, request.user)
        check_quick_run_perm(workspace, user)
        inventory = self.get_object()
        action = request.query_params.get('action', 'execute')
        module = request.query_params.get('module', 'shell')
        if action not in ('execute', 'upload') or module not in JobModules.values:
            raise ValidationError(gettext('Invalid targets'))
        upload = action == 'upload'
        # Use the same permissions, module checks and account selection as the eventual run.
        job = JobTemplate(
            workspace=workspace, creator=user, org_id=inventory.org_id,
            inventory=inventory, account_mode='inventory', runas_policy='skip',
            type=Types.upload_file if upload else Types.adhoc, module='shell' if upload else module,
        )
        builder = job.inventory_builder
        with tempfile.TemporaryDirectory(prefix='jms-quick-') as tmp:
            classified = builder.get_classified_hosts(tmp)
        plan = builder.target_plan
        assert plan is not None
        for asset in Asset.objects.filter(id__in=plan.asset_ids, is_active=False):
            classified['error'].append({
                'id': asset.id, 'name': asset.name, 'error': gettext('The asset is inactive'),
            })
        for host in classified['runnable'] + classified['error']:
            host['account'] = plan.accounts.get(str(host['id']), '')
            host.update(plan.host_info(host['id']))
        required_error = plan.required_error(
            (host['id'] for host in classified['runnable']),
            ({**host, 'asset_id': host['id']} for host in classified['error']),
        )
        return Response({**classified, 'missing': plan.missing, 'required_error': required_error})

    @extend_schema(parameters=PREVIEW_PARAMETERS, responses=OpenApiTypes.OBJECT)
    @action(methods=['get'], detail=True, url_path='preview')
    def preview(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """The hosts a saved inventory selects, by group, and the excluded ones with the
        reason. Only asset status, access and account availability are checked."""
        inventory = self.get_object()
        version = request.query_params.get('revision') or DRAFT
        if version == DRAFT:
            definition = inventory.definition
        else:
            revision = get_revision(inventory, version)
            if revision is None:
                raise NotFound()
            definition = inventory_definition(revision.content)
        return Response(preview_targets(
            definition, workspace=team_workspace_of(inventory), account_mode='inventory',
            user=inventory.creator if inventory.creator_id else cast(User, request.user),
        ))

    @extend_schema(request=TargetPreviewSerializer, responses=OpenApiTypes.OBJECT)
    @action(methods=['post'], detail=False, url_path='preview')
    def preview_definition(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Preview an unsaved definition (editors, while editing)."""
        serializer = TargetPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        definition = serializer.validated_data.get('definition') or {}
        return Response(preview_in_request_workspace(request, definition, {'account_mode': 'inventory'}))
