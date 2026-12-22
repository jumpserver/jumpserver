"""Tree responses built from the filtered, unpaginated list queryset."""
from collections import Counter
from typing import Any

from django.db.models import Count, F, Max, Q, QuerySet, Value
from django.db.models.functions import Concat, Left, Length, StrIndex, Substr
from rest_framework import serializers
from rest_framework.generics import get_object_or_404

from assets.const import AllTypes
from assets.models import Asset, Node
from .category_tree import _category_platform_targets
from .node_asset_tree import _serialize_search_asset, _serialize_search_node, search_node_asset_tree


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
    tree_order = serializers.ChoiceField(choices=('name', 'address', 'username'), default='name')
    tree_display = serializers.ChoiceField(choices=('nodes', 'assets', 'groups', 'users', 'all'), default='all')
    tree_search = serializers.CharField(default='', allow_blank=True, max_length=256)
    tree_target = serializers.ChoiceField(
        choices=('all', 'node', 'asset', 'user', 'user_group'), default='all',
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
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
        self.rows = queryset.order_by()
        self.related = not issubclass(queryset.model, Asset)
        self.owner = 'asset_id' if self.related else 'pk'
        self.display = options['tree_display'] if options['tree_view'] == 'assets' else 'nodes'
        self.include_direct = (
            options.get('tree_include_direct', False) and options['tree_view'] in ('nodes', 'assets')
            and options['tree_scope'] == 'all' and self.display != 'assets'
        )
        self.direct_counts: Counter[str] | None = None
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
            rows = CategoryTreeApi.filter_tree_nodes(rows, self.options['tree_search'])
        return {'results': rows}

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
        matches = (
            self.rows.filter(memberships or Q(), **filters).values(branch=branch)
            .annotate(total=Count('pk', distinct=True, filter=scope), deepest=Max(Length(key)))
        )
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
            if row['deepest'] > len(child) or self.display != 'nodes':
                branches.add(child)
        return amounts, branches

    def search_node_counts(self) -> Counter[str]:
        """Left-hand tree text search can match any level, including ancestors."""
        path = 'asset__nodes' if self.related else 'nodes'
        matches = (
            self.rows.filter(**{f'{path}__org_id': F('org_id')})
            .order_by(self.owner)
            .values_list(self.owner, f'{path}__key')
            .annotate(total=Count('pk', distinct=True))
        )
        direct = self.options['tree_scope'] == 'direct'
        if self.include_direct:
            self.direct_counts = Counter()
        amounts: Counter[str] = Counter()
        counted: set[str] = set()
        previous = None
        # One asset may occur under several branches. Keep just the current
        # asset's ancestors in memory while deduplicating overlapping paths.
        for asset_id, key, total in matches.iterator(chunk_size=10000):
            if self.direct_counts is not None:
                # The projection contains one row per visible asset and node.
                self.direct_counts[key] += total
            if asset_id != previous:
                counted.clear()
                previous = asset_id
            for branch in Node.get_node_ancestor_keys(key, with_self=True):
                if direct and branch != key:
                    amounts.setdefault(branch, 0)
                elif branch not in counted:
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
        amounts = Counter() if self.display == 'assets' else self.search_node_counts()
        result = search_node_asset_tree(
            self.options['tree_search'], target, self.limit,
            include_ancestors=self.display != 'assets',
            nodes=Node.objects.filter(key__in=amounts.keys()),
            assets=self.assets(),
        )
        rows = result.pop('tree')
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
