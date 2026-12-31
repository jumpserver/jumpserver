"""Project permission bindings onto a batch of assets and node subtrees.

A rule is counted once per requested column, even when bound to several nodes
and assets. Each bit in a source's mask represents one (resource, column).
A shared ancestor therefore takes one entry, not one entry per inherited asset.
"""
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from itertools import groupby
from operator import itemgetter
from uuid import UUID

from django.db.models import CharField, Exists, OuterRef, Q, QuerySet
from django.db.models.functions import Cast

from assets.models import Asset, Node
from perms.models import AssetPermission
from .permission_tree_cache import PermissionMetricResult
from .tree_metrics import (
    DIRECT, EFFECTIVE, TOTAL, PermissionMetricItem, count_destinations, metric_bits, projected_pairs,
)

# Keep both the rule-ID snapshot and the number of indexed path prefixes bounded.
SMALL_SELECTION = 64


def _branches(keys: Iterable[str], org_id: str) -> QuerySet[Node]:
    roots = Node.clean_children_keys(keys)
    condition = Q(key__in=roots)
    for key in roots:
        condition |= Q(key__startswith=f'{key}:')
    return Node.objects.filter(condition, org_id=org_id).order_by()


def _paths(key: str) -> list[str]:
    return Node.get_node_ancestor_keys(key, with_self=True)


