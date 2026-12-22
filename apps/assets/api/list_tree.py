from typing import Any

from django.contrib.auth.models import PermissionsMixin
from django.db.models import QuerySet
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from assets.utils.label_tree import LabelListTree, LabelTreeFilterBackend, LabelTreeQuerySerializer
from assets.utils.list_tree import FilteredListTree, ListTreeQuerySerializer
from orgs.mixins.api import OrgBulkModelViewSet


class AssetTreeListViewSet(OrgBulkModelViewSet):
    """Optional tree representation of exactly the results visible to this list."""

    tree_views: tuple[str, ...] = ('nodes', 'types', 'labels')
    default_added_filters = (*OrgBulkModelViewSet.default_added_filters, LabelTreeFilterBackend)
    page_no_limit = False

    def setup_eager_loading(self, queryset: QuerySet, is_paginated: bool = False) -> QuerySet | list:
        # Serializers can evaluate an entire unpaginated queryset to populate
        # relation counts. The tree aggregates the filtered queryset itself.
        if self.page_no_limit and 'tree_view' in self.request.query_params:
            return queryset
        return super().setup_eager_loading(queryset, is_paginated=is_paginated)

    def get_list_tree(self, queryset: QuerySet, options: dict[str, Any]) -> dict:
        return FilteredListTree(queryset, options).render()

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        params = request.query_params
        if not self.tree_views or 'tree_view' not in params or params.get('format') in ('csv', 'xlsx'):
            return super().list(request, *args, **kwargs)

        serializer_class = LabelTreeQuerySerializer if params['tree_view'] == 'labels' else ListTreeQuerySerializer
        serializer = serializer_class(data=params)
        serializer.is_valid(raise_exception=True)
        options = serializer.validated_data
        view = options['tree_view']
        if view not in self.tree_views:
            raise ValidationError({'tree_view': view})
        # The normal list permission has already been checked by DRF. A list
        # permission alone must not expose unrelated tree metadata.
        if view == 'labels':
            permissions = ['labels.view_label']
        elif view == 'users':
            permissions = []
        else:
            permissions = ['assets.view_asset']
            if view != 'types':
                permissions.append('assets.view_node')
        user = request.user
        if permissions and (not isinstance(user, PermissionsMixin) or not user.has_perms(permissions)):
            raise PermissionDenied()

        # Suppress the default list slice even for requests without a limit.
        self.page_no_limit = True
        queryset = self.filter_queryset(self.get_queryset())
        if view == 'labels':
            result = LabelListTree(queryset, options).render()
        else:
            result = self.get_list_tree(queryset, options)
        return Response({'tree_view': view, **result})
