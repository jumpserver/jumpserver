from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from itertools import batched
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from django.db import connections
from django.db.models import CharField, Count, QuerySet
from django.db.models.functions import Cast

from assets.models import Asset, FavoriteAsset, FavoriteFolder
from orgs.models import Organization
from orgs.utils import get_current_org_id, tmp_to_org
from perms.models import PermNode
from perms.utils.permission_tree_cache import user_tree_scope
from perms.utils.tree_metrics import projected_pairs
from perms.utils.user_perm import MYSQL_SMALL_DIRECT_SET, SUBTREE_QUERY_KEY_LIMIT, FavoriteAssetQuery, UserPermAssetUtil
from users.models import User


FAVORITE_ROOT_ID = 'favorite-root'
TREE_COUNTS_HEADER = 'X-JMS-TREE-COUNTS'
# Reuse a root roll-up even in a small organization. For ordinary pages
# keep a shared snapshot only if it contains more than a page of results.
CACHE_PAGE_SIZE = 100
MAX_CACHED_DESCENDANTS = 4096
# A handful of roots can reuse the same organization-scoped roll-ups as
# expansion. Keep large root pages on a single batched query.
MAX_SCOPED_ROOTS = 8
# Bound the extra request-local set used for large MySQL semijoins.
MAX_LOCAL_DIRECT_ASSETS = 100_000


def _uuid_values(values: Iterable[str | UUID]) -> list[UUID]:
    result = []
    for value in values:
        try:
            result.append(UUID(str(value)))
        except (TypeError, ValueError, AttributeError):
            continue
    return result


def _direct_memberships(util: UserPermAssetUtil, node_ids: list[UUID]) -> Iterator[tuple[str, str]]:
    # Filter the through table by node_id. Filtering the joined key here
    # can cause a new node range scan for every direct grant on MySQL.
    links = util.asset_mounts()
    asset_id = Cast('asset_id', CharField(max_length=36))
    postgres = connections[links.db].vendor == 'postgresql'
    direct = util.direct_asset_ids
    if postgres and len(node_ids) <= SUBTREE_QUERY_KEY_LIMIT:
        direct = util.direct_asset_grants
    if util.large_mysql_grant_set and len(node_ids) > SUBTREE_QUERY_KEY_LIMIT:
        # With thousands of grants MySQL can repeat the permission lookup
        # for each mount. Resolve a bounded set once, retaining the indexed
        # query for sparse grants and for sets too large to keep in memory.
        allowed = util.limited_direct_asset_ids(MAX_LOCAL_DIRECT_ASSETS)
        if allowed is not None and len(allowed) > MYSQL_SMALL_DIRECT_SET:
            # The MySQL driver buffers the result even with iterator().
            for batch in batched(node_ids, 500):
                pairs = links.filter(node_id__in=batch).values_list(asset_id, 'node__key')
                for asset, key in pairs.iterator(chunk_size=5000):
                    if asset in allowed:
                        yield asset, key
            return
        if allowed is not None:
            direct = allowed
    pairs = links.filter(node_id__in=node_ids, asset_id__in=direct).values_list(asset_id, 'node__key')
    if postgres:
        yield from projected_pairs(pairs)
    else:
        yield from pairs.iterator(chunk_size=5000)


def _permitted_memberships(
    util: UserPermAssetUtil, covered: dict[str, tuple[UUID, str]], direct: bool,
) -> Iterator[tuple[str, str]]:
    """A node grant covers only that path. A direct grant covers every mount."""
    granted = {key for key in covered if util.is_node_fully_granted(key)}
    remaining = covered.keys() - granted if direct else set()
    if remaining:
        yield from _direct_memberships(util, [covered[key][0] for key in remaining])

    asset_id = Cast('asset_id', CharField(max_length=36))
    granted_links = util.asset_mounts().filter(node_id__in=[covered[k][0] for k in granted])
    pairs = granted_links.values_list(asset_id, 'node__key')
    if connections[pairs.db].vendor == 'postgresql':
        yield from projected_pairs(pairs)
    else:
        yield from pairs.iterator(chunk_size=5000)


