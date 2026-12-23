from uuid import UUID

from rest_framework.generics import CreateAPIView, ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from assets.models import FavoriteFolder
from assets.serializers import FavoriteAssetSerializer
from common.utils.http import is_true
from perms import serializers
from perms.utils import (
    FAVORITE_ROOT_ID,
    TREE_COUNTS_HEADER,
    UserPermAssetUtil,
    favorite_folder_counts,
    get_user_asset_tree_metrics,
)
from ..mixin import SelfOrPKUserMixin


__all__ = ['UserFavoriteTreeApi', 'UserAssetTreeMetricsApi']


def _folder_key(folder_id):
    return f'favorite-folder:{folder_id}'


class UserFavoriteTreeApi(SelfOrPKUserMixin, ListAPIView):
    """List a folder and its assets.

    At the root, recursive=true and include_assets=false return all folders
    linked by pId. Set include_asset_count=true to include authorized totals
    and the X-JMS-TREE-COUNTS response header.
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
        parent_id = request.query_params.get('parent_id')
        folder_parent_id = None
        parent_key = FAVORITE_ROOT_ID
        include_root = not parent_id
        include_assets = is_true(request.query_params.get('include_assets', True))
        recursive = include_root and not include_assets and is_true(request.query_params.get('recursive'))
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

        if not recursive:
            folders = folders.filter(parent_id=folder_parent_id)
        folders = list(folders.only('id', 'name', 'parent_id').order_by('name'))
        if recursive:
            # Match a walk starting at the owner's root, even for stale parent links.
            reachable = FavoriteFolder.subtree_ids(
                (folder.id for folder in folders if folder.parent_id is None),
                ((folder.id, folder.parent_id) for folder in folders),
            )
            folders = [folder for folder in folders if folder.id in reachable]
        favorites = []
        if include_assets:
            favorites = list(
                UserPermAssetUtil(user).get_favorites_for_display().filter(folder_id=folder_parent_id)
                .order_by('asset__name')
            )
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
        if recursive and is_true(request.query_params.get('include_asset_count')):
            # Whole-tree clients can reconstruct the hierarchy using pId and
            # receive the counts without requesting every folder separately.
            parents = {folder.id: folder.parent_id for folder in folders}
            total, amounts = favorite_folder_counts(UserPermAssetUtil(user).get_favorites(), parents)
            results[0]['assets_amount'] = total
            for row, folder in zip(results[1:], folders):
                row['assets_amount'] = amounts[folder.id]
            return Response({'results': results}, headers={TREE_COUNTS_HEADER: '1'})
        if favorites:
            serializer = FavoriteAssetSerializer()
            results.extend({
                **serializer.get_asset_info(favorite),
                'pId': parent_key, 'parent_key': parent_key,
            } for favorite in favorites)
        return Response({'results': results})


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
            self.user, data['resources'], data['tree'],
        )
        return Response({'results': results})
