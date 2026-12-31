from uuid import UUID

from rest_framework.generics import CreateAPIView, ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from assets.models import FavoriteFolder
from assets.serializers import FavoriteAssetSerializer
from perms import serializers
from perms.utils import (
    FAVORITE_ROOT_ID,
    TREE_COUNTS_HEADER,
    FavoriteAssetQuery,
    favorite_folder_counts,
    get_favorite_tree_counts,
    get_user_asset_tree_metrics,
)
from ..mixin import SelfOrPKUserMixin


__all__ = ['UserFavoriteTreeApi', 'UserAssetTreeMetricsApi']


def _folder_key(folder_id):
    return f'favorite-folder:{folder_id}'


class UserFavoriteTreeApi(SelfOrPKUserMixin, ListAPIView):
    """List a folder's direct children and assets.

    Set asset_page_size and asset_offset to page assets. Only the first page
    includes folders. Set include_asset_count=true for saved subtree totals.
    At the root, recursive=true and include_assets=false return all folders
    linked by pId. An optional asset_id also identifies its current folder.
    """

    @staticmethod
    def _folder_node(folder):
        parent_key = (
            _folder_key(folder.parent_id)
            if folder.parent_id else FAVORITE_ROOT_ID
        )
        return {
            'id': _folder_key(folder.id),
            'name': folder.name,
            'title': folder.name,
            'pId': parent_key,
            'open': False,
            'isParent': True,
            'hasChildren': True,
            'meta': {
                'type': 'node',
                'data': {
                    'id': str(folder.id),
                    'key': _folder_key(folder.id),
                    'value': folder.name,
                    'is_root': False,
                },
            },
        }

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        user = self.user
        options = serializers.UserFavoriteTreeQuerySerializer(data=request.query_params)
        options.is_valid(raise_exception=True)
        query = options.validated_data
        parent_id = request.query_params.get('parent_id')
        folder_parent_id = None
        parent_key = FAVORITE_ROOT_ID
        include_assets = query['include_assets']
        page_size = query.get('asset_page_size') if include_assets else None
        offset = query['asset_offset'] if page_size else 0
        include_root = not parent_id and not offset
        recursive = include_root and not include_assets and query['recursive']
        asset_id = query.get('asset_id') if recursive else None
        folders = FavoriteFolder.objects.filter(user=user)
        if parent_id and parent_id != FAVORITE_ROOT_ID:
            try:
                folder_parent_id = UUID(parent_id)
            except (TypeError, ValueError, AttributeError):
                return Response({'results': []})
            if include_assets and not folders.filter(id=folder_parent_id).exists():
                return Response({'results': []})
            if not include_assets:
                # Check parent ownership in the same query as the children.
                folders = folders.filter(parent__user=user)
            parent_key = _folder_key(folder_parent_id)

        if offset:
            folders = folders.none()
        elif not recursive:
            folders = folders.filter(parent_id=folder_parent_id)
        folders = list(folders.only('id', 'name', 'parent_id').order_by('name'))
        reachable: set[UUID] = set()
        if recursive:
            # Match a walk starting at the owner's root, even for stale parent links.
            reachable = FavoriteFolder.subtree_ids(
                (folder.id for folder in folders if folder.parent_id is None),
                ((folder.id, folder.parent_id) for folder in folders),
            )
            folders = [folder for folder in folders if folder.id in reachable]
        results = []
        if include_root:
            results.append({
                'id': FAVORITE_ROOT_ID,
                'name': 'Favorite',
                'title': 'Favorite',
                'pId': '',
                'open': True,
                'isParent': True,
                'hasChildren': True,
                'meta': {
                    'type': 'node',
                    'data': {
                        'id': FAVORITE_ROOT_ID,
                        'key': FAVORITE_ROOT_ID,
                        'value': 'Favorite',
                        'is_root': True,
                    },
                },
            })
        results.extend(self._folder_node(folder) for folder in folders)
        data: dict[str, object] = {'results': results}
        include_counts = bool(results) and query['include_asset_count']
        # Lina can request just the folder structure, then fetch counts separately.
        util = FavoriteAssetQuery.for_tree(user, authorized_only=self.authorized_favorites_only)
        if not (include_counts or include_assets or asset_id):
            return Response(data)

        if include_counts:
            if recursive:
                parents = {folder.id: folder.parent_id for folder in folders}
                total, amounts = favorite_folder_counts(util.get_favorites(), parents)
                results[0]['assets_amount'] = total
                for row, folder in zip(results[1:], folders):
                    row['assets_amount'] = amounts[folder.id]
            else:
                ids = [row['meta']['data']['id'] for row in results]
                counts = get_favorite_tree_counts(util, ids)
                for row, resource_id in zip(results, ids):
                    row['assets_amount'] = counts.get(resource_id, 0)
        if asset_id:
            # An unfiled favorite is distinct from an absent or removed favorite.
            match = util.get_favorites().filter(asset_id=asset_id).values('folder_id').first()
            if match and (match['folder_id'] is None or match['folder_id'] in reachable):
                data['current_folder_id'] = str(match['folder_id']) if match['folder_id'] else None
        if include_assets:
            favorites = util.get_favorites_for_display().filter(folder_id=folder_parent_id).order_by(
                'asset__name', 'asset_id'
            )
            if page_size:
                favorites = list(favorites[offset:offset + page_size + 1])
                has_more = len(favorites) > page_size
                favorites = favorites[:page_size]
                data['asset_pagination'] = {
                    'has_more': has_more,
                    'next_offset': offset + page_size if has_more else None,
                }
            serializer = FavoriteAssetSerializer()
            for favorite in favorites:
                row = serializer.get_asset_info(favorite)
                if page_size:
                    row['meta']['data'].update(id=row['id'], org_id=str(favorite.asset.org_id))
                results.append({**row, 'pId': parent_key, 'parent_key': parent_key})
        return Response(data, headers={TREE_COUNTS_HEADER: '1'} if include_counts else None)


class UserAssetTreeMetricsApi(SelfOrPKUserMixin, CreateAPIView):
    serializer_class = serializers.UserAssetTreeMetricsQuerySerializer

    @property
    def self_rbac_perms(self):
        return (*super().self_rbac_perms, ('POST', 'perms.view_myassets'))

    @property
    def admin_rbac_perms(self):
        return (
            *super().admin_rbac_perms,
            ('POST', 'perms.view_userassets'),
        )

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        results = get_user_asset_tree_metrics(
            self.user, data['resources'], data['tree'], authorized_only=self.authorized_favorites_only,
        )
        return Response({'results': results})
