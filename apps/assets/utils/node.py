# ~*~ coding: utf-8 ~*~
#
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from time import monotonic
from uuid import UUID, uuid4

from django.core.cache import cache
from django.db import connection
from django.db.models import Count, F, OuterRef, Q, QuerySet, Subquery

from common.struct import Stack
from common.utils import dict_get_any, is_uuid, get_object_or_none, timeit
from common.utils.http import is_true
from common.utils.lock import DistributedLock
from ..models import Node
from .tree_counts import apply_tree_counts, cached_tree_counts, publish_tree_counts


def _node_assets_amount_cache_key(node, include_descendants):
    scope = 'all' if include_descendants else 'direct'
    return f'assets:node-assets-amount:{node.org_id}:{scope}:{node.id}'


def is_query_node_all_assets(request):
    request = request
    query_all_arg = request.query_params.get('all', 'true')
    show_current_asset_arg = request.query_params.get('show_current_asset')
    if show_current_asset_arg is not None:
        return not is_true(show_current_asset_arg)
    return is_true(query_all_arg)


def get_node_from_request(request):
    node_id = dict_get_any(request.query_params, ['node', 'node_id'])
    if not node_id:
        return None

    if is_uuid(node_id):
        node = get_object_or_none(Node, id=node_id)
    else:
        node = get_object_or_none(Node, key=node_id)
    return node


def _count_assets_by_target_key(
        relations: Iterable[tuple[UUID, str]], target_keys: set[str],
        direct: Counter[str] | None = None,
) -> dict[str, int]:
    """Count distinct assets for target node subtrees in one relation pass."""
    assets_by_key = defaultdict(set)
    matches_by_node_key = {}

    for asset_id, node_key in relations:
        # The through table has one row per asset/node pair. A descendant
        # may already have contributed to the subtree, independently of this link.
        if direct is not None and node_key in target_keys:
            direct[node_key] += 1
        matched_keys = matches_by_node_key.get(node_key)
        if matched_keys is None:
            matched_keys = []
            key = node_key
            while key:
                if key in target_keys:
                    matched_keys.append(key)
                key = key.rpartition(':')[0]
            matches_by_node_key[node_key] = matched_keys

        for key in matched_keys:
            assets_by_key[key].add(asset_id)

    return {
        key: len(assets_by_key[key])
        for key in target_keys
    }


def _node_assets_amount_lock_name(
        org_id, include_descendants
):
    scope = 'all' if include_descendants else 'direct'
    return f'assets.node-assets-amount.{org_id}.{scope}'


def _node_assets_amount_flight_marker_key(lock_name):
    return f'assets:node-assets-amount:flight:{lock_name}'


def _node_assets_amount_flight_marker_token(marker):
    if isinstance(marker, dict):
        return marker.get('token')
    return marker


def _node_assets_amount_flight_marker_node_ids(marker):
    if not isinstance(marker, dict):
        return set()
    return set(marker.get('node_ids', ()))


def _node_assets_amount_flight_marker_is_fresh(marker):
    if not isinstance(marker, dict):
        return False
    return marker.get('fresh') is True


def metric_node_batches(nodes: list[Node], combine_orgs: bool) -> Iterator[tuple[str | None, list[Node]]]:
    """Bound the OR expression when a global page requests roots from many organizations."""
    by_org: dict[str, list[Node]] = defaultdict(list)
    for node in nodes:
        by_org[str(node.org_id)].append(node)
    if combine_orgs and len(by_org) > 1:
        for start in range(0, len(nodes), 100):
            yield None, nodes[start:start + 100]
    else:
        yield from by_org.items()


def metric_subtree_nodes(nodes: list[Node]) -> QuerySet[Node]:
    """A cross-organization batch must constrain each path to its own organization."""
    paths = Q()
    for node in nodes:
        paths |= Q(org_id=node.org_id) & (Q(key=node.key) | Q(key__startswith=f'{node.key}:'))
    return Node.objects.filter(paths).order_by()


def is_single_leaf(nodes: list[Node]) -> bool:
    """Only probe single expansions. A leaf's subtree equals its direct mounts."""
    if len(nodes) != 1 or nodes[0].is_org_root():
        return False
    node = nodes[0]
    return not Node.objects.filter(org_id=node.org_id, key__startswith=f'{node.key}:').exists()


