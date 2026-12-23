# -*- coding: utf-8 -*-
from typing import cast

from rest_framework_bulk.mixins import BulkCreateModelMixin, BulkDestroyModelMixin

from common.api.generic import JMSModelViewSet
from common.utils.http import is_true
from ops.filters import ScriptFilterSet
from rbac.permissions import RBACPermission
from users.models import User
from ..models import Script
from ..serializers import ScriptSerializer
from ..workspace_scope import WorkspaceResourcePermission, workspace_scope_q
from workspaces.utils import get_request_workspace

__all__ = [
    'ScriptViewSet'
]


class ScriptViewSet(BulkCreateModelMixin, BulkDestroyModelMixin, JMSModelViewSet):
    queryset = Script.objects.all()
    serializer_class = ScriptSerializer
    permission_classes = (RBACPermission, WorkspaceResourcePermission)
    search_fields = ('name', 'comment')
    filterset_class = ScriptFilterSet
    ordering_fields = (  # pyright: ignore[reportAssignmentType]
        'name', 'module', 'scope', 'created_by', 'date_created',
        'date_updated',
    )

    def allow_bulk_destroy(self, qs, filtered):
        for obj in filtered:
            self.check_object_permissions(self.request, obj)
        return True

    def get_queryset(self):
        queryset = super().get_queryset()
        if getattr(self, 'swagger_fake_view', False):
            return queryset.none()
        user = cast(User, self.request.user)
        workspace = get_request_workspace(self.request)
        queryset = queryset.filter(workspace_scope_q(workspace, user))
        if is_true(self.request.query_params.get('only_mine')):
            queryset = queryset.filter(creator=user)
        return queryset