def _subtree_counts(
    util: UserPermAssetUtil, targets: set[str],
) -> tuple[dict[str, int], dict[str, tuple[UUID, str]]]:
    """Resolve grants once per node, then roll up distinct assets bottom up."""
    roots = set(PermNode.clean_children_keys(targets))
    granted_roots = {key for key in roots if util.is_node_fully_granted(key)}
    direct = not settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE and granted_roots != roots
    # A handful of node-only grants should use indexed prefix lookups even
    # when the request is for the entire organization.
    if direct and len(util.direct_node_keys) <= SUBTREE_QUERY_KEY_LIMIT:
        direct = util.direct_asset_ids.exists()
    if not direct:
        roots = granted_roots | {
            key for key in util.direct_node_keys if util.is_key_in_subtrees(key, roots)
        }

    nodes = util.get_descendant_nodes(roots).values_list('key', 'id', 'org_id')
    covered = {key: (pk, org_id) for key, pk, org_id in nodes}
    if len(covered) == 1 and covered.keys() == targets:
        # A leaf has one membership per asset. Count it in the database even
        # if it holds the entire inventory. Only direct grants can make an
        # asset visible on a leaf without a node grant.
        key, (node_id, _) = next(iter(covered.items()))
        links = util.asset_mounts().filter(node_id=node_id)
        if key in granted_roots:
            total = links.count()
        elif direct:
            total = util.direct_asset_ids.filter(asset_id__in=links.values('asset_id')).count()
        else:
            total = 0
        return {key: total}, covered

    # A multi-mounted asset arrives as a separate string for each path. Share
    # one copy per request, and allocate a set only for the node being counted.
    members: dict[str, list[str]] = defaultdict(list)
    asset_ids: dict[str, str] = {}
    for asset, key in _permitted_memberships(util, covered, direct):
        members[key].append(asset_ids.setdefault(asset, asset))
    del asset_ids

    # With scattered grants, intermediate ancestors need not be granted nodes
    # themselves. Include them in the roll-up but cache only complete subtrees.
    paths = set(covered)
    for key in roots:
        paths.update(PermNode.get_node_ancestor_keys(key))
    counts = {}
    for key in sorted(paths, key=len, reverse=True):
        rows = members.pop(key, None)
        if not rows:
            continue
        assets = set(rows)
        counts[key] = len(assets)
        parent = key.rpartition(':')[0]
        if parent in paths:
            members[parent].extend(assets)
    return counts, covered


def _uncached_node_counts(
    util: UserPermAssetUtil, missing: Mapping[str, tuple[UUID, str]],
) -> dict[str, dict[str, int]]:
    """Group exact counts by organization, including any complete subtrees we already visited."""
    by_org: dict[str, dict[str, int]] = defaultdict(dict)
    for pk, org_id in missing.values():
        by_org[org_id][str(pk)] = 0
    if not util.perm_ids:
        return by_org

    # A full organization grant includes assets without node memberships.
    roots = {key for key in missing if key.isdigit() and util.is_node_fully_granted(key)}
    if len(roots) == 1:
        # COUNT(*) on the organization index avoids scanning the asset rows.
        pk, org_id = missing[next(iter(roots))]
        by_org[org_id][str(pk)] = Asset.objects.filter(org_id=org_id).count()
    elif roots:
        org_ids = {missing[key][1] for key in roots}
        totals = dict(
            Asset.objects.filter(org_id__in=org_ids).order_by().values_list('org_id')
            .annotate(total=Count('*'))
        )
        for key in roots:
            pk, org_id = missing[key]
            by_org[org_id][str(pk)] = totals.get(org_id, 0)

    if targets := missing.keys() - roots:
        amounts, covered = _subtree_counts(util, targets)
        for key in targets:
            pk, org_id = missing[key]
            by_org[org_id][str(pk)] = amounts.get(key, 0)
        if len(covered) <= MAX_CACHED_DESCENDANTS:
            for key, (pk, org_id) in covered.items():
                if org_id in by_org:
                    by_org[org_id][str(pk)] = amounts.get(key, 0)
    return by_org


def get_authorization_node_counts(
    user: User, nodes: Mapping[str, tuple[UUID, str]], asset_util: UserPermAssetUtil | None = None,
    *, fresh_grants: bool = False,
) -> dict[str, int]:
    """Return counts by node ID for the request's organization-scoped paths."""
    if not nodes:
        return {}
    if asset_util is not None and not asset_util.use_cache:
        computed = _uncached_node_counts(asset_util, nodes)
        return {str(pk): computed[owner][str(pk)] for pk, owner in nodes.values()}
    mode = int(settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE)
    org_ids = {org_id for _, org_id in nodes.values()}
    current = str(get_current_org_id() or Organization.ROOT_ID)
    scopes = {org: f'{user_tree_scope(str(user.id), org)}:asset-count:{mode}' for org in org_ids}
    batches = cache.get_many(scopes.values())
    counts = {}
    missing = {}
    keys = {}
    for key, (pk, org_id) in nodes.items():
        node_id = str(pk)
        batch = batches.get(scopes[org_id], {})
        if node_id in batch:
            counts[node_id] = batch[node_id]
        else:
            missing[key] = (pk, org_id)
            keys[node_id] = f'{scopes[org_id]}:{node_id}'
    if not missing:
        return counts
    cached = cache.get_many(keys.values())
    for key, (pk, _) in list(missing.items()):
        node_id = str(pk)
        if keys[node_id] in cached:
            counts[node_id] = cached[keys[node_id]]
            del missing[key]
    if not missing:
        return counts

    def compute(targets: Mapping[str, tuple[UUID, str]], util: UserPermAssetUtil | None = None) -> None:
        # A search can expose a newly granted branch absent from a warm
        # permission snapshot. Only reuse a completed display count.
        util = util or UserPermAssetUtil(user, use_cache=True, fresh_grants=fresh_grants)
        computed = _uncached_node_counts(util, targets)
        # Publish each roll-up with its own permission snapshot's deadline.
        # Merging a miss into an existing batch would extend older counts.
        writes: dict[str, int | dict[str, int]] = {}
        root_owners = {org_id for key, (_, org_id) in targets.items() if ':' not in key}
        for org_id, amounts in computed.items():
            scope = scopes[org_id]
            reusable = len(amounts) > CACHE_PAGE_SIZE or (org_id in root_owners and len(amounts) > 1)
            if reusable and scope not in batches and len(amounts) <= MAX_CACHED_DESCENDANTS:
                writes[scope] = amounts
        for pk, org_id in targets.values():
            node_id = str(pk)
            counts[node_id] = computed[org_id][node_id]
            if scopes[org_id] not in writes:
                writes[keys[node_id]] = counts[node_id]
        util.cache_tree_data(writes)

    owners = {owner for _, owner in missing.values()}
    small_root_page = (
        len(owners) <= MAX_SCOPED_ROOTS and all(key.isdigit() for key in missing)
        and connections[Asset.objects.db].vendor == 'postgresql'
    )
    if current == Organization.ROOT_ID and (len(owners) == 1 or small_root_page):
        for owner in owners:
            group = {key: item for key, item in missing.items() if item[1] == owner}
            org = Organization.get_instance(owner)
            if not org or org.is_root() or str(org.id) != owner:
                counts.update({str(pk): 0 for pk, _ in group.values()})
                continue
            with tmp_to_org(org):
                compute(group)
    else:
        compute(missing, asset_util)
    return counts


