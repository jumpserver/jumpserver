import abc
from typing import Any

from django.conf import settings
from django.db import connections
from django.db.models import F, FilteredRelation, Q, QuerySet, Value
from django.db.models.functions import Coalesce, NullIf
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import ListSerializer

from assets.filters import ProtocolFilter, get_name_option
from assets.models import Asset, FavoriteAsset, FavoriteFolder, MyAsset, Node, Protocol
from common.api.mixin import ExtraFilterFieldsMixin
from common.drf.filters import SearchFilter
from common.drf.suggestions import text_options
from common.exceptions import JMSObjectDoesNotExist
from common.tree import TREE_SEARCH_LIMIT
from common.utils import get_logger, lazyproperty, parse_uuid
from orgs.utils import current_org, tmp_to_root_org
from perms import serializers
from perms.filters import PermedAssetFilterSet
from perms.pagination import AllPermedAssetPagination, LimitedPermedAssetPagination
from perms.serializers.asset_page import GrantedAssetPageSerializer
from perms.utils import FavoriteAssetQuery, UserPermAssetUtil, PermAssetDetailUtil
from perms.utils.granted_list_tree import (
    GrantedListTreeQuerySerializer, favorite_list_tree, granted_list_tree,
)
from perms.utils.granted_tree_search import search_granted_tree
from .mixin import SelfOrPKUserMixin

__all__ = [
    'UserAllPermedAssetsApi',
    'UserDirectPermedAssetsApi',
    'UserFavoriteAssetsApi',
    'UserPermedNodeAssetsApi',
    'UserPermedAssetRetrieveApi',
]

