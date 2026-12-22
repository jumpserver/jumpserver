# -*- coding: utf-8 -*-
#

from collections.abc import Sequence
from copy import copy
from typing import Any
from urllib.parse import urlencode

from django.db.models import QuerySet
from django.http import QueryDict
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.request import Request, clone_request
from rest_framework.response import Response

from assets.api.list_tree import AssetTreeListViewSet
from common.api import ExtraFilterFieldsMixin
from orgs.mixins import generics
from perms import serializers
from perms.filters import AssetPermissionFilter
from perms.models import AssetPermission
from perms.utils import get_permission_metrics, get_permission_tree_metrics
from perms.utils.list_tree import get_permission_list_tree
from perms.utils.permission_tree_cache import PermissionMetricResult, cached_permission_metrics
from perms.utils.tree_metrics import PermissionMetricItem

__all__ = ['AssetPermissionViewSet', 'AssetPermissionTreeMetricsApi']


class AssetPermissionViewSet(AssetTreeListViewSet):
    """
    资产授权列表的增删改查api
    """
    model = AssetPermission
    serializer_classes = {
        'default': serializers.AssetPermissionSerializer,
        'list': serializers.AssetPermissionListSerializer,
    }
    filterset_class = AssetPermissionFilter
    search_fields = ('name',)

    tree_views = ('assets', 'users', 'labels')

    def get_list_tree(self, queryset: QuerySet, options: dict[str, Any]) -> dict:
        options['tree_counts'] = self.request.query_params.get('tree_counts', 'true') not in ('false', '0')
        return get_permission_list_tree(queryset, options)


@extend_schema_view(post=extend_schema(responses={200: serializers.PermissionTreeMetricsResponseSerializer}))
class AssetPermissionTreeMetricsApi(generics.CreateAPIView):
    """Return rule counts for visible resources in the current list context."""

    model = AssetPermission
    serializer_class = serializers.PermissionTreeMetricsQuerySerializer
    rbac_perms = {
        'POST': 'perms.view_assetpermission',
    }

    @staticmethod
    def filtered_permissions(request: Request, filters: dict[str, list[str]]) -> QuerySet[AssetPermission]:
        # Reuse all list filters (including search, label and dynamic operators)
        # without pagination, serializer relation counts or a tree selection.
        view = AssetPermissionViewSet()
        view.request = clone_request(request, 'GET')
        view.request._request = copy(request._request)
        view.request._request.GET = QueryDict(urlencode(filters, doseq=True))
        view.action = 'list'
        view.args = ()
        view.kwargs = {}
        view.format_kwarg = None
        return ExtraFilterFieldsMixin.filter_queryset(view, view.get_queryset())

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if 'metrics' in data:
            metrics = data['metrics']

            def compute(items: Sequence[PermissionMetricItem]) -> list[PermissionMetricResult]:
                permissions = self.filtered_permissions(request, data['filters'])
                return get_permission_metrics(items, metrics, permissions)

            counts = cached_permission_metrics(
                data['resources'], metrics, filters=data['filters'], fresh=data['fresh'],
                user_id=str(request.user.pk), compute=compute,
            )
            return Response({'metrics': metrics, 'results': counts})
        results = get_permission_tree_metrics(
            items=data['resources'], metric=data['metric'],
            permissions=self.filtered_permissions(request, data['filters']),
        )
        return Response({
            'metric': data['metric'],
            'results': results,
        })
