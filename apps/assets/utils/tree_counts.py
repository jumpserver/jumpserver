"""Exact, organization-scoped counts for the management asset trees."""
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from itertools import batched
from time import monotonic
from uuid import UUID, uuid4

from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import CharField, Count, QuerySet
from django.db.models.functions import Cast

from assets.models import Asset, Node
from common.utils.lock import DistributedLock


# Only counts leave the request. Bound both the Redis value and the extra
# working set used to preaggregate a list before joining its node memberships.
CACHE_SECONDS = 5
MAX_CACHED_PATHS = 4096
MAX_OWNERS = 200_000
MAX_MOUNTS = 1_000_000
SPARSE_OWNERS = 10_000
type TreeCounts = dict[str, tuple[int, int]]


def publish_tree_counts(
    entries: Mapping[str, object], started: float, *, remove: Collection[str] = (),
) -> None:
    """Cache display counts only after commit. Reads and slow scans never extend the five-second window."""
    def publish() -> None:
        remaining = CACHE_SECONDS - (monotonic() - started)
        if remaining > 0:
            if entries:
                cache.set_many(dict(entries), timeout=remaining)
            if remove:
                cache.delete_many(list(remove))

    transaction.on_commit(publish, robust=True)


def _owners(
    rows: QuerySet, org_id: str, branch_assets: set[str] | None = None,
) -> tuple[dict[str, int], list[int]] | None:
    """Assign a compact integer to each asset, weighted by its distinct list rows."""
    if rows.query.combinator or rows.query.group_by or rows.query.distinct_fields:
        return None
    rows = rows.order_by().filter(org_id=org_id)
    owners: dict[str, int] = {}
    weights: list[int] = []
    if issubclass(rows.model, Asset):
        if branch_assets is not None:
            rows = rows.filter(pk__in=branch_assets)
        # Several label/filter joins can return the same asset.
        ids = rows.values_list(Cast('pk', CharField(max_length=36)), flat=True)
        # The slice bounds the result. A server-side cursor would disable
        # parallel scans for PostgreSQL list filters.
        for index, pk in enumerate(ids[:MAX_OWNERS + 1]):
            if index == MAX_OWNERS:
                return None
            if pk not in owners:
                owners[pk] = len(owners)
    else:
        # Group before joining the through table. A multi-mounted asset must
        # not multiply an account, discovery result or risk record.
        # A single-table status/source filter cannot duplicate the primary
        # key. Keep DISTINCT for any filter that has introduced a join.
        distinct = len(rows.query.alias_map) > 1 or bool(rows.query.extra_tables)
        # A small branch already checked the assets. On MySQL a large,
        # single-table aggregation is quicker if we validate owners afterwards.
        check_owners = branch_assets is None and connection.vendor == 'mysql' and not distinct
        if branch_assets is not None:
            rows = rows.filter(asset_id__in=branch_assets)
        elif not check_owners:
            rows = rows.filter(asset__org_id=org_id)
        values = rows.values_list(Cast('asset_id', CharField(max_length=36))).annotate(
            amount=Count('pk', distinct=distinct),
        )
        for pk, amount in values[:MAX_OWNERS + 1]:
            owners[pk] = len(weights)
            weights.append(amount)
            if len(owners) > MAX_OWNERS:
                return None
        if check_owners and len(owners) > SPARSE_OWNERS:
            # The account and its owner must both belong to the selected
            # organization. Avoid joining a full asset row for every record.
            visible = Asset.objects.filter(org_id=org_id).order_by().values_list(
                Cast('pk', CharField(max_length=36)), flat=True,
            )
            owners = {pk: owners[pk] for pk in visible.iterator(chunk_size=5000) if pk in owners}
    return owners, weights


def _memberships(
    rows: QuerySet, org_id: str, owners: dict[str, int],
) -> Iterable[tuple[str, str]]:
    links = Asset.nodes.through.objects.filter(node__org_id=org_id).order_by()
    owner = Cast('asset_id', CharField(max_length=36))
    if len(owners) <= SPARSE_OWNERS:
        # Use the asset index for selective searches and sparse risk lists.
        if (
            connection.vendor == 'postgresql' and len(owners) > 2000
            and not issubclass(rows.model, Asset) and len(rows.query.alias_map) <= 1
        ):
            # For sparse single-table lists (notably risks), PostgreSQL can
            # join the matching IDs more cheaply than binding thousands of UUIDs.
            ids = rows.filter(org_id=org_id).order_by().values('asset_id')
            pairs = links.filter(asset_id__in=ids).values_list(owner, 'node__key')
            yield from pairs[:MAX_MOUNTS + 1].iterator(chunk_size=5000)
            return
        if connection.vendor == 'mysql':
            # Single-table MySQL aggregations deferred this check.
            links = links.filter(asset__org_id=org_id)
        for part in batched(owners, 2000):
            pairs = links.filter(asset_id__in=part).values_list(owner, 'node__key')
            yield from pairs[:MAX_MOUNTS + 1].iterator(chunk_size=5000)
    else:
        yield from links.values_list(owner, 'node__key')[:MAX_MOUNTS + 1].iterator(chunk_size=5000)


