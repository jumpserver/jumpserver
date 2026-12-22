import abc
from collections import defaultdict
from uuid import UUID

from django.conf import settings
from django.db.models import F, FilteredRelation, Q, QuerySet, Value
from django.db.models.functions import Coalesce, NullIf
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import ListSerializer

from assets.models import Asset, FavoriteAsset, FavoriteFolder, MyAsset, Node
from common.api.mixin import ExtraFilterFieldsMixin
from common.utils import get_logger, lazyproperty, is_uuid
from orgs.utils import tmp_to_root_org
from perms import serializers
from perms.filters import PermedAssetFilterSet
from perms.pagination import NodePermedAssetPagination, AllPermedAssetPagination
from perms.serializers.asset_page import GrantedAssetPageSerializer
from perms.utils import UserPermAssetUtil, PermAssetDetailUtil
from perms.utils.granted_list_tree import (
    GrantedListTreeQuerySerializer, favorite_list_tree, granted_list_tree,
)
from .mixin import SelfOrPKUserMixin

__all__ = [
    'UserAllPermedAssetsApi',
    'UserDirectPermedAssetsApi',
    'UserFavoriteAssetsApi',
    'UserPermedNodeAssetsApi',
    'UserPermedAssetRetrieveApi',
]

logger = get_logger(__name__)


class UserPermedAssetRetrieveApi(SelfOrPKUserMixin, RetrieveAPIView):
    serializer_class = serializers.AssetPermedDetailSerializer

    def get_object(self):
        with tmp_to_root_org():
            asset_id = self.kwargs.get('pk')
            util = PermAssetDetailUtil(self.user, asset_id)
            asset = util.asset
            asset.permed_accounts = util.get_permed_accounts_for_user()
            asset.permed_protocols = util.get_permed_protocols_for_user()
            return asset


class BaseUserPermedAssetsApi(SelfOrPKUserMixin, ExtraFilterFieldsMixin, ListAPIView):
    ordering = []
    search_fields = (
        'name', 'address', 'comment',
        'user_custom__name', 'user_custom__comment',
    )
    ordering_fields = ("name", "address", "connectivity", "date_updated")
    filterset_class = PermedAssetFilterSet
    serializer_class: type[serializers.AssetPermedSerializer] = serializers.AssetPermedSerializer

    def get_queryset(self) -> QuerySet[Asset]:
        if getattr(self, 'swagger_fake_view', False):
            return Asset.objects.none()
        assets = self.with_user_values(self.get_assets())
        return self.serializer_class.setup_eager_loading(assets)

    def with_user_values(self, assets: QuerySet[Asset]) -> QuerySet[Asset]:
        if settings.ASSET_SIZE == 'small':
            self.ordering = ['name']
        custom_user_id = self.user.id if self.need_custom_value_user else None
        return assets.alias(
            user_custom=FilteredRelation(
                'my_assets',
                condition=Q(my_assets__user_id=custom_user_id),
            )
        )

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        ordering = self.request.query_params.get('order')
        if not self.need_custom_value_user or ordering not in ('name', '-name'):
            return queryset
        prefix = '-' if ordering.startswith('-') else ''
        queryset = queryset.alias(
            display_name=Coalesce(
                NullIf(F('user_custom__name'), Value('')),
                F('name'),
            )
        )
        return queryset.order_by(f'{prefix}display_name')

    def get_serializer(self, *args, **kwargs):
        if len(args) == 1 and kwargs.get('many', False) and self.need_custom_value_user:
            MyAsset.set_asset_custom_value(args[0], self.user)
        return super().get_serializer(*args, **kwargs)

    @lazyproperty
    def need_custom_value_user(self):
        return True

    @abc.abstractmethod
    def get_assets(self):
        return Asset.objects.none()

    query_asset_util: UserPermAssetUtil

    @lazyproperty
    def query_asset_util(self):
        return UserPermAssetUtil(self.user)


