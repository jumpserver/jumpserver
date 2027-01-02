# -*- coding: utf-8 -*-
#

from django.db.models import F, QuerySet

from common.api import JMSBulkRelationModelViewSet
from orgs.utils import current_org
from .. import serializers
from ..models import User, UserGroup

__all__ = ['UserUserGroupRelationViewSet']


class UserUserGroupRelationViewSet(JMSBulkRelationModelViewSet):
    perm_model = UserGroup
    filterset_fields = ('user', 'usergroup')
    search_fields = ('user__name', 'user__username', 'usergroup__name')
    serializer_class = serializers.User2GroupRelationSerializer
    m2m_field = User.groups.field
    rbac_perms = {
        'create': 'users.change_usergroup',
        'bulk_destroy': 'users.change_usergroup',
    }

    def get_queryset(self) -> QuerySet:
        queryset = super().get_queryset()
        if not current_org.is_root():
            queryset = queryset.filter(usergroup__org_id=current_org.id)
        return queryset.annotate(
            user_display=F('user__name'), usergroup_display=F('usergroup__name')
        )

    def allow_bulk_destroy(self, qs, filtered):
        if filtered.count() != 1:
            return False
        else:
            return True