logger = get_logger(__name__)
LARGE_GRANT_THRESHOLD = 1000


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
    # Checking RBAC and OPTIONS must not construct an authorized asset list.
    perm_model = Asset
    pagination_class = AllPermedAssetPagination
    _project_page = False
    _name_option: str | None = None
    _option_fields = {
        'name': 'name',
        'address': 'address',
        'zone': 'zone__name',
        'platform': 'platform__name',
        'user_name': 'user_custom__name',
    }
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
        if self._project_page or self._name_option:
            return self.with_search_values(assets)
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

    def filter_queryset(self, queryset: QuerySet[Asset]) -> QuerySet[Asset]:
        queryset = super().filter_queryset(queryset)
        ordering = self.request.query_params.get('order')
        if not ordering and self.ordering == ['name']:
            return queryset.order_by('name', 'pk')
        if self._project_page and ordering and ordering not in ('name', '-name'):
            return queryset.order_by(ordering, 'pk')
        if not self.need_custom_value_user or ordering not in ('name', '-name'):
            return queryset
        prefix = '-' if ordering.startswith('-') else ''
        queryset = queryset.alias(
            display_name=Coalesce(
                NullIf(F('user_custom__name'), Value('')),
                F('name'),
            )
        )
        # Aliases and names across organizations can coincide. A unique
        # tiebreaker keeps LIMIT/OFFSET pages disjoint even with a top-N sort.
        return queryset.order_by(f'{prefix}display_name', 'pk')

    def get_serializer(self, *args, **kwargs):
        if len(args) == 1 and kwargs.get('many', False) and self.need_custom_value_user:
            MyAsset.set_asset_custom_value(args[0], self.user)
        return super().get_serializer(*args, **kwargs)

    @property
    def include_favorite(self) -> bool:
        return self.request_user_is_self() and self.request.query_params.get('include_favorite') == '1'

    @property
    def authorized_favorites_only(self) -> bool:
        # Saved associations can outlive a grant. A linked search must use live grants.
        return 'global_search' in self.request.query_params or super().authorized_favorites_only

    def get_paginated_response(self, data: list[dict[str, Any]]) -> Response:
        if (data and 'id' in data[0] and self.request_user_is_self()
                and self.request.query_params.get('include_node_paths') == '1'):
            paths = self.query_asset_util.get_asset_node_paths({str(row['id']) for row in data})
            for row in data:
                row['node_paths'] = paths.get(str(row['id']), [])
        if self.include_favorite and data and 'id' in data[0]:
            # The page already determines which assets may be displayed.
            saved = FavoriteAsset.saved_for(self.user).filter(asset_id__in=[row['id'] for row in data])
            by_asset = {
                str(pk): {'folder': folder}
                for pk, folder in saved.values_list('asset_id', 'folder_id')
            }
            for row in data:
                row['favorite'] = by_asset.get(str(row['id']))
        return super().get_paginated_response(data)

    @lazyproperty
    def need_custom_value_user(self):
        return True

    @abc.abstractmethod
    def get_assets(self):
        return Asset.objects.none()

    query_asset_util: UserPermAssetUtil

    @lazyproperty
    def query_asset_util(self) -> UserPermAssetUtil:
        return UserPermAssetUtil(self.user)

    _page_params = frozenset({
        'limit', 'offset', 'order', 'fields', 'fields!', 'fields_size', 'search', 'display',
        'type', 'category', 'protocols', 'protocols__exact', 'platform', 'zone', 'zone__exact',
        'is_active', 'connectable_protocols',
        'connectivity', 'connectivity__exact', 'connectivity__in',
        'connectivity!', 'connectivity__exact!', 'connectivity__in!',
        'name', 'address', 'comment', 'user_name', 'user_comment', 'node_id', 'include_favorite',
        'q', 'search__icontains_any', 'search__icontains_all', 'global_search', 'include_node_paths',
    } | {
        f'{field}__{lookup}' for field in ('name', 'address', 'comment')
        for lookup in ('icontains', 'icontains_any', 'icontains_all', 'startswith')
    })

    @property
    def has_search(self) -> bool:
        return any(
            self.request.query_params.get(k) for k in ('q', 'search', 'search__icontains_any', 'search__icontains_all')
        )

    def with_search_values(self, assets: QuerySet[Asset], *, tree_search: bool = False) -> QuerySet[Asset]:
        # A user has at most one MyAsset row per asset. Use scalar aliases so
        # SearchFilter does not rebuild the wide list query to deduplicate it.
        if self.has_search or tree_search:
            assets = assets.alias(
                custom_name=F('user_custom__name'), custom_comment=F('user_custom__comment'),
            )
            self.search_fields = ('name', 'address', 'comment', 'custom_name', 'custom_comment')
        return assets

    def _can_project_page(self, request: Request) -> bool:
        # Tree subclasses and arbitrary relation filters have different joins.
        if type(self) not in (
            UserAllPermedAssetsApi, UserPermedNodeAssetsApi, UserDirectPermedAssetsApi, UserFavoriteAssetsApi,
        ):
            return False
        renderer = getattr(request, 'accepted_renderer', None)
        if request.method != 'GET' or getattr(renderer, 'format', None) != 'json':
            return False
        params = request.query_params
        allowed = self._page_params
        if type(self) is UserFavoriteAssetsApi:
            allowed = allowed | {'folder_id', 'authorized_only'}
        if not params.get('limit') or not allowed.issuperset(params):
            return False
        order = params.get('order')
        if order and order not in ('name', '-name'):
            # Other sorts are supported on the clients' compact lists. Keep
            # the full-detail API on its existing ordering/serializer path.
            if not params.get('fields') and 'connectable_protocols' not in params:
                return False
            if order.removeprefix('-') not in self.ordering_fields:
                return False
        return isinstance(self.paginator, AllPermedAssetPagination) and bool(self.paginator.get_limit(request))

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        self._name_option = get_name_option(request)
        if self._name_option and self._name_option != 'protocols' and self._name_option not in self._option_fields:
            return Response({'results': []})
        self._project_page = self._can_project_page(request)
        raw = request.query_params.get('connectable_protocols')
        supported = None
        if raw is not None:
            protocols = [p.strip() for p in raw.split(',') if p.strip()]
            if not (self._project_page or self._name_option) or not protocols:
                raise ValidationError({'connectable_protocols': 'Expected protocols on a paginated asset list.'})
            # This is a display filter on configured protocols. The normal
            # connection flow still checks the user's protocol and account grants.
            supported = Protocol.objects.filter(name__in=protocols).order_by().values('asset_id')

        if self._name_option:
            assets = self.filter_queryset(self.get_queryset())
            if supported is not None:
                assets = assets.filter(is_active=True, pk__in=supported)
            if self._name_option == 'protocols':
                return Response({'results': ProtocolFilter.options(assets, request)})
            column = self._option_fields[self._name_option]
            key = column.split('__')[-1]
            return Response({'results': text_options(assets, request, column, key)})

        paginator = self.paginator
        if not self._project_page or not isinstance(paginator, AllPermedAssetPagination):
            return super().list(request, *args, **kwargs)

        queryset = self.filter_queryset(self.get_queryset())
        context = self.get_serializer_context()
        item = GrantedAssetPageSerializer(context=context)
        ids = paginator.paginate_ids(queryset, request, supported)
        if ids is None:
            if supported is not None:
                paginator.unfiltered_count = queryset.count()
                queryset = queryset.filter(is_active=True, pk__in=supported)
            if not queryset.ordered:
                queryset = queryset.order_by('pk')
            page = self.paginate_queryset(item.project(queryset))
        else:
            assets = self.with_user_values(Asset.objects.filter(pk__in=ids).order_by())
            by_id = {asset.pk: asset for asset in item.project(assets)}
            page = [by_id[pk] for pk in ids if pk in by_id]
        result = ListSerializer(page, child=item, context=context)
        response = self.get_paginated_response(result.data)
        if paginator.unfiltered_count is not None:
            response.data['unfiltered_count'] = paginator.unfiltered_count
        return response