def favorite_folder_counts(
    favorites: QuerySet[FavoriteAsset], parents: dict[UUID, UUID | None],
) -> tuple[int, Counter[UUID]]:
    # Each asset is saved at most once by a user. Roll up each populated
    # folder once, including unfiled favorites only in the root total.
    grouped = favorites.order_by().values_list('folder_id').annotate(total=Count('asset_id'))
    amounts: Counter[UUID] = Counter()
    total = 0
    for folder_id, count in grouped:
        total += count
        visited = set()
        while folder_id is not None and folder_id in parents and folder_id not in visited:
            visited.add(folder_id)
            amounts[folder_id] += count
            folder_id = parents[folder_id]
    return total, amounts


def get_favorite_tree_counts(util: FavoriteAssetQuery, resource_ids: Sequence[str | UUID]) -> dict[str, int]:
    requested = set(_uuid_values(resource_ids))
    if not requested:
        return {FAVORITE_ROOT_ID: util.get_favorites().count()} if FAVORITE_ROOT_ID in resource_ids else {}
    parents = dict(FavoriteFolder.objects.filter(user=util.user).values_list('id', 'parent_id'))
    requested.intersection_update(parents)
    favorites = util.get_favorites()
    if FAVORITE_ROOT_ID not in resource_ids:
        subtree = FavoriteFolder.subtree_ids(requested, parents.items())
        favorites = favorites.filter(folder_id__in=subtree)
    total, amounts = favorite_folder_counts(favorites, parents)
    counts = {str(pk): amounts[pk] for pk in requested}
    if FAVORITE_ROOT_ID in resource_ids:
        counts[FAVORITE_ROOT_ID] = total
    return counts


def get_user_asset_tree_metrics(
    user: User, resources: Sequence[Mapping[str, str]], tree: str, *, authorized_only: bool = False,
) -> list[dict[str, str | int]]:
    node_ids = [item['id'] for item in resources if item['type'] == 'node']
    asset_ids = _uuid_values(item['id'] for item in resources if item['type'] == 'asset')
    visible_asset_ids: set[UUID] = set()
    if tree == 'favorite':
        favorites_query = FavoriteAssetQuery.for_tree(user, authorized_only=authorized_only)
        node_counts = get_favorite_tree_counts(favorites_query, node_ids)
        if asset_ids:
            favorites = favorites_query.get_favorites().filter(asset_id__in=asset_ids)
            visible_asset_ids = set(favorites.values_list('asset_id', flat=True))
    else:
        requested = PermNode.objects.filter(id__in=_uuid_values(node_ids)).values_list('key', 'id', 'org_id')
        nodes = {key: (pk, org_id) for key, pk, org_id in requested}
        # Node-only cache hits do not need the user's entire permission list.
        ungrouped = PermNode.UNGROUPED_NODE_KEY in node_ids
        util = UserPermAssetUtil(user, use_cache=not asset_ids) if asset_ids or ungrouped else None
        node_counts = get_authorization_node_counts(user, nodes, util)
        if ungrouped and util is not None:
            node_counts[PermNode.UNGROUPED_NODE_KEY] = util.get_direct_assets_count()
        if asset_ids and util is not None:
            assets = util.get_list_assets().filter(pk__in=asset_ids)
            visible_asset_ids = set(assets.values_list('pk', flat=True))

    results = []
    for item in resources:
        resource_type = item['type']
        resource_id = item['id']
        if resource_type == 'node':
            if resource_id not in node_counts:
                continue
            count = node_counts[resource_id]
        else:
            try:
                asset_id = UUID(resource_id)
            except (TypeError, ValueError, AttributeError):
                continue
            if asset_id not in visible_asset_ids:
                continue
            count = 1
        results.append({
            'type': resource_type,
            'id': resource_id,
            'count': count,
        })
    return results
