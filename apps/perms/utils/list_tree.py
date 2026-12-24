"""Project an already filtered permission list onto the console's two trees."""
from collections import Counter
from functools import cached_property
from typing import Any
from uuid import UUID

from django.db.models import Exists, OuterRef, Q, QuerySet

from assets.models import Asset, Node
from assets.utils.list_tree import FilteredListTree, list_tree_page
from perms.models import AssetPermission
from users.models import User
from users.tree import UserGroupTree
from .tree_metrics import PermissionMetricItem, get_permission_tree_metrics


MAX_INLINE_IDS = 1000


def _user_tree(permissions: QuerySet[AssetPermission], options: dict[str, Any]) -> dict[str, Any]:
    tree = UserGroupTree()
    tree.show_empty_ungrouped = False
    limit, offset = options['tree_limit'], options['tree_offset']
    order, display = options['tree_order'], options['tree_display']

    if not options.get('tree_parent') and not options['tree_search']:
        return list_tree_page(tree.root(), offset, limit)

    permission_ids = permissions.order_by().values('pk')
    assigned_groups = AssetPermission.user_groups.through.objects.filter(
        assetpermission_id__in=permission_ids
    ).values('usergroup_id')
    assigned_users = AssetPermission.users.through.objects.filter(
        assetpermission_id__in=permission_ids
    ).values('user_id')
    user_filter = Q(id__in=assigned_users)
    if options['tree_scope'] == 'all':
        inherited = User.groups.through.objects.filter(
            usergroup_id__in=tree.groups.filter(id__in=assigned_groups).values('id')
        ).values('user_id')
        user_filter |= Q(id__in=inherited)
    # The outer membership check keeps one row per user, even across multiple groups.
    tree.users = tree.users.filter(user_filter)
    if display != 'users':
        # A directly granted user may have no grants on their parent group.
        # Preserve all their paths, but keep the group's own count independent.
        memberships = User.groups.through.objects.filter(
            user_id__in=tree.users.values('id')
        ).values('usergroup_id')
        tree.groups = tree.groups.filter(Q(id__in=assigned_groups) | Q(id__in=memberships))

    if options['tree_search']:
        return tree.search(options['tree_search'], order=order, limit=limit, display=display)

    page = tree.children(
        options['tree_parent_type'], options['tree_parent'], order=order, limit=limit, offset=offset, display=display,
    )
    more = page['has_more']
    return {
        'results': page['results'],
        'node_pagination': {'has_more': more, 'next': offset + limit if more else None, 'limit': limit},
    }


def _covered_keys(permissions: QuerySet[AssetPermission], effective: bool) -> set[str]:
    keys = set(Node.objects.filter(
        granted_by_permissions__in=permissions
    ).order_by().values_list('key', flat=True))
    if not effective or not keys:
        return keys

    # A rule on a node also matches descendant nodes in inherited mode.
    # Avoid building a very long chain of SQL ORs for scattered grants.
    roots = Node.clean_children_keys(keys)
    if len(roots) > 100:
        return {
            key for key in Node.objects.order_by().values_list('key', flat=True).iterator()
            if keys.intersection(Node.get_node_ancestor_keys(key, with_self=True))
        }
    descendants = Q()
    for key in roots:
        descendants |= Q(key__startswith=f'{key}:')
    keys.update(Node.objects.filter(descendants).order_by().values_list('key', flat=True))
    return keys