class PermissionScope:
    """Sources of rule IDs for both the list filter and the batched counters."""

    def __init__(self, org_id: str) -> None:
        self.org_id = org_id
        self.node_masks: dict[str, int] = defaultdict(int)
        self.asset_masks: dict[UUID, int] = {}
        self.requested_assets: dict[str, int] = {}
        self.member_masks: dict[str, int] = {}
        self.org_totals: list[int] = []
        self.roots: dict[str, int] = {}
        self.subtree: QuerySet[Node] = Node.objects.none()
        self.branch_masks: dict[str, int] = {}

    def add_node(self, key: str, direct: int, inherited: int, total: int) -> None:
        # An organization root summarizes every matching rule, even when
        # its resources were removed or its assets have no tree membership.
        if total and key.isdigit():
            self.org_totals.append(total)
            total = 0
            if not (direct or inherited):
                return
        self.node_masks[key] |= direct
        if inherited or total:
            for ancestor in _paths(key):
                self.node_masks[ancestor] |= inherited | total
        if total:
            self.roots[key] = total

    def add_assets(self, direct: dict[UUID, int], inherited: dict[UUID, int]) -> None:
        self.asset_masks = direct
        self.requested_assets = {variant: mask for pk, mask in direct.items() for variant in (str(pk), pk.hex)}
        if not inherited:
            return
        links = Asset.nodes.through.objects.filter(
            asset_id__in=inherited, node__org_id=self.org_id,
        ).values_list('asset_id', 'node__key')
        for asset_id, key in links:
            for ancestor in _paths(key):
                self.node_masks[ancestor] |= inherited[asset_id]

    def _members(self) -> QuerySet:
        return Asset.nodes.through.objects.filter(node_id__in=self.subtree.values('pk'))

    def _membership_candidates(self, rule_ids: list[UUID]) -> QuerySet | None:
        """For a selective search only visit assets that can carry a matching rule."""
        grants = AssetPermission.nodes.through.objects.filter(
            assetpermission_id__in=rule_ids, node__org_id=self.org_id,
        ).values_list('node__key', flat=True).distinct()
        keys = list(grants[:SMALL_SELECTION + 1])
        if len(keys) > SMALL_SELECTION:
            return None
        direct = AssetPermission.assets.through.objects.filter(
            assetpermission_id__in=rule_ids,
        ).values('asset_id')
        # A grant above all requested nodes is already in every total.
        paths = [k for k in keys if not all(r == k or r.startswith(f'{k}:') for r in self.roots)]
        if not paths:
            return direct
        covered = _branches(paths, self.org_id)
        inherited = Asset.nodes.through.objects.filter(node_id__in=covered.values('pk')).values('asset_id')
        return direct.union(inherited, all=True)

    def expand(self, candidates: QuerySet | None = None) -> None:
        if not self.roots:
            return
        self.subtree = _branches(self.roots, self.org_id)
        if len(self.roots) == 1:
            # The database can keep the entire subtree as a subquery. Only
            # assets also mounted outside the branch can add other paths.
            root, total = next(iter(self.roots.items()))
            external = Asset.nodes.through.objects.filter(node__org_id=self.org_id).exclude(
                Q(node__key=root) | Q(node__key__startswith=f'{root}:')
            )
            if not external.exists():
                return
            keys = external.filter(asset_id__in=self._members().values('asset_id')).values_list(
                'node__key', flat=True,
            ).distinct()
            for key in keys:
                for path in _paths(key):
                    self.node_masks[path] |= total
            return

        for key in self.subtree.values_list('key', flat=True):
            mask = 0
            for path in _paths(key):
                mask |= self.roots.get(path, 0)
            self.branch_masks[key] = mask
            self.node_masks[key] |= mask

        # Process one asset at a time. A self-join would generate N² rows
        # for an asset mounted in N places, even when all are in one branch.
        links = Asset.nodes.through.objects.filter(node__org_id=self.org_id)
        if candidates is not None:
            links = links.filter(asset_id__in=candidates)
        elif len(self.branch_masks) < 500:
            links = links.filter(asset_id__in=self._members().values('asset_id'))
        pairs = links.order_by('asset_id').values_list(
            Cast('asset_id', CharField(max_length=36)), 'node__key',
        )
        extra: dict[str, int] = defaultdict(int)
        for asset, group in groupby(projected_pairs(pairs), itemgetter(0)):
            keys = [key for _, key in group]
            mask = 0
            for key in keys:
                mask |= self.branch_masks.get(key, 0)
            if not mask:
                continue
            self.member_masks[asset] = mask
            if len(keys) > 1:
                for key in keys:
                    if missing := mask & ~self.branch_masks.get(key, 0):
                        extra[key] |= missing
        for key, mask in extra.items():
            for path in _paths(key):
                self.node_masks[path] |= mask

    def _node_links(self) -> QuerySet:
        links = AssetPermission.nodes.through.objects
        if len(self.roots) == 1:
            extra = self.node_masks.keys() - self.roots.keys()
            nodes = self.subtree
            if extra:
                nodes = nodes | Node.objects.filter(key__in=extra, org_id=self.org_id).order_by()
            return links.filter(node_id__in=nodes.values('pk'))
        if not self.roots or len(self.node_masks) < 500:
            return links.filter(node__key__in=self.node_masks, node__org_id=self.org_id)
        extra = self.node_masks.keys() - self.branch_masks.keys()
        return links.filter(node__org_id=self.org_id).filter(
            Q(node_id__in=self.subtree.values('pk')) | Q(node__key__in=extra)
        )

    def _asset_links(self) -> QuerySet:
        return AssetPermission.assets.through.objects.filter(asset_id__in=self._members().values('asset_id'))

    def filter(self, permissions: QuerySet[AssetPermission]) -> QuerySet[AssetPermission]:
        """Apply one resource's scope as a semi-join, before list pagination."""
        if self.org_totals:
            return permissions.filter(org_id=self.org_id)
        self.expand()
        bindings = []
        if self.node_masks:
            bindings.append(self._node_links())
        if self.roots:
            bindings.append(self._asset_links())
        if self.asset_masks:
            bindings.append(AssetPermission.assets.through.objects.filter(asset_id__in=self.asset_masks))
        if not bindings:
            return permissions.none()
        ids = [qs.order_by().values('assetpermission_id') for qs in bindings]
        sources = ids[0].union(*ids[1:], all=True) if len(ids) > 1 else ids[0]
        return permissions.filter(org_id=self.org_id, pk__in=sources)

    def counts(self, permissions: QuerySet[AssetPermission]) -> Counter[int]:
        # For a single tree node let the database count the entire union.
        # The small direct/inherited part still uses just its ancestor chain.
        total_count = None
        bit = 0
        matched = permissions.filter(org_id=self.org_id).order_by().values('pk')
        candidates = None
        if len(self.roots) > 1:
            rule_ids = list(matched.values_list('pk', flat=True)[:SMALL_SELECTION + 1])
            if not rule_ids:
                return Counter()
            if len(rule_ids) <= SMALL_SELECTION:
                candidates = self._membership_candidates(rule_ids)
                matched = AssetPermission.objects.filter(pk__in=rule_ids).order_by().values('pk')
        selected = Exists(matched.filter(pk=OuterRef('assetpermission_id')))
        if len(self.roots) == 1:
            root, bit = self.roots.popitem()
            total = PermissionScope(self.org_id)
            total.add_node(root, 0, 0, bit)
            total.expand()
            # Union only the rule IDs. This also deduplicates multiple bindings
            # within each source, without a second join to the permission table.
            nodes = total._node_links().filter(selected).values('assetpermission_id')
            assets = total._asset_links().filter(selected).values('assetpermission_id')
            total_count = nodes.union(assets).count()
            self.node_masks = {key: flags & ~bit for key, flags in self.node_masks.items() if flags & ~bit}
        self.expand(candidates)
        destinations: dict[str, int] = defaultdict(int)
        rule = Cast('assetpermission_id', CharField(max_length=36))
        if self.node_masks:
            nodes = self._node_links().filter(selected)
            for pk, path in projected_pairs(nodes.values_list(rule, 'node__key')):
                destinations[pk] |= self.node_masks[path]

        if self.asset_masks or self.member_masks:
            links = AssetPermission.assets.through.objects.filter(selected)
            if len(self.member_masks) <= 500:
                links = links.filter(asset_id__in=[*self.member_masks, *self.asset_masks])
            asset = Cast('asset_id', CharField(max_length=36))
            for pk, aid in projected_pairs(links.values_list(rule, asset)):
                mask = self.member_masks.get(aid, 0)
                if self.asset_masks:
                    mask |= self.requested_assets.get(aid, 0)
                if mask:
                    destinations[pk] |= mask

        counts = count_destinations(destinations.values())
        if total_count is not None:
            counts[bit] = total_count
        if self.org_totals:
            counts.update(dict.fromkeys(self.org_totals, matched.distinct().count()))
        return counts


