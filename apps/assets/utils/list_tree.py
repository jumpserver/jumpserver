"""Tree responses built from the filtered, unpaginated list queryset."""
from collections import Counter
from typing import Any

from django.db import connection
from django.db.models import CharField, Count, Exists, F, Max, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Cast, Concat, Left, Length, StrIndex, Substr
from rest_framework import serializers
from rest_framework.generics import get_object_or_404

from assets.const import AllTypes
from assets.models import Asset, Node
from common.tree import TREE_SEARCH_LIMIT
from orgs.utils import current_org
from .category_tree import _category_platform_targets
from .node_asset_tree import _serialize_search_asset, _serialize_search_node, search_node_asset_tree
from .tree_counts import TreeCounts, organization_tree_counts, small_branch_counts


# Bound both the number of OR predicates and the number of distinct counts
# in one statement. Broader searches use one pass over memberships instead.
MAX_SEARCH_BRANCHES = 32


class ListTreeQuerySerializer(serializers.Serializer):
    tree_view = serializers.ChoiceField(choices=('nodes', 'assets', 'types', 'users'))
    tree_parent = serializers.UUIDField(required=False)
    tree_parent_type = serializers.ChoiceField(
        choices=('node', 'organization', 'user_group', 'ungrouped_users'), default='node',
    )
    tree_offset = serializers.IntegerField(default=0, min_value=0)
    tree_limit = serializers.IntegerField(default=100, min_value=1, max_value=1000)
    tree_scope = serializers.ChoiceField(choices=('direct', 'all'), default='all')
    tree_include_direct = serializers.BooleanField(default=False)
    tree_initial_page = serializers.BooleanField(default=False)
    tree_order = serializers.ChoiceField(choices=('name', 'address', 'username'), default='name')
    tree_display = serializers.ChoiceField(choices=('nodes', 'assets', 'groups', 'users', 'all'), default='all')
    tree_search = serializers.CharField(default='', allow_blank=True, max_length=256)
    tree_target = serializers.ChoiceField(
        choices=('all', 'node', 'asset', 'user', 'user_group'), default='all',
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs['tree_search']:
            requested = attrs['tree_limit'] if 'tree_limit' in self.initial_data else TREE_SEARCH_LIMIT
            attrs['tree_limit'] = min(requested, TREE_SEARCH_LIMIT)
        user_tree = attrs['tree_view'] == 'users'
        displays = ('groups', 'users', 'all') if user_tree else ('nodes', 'assets', 'all')
        if attrs['tree_display'] not in displays:
            raise serializers.ValidationError({'tree_display': attrs['tree_display']})
        if user_tree and attrs['tree_order'] not in ('name', 'username'):
            raise serializers.ValidationError({'tree_order': attrs['tree_order']})
        return attrs


def list_tree_page(
        rows: list[dict], offset: int, limit: int, *, presliced: bool = False,
) -> dict[str, Any]:
    """A presliced page includes one extra row to avoid a separate COUNT query."""
    if not presliced:
        rows = rows[offset:offset + limit + 1]
    more = len(rows) > limit
    return {
        'results': rows[:limit],
        'node_pagination': {
            'has_more': more, 'next': offset + limit if more else None, 'limit': limit,
        },
    }


def node_row(node: Node, count: int, *, has_children: bool, opened: bool = False) -> dict:
    row = _serialize_search_node(node, ())
    row.update(
        assets_amount=count, hasChildren=has_children, isParent=has_children, open=opened,
    )
    return row


def asset_row(asset: Asset, parent: Node | None, count: int) -> dict:
    row = _serialize_search_asset(asset, parent, detached=parent is None)
    row['assets_amount'] = count
    return row


class FilteredListTree:
    """Map filtered assets or related account records to visible tree rows."""

    def __init__(self, queryset: QuerySet, options: dict[str, Any]) -> None:
        self.options = options
        self._source_rows = queryset.order_by()
        # Only account records have a single asset FK. Permission trees resolve
        # their own many-to-many links to assets and nodes.
        self.related = hasattr(queryset.model, 'asset_id')
        # Stale cross-organization links must not appear in search, type
        # totals or expanded assets when the caller can see both owners.
        self.rows = self._source_rows
        if self.related:
            self.rows = self.rows.filter(asset__org_id=F('org_id'))
        self.owner = 'asset_id' if self.related else 'pk'
        self.display = options['tree_display'] if options['tree_view'] == 'assets' else 'nodes'
        self.include_direct = (
            options.get('tree_include_direct', False) and options['tree_view'] in ('nodes', 'assets')
            and options['tree_scope'] == 'all' and self.display != 'assets'
        )
        self.direct_counts: Counter[str] | None = None
        self.initial_counts: TreeCounts | None = None
        self.offset = options['tree_offset']
        self.limit = options['tree_limit']

    def render(self) -> dict:
        if self.options['tree_view'] == 'types':
            return self.type_tree()
        if self.options['tree_search']:
            return self.search()
        parent_id = self.options.get('tree_parent')
        parent = get_object_or_404(Node, pk=parent_id) if parent_id else None
        return self.page(parent)

    def type_tree(self) -> dict:
        from assets.api.tree import CategoryTreeApi

        platform = 'asset__platform_id' if self.related else 'platform_id'
        counts = self.rows.values_list(platform).annotate(total=Count('pk', distinct=True))
        nodes = AllTypes.get_tree_nodes((), with_resource_amount=False)
        ancestors = _category_platform_targets(nodes, {node['id'] for node in nodes})
        totals: Counter[str] = Counter()
        for platform_id, count in counts:
            for key in ancestors.get(platform_id, []):
                totals[key] += count
        rows = [
            {**node, 'assets_amount': totals[str(node['id'])]}
            for node in nodes if totals[str(node['id'])]
        ]
        if self.options['tree_search']:
            rows = CategoryTreeApi.filter_tree_nodes(rows, self.options['tree_search'], self.limit)
        return {'results': rows}

    def _rollup_page(self, parent: Node | None, counts: TreeCounts) -> tuple[dict[str, int], set[str]]:
        parent_key = parent.key if parent else ''
        direct_only = self.options['tree_scope'] == 'direct'
        if self.include_direct:
            self.direct_counts = Counter()
        amounts = {}
        branches = set()
        for key, (total, direct) in counts.items():
            ancestor = key.rpartition(':')[0]
            if ancestor == parent_key:
                # Even in direct mode keep the route to a match further down.
                amounts[key] = direct if direct_only else total
                if self.direct_counts is not None:
                    self.direct_counts[key] = direct
                if self.display != 'nodes':
                    branches.add(key)
            elif ancestor and ancestor.rpartition(':')[0] == parent_key:
                branches.add(ancestor)
        return amounts, branches

    def node_counts(
            self, parent: Node | None, *, memberships: Q | None = None,
    ) -> tuple[dict[str, int], set[str]]:
        """Group by the next path component, counting each list row once per branch."""
        if self.display == 'assets':
            # The flat view groups assets by organization, independently of
            # their node memberships (one asset can have several or none).
            totals = dict(self.rows.values_list('org_id').annotate(total=Count('pk', distinct=True)))
            roots = Node.org_root_nodes().filter(org_id__in=totals)
            amounts = {node.key: totals[node.org_id] for node in roots}
            return amounts, set(amounts)

        # The auto-expanded root and its first page share the same filtered
        # rows for this response only. Grant-specific links stay in SQL.
        if self.initial_counts is not None:
            return self._rollup_page(parent, self.initial_counts)
        if memberships is None and not current_org.is_root():
            initial = parent is None and not self.offset and self.options.get('tree_initial_page')
            org_id = str(current_org.id)
            counts = None
            if initial or (connection.vendor == 'mysql' and (parent is None or parent.is_org_root())):
                # These roll-ups validate ownership themselves, without
                # joining every account record to an asset up front.
                counts = organization_tree_counts(self._source_rows, org_id)
                if initial:
                    self.initial_counts = counts
            elif connection.vendor == 'mysql' and parent is not None:
                links = Asset.nodes.through.objects.filter(
                    node__org_id=org_id, node__key__startswith=f'{parent.key}:',
                ).order_by()
                counts = small_branch_counts(self._source_rows, org_id, links)
            if counts is not None:
                return self._rollup_page(parent, counts)

        path = 'asset__nodes' if self.related else 'nodes'
        key = f'{path}__key'
        prefix = f'{parent.key}:' if parent else ''
        filters: dict[str, F | str] = {f'{path}__org_id': F('org_id')}
        if prefix:
            filters[f'{key}__startswith'] = prefix
        # A path such as 1:24:8 contributes to 1:24 when 1 is opened.
        # Append a separator so direct memberships use the same expression.
        rest = Substr(Concat(key, Value(':')), len(prefix) + 1)
        branch = Left(key, StrIndex(rest, Value(':')) + len(prefix) - 1)
        # Filter just the aggregate so parents leading to a descendant match remain visible.
        direct = Q(**{f'{path}__parent_key': parent.key if parent else ''})
        scope = direct if self.options['tree_scope'] == 'direct' else None
        # A user grant can restrict the specific M2M links, not just the asset.
        # Keep these conditions in one filter so they use the same nodes JOIN.
        matches = self.rows.filter(memberships or Q(), **filters).values(branch=branch).annotate(
            total=Count('pk', distinct=True, filter=scope),
        )
        if self.display == 'nodes':
            matches = matches.annotate(deepest=Max(Length(key)))
        if self.include_direct:
            matches = matches.annotate(direct_count=Count('pk', distinct=True, filter=direct))
            self.direct_counts = Counter()
        amounts = {}
        branches = set()
        for row in matches:
            child = row['branch']
            amounts[child] = row['total']
            if self.direct_counts is not None:
                self.direct_counts[child] = row['direct_count']
            if self.display != 'nodes' or row['deepest'] > len(child):
                branches.add(child)
        return amounts, branches

    def search_nodes(self) -> QuerySet[Node]:
        """Resolve visible matches before applying the search result limit."""
        candidates = list(
            Node.objects.filter(value__icontains=self.options['tree_search']).order_by()
            .values_list('key', flat=True)[:MAX_SEARCH_BRANCHES + 1]
        )
        if not candidates:
            return Node.objects.none()

        # Keep ancestors with a visible descendant even in direct-only mode.
        # For a broad search the sample above is incomplete, so don't restrict
        # the membership query to those first keys.
        path = 'asset__nodes' if self.related else 'nodes'
        branches = Q()
        if len(candidates) <= MAX_SEARCH_BRANCHES:
            for key in Node.clean_children_keys(candidates):
                branches |= Q(key=key) | Q(key__startswith=f'{key}:')
        members = self.rows.filter(org_id=OuterRef('org_id'), **{path: OuterRef('pk')})
        populated = Node.objects.filter(branches, Exists(members)).order_by().values_list('key', flat=True)
        visible = set()
        for key in populated:
            while key and key not in visible:
                visible.add(key)
                key = key.rpartition(':')[0]
        if branches:
            visible.intersection_update(candidates)
        return Node.objects.filter(key__in=visible)

    def search_node_counts(self, keys: set[str]) -> Counter[str]:
        """Count all filtered list rows under the paths returned by tree search."""
        if not keys:
            return Counter()
        path = 'asset__nodes' if self.related else 'nodes'
        key_field = f'{path}__key'
        membership = {f'{path}__org_id': F('org_id')}
        sparse = len(keys) <= MAX_SEARCH_BRANCHES
        if self.options['tree_scope'] == 'direct' or (self.include_direct and sparse):
            direct = (
                self.rows.filter(**membership, **{f'{key_field}__in': keys})
                .values_list(key_field).annotate(total=Count('pk', distinct=True))
            )
            counts = Counter(dict(direct))
            if not self.include_direct:
                return counts
            self.direct_counts = counts

        rows = self.rows.filter(**membership)
        if sparse:
            # A selective query normally returns a handful of paths. Avoid
            # transferring every asset/node pair under their common root.
            targets = list(keys)
            expressions = {
                f'branch_{i}': Count(
                    'pk', distinct=True,
                    filter=Q(**{key_field: key}) | Q(**{f'{key_field}__startswith': f'{key}:'}),
                )
                for i, key in enumerate(targets)
            }
            totals = rows.aggregate(**expressions)
            return Counter({key: totals[f'branch_{i}'] for i, key in enumerate(targets)})

        return self._count_search_memberships(keys, rows, key_field)

    def _count_search_memberships(self, keys: set[str], rows: QuerySet, key_field: str) -> Counter[str]:
        """For broad searches, avoid one conditional COUNT for every returned node."""
        if self.related:
            matches = (
                rows.order_by(self.owner).values_list(self.owner, key_field)
                .annotate(total=Count('pk', distinct=True))
            )
        else:
            # The through table already has a unique asset/node pair. Use
            # the filtered list for membership only, even for multi-join lists.
            matches = (
                Asset.nodes.through.objects.filter(
                    asset_id__in=self.rows.values('pk'), asset__org_id=F('node__org_id'),
                ).order_by('asset_id')
                .values_list(Cast('asset_id', CharField()), 'node__key', Value(1))
            )
        if self.include_direct:
            self.direct_counts = Counter()
        amounts: Counter[str] = Counter()
        counted: set[str] = set()
        ancestors: dict[str, set[str]] = {}
        previous = None
        # One asset may occur under several branches. Keep just the current
        # asset's ancestors in memory while deduplicating overlapping paths.
        for asset_id, key, total in matches.iterator(chunk_size=10000):
            if self.direct_counts is not None and key in keys:
                self.direct_counts[key] += total
            if asset_id != previous:
                counted.clear()
                previous = asset_id
            if key not in ancestors:
                ancestors[key] = keys.intersection(Node.get_node_ancestor_keys(key, with_self=True))
            for branch in ancestors[key] - counted:
                amounts[branch] += total
                counted.add(branch)
        return amounts

    def assets(self) -> QuerySet[Asset]:
        return Asset.objects.filter(pk__in=self.rows.values(self.owner))

    def asset_counts(self, ids: list[str]) -> dict[str, int]:
        if not ids:
            return {}
        counts = (
            self.rows.filter(asset_id__in=ids).values_list('asset_id')
            .annotate(total=Count('pk', distinct=True))
        )
        return {str(asset_id): total for asset_id, total in counts}

    def page(self, parent: Node | None) -> dict:
        rows = []
        asset_offset = self.offset
        if parent is None or self.display != 'assets':
            amounts, branches = self.node_counts(parent)
            nodes = Node.objects.filter(
                parent_key=parent.key if parent else '', key__in=amounts.keys(),
            ).order_by('value', 'key')
            if parent:
                if self.offset and self.display != 'nodes':
                    asset_offset = max(0, self.offset - nodes.count())
                nodes = nodes[self.offset:self.offset + self.limit + 1]
            rows = [
                node_row(
                    node, amounts[node.key], has_children=node.key in branches,
                    opened=parent is None,
                ) for node in nodes
            ]
            if self.direct_counts is not None:
                for row in rows:
                    row['direct_count'] = self.direct_counts[row['id']]
            if parent is None:
                if self.initial_counts is not None and len(rows) == 1 and rows[0]['hasChildren']:
                    # Pagination belongs to the children, never to the root.
                    first = self.page(nodes[0])
                    first['results'].insert(0, rows[0])
                    first['node_pagination']['parent_key'] = rows[0]['id']
                    return first
                return {'results': rows}

        if self.display != 'nodes' and len(rows) <= self.limit:
            assets = self.assets().filter(org_id=parent.org_id)
            if self.display == 'assets':
                if not parent.is_org_root():
                    return {'results': []}
            else:
                assets = assets.filter(nodes=parent)
            order = ('address', 'name') if self.options['tree_order'] == 'address' else ('name', 'address')
            stop = asset_offset + self.limit + 1 - len(rows)
            page = list(assets.select_related('platform').order_by(*order, 'pk')[asset_offset:stop])
            counts = self.asset_counts([str(asset.id) for asset in page])
            rows.extend(asset_row(asset, parent, counts.get(str(asset.id), 0)) for asset in page)
        return list_tree_page(rows, self.offset, self.limit, presliced=True)

    def search(self) -> dict:
        target = {'assets': 'asset', 'nodes': 'node'}.get(self.display, self.options['tree_target'])
        if target not in ('asset', 'node', 'all'):
            raise serializers.ValidationError({'tree_target': target})
        result = search_node_asset_tree(
            self.options['tree_search'], target, self.limit,
            include_ancestors=self.display != 'assets',
            nodes=self.search_nodes() if target != 'asset' else None,
            assets=self.assets() if target != 'node' else None,
        )
        rows = result.pop('tree')
        amounts = self.search_node_counts({row['id'] for row in rows if row['meta']['type'] == 'node'})
        counts = self.asset_counts([
            row['resource_id'] for row in rows if row['meta']['type'] == 'asset'
        ])
        for row in rows:
            if row['meta']['type'] == 'asset':
                row['assets_amount'] = counts.get(row['resource_id'], 0)
            else:
                row['assets_amount'] = amounts.get(row['id'], 0)
                if self.direct_counts is not None:
                    row['direct_count'] = self.direct_counts[row['id']]
        return {'results': rows, **result}