class _PermissionAssetTree(FilteredListTree):
    """Use ordinary asset-tree paging and search, deferring permission counts.

    A permission can target a node or an asset, or reach both through ancestors.
    Only the final page needs the batch of distinct direct/inherited counts.
    """

    @cached_property
    def granted(self) -> set[str]:
        return _covered_keys(self.rows, self.options['tree_scope'] == 'all')

    def assets(self) -> QuerySet[Asset]:
        assigned = AssetPermission.assets.through.objects.filter(
            assetpermission_id__in=self.rows.values('pk')
        ).values('asset_id')
        if self.options['tree_scope'] == 'all' and self.granted:
            inherited = Asset.nodes.through.objects.filter(node__key__in=self.granted).values('asset_id')
            # A single semi-join avoids re-scanning a broad inherited grant
            # for every asset when the database cannot hash both sides of OR.
            assigned = assigned.union(inherited, all=True)
        return Asset.objects.filter(id__in=assigned)

    def _asset_parents(self, nodes: QuerySet[Node], granted: set[str]) -> set[str]:
        # A broad inherited grant often covers every populated node. In that
        # case an indexed membership check replaces the union of all assigned
        # and inherited assets, including assets mounted in several branches.
        if self.options['tree_scope'] == 'all' and len(self.granted) > MAX_INLINE_IDS:
            links = Asset.nodes.through.objects.filter(
                node_id=OuterRef('pk'), asset_id__in=Asset.objects.order_by().values('pk'),
            )
            populated = set(nodes.filter(Exists(links)).values_list('key', flat=True))
            if populated <= granted:
                return populated
        return set(nodes.filter(assets__in=self.assets().order_by()).values_list('key', flat=True).distinct())

    def _root_keys(self) -> set[str]:
        # Rules without resources still contribute to the organization total.
        # Only actual descendant paths make a root expandable.
        roots = Node.org_root_nodes().filter(org_id__in=self.rows.values('org_id'))
        return set(roots.values_list('key', flat=True))

    def _paths(self, parent: Node | None) -> tuple[set[str], set[str]]:
        nodes = Node.objects.order_by()
        granted = self.granted
        if parent:
            prefix = f'{parent.key}:'
            nodes = nodes.filter(key__startswith=prefix)
            granted = {key for key in granted if key.startswith(prefix)}
        keys = self._asset_parents(nodes, granted)
        visible = granted | keys
        expandable = set() if self.display == 'nodes' else keys
        for key in visible:
            expandable.update(Node.get_node_ancestor_keys(key))
        if parent is None:
            visible.update(self._root_keys())
        return visible | expandable, expandable

    def node_counts(
            self, parent: Node | None, *, memberships: Q | None = None,
    ) -> tuple[dict[str, int], set[str]]:
        if self.display == 'assets':
            roots = Node.org_root_nodes().filter(org_id__in=self.assets().order_by().values('org_id'))
            return dict.fromkeys(self._root_keys(), 0), set(roots.values_list('key', flat=True))

        visible, expandable = self._paths(parent)
        parent_key = parent.key if parent else ''
        children = {key: 0 for key in visible if key.rpartition(':')[0] == parent_key}
        return children, expandable

    def search_nodes(self) -> QuerySet[Node]:
        if not Node.objects.filter(value__icontains=self.options['tree_search']).exists():
            return Node.objects.none()
        visible, _ = self._paths(None)
        return Node.objects.filter(key__in=visible)

    def search_node_counts(self, keys: set[str]) -> Counter[str]:
        # The shared permission metrics batch covers both nodes and assets.
        return Counter()

    def asset_counts(self, ids: list[str]) -> dict[str, int]:
        # The shared batch below also covers assets occurring in several branches.
        return {}


def get_permission_list_tree(
        permissions: QuerySet[AssetPermission], options: dict[str, Any],
) -> dict[str, Any]:
    # A selective list search is otherwise repeated inside every membership
    # and metric subquery. Bound the ID snapshot, keeping broad filters in SQL.
    matches = list(permissions.order_by().values_list('pk', flat=True)[:MAX_INLINE_IDS + 1])
    if not matches:
        return list_tree_page([], options['tree_offset'], options['tree_limit'])
    if len(matches) <= MAX_INLINE_IDS:
        permissions = AssetPermission.objects.filter(pk__in=matches)

    if options['tree_view'] == 'users':
        result = _user_tree(permissions, options)
    else:
        result = _PermissionAssetTree(permissions, options).render()
    result.setdefault('node_pagination', {
        'has_more': False, 'next': None, 'limit': options['tree_limit'],
    })
    rows = result['results']
    if not options.get('tree_counts', True):
        # The multi-count client fetches one batch after rendering the rows.
        for row in rows:
            row.pop('assets_amount', None)
        return result
    if not rows:
        return result

    items: list[PermissionMetricItem] = [
        {'type': row['meta']['type'], 'id': UUID(row['meta']['data']['id'])}
        for row in rows
    ]
    metric = 'permission_direct' if options['tree_scope'] == 'direct' else 'permission_effective'
    metrics = get_permission_tree_metrics(items, metric, permissions=permissions)
    counts = {(item['type'], item['id']): item['count'] for item in metrics}
    for row, item in zip(rows, items):
        row['assets_amount'] = counts.get((item['type'], str(item['id'])), 0)
    return result
