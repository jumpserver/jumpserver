from typing import Any

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from django.views.decorators.clickjacking import xframe_options_sameorigin
from drf_spectacular.utils import extend_schema, OpenApiParameter
from rest_framework import status, mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response

from accounts.filters import AutomationAssetFilterSet, AutomationExecutionFilterSet
from accounts.models import AutomationExecution
from accounts.tasks import execute_account_automation_task
from assets import serializers
from assets.models import Asset, BaseAutomation, Node
from common.const.choices import Trigger
from orgs.mixins import generics

__all__ = [
    'AutomationAssetsListApi', 'AutomationRemoveAssetApi',
    'AutomationAddAssetApi', 'AutomationNodeAddRemoveApi',
    'AutomationExecutionViewSet'
]


class AccountPreviewMixin:
    rbac_perms = {'preview': 'accounts.view_account'}

    @action(methods=['post'], detail=False)
    def preview(self, request):
        name = self.model._meta.model_name
        if not any(request.user.has_perm(f'accounts.{op}_{name}') for op in ('add', 'change')):
            raise PermissionDenied()
        serializer = self.preview_serializer(data=request.data, context={'model': self.model})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        asset_ids = {asset.pk for asset in data.pop('assets', [])}
        node_assets = Node.get_nodes_all_assets(*data.pop('nodes', []))
        asset_ids.update(node_assets.values_list('pk', flat=True))
        offset = data.pop('offset')
        limit = data.pop('limit')
        search = data.pop('search')
        plan = self.model(**data)
        return Response(plan.preview_accounts(Asset.objects.filter(pk__in=asset_ids), offset, limit, search))


class AutomationAssetsListApi(generics.ListAPIView):
    model = BaseAutomation
    queryset = Asset.objects.none()
    serializer_class = serializers.AutomationAssetsSerializer
    filterset_class = AutomationAssetFilterSet
    search_fields = ("name", "address")

    def get_object(self):
        pk = self.kwargs.get('pk')
        return get_object_or_404(self.model, pk=pk)

    def get_queryset(self):
        instance = self.get_object()
        assets = instance.get_all_assets().only(
            *self.serializer_class.Meta.only_fields
        )
        return assets


class AutomationRemoveAssetApi(generics.UpdateAPIView):
    model = BaseAutomation
    queryset = BaseAutomation.objects.all()
    serializer_class = serializers.UpdateAssetSerializer
    http_method_names = ['patch']

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.serializer_class(data=request.data)

        if not serializer.is_valid():
            return Response({'error': serializer.errors})

        assets = serializer.validated_data.get('assets')
        if assets:
            instance.assets.remove(*tuple(assets))
        return Response({'msg': 'ok'})


class AutomationAddAssetApi(generics.UpdateAPIView):
    model = BaseAutomation
    queryset = BaseAutomation.objects.all()
    serializer_class = serializers.UpdateAssetSerializer
    http_method_names = ['patch']

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.serializer_class(data=request.data)
        if serializer.is_valid():
            assets = serializer.validated_data.get('assets')
            if assets:
                instance.assets.add(*tuple(assets))
            return Response({"msg": "ok"})
        else:
            return Response({"error": serializer.errors})


NODE_UPDATE_ACTIONS = ('add', 'remove')


@extend_schema(
    parameters=[
        OpenApiParameter(
            name='action', type=str, location=OpenApiParameter.QUERY,
            required=True, enum=NODE_UPDATE_ACTIONS,
            description=_('Add nodes to or remove nodes from the automation.'),
        ),
    ],
    responses={
        200: {
            'type': 'object',
            'properties': {'msg': {'type': 'string', 'enum': ['ok']}},
            'required': ['msg'],
        },
        400: {
            'type': 'object',
            'properties': {
                'error': {'oneOf': [{'type': 'string'}, {'type': 'object'}]},
            },
            'required': ['error'],
        },
    },
)
class AutomationNodeAddRemoveApi(generics.UpdateAPIView):
    model = BaseAutomation
    serializer_class = serializers.UpdateNodeSerializer
    http_method_names = ['patch']

    def update(self, request, *args, **kwargs):
        action_params = NODE_UPDATE_ACTIONS
        action = request.query_params.get('action')
        if action not in action_params:
            err_info = _("The parameter 'action' must be [{}]".format(','.join(action_params)))
            return Response({"error": err_info}, status=status.HTTP_400_BAD_REQUEST)

        instance = self.get_object()
        serializer = self.serializer_class(data=request.data)
        if serializer.is_valid():
            nodes = serializer.validated_data.get('nodes')
            if nodes:
                # eg: plan.nodes.add(*tuple(assets))
                getattr(instance.nodes, action)(*tuple(nodes))
            return Response({"msg": "ok"})
        else:
            return Response({"error": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)


class AutomationExecutionViewSet(
    mixins.CreateModelMixin, mixins.ListModelMixin,
    mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    search_fields = ('id', 'trigger', 'automation__name')
    filterset_class = AutomationExecutionFilterSet
    serializer_class = serializers.AutomationExecutionSerializer
    execute_task = execute_account_automation_task
    tp: str

    def get_queryset(self):
        queryset = AutomationExecution.objects.all()
        return queryset

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        automation = serializer.validated_data.get('automation')
        from accounts.models import CredentialRotationRecord
        from accounts.credential_rotation.execution import execute
        from rest_framework.exceptions import ValidationError, PermissionDenied
        if not automation or automation.type != self.tp:
            raise ValidationError(_('Invalid automation task type.'))
        rotation = CredentialRotationRecord.objects.filter(change_automation_id=automation.id).first()
        if rotation:
            if not request.user.has_perm('accounts.change_applicationcredential'):
                raise PermissionDenied()
            execution = execute(rotation.id, operator=request.user.name)
            return Response({
                'task': str(execution.id), 'credential_id': str(rotation.credential_id),
            }, status=status.HTTP_201_CREATED)
        task = self.execute_task.delay(
            pid=str(automation.pk), trigger=Trigger.manual, tp=self.tp
        )
        return Response({'task': task.id}, status=status.HTTP_201_CREATED)

    @xframe_options_sameorigin
    @action(methods=['get'], detail=True, url_path='report')
    def report(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponse:
        execution = self.get_object()
        report = execution.manager.gen_report(user=request.user)
        return HttpResponse(report)
