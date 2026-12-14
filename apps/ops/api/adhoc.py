# -*- coding: utf-8 -*-
from django.db.models import Q
from rest_framework_bulk.mixins import BulkCreateModelMixin, BulkDestroyModelMixin

from common.api.generic import JMSModelViewSet
from common.permissions import IsOwnerOrAdminWritable
from common.utils.http import is_true
from ops.filters import AdHocFilterSet
from rbac.permissions import RBACPermission
from ..const import Scope
from ..models import AdHoc
from ..serializers import AdHocSerializer

__all__ = [
    'AdHocViewSet'
]


class AdHocViewSet(BulkCreateModelMixin, BulkDestroyModelMixin, JMSModelViewSet):
    queryset = AdHoc.objects.all()
    serializer_class = AdHocSerializer
    permission_classes = (RBACPermission, IsOwnerOrAdminWritable)
    search_fields = ('name', 'comment')
    filterset_class = AdHocFilterSet
    ordering_fields = (
        'name', 'module', 'scope', 'created_by', 'date_created',
        'date_updated',
    )

    def allow_bulk_destroy(self, qs, filtered):
        for obj in filtered:
            self.check_object_permissions(self.request, obj)
        return True

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        if is_true(self.request.query_params.get('only_mine')):
            queryset = queryset.filter(creator=user)
        else:
            queryset = queryset.filter(Q(creator=user) | Q(scope=Scope.public))
        return queryset