def _compute_nodes_assets_amount(
        org_id: str | None, nodes: list[Node], include_descendants: bool, *,
        category: str | None = None, search: str | None = None,
        direct_counts: dict[UUID, int] | None = None,
) -> dict[UUID, int]:
    from assets.models import Asset

    direct_only = not include_descendants or is_single_leaf(nodes)
    relations = Asset.nodes.through.objects.order_by()
    if (
        connection.vendor == 'postgresql' and org_id is not None and direct_only
        and category is None and not search and len(nodes) <= 100 and not any(n.is_org_root() for n in nodes)
    ):
        # Probe just the directly mounted assets on one page. A broad join
        # can otherwise scan the entire inventory to check their organization.
        owner = Asset.objects.filter(org_id=org_id, pk=OuterRef('asset_id')).order_by()
        relations = relations.filter(asset_id=Subquery(owner.values('pk')[:1]))
    else:
        relations = relations.filter(asset__org_id=org_id if org_id is not None else F('node__org_id'))
    if category is not None:
        relations = relations.filter(asset__platform__category=category)
    if search:
        relations = relations.filter(
            Q(asset__name__icontains=search) | Q(asset__address__icontains=search)
        )
    computed = {node.id: 0 for node in nodes}
    if direct_only:
        rows = (
            relations.filter(node_id__in=computed)
            .values('node_id')
            .annotate(amount=Count('asset_id'))
        )
        computed.update({row['node_id']: row['amount'] for row in rows})
        if direct_counts is not None:
            direct_counts.update(computed)
        return computed

    nodes_by_key = {node.key: node for node in nodes}
    target_keys = set(nodes_by_key)
    if org_id is None:
        relations = relations.filter(node_id__in=metric_subtree_nodes(nodes).values('pk'))
    else:
        descendant_filter = Q()
        for root_key in Node.clean_children_keys(target_keys):
            descendant_filter |= (
                Q(node__key=root_key) |
                Q(node__key__startswith=f'{root_key}:')
            )
        relations = relations.filter(node__org_id=org_id).filter(descendant_filter)
    org_relations = relations.values_list('asset_id', 'node__key')
    direct: Counter[str] | None = Counter() if direct_counts is not None else None
    amounts_by_key = _count_assets_by_target_key(
        org_relations.iterator(chunk_size=10000), target_keys, direct,
    )
    for key, node in nodes_by_key.items():
        computed[node.id] = amounts_by_key[key]
        if direct_counts is not None and direct is not None:
            direct_counts[node.id] = direct[key]
    return computed


def get_nodes_realtime_assets_amount(
        nodes: Iterable[Node], include_descendants: bool = True, fresh: bool = False,
        *, category: str | None = None, direct_counts: dict[UUID, int] | None = None,
) -> dict[UUID, int]:
    """Return asset amounts for a bounded node collection.

    Descendant counts intentionally avoid a correlated subquery per node.
    Relevant M2M rows are read once per organization, then distinct assets are
    accumulated along the materialized node path. All query expressions used
    here are portable across PostgreSQL, MySQL and MariaDB. Ordinary reads may
    reuse results for five seconds; ``fresh`` bypasses older values,
    while concurrent fresh reads for the same nodes share the completed scan.
    """
    nodes = list(nodes)
    amounts = {node.id: 0 for node in nodes}
    if not nodes:
        return amounts

    # Keep pairs from the same scan together, separate from the scalar cache.
    suffix = f':{category}' if category is not None else ''
    if not include_descendants:
        direct_counts = None
    if direct_counts is not None:
        suffix += ':with-direct'

    def use_cached(node_id: UUID, value: int | tuple[int, int]) -> None:
        if isinstance(value, int):
            amounts[node_id] = value
        else:
            amounts[node_id] = value[0]
            if direct_counts is not None:
                direct_counts[node_id] = value[1]

    from assets.models import Asset

    for org_id, org_nodes in metric_node_batches(nodes, direct_counts is not None):
        if org_id is None:
            # Cross-org batches must not populate a single organization's cache.
            amounts.update(_compute_nodes_assets_amount(
                org_id, org_nodes, include_descendants, category=category, direct_counts=direct_counts,
            ))
            continue
        if category is None:
            counts = cached_tree_counts(
                Asset.objects.all(), org_nodes, org_id, fresh=fresh, include_descendants=include_descendants,
            )
            if counts is not None:
                apply_tree_counts(counts, org_nodes, amounts, direct_counts, include_descendants=include_descendants)
                continue
        cache_keys = {
            node.id: _node_assets_amount_cache_key(node, include_descendants) + suffix
            for node in org_nodes
        }
        cached = {} if fresh else cache.get_many(cache_keys.values())
        missing_nodes = []
        for node in org_nodes:
            cache_key = cache_keys[node.id]
            if cache_key in cached:
                use_cached(node.id, cached[cache_key])
            else:
                missing_nodes.append(node)
        if not missing_nodes:
            continue

        # Both ordinary cold loads and explicit fresh reads share one lock per
        # organization and scope. This prevents overlapping batches from
        # scanning the same relation table or overwriting a newer fresh read.
        lock_name = _node_assets_amount_lock_name(org_id, include_descendants) + suffix
        marker_key = _node_assets_amount_flight_marker_key(lock_name)
        observed_marker = cache.get(marker_key) if fresh else None
        requested_node_ids = [str(node.id) for node in missing_nodes]
        with DistributedLock(lock_name):
            current_marker = cache.get(marker_key) if fresh else None
            another_flight_completed = bool(
                fresh and
                _node_assets_amount_flight_marker_is_fresh(current_marker) and
                _node_assets_amount_flight_marker_token(current_marker) and
                _node_assets_amount_flight_marker_token(current_marker) !=
                _node_assets_amount_flight_marker_token(observed_marker)
            )
            completed_node_ids = (
                _node_assets_amount_flight_marker_node_ids(current_marker)
                if another_flight_completed else set()
            )
            reusable_nodes = [
                node for node in missing_nodes
                if not fresh or str(node.id) in completed_node_ids
            ]
            if reusable_nodes:
                cached = cache.get_many([
                    cache_keys[node.id] for node in reusable_nodes
                ])
                reusable_node_ids = {node.id for node in reusable_nodes}
                still_missing = []
                for node in missing_nodes:
                    cache_key = cache_keys[node.id]
                    if node.id in reusable_node_ids and cache_key in cached:
                        use_cached(node.id, cached[cache_key])
                    else:
                        still_missing.append(node)
                missing_nodes = still_missing
            if not missing_nodes:
                continue

            started = monotonic()
            computed = _compute_nodes_assets_amount(
                org_id, missing_nodes, include_descendants, category=category, direct_counts=direct_counts,
            )
            amounts.update(computed)
            updates: dict[str, object] = {
                cache_keys[node_id]: (amount, direct_counts[node_id]) if direct_counts is not None else amount
                for node_id, amount in computed.items()
            }
            updates[marker_key] = {
                'token': uuid4().hex,
                'node_ids': requested_node_ids,
                'fresh': fresh,
            }
            publish_tree_counts(updates, started)

    return amounts