def _roll_up(
    owners: dict[str, int], weights: list[int], links: Iterable[tuple[str, str]],
) -> TreeCounts | None:
    """Get (including descendants, direct) for each populated path."""
    members: dict[str, list[int]] = defaultdict(list)
    for number, (asset_id, path) in enumerate(links):
        if number == MAX_MOUNTS:
            return None
        index = owners.get(asset_id)
        if index is not None:
            members[path].append(index)
    # The temporary UUID index is no longer needed during the set unions.
    owners.clear()

    # The through table is unique per (asset, node). Capture direct counts
    # before merging children, including a parent that is also a direct mount.
    def amount(ids: list[int] | set[int]) -> int:
        return sum(map(weights.__getitem__, ids)) if weights else len(ids)

    direct = {path: amount(ids) for path, ids in members.items()}
    paths = set(direct)
    for path in direct:
        parent = path.rpartition(':')[0]
        while parent and parent not in paths:
            paths.add(parent)
            parent = parent.rpartition(':')[0]
    result = {}
    for path in sorted(paths, key=len, reverse=True):
        unique = set(members.pop(path))
        result[path] = amount(unique), direct.get(path, 0)
        parent = path.rpartition(':')[0]
        if parent:
            members[parent].extend(unique)
    return result


def organization_tree_counts(rows: QuerySet, org_id: str) -> TreeCounts | None:
    data = _owners(rows, org_id)
    if data is None:
        return None
    owners, weights = data
    return _roll_up(owners, weights, _memberships(rows, org_id, owners))


def small_branch_counts(rows: QuerySet, org_id: str, links: QuerySet) -> TreeCounts | None:
    """Use a bounded set of owner IDs instead of a MySQL semijoin over a small subtree."""
    pairs = links.filter(asset__org_id=org_id).values_list(Cast('asset_id', CharField(max_length=36)), 'node__key')
    selected = list(pairs[:SPARSE_OWNERS + 1])
    if len(selected) > SPARSE_OWNERS:
        return None
    if not selected:
        return {}
    data = _owners(rows, org_id, {pk for pk, _ in selected})
    if data is None:
        return None
    return _roll_up(*data, selected)


def _covers_organization(nodes: list[Node], org_id: str) -> bool:
    if any(node.is_org_root() for node in nodes):
        return True
    # A client can request the entire first page without its root. Only
    # widen a large batch when it already includes all first-level paths.
    if len(nodes) < 32 or not all(node.key.count(':') == 1 for node in nodes):
        return False
    root = nodes[0].key.partition(':')[0]
    return not Node.objects.filter(org_id=org_id, parent_key=root).exclude(pk__in=[n.pk for n in nodes]).exists()


def cached_tree_counts(
    rows: QuerySet, nodes: list[Node], org_id: str, *, fresh: bool,
    include_descendants: bool = True,
) -> TreeCounts | None:
    """Share a complete unfiltered roll-up with later expansions, never a filtered list."""
    # get_queryset() may include an asset detail or another restriction.
    # Only a plain organization queryset is eligible, even on manual refresh.
    query = rows.query
    if (
        query.combinator or query.extra_tables or len(query.alias_map) > 1
        or query.where != rows.model._default_manager.all().query.where
    ):
        return None
    scope = f'assets:tree-counts:{org_id}:{rows.model._meta.label_lower}'
    initial = cache.get(scope)
    if initial is not None and not fresh:
        return initial[1]
    # A direct-only request can reuse a pair but must not trigger a full scan.
    if not include_descendants and initial is None:
        return None
    full = include_descendants and _covers_organization(nodes, org_id)
    lock = DistributedLock(scope)
    if not full and initial is None and not lock.locked():
        return None
    with lock:
        current = cache.get(scope)
        # A refresh may only reuse another refresh completed while waiting.
        if current is not None and (
            not fresh or (current[0] and (initial is None or current[0] != initial[0]))
        ):
            return current[1]
        started = monotonic()
        if not full:
            if fresh and current is not None:
                publish_tree_counts({}, started, remove=[scope])
            return None
        counts = organization_tree_counts(rows, org_id)
        if counts is not None and len(counts) <= MAX_CACHED_PATHS:
            publish_tree_counts({scope: (uuid4().hex if fresh else '', counts)}, started)
        elif fresh:
            publish_tree_counts({}, started, remove=[scope])
        return counts


def apply_tree_counts(
    counts: TreeCounts, nodes: list[Node], totals: dict[UUID, int], direct: dict[UUID, int] | None,
    *, include_descendants: bool = True,
) -> None:
    """The unfiltered tree keeps empty nodes and only returns requested resources."""
    for node in nodes:
        total, own = counts.get(node.key, (0, 0))
        totals[node.id] = total if include_descendants else own
        if direct is not None:
            direct[node.id] = own