class TreeAssetSearchFilter(SearchFilter):
    """Use the asset list's search syntax independently of its current filters."""

    def get_search_condition_groups(self, request: Request) -> list[tuple[str, bool, bool]]:
        return [(request.query_params['tree_search'], False, True)]


class UserAllPermedAssetsApi(BaseUserPermedAssetsApi):
    _tree_search_limit = 1000

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        if type(self) is UserAllPermedAssetsApi and 'tree_view' in request.query_params:
            return self.get_list_tree(request)
        return super().list(request, *args, **kwargs)

    def _search_granted_assets(self, *, tree_search: bool) -> QuerySet[Asset]:
        """Use the normal text and alias filters to bound both live grant paths."""
        util = self.query_asset_util
        # Only large PostgreSQL pages have a costly union to avoid. For a
        # sparse grant set, scanning the inventory first can cost more.
        if (
            len(util.perm_ids) < LARGE_GRANT_THRESHOLD or connections[Asset.objects.db].vendor != 'postgresql'
            or not util.direct_node_keys or util.is_current_org_root_fully_granted()
        ):
            return util.get_list_assets(for_page=True)
        candidates = self.with_user_values(Asset.objects.order_by())
        candidates = self.with_search_values(candidates, tree_search=tree_search)
        backend = TreeAssetSearchFilter() if tree_search else SearchFilter()
        candidates = backend.filter_queryset(self.request, candidates, self)
        ids = list(candidates.values_list('pk', flat=True)[:TREE_SEARCH_LIMIT + 1])
        if not ids:
            return Asset.objects.none()
        if len(ids) > TREE_SEARCH_LIMIT:
            return util.get_list_assets(for_page=True)
        # Correlated grant checks can probe just these assets, avoiding the
        # global pagination query's union of all granted IDs.
        return util.get_list_assets().filter(pk__in=ids)

    def get_list_tree(self, request: Request) -> Response:
        serializer = GrantedListTreeQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        options = serializer.validated_data
        view = options['tree_view']
        # A list-linked type tree without a target searches its node labels only.
        tree_search = bool(options['tree_search']) and (view != 'types' or 'tree_target' in request.query_params)
        if view == 'favorites':
            util = FavoriteAssetQuery.for_tree(self.user, authorized_only=self.authorized_favorites_only)
            assets = util.get_assets() if tree_search else util.candidates
        else:
            util = self.query_asset_util
            if view == 'authorization' and 'global_search' not in request.query_params:
                # Memberships enforce grants later. Linked searches also need an
                # authorized asset queryset before matching personal fields.
                assets = Asset.objects.order_by() if util.perm_ids else Asset.objects.none()
            else:
                assets = util.get_list_assets(for_page=tree_search)
        assets = self.with_user_values(assets)
        assets = self.with_search_values(assets)
        matched = self.filter_queryset(assets)
        if tree_search:
            # Without list filters even an empty, explicitly granted node is visible.
            filtered = matched if matched.query.where != assets.query.where else None
            hits = Asset.objects.none()
            if options['tree_target'] != 'node':
                if options['tree_order'] not in ('name', 'address'):
                    raise ValidationError({'tree_order': options['tree_order']})
                allowed = self._search_granted_assets(tree_search=True) if view == 'authorization' else matched
                if view == 'authorization' and filtered is not None:
                    allowed = allowed.filter(pk__in=filtered.order_by().values('pk'))
                if view == 'authorization':
                    allowed = self.with_user_values(allowed)
                allowed = self.with_search_values(allowed, tree_search=True)
                hits = TreeAssetSearchFilter().filter_queryset(request, allowed, self)
            result = search_granted_tree(util, options, hits, matched, filtered is not None)
            return Response({'tree_view': view, **result})
        if self.has_search and view == 'authorization':
            # A selective search can use the asset index on the through table
            # instead of repeating text comparisons for every mount.
            ids = list(matched.order_by().values_list('pk', flat=True)[:self._tree_search_limit + 1])
            if len(ids) <= self._tree_search_limit:
                matched = Asset.objects.filter(pk__in=ids)
        if isinstance(util, FavoriteAssetQuery):
            result = favorite_list_tree(matched, util, options)
        else:
            result = granted_list_tree(matched, util, options)
        return Response({'tree_view': view, **result})

    def get_assets(self) -> QuerySet[Asset]:
        node_id = self.request.query_params.get('node_id')
        if node_id:
            node_uuid = parse_uuid(node_id)
            if node_uuid is None:
                raise JMSObjectDoesNotExist(object_name=_('PermNode'))
            __, assets = UserPermAssetUtil.get_node_list_assets(self.user, node_uuid)
            return assets
        if 'global_search' in self.request.query_params:
            # Keep the linked list scoped to live grants even for a superuser's ID lookup.
            return self.query_asset_util.get_list_assets()
        asset_id = self.request.query_params.get('id')
        if not self._name_option and asset_id and self.user.is_superuser:
            asset_uuid = parse_uuid(asset_id)
            if asset_uuid is None:
                return Asset.objects.none()
            return Asset.objects.filter(id=asset_uuid)
        if self._project_page or self._name_option or self.include_favorite:
            if self._project_page and self.has_search:
                return self._search_granted_assets(tree_search=False)
            util = self.query_asset_util
            if (
                self._project_page and len(util.perm_ids) >= LARGE_GRANT_THRESHOLD
                and current_org.is_root() and connections[Asset.objects.db].vendor == 'postgresql'
                and util.direct_node_keys
            ):
                # Probe grants per asset to avoid sorting every (asset, owner)
                # pair in a large cross-organization union.
                return util.get_list_assets()
            return util.get_list_assets(for_page=True)
        return self.query_asset_util.get_all_assets()


