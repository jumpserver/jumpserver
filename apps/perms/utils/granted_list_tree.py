"""Filtered trees for the workbench and the console's user detail page."""
from typing import Any
from uuid import UUID

from django.conf import settings
from django.db.models import Count, Q, QuerySet
from rest_framework import serializers

from assets.models import Asset, FavoriteFolder, Node
from assets.utils.list_tree import FilteredListTree, ListTreeQuerySerializer, list_tree_page, node_row
from common.utils import is_uuid
from perms.models import PermNode
from .user_asset_tree import FAVORITE_ROOT_ID, favorite_folder_counts
from .user_perm import FavoriteAssetQuery, UserPermAssetUtil


class GrantedListTreeQuerySerializer(ListTreeQuerySerializer):
    tree_view = serializers.ChoiceField(choices=('authorization', 'favorites', 'types'))
    tree_parent = serializers.CharField(default='', allow_blank=True, max_length=64)
    tree_target = serializers.ChoiceField(choices=('node', 'asset', 'all'), default='all')
    tree_flat = serializers.BooleanField(default=False)
    tree_counts = serializers.BooleanField(default=True)

    def validate_tree_parent(self, value: str) -> str:
        if value in ('', FAVORITE_ROOT_ID, PermNode.UNGROUPED_NODE_KEY):
            return value
        return str(serializers.UUIDField().run_validation(value))


def granted_list_tree(
        assets: QuerySet[Asset], util: UserPermAssetUtil, options: dict[str, Any],
) -> dict:
    tree = FilteredListTree(assets, options)
    if options['tree_view'] == 'types':
        # Match UserPermAssetUtil.get_type_nodes_tree: no individual platforms.
        rows = tree.type_tree()['results']
        return {'results': [row for row in rows if row.get('meta', {}).get('type') != 'platform']}

    parent_id = options['tree_parent']
    parent = None
    if parent_id:
        if not is_uuid(parent_id):
            return {'results': []}
        parent = Node.objects.filter(pk=parent_id).only('key').first()
        if parent is None:
            return {'results': []}

    # An asset authorized through A may also belong to ungranted B. Count
    # only the actual granted node memberships, never every path of that asset.
    memberships = Q(nodes__id__in=util.get_descendant_nodes().values('pk'))
    rows = []
    if not settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE:
        memberships |= Q(pk__in=util.direct_asset_ids)
    elif not parent:
        direct_count = assets.filter(pk__in=util.direct_asset_ids).distinct().count()
        if direct_count:
            ungrouped = PermNode.get_ungrouped_node(direct_count)
            rows.append(node_row(ungrouped, direct_count, has_children=False))

    amounts, branches = tree.node_counts(parent, memberships=memberships)
    if not parent and options['tree_scope'] == 'all' and util.granted_root_keys:
        # A full root also covers inventory with no node links. Keep branch
        # visibility based on real mounts, and count the filtered rows once.
        roots = dict(Node.objects.filter(key__in=util.granted_root_keys).values_list('org_id', 'key'))
        totals = tree.rows.filter(org_id__in=roots).values_list('org_id').annotate(total=Count('pk', distinct=True))
        for owner, total in totals:
            amounts[roots[owner]] = total
    nodes = Node.objects.filter(
        key__in=amounts.keys(), parent_key=parent.key if parent else '',
    ).order_by('value', 'id')
    if parent:
        nodes = nodes[tree.offset:tree.offset + tree.limit + 1]
    for node in nodes:
        row = node_row(node, amounts[node.key], has_children=node.key in branches, opened=not parent)
        row['meta']['data']['is_root'] = not parent
        rows.append(row)
    if parent is None:
        return {'results': rows}
    return list_tree_page(rows, tree.offset, tree.limit, presliced=True)


def favorite_list_tree(
        assets: QuerySet[Asset], util: FavoriteAssetQuery, options: dict[str, Any],
) -> dict:
    from perms.api.user_permission.tree.favorite import UserFavoriteTreeApi

    # Use the same resolved owner as the asset list, including self/my URLs.
    folders = FavoriteFolder.objects.filter(user=util.user)
    parent_by_id = dict(folders.values_list('pk', 'parent_id'))
    matches = util.get_favorites(assets)
    total, amounts = favorite_folder_counts(matches, parent_by_id)

    parent = options['tree_parent']
    if not parent:
        if not total:
            return {'results': []}
        return {'results': [{
            'id': FAVORITE_ROOT_ID, 'name': 'Favorite', 'title': 'Favorite', 'pId': '',
            'open': True, 'isParent': bool(amounts), 'hasChildren': bool(amounts),
            'assets_amount': total,
            'meta': {'type': 'node', 'data': {
                'id': FAVORITE_ROOT_ID, 'key': FAVORITE_ROOT_ID, 'value': 'Favorite', 'is_root': True,
            }},
        }]}
    if parent != FAVORITE_ROOT_ID and (not is_uuid(parent) or UUID(parent) not in amounts):
        return {'results': []}

    offset, limit = options['tree_offset'], options['tree_limit']
    children = folders.filter(
        parent_id=None if parent == FAVORITE_ROOT_ID else parent, pk__in=amounts.keys(),
    ).order_by('name', 'pk')
    expandable = {parent_by_id[folder_id] for folder_id in amounts}
    rows = []
    for folder in children[offset:offset + limit + 1]:
        row = UserFavoriteTreeApi._folder_node(folder)
        row['assets_amount'] = amounts[folder.id]
        row['hasChildren'] = row['isParent'] = folder.id in expandable
        rows.append(row)
    return list_tree_page(rows, offset, limit, presliced=True)
