from typing import TYPE_CHECKING, Literal, cast

from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.utils.translation import gettext
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from common.exceptions import ReferencedByOthers
from orgs.models import Organization
from orgs.utils import current_org, tmp_to_root_org
from rbac.permissions import RBACPermission
from tickets.filters import WorkflowFilter
from tickets.models import Workflow, WorkflowInstance, ApprovalTask
from tickets.serializers.workflow import (
    WorkflowSerializer, WorkflowPublishSerializer, WorkflowVersionSerializer,
    WorkflowInstanceSerializer, WorkflowInstanceDetailSerializer, WorkflowEventSerializer,
    ApprovalTaskSerializer, WorkflowDecisionSerializer, WorkflowReassignSerializer,
)
from tickets.workflow.approvers import available_users, excluded_approver_ids
from tickets.workflow.engine import WorkflowEngine
from tickets.workflow.publication import publish_workflow
from tickets.workflow.references import check_archive_references, combined_workflow_ids, visible_workflow_references
from tickets.plugins import get_ticket_plugin

if TYPE_CHECKING:
    from users.models import User

__all__ = ['WorkflowViewSet', 'WorkflowInstanceViewSet', 'ApprovalTaskViewSet']


class WorkflowViewSet(viewsets.ModelViewSet):
    page_default_limit = 50
    page_max_limit = 200
    serializer_class = WorkflowSerializer
    permission_classes = [RBACPermission]
    perm_model = Workflow
    filterset_class = WorkflowFilter
    custom_filter_fields = ['archived']
    search_fields = ['name']
    rbac_perms = {'publish': 'tickets.change_workflow', 'versions': 'tickets.view_workflow',
                  'references': 'tickets.view_workflow', 'archive': 'tickets.change_workflow'}

    def get_queryset(self):
        # The root organization may manage global and organization definitions.
        queryset = Workflow.objects.all()
        if self.action in ('destroy', 'archive'):
            return queryset.filter(is_system=False).select_for_update()
        if not current_org.is_root() and self.action in ('list', 'retrieve', 'versions', 'references', 'update', 'partial_update'):
            queryset = Workflow.get_org_related_flows(current_org.id)
        if self.action == 'list' and not self.request.query_params.get('status'):
            queryset = queryset.filter(archived=self.request.query_params.get('archived') == 'true')
        return queryset.select_related('active_version').filter(is_system=False)

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def archive(self, request: Request, **kwargs: object) -> Response:
        workflow = self.get_object()
        if not workflow.archived:
            check_archive_references(workflow)
            workflow.archived = True
            workflow.enabled = False
            workflow.save(update_fields=['archived', 'enabled', 'date_updated'])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, workflow):
        versions = workflow.versions.select_for_update().order_by('pk')
        version_ids = {str(pk) for pk in versions.values_list('pk', flat=True)}
        if combined_workflow_ids(workflow, version_ids):
            raise ReferencedByOthers(gettext('Approval history uses this workflow. Disable it to stop new requests.'))
        if workflow.active_version_id:
            workflow.active_version = None
            workflow.save(update_fields=['active_version'])
        try:
            workflow.delete()
        except ProtectedError as exc:
            references = sorted({str(obj._meta.verbose_name) for obj in exc.protected_objects})
            raise ReferencedByOthers(gettext(
                'This workflow is in use ({references}). Review the linked records.'
            ).format(references=', '.join(references))) from exc

    @action(detail=True, methods=['get'])
    def references(self, request: Request, **kwargs: object) -> Response:
        rows = visible_workflow_references(self.get_object(), request.user)
        # MaxLimitOffsetPagination uses this view's nonzero page_default_limit.
        page = cast('list[dict[str, object]]', self.paginate_queryset(rows))
        for row in page:
            org = Organization.get_instance(row['record_org'])
            row['org_name'] = str(org.name) if org else row['record_org']
        return self.get_paginated_response(page)

    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated], url_path='options')
    def options_list(self, request: Request, **kwargs: object) -> Response:
        org_id = request.query_params.get('org_id', str(current_org.id))
        ticket_type = request.query_params.get('type', 'apply_asset')
        plugin = get_ticket_plugin(ticket_type)
        if org_id == Organization.ROOT_ID:
            if not plugin.allow_global or not plugin.global_options_permission or not cast('User', request.user).has_perm(plugin.global_options_permission):
                raise PermissionDenied()
        elif not Organization.objects.filter(pk=org_id).exists() or not (
            available_users(org_id).filter(pk=request.user.pk).exists() or cast('User', request.user).is_superuser
        ):
            raise PermissionDenied()
        with tmp_to_root_org():
            workflows = Workflow.get_org_related_flows(org_id).filter(
                type=ticket_type, is_system=False, enabled=True, active_version__published_at__isnull=False,
            )
            workflows = workflows.select_related('active_version').prefetch_related(
                'active_version__nodes',
            )
            workflows = plugin.filter_workflow_options(request, org_id, workflows)
            return Response([
                {'id': str(workflow.pk), 'name': str(workflow.display_name), 'type': workflow.type,
                 'requires_acl_reviewers': workflow.requires_acl_reviewers}
                for workflow in workflows
            ])

    @action(detail=True, methods=['post'])
    def publish(self, request: Request, **kwargs: object) -> Response:
        workflow = self.get_object()
        serializer = WorkflowPublishSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        version = publish_workflow(workflow, actor=request.user, **serializer.validated_data)
        return Response(WorkflowVersionSerializer(version).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def versions(self, request: Request, **kwargs: object) -> Response:
        versions = self.get_object().versions.filter(published_at__isnull=False)
        page = self.paginate_queryset(versions)
        data = WorkflowVersionSerializer(page if page is not None else versions, many=True).data
        return self.get_paginated_response(data) if page is not None else Response(data)


class WorkflowInstanceViewSet(viewsets.ReadOnlyModelViewSet):
    page_default_limit = 50
    page_max_limit = 200
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowInstanceSerializer
    filterset_fields = ['ticket', 'state', 'version']

    def get_queryset(self):
        qs = WorkflowInstance.objects.select_related('version__workflow').prefetch_related(
            'node_instances__node', 'node_instances__tasks',
        )
        if self.action == 'retrieve':
            qs = qs.prefetch_related('version__nodes', 'version__edges')
        if not current_org.is_root():
            qs = qs.filter(org_id=str(current_org.id))
        if not (cast('User', self.request.user).has_perm('tickets.view_workflowinstance') or
                cast('User', self.request.user).has_perm('audits.view_ticketaudit')):
            qs = qs.filter(Q(applicant=self.request.user) | Q(node_instances__tasks__assignee=self.request.user) |
                           Q(ticket__cc_users=self.request.user) |
                           Q(ticket__beneficiaries__user=self.request.user)).distinct()
        return qs

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return WorkflowInstanceDetailSerializer
        return self.serializer_class

    @action(detail=True, methods=['get'])
    def events(self, request: Request, **kwargs: object) -> Response:
        instance = self.get_object()
        events = instance.events.all()
        page = self.paginate_queryset(events)
        context = {**self.get_serializer_context(), 'workflow_instance': instance}
        data = WorkflowEventSerializer(page if page is not None else events, many=True, context=context).data
        return self.get_paginated_response(data) if page is not None else Response(data)

    @action(detail=True, methods=['post'])
    def cancel(self, request: Request, **kwargs: object) -> Response:
        instance = self.get_object()
        serializer = WorkflowDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = WorkflowEngine().cancel(instance, request.user, **serializer.validated_data)
        return Response(WorkflowInstanceSerializer(instance).data)


class ApprovalTaskViewSet(viewsets.ReadOnlyModelViewSet):
    page_default_limit = 50
    page_max_limit = 200
    permission_classes = [IsAuthenticated]
    serializer_class = ApprovalTaskSerializer
    filterset_fields = ['state', 'node_instance__instance']

    def get_queryset(self):
        qs = ApprovalTask.objects.filter(assignee=self.request.user).select_related(
            'node_instance__node', 'node_instance__instance__version__workflow',
        )
        if not current_org.is_root():
            qs = qs.filter(node_instance__instance__org_id=current_org.id)
        return qs

    def _decide(
            self, request: Request, operation: Literal['approve', 'reject', 'transfer', 'add_approver'],
    ) -> Response:
        task = self.get_object()
        serializer_class = WorkflowReassignSerializer if operation in ('transfer', 'add_approver') else WorkflowDecisionSerializer
        if operation == 'approve':
            from tickets.serializers.workflow import WorkflowApproveSerializer
            serializer_class = WorkflowApproveSerializer
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        if 'target' in data:
            target = available_users(task.node_instance.instance.org_id).filter(pk=data['target']).first()
            if target is None:
                raise ValidationError({'target': gettext('Select an active member of this organization.')})
            data['target'] = target
        instance = getattr(WorkflowEngine(), operation)(task, request.user, **data)
        return Response(WorkflowInstanceSerializer(instance).data)

    @action(detail=True, methods=['get'])
    def candidates(self, request: Request, **kwargs: object) -> Response:
        task = self.get_object()
        users = available_users(task.node_instance.instance.org_id).exclude(
            pk__in=task.node_instance.tasks.filter(assignee__isnull=False).values('assignee_id')
        )
        instance = task.node_instance.instance
        excluded = excluded_approver_ids(task.node_instance.node.config, instance.context, instance.applicant_id)
        if excluded:
            users = users.exclude(pk__in=excluded)
        search = request.query_params.get('search', '')[:128]
        if search:
            users = users.filter(Q(name__icontains=search) | Q(username__icontains=search))
        page = self.paginate_queryset(users.order_by('name', 'id').values('id', 'name', 'username'))
        return self.get_paginated_response(page)

    @action(detail=True, methods=['get'], url_path='resource-options')
    def resource_options(self, request: Request, **kwargs: object) -> Response:
        from tickets.workflow.resources import resource_options
        task = self.get_object()
        return Response(resource_options(task.node_instance.instance, task, request.user, request.query_params))

    @action(detail=True, methods=['post'], url_path='adjust-resources')
    def adjust_resources(self, request: Request, **kwargs: object) -> Response:
        from tickets.serializers.workflow import WorkflowResourceSerializer
        serializer = WorkflowResourceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = WorkflowEngine().adjust_resources(self.get_object(), request.user, **serializer.validated_data)
        return Response(WorkflowInstanceSerializer(instance).data)

    @action(detail=True, methods=['post'])
    def approve(self, request: Request, **kwargs: object) -> Response:
        return self._decide(request, 'approve')

    @action(detail=True, methods=['post'])
    def reject(self, request: Request, **kwargs: object) -> Response:
        return self._decide(request, 'reject')

    @action(detail=True, methods=['post'])
    def transfer(self, request: Request, **kwargs: object) -> Response:
        return self._decide(request, 'transfer')

    @action(detail=True, methods=['post'], url_path='add-approver')
    def add_approver(self, request: Request, **kwargs: object) -> Response:
        return self._decide(request, 'add_approver')