def filter_node_permissions(
    permissions: QuerySet[AssetPermission], node: Node, scope: str,
) -> QuerySet[AssetPermission]:
    source = PermissionScope(node.org_id)
    source.add_node(node.key, 1, int(scope != 'direct'), int(scope == 'total'))
    return source.filter(permissions)


def filter_asset_permissions(
    permissions: QuerySet[AssetPermission], asset: Asset, scope: str,
) -> QuerySet[AssetPermission]:
    source = PermissionScope(asset.org_id)
    source.add_assets({asset.pk: 1}, {} if scope == 'direct' else {asset.pk: 1})
    return source.filter(permissions)


def get_asset_permission_metrics(
    items: Sequence[PermissionMetricItem], metrics: Sequence[str], permissions: QuerySet[AssetPermission],
) -> list[PermissionMetricResult]:
    nodes = Node.objects.filter(pk__in=[i['id'] for i in items if i['type'] == 'node'])
    assets = Asset.objects.filter(pk__in=[i['id'] for i in items if i['type'] == 'asset'])
    groups = defaultdict(list)
    for pk, key, org in nodes.order_by().values_list('pk', 'key', 'org_id'):
        groups[org].append(('node', pk, key))
    for pk, org in assets.order_by().values_list('pk', 'org_id'):
        groups[org].append(('asset', pk, ''))

    result: list[PermissionMetricResult] = []
    for org, resources in groups.items():
        scope = PermissionScope(org)
        direct_assets, inherited_assets = {}, {}
        columns = []
        for i, (kind, pk, key) in enumerate(resources):
            bits = metric_bits(i, metrics)
            columns.append(bits)
            direct, inherited, total = bits.get(DIRECT, 0), bits.get(EFFECTIVE, 0), bits.get(TOTAL, 0)
            if kind == 'node':
                scope.add_node(key, direct, inherited, total)
            else:
                direct_assets[pk] = direct | inherited | total
                if inherited or total:
                    inherited_assets[pk] = inherited | total
        scope.add_assets(direct_assets, inherited_assets)
        counts = scope.counts(permissions)
        for (kind, pk, _), bits in zip(resources, columns):
            result.append({
                'type': kind, 'id': str(pk),
                'metrics': {name: counts[bit] for name, bit in bits.items()},
            })
    return result
