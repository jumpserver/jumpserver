from typing import Any

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.generics import get_object_or_404
from rest_framework.request import Request
from rest_framework.response import Response

from common.api import JMSModelViewSet
from common.tree import TreeNodeSerializer
from ..models import Permission, Role
from ..serializers import PermissionSerializer

__all__ = ['PermissionViewSet']


class PermissionViewSet(JMSModelViewSet):
    perm_model = Permission
    rbac_perms = {'get_tree': 'rbac.view_permission'}
    queryset = Permission.objects.none()
    filterset_fields = ['codename']
    custom_filter_fields = [
        {
            'name': 'scope', 'example': 'org',
            'schema': {'type': 'string', 'enum': Role.Scope.values, 'default': 'org'},
        },
        {
            'name': 'role', 'schema': {'type': 'string', 'format': 'uuid'},
            'description': 'The role ID determines the permissions and overrides scope.',
        },
    ]
    serializer_classes = {
        'get_tree': TreeNodeSerializer,
        'default': PermissionSerializer
    }
    scope = 'org'
    check_disabled = False
    http_method_names = ['get', 'option', 'head']

    @extend_schema(responses={
        200: OpenApiResponse(TreeNodeSerializer(many=True), description='Permission tree nodes.'),
        403: OpenApiResponse(description='Requires rbac.view_permission.'),
    })
    @action(methods=['GET'], detail=False, url_path='tree', pagination_class=None)
    def get_tree(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        queryset = self.get_queryset()
        if self.scope not in Role.Scope.values:
            raise ValidationError({'scope': _('Invalid value.')})
        queryset = self.filter_queryset(queryset).distinct()
        tree_nodes = Permission.create_tree_nodes(
            queryset, scope=self.scope, check_disabled=self.check_disabled
        )
        serializer = self.get_serializer(tree_nodes, many=True)
        return Response(serializer.data)

    def get_queryset(self):
        self.scope = self.request.query_params.get('scope') or 'org'
        role_id = self.request.query_params.get('role')

        if role_id:
            role = get_object_or_404(Role, pk=role_id)
            self.scope = role.scope
            queryset = role.get_permissions()
        else:
            queryset = Permission.get_permissions(self.scope)
        queryset = queryset.prefetch_related('content_type')
        return queryset
