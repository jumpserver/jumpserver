from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import TypedDict, TypeVar
from uuid import UUID

from django.db import connection
from django.db.models import Count, F, Q, QuerySet

from assets.models import Asset, Node
from assets.utils.node import is_single_leaf, metric_node_batches, metric_subtree_nodes
from assets.utils.tree_counts import apply_tree_counts, cached_tree_counts, small_branch_counts
from .models import Account, AccountRisk, GatheredAccount


_AssetId = TypeVar('_AssetId', str, UUID)
_AccountRecord = Account | AccountRisk | GatheredAccount


def _sum_account_counts_by_node(
    relations: Iterable[tuple[_AssetId, str]], account_counts: Mapping[_AssetId, int], target_keys: set[str],
    direct: Counter[str] | None = None,
) -> dict[str, int]:
    """Count each asset's accounts once per requested ancestor node."""
    seen_assets = defaultdict(set)
    totals = {key: 0 for key in target_keys}
    ancestors_by_key = {}
    for asset_id, node_key in relations:
        count = account_counts.get(asset_id, 0)
        if not count:
            continue
        # The asset/node pair is unique. Count this placement even if another
        # placement has already contributed the asset to this node's subtree.
        if direct is not None and node_key in target_keys:
            direct[node_key] += count
        if node_key not in ancestors_by_key:
            ancestors = []
            key = node_key
            while key:
                if key in target_keys:
                    ancestors.append(key)
                key = key.rpartition(':')[0]
            ancestors_by_key[node_key] = ancestors
        for key in ancestors_by_key[node_key]:
            if asset_id not in seen_assets[key]:
                totals[key] += count
                seen_assets[key].add(asset_id)
    return totals


def get_node_account_counts(
    nodes: Iterable[Node], accounts: QuerySet[_AccountRecord] | None = None, include_descendants: bool = True,
    *, direct_counts: dict[UUID, int] | None = None, fresh: bool = False,
) -> dict[UUID, int]:
    """Batch exact account counts, deduplicating assets across subtree nodes.

    Aggregate accounts per asset in SQL before traversing asset/node relations,
    so assets with many accounts do not multiply the rows transferred to Python.
    Only the unfiltered organization queryset can use the shared snapshot.
    """
    nodes = list(nodes)
    totals = {node.id: 0 for node in nodes}
    if direct_counts is not None:
        direct_counts.update(totals)
    if accounts is None:
        accounts = Account.objects.all()
    combine_orgs = (direct_counts is not None and include_descendants) or accounts.model in (AccountRisk, GatheredAccount)
    for org_id, org_nodes in metric_node_batches(nodes, combine_orgs):
        if org_id is None:
            org_accounts = accounts.filter(
                org_id__in={node.org_id for node in org_nodes}, org_id=F('asset__org_id'),
            ).order_by()
        else:
            counts = cached_tree_counts(
                accounts, org_nodes, org_id, fresh=fresh, include_descendants=include_descendants,
            )
            if counts is not None:
                apply_tree_counts(counts, org_nodes, totals, direct_counts, include_descendants=include_descendants)
                continue
            org_accounts = accounts.filter(org_id=org_id, asset__org_id=org_id).order_by()
        if not include_descendants or is_single_leaf(org_nodes):
            membership = Q(asset__nodes__id__in=[n.id for n in org_nodes])
            if org_id is None:
                membership &= Q(asset__nodes__org_id=F('org_id'))
            rows = (
                org_accounts.filter(membership)
                .values('asset__nodes__id')
                .annotate(count=Count('id', distinct=True))
            )
            counts_by_node = {row['asset__nodes__id']: row['count'] for row in rows}
            totals.update(counts_by_node)
            if direct_counts is not None:
                direct_counts.update(counts_by_node)
            continue

        nodes_by_key = {node.key: node for node in org_nodes}
        if org_id is None:
            relations = Asset.nodes.through.objects.filter(
                node_id__in=metric_subtree_nodes(org_nodes).values('pk'),
            ).order_by()
        else:
            descendant_filter = Q()
            for key in Node.clean_children_keys(nodes_by_key):
                descendant_filter |= Q(key=key) | Q(key__startswith=f'{key}:')
            descendant_ids = Node.objects.filter(
                descendant_filter, org_id=org_id,
            ).order_by().values('id')
            relations = Asset.nodes.through.objects.filter(node_id__in=descendant_ids).order_by()
            if connection.vendor == 'mysql' and not any(node.is_org_root() for node in org_nodes):
                amounts = small_branch_counts(accounts, org_id, relations)
                if amounts is not None:
                    apply_tree_counts(amounts, org_nodes, totals, direct_counts)
                    continue
        account_counts = dict(
            org_accounts.filter(asset_id__in=relations.values('asset_id'))
            .values('asset_id')
            .annotate(count=Count('id', distinct=len(accounts.query.alias_map) > 1))
            .values_list('asset_id', 'count')
        )
        if not account_counts:
            continue
        if org_id is None:
            # Check each actual mount here. Rejoining both assets and nodes
            # inside the candidate-ID subquery can lose rows in MySQL's
            # duplicate-removal semijoin plan.
            relations = relations.filter(asset__org_id=F('node__org_id'))
        direct: Counter[str] | None = Counter() if direct_counts is not None else None
        counts_by_key = _sum_account_counts_by_node(
            relations.values_list('asset_id', 'node__key').iterator(chunk_size=10000),
            account_counts, set(nodes_by_key), direct,
        )
        totals.update({nodes_by_key[key].id: count for key, count in counts_by_key.items()})
        if direct_counts is not None and direct is not None:
            direct_counts.update({nodes_by_key[key].id: count for key, count in direct.items()})
    return totals