def attach_nodes_realtime_assets_amount(
        nodes, include_descendants=True, fresh=False
):
    nodes = list(nodes)
    amounts = get_nodes_realtime_assets_amount(
        nodes, include_descendants=include_descendants, fresh=fresh
    )
    for node in nodes:
        node.assets_amount_realtime = amounts[node.id]
    return nodes


class NodeAssetsInfo:
    __slots__ = ('key', 'assets_amount', 'assets')

    def __init__(self, key, assets_amount, assets):
        self.key = key
        self.assets_amount = assets_amount
        self.assets = assets

    def __str__(self):
        return self.key


class NodeAssetsUtil:
    def __init__(self, nodes, nodekey_assetsid_mapper):
        """
        :param nodes: 节点
        :param nodekey_assetsid_mapper:  节点直接资产id的映射 {"key1": set(), "key2": set()}
        """
        self.nodes = nodes
        # node_id --> set(asset_id1, asset_id2)
        self.nodekey_assetsid_mapper = nodekey_assetsid_mapper
        self.nodekey_assetsinfo_mapper = {}

    @timeit
    def generate(self):
        # 准备排序好的资产信息数据
        infos = []
        for node in self.nodes:
            assets = self.nodekey_assetsid_mapper.get(node.key, set())
            info = NodeAssetsInfo(key=node.key, assets_amount=0, assets=assets)
            infos.append(info)
        infos = sorted(infos, key=lambda i: [int(i) for i in i.key.split(':')])
        # 这个守卫需要添加一下，避免最后一个无法出栈
        guarder = NodeAssetsInfo(key='', assets_amount=0, assets=set())
        infos.append(guarder)

        stack = Stack()
        for info in infos:
            # 如果栈顶的不是这个节点的父祖节点，那么可以出栈了，可以计算资产数量了
            while stack.top and not info.key.startswith(f'{stack.top.key}:'):
                pop_info = stack.pop()
                pop_info.assets_amount = len(pop_info.assets)
                self.nodekey_assetsinfo_mapper[pop_info.key] = pop_info
                if not stack.top:
                    continue
                stack.top.assets.update(pop_info.assets)
            stack.push(info)

    def get_assets_by_key(self, key):
        info = self.nodekey_assetsinfo_mapper[key]
        return info['assets']

    def get_assets_amount(self, key):
        info = self.nodekey_assetsinfo_mapper[key]
        return info.assets_amount

    @classmethod
    def test_it(cls):
        from assets.models import Node, Asset

        nodes = list(Node.objects.all())
        nodes_assets = Asset.nodes.through.objects.all() \
            .annotate(aid=F('asset_id')) \
            .values_list('node__key', 'aid')

        mapping = defaultdict(set)
        for key, asset_id in nodes_assets:
            asset_id = str(asset_id)
            mapping[key].add(asset_id)

        util = cls(nodes, mapping)
        util.generate()
        return util