class UserDirectPermedAssetsApi(BaseUserPermedAssetsApi):
    pagination_class = LimitedPermedAssetPagination

    def get_assets(self):
        return self.query_asset_util.get_direct_assets()


class UserFavoriteAssetsApi(BaseUserPermedAssetsApi):
    pagination_class = LimitedPermedAssetPagination

    def get_assets(self) -> QuerySet[Asset]:
        if self._name_option:
            # Check live grants without reconciling or modifying saved favorites.
            query = FavoriteAssetQuery(self.user, authorized_only=True)
        else:
            query = FavoriteAssetQuery.for_tree(self.user, authorized_only=self.authorized_favorites_only)
        folder_id_raw = self.request.query_params.get('folder_id')
        if not folder_id_raw:
            return query.get_assets()
        folder_id = parse_uuid(folder_id_raw)
        if folder_id is None:
            return Asset.objects.none()
        folders = FavoriteFolder.objects.filter(user=self.user).values_list('id', 'parent_id')
        folder_ids = FavoriteFolder.subtree_ids([folder_id], folders)
        return query.get_assets(folder_ids)


class UserPermedNodeAssetsApi(BaseUserPermedAssetsApi):
    pagination_node: Node

    def get_assets(self) -> QuerySet[Asset]:
        node_id = self.kwargs['node_id']
        node, assets = UserPermAssetUtil.get_node_list_assets(self.user, node_id)
        self.pagination_node = node
        return assets