def get_asset_account_counts(
    asset_ids: Iterable[UUID], accounts: QuerySet[_AccountRecord],
    *, include_directory_accounts: bool = True,
) -> dict[UUID, int]:
    """Count account owners, optionally including accounts from joined directories."""
    visible_ids = list(
        Asset.objects.filter(id__in=asset_ids).order_by().values_list('id', flat=True)
    )
    if not visible_ids:
        return {}
    if not include_directory_accounts or accounts.model in (AccountRisk, GatheredAccount):
        counts = dict.fromkeys(visible_ids, 0)
        counts.update(
            accounts.filter(asset_id__in=visible_ids, org_id=F('asset__org_id')).order_by()
            .values('asset_id').annotate(count=Count('id', distinct=True))
            .values_list('asset_id', 'count')
        )
        return counts
    account_owner_ids = {asset_id: {asset_id} for asset_id in visible_ids}
    relations = Asset.directory_services.through.objects.filter(
        asset_id__in=visible_ids,
    ).values_list('asset_id', 'directoryservice_id')
    for asset_id, directory_id in relations:
        account_owner_ids[asset_id].add(directory_id)
    counts = dict(
        accounts.filter(asset_id__in=set().union(*account_owner_ids.values())).order_by()
        .values('asset_id').annotate(count=Count('id', distinct=True))
        .values_list('asset_id', 'count')
    )
    return {
        asset_id: sum(counts.get(owner_id, 0) for owner_id in owner_ids)
        for asset_id, owner_ids in account_owner_ids.items()
    }


class _AccountMetricItem(TypedDict):
    type: str
    id: UUID


def get_account_tree_metrics(
    resources: Sequence[_AccountMetricItem], accounts: QuerySet[_AccountRecord] | None = None,
    include_descendants: bool = True, *, include_direct: bool = False, fresh: bool = False,
) -> list[dict[str, str | int]]:
    """Return counts for visible nodes/assets, using their stable resource IDs."""
    if accounts is None:
        accounts = Account.objects.all()
    node_ids = [item['id'] for item in resources if item['type'] == 'node']
    asset_ids = [item['id'] for item in resources if item['type'] == 'asset']
    nodes = Node.objects.filter(id__in=node_ids).only('id', 'key', 'org_id')
    direct_counts: dict[UUID, int] | None = {} if include_direct and include_descendants else None
    node_counts = get_node_account_counts(
        nodes, accounts=accounts, include_descendants=include_descendants, direct_counts=direct_counts, fresh=fresh,
    )
    # The list tree selects asset_id (exact owner), unlike the asset detail's
    # asset filter which includes accounts from joined directories.
    asset_counts = get_asset_account_counts(asset_ids, accounts, include_directory_accounts=False)
    counts_by_type = {'node': node_counts, 'asset': asset_counts}
    results = []
    for item in resources:
        kind, key = item['type'], item['id']
        if key not in counts_by_type[kind]:
            continue
        row: dict[str, str | int] = {'type': kind, 'id': str(key), 'count': counts_by_type[kind][key]}
        if direct_counts is not None and kind == 'node':
            row['direct_count'] = direct_counts[key]
        results.append(row)
    return results