class UserAllPermedAssetsApi(BaseUserPermedAssetsApi):
    pagination_class = AllPermedAssetPagination
    _project_page = False
    _page_params = frozenset({
        'limit', 'offset', 'order', 'fields', 'fields!', 'fields_size', 'search',
        'type', 'category', 'protocols', 'platform', 'zone', 'is_active',
        'name', 'address', 'comment', 'user_name', 'user_comment',
    })

    def _can_project_page(self, request: Request) -> bool:
        # Tree subclasses, arbitrary relation filters and node queries have different joins.
        if type(self) is not UserAllPermedAssetsApi or not self.request_user_is_self():
            return False
        renderer = getattr(request, 'accepted_renderer', None)
        if request.method != 'GET' or getattr(renderer, 'format', None) != 'json':
            return False
        params = request.query_params
        if not params.get('limit') or not self._page_params.issuperset(params):
            return False
        order = params.get('order')
        if order not in ('name', '-name') and not (order is None and settings.ASSET_SIZE == 'small'):
            return False
        paginator = self.paginator
        return isinstance(paginator, AllPermedAssetPagination) and bool(paginator.get_limit(request))

    def check_permissions(self, request: Request) -> None:
        self._project_page = self._can_project_page(request)
        if self._project_page:
            # RBAC can check view_myassets without building the entire queryset first.
            self.perm_model = Asset
        super().check_permissions(request)

    def get_queryset(self) -> QuerySet[Asset]:
        # SearchFilter may rebuild the outer queryset for an EXISTS condition.
        if self._project_page:
            return self.with_user_values(self.query_asset_util.get_list_assets())
        return super().get_queryset()

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        # The workbench and user details share this list. Subclasses such
        # as the standalone asset tree keep their own response format.
        if type(self) is UserAllPermedAssetsApi and 'tree_view' in request.query_params:
            return self.get_list_tree(request)
        if not self._project_page:
            return super().list(request, *args, **kwargs)

        queryset = self.filter_queryset(self.get_queryset())
        context = self.get_serializer_context()
        item = GrantedAssetPageSerializer(context=context)
        page = self.paginate_queryset(item.project(queryset))
        result = ListSerializer(page, child=item, context=context)
        return self.get_paginated_response(result.data)

    def get_list_tree(self, request: Request) -> Response:
        serializer = GrantedListTreeQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        options = serializer.validated_data
        view = options['tree_view']
        util = self.query_asset_util
        assets = util.get_favorite_assets() if view == 'favorites' else util.get_list_assets()
        matched = self.filter_queryset(self.with_user_values(assets))
        if view == 'favorites':
            result = favorite_list_tree(matched, util, options)
        else:
            result = granted_list_tree(matched, util, options)
        return Response({'tree_view': view, **result})

    def get_assets(self):
        if self.user.is_superuser and self.request.query_params.get('id'):
            return Asset.objects.filter(id=self.request.query_params.get('id'))

        node_id = self.request.query_params.get('node_id')
        if is_uuid(node_id):
            __, assets = self.query_asset_util.get_node_all_assets(node_id)
        else:
            assets = self.query_asset_util.get_all_assets()
        return assets


class UserDirectPermedAssetsApi(BaseUserPermedAssetsApi):
    def get_assets(self):
        return self.query_asset_util.get_direct_assets()


class UserFavoriteAssetsApi(BaseUserPermedAssetsApi):
    def get_assets(self):
        favorite_asset_ids = FavoriteAsset.objects.filter(
            user=self.user,
        ).values('asset_id')
        assets = Asset.objects.all().valid().filter(id__in=favorite_asset_ids)
        folder_id = self.request.query_params.get('folder_id')
        if not is_uuid(folder_id):
            return assets
        folders = list(
            FavoriteFolder.objects.filter(user=self.user)
            .values_list('id', 'parent_id')
        )
        children_by_parent = defaultdict(list)
        for child_id, parent_id in folders:
            children_by_parent[parent_id].append(child_id)
        folder_ids = set()
        pending = [UUID(folder_id)]
        while pending:
            current = pending.pop()
            if current in folder_ids:
                continue
            folder_ids.add(current)
            pending.extend(children_by_parent.get(current, ()))
        folder_asset_ids = FavoriteAsset.objects.filter(
            user=self.user, folder_id__in=folder_ids,
        ).values('asset_id')
        return assets.filter(id__in=folder_asset_ids)


class UserPermedNodeAssetsApi(BaseUserPermedAssetsApi):
    pagination_class = NodePermedAssetPagination
    pagination_node: Node

    def get_assets(self):
        node_id = self.kwargs.get("node_id")
        node, assets = self.query_asset_util.get_node_all_assets(node_id)
        self.pagination_node = node
        return assets
