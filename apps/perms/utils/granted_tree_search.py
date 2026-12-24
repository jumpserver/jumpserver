"""Search the user's actual grant paths and personal favorite folders."""
import re
from collections import Counter, defaultdict
from typing import Any
from uuid import UUID

from django.conf import settings
from django.db.models import CharField, Count, F, Q, QuerySet, Value
from django.db.models.functions import Cast, Coalesce, NullIf

from assets.models import Asset, FavoriteAsset, FavoriteFolder, MyAsset, Node
from assets.utils.list_tree import node_row
from assets.utils.node_asset_tree import MAX_SEARCH_ASSET_RELATIONS
from common.drf.filters import SearchFilter
from perms.models import PermNode
from .tree_metrics import projected_pairs
from .user_asset_tree import FAVORITE_ROOT_ID, favorite_folder_counts, get_authorization_node_counts
from .user_perm import FavoriteAssetQuery, UserPermAssetUtil, UserPermNodeUtil


def _matching_nodes(util: UserPermAssetUtil, keyword: str, limit: int) -> list[str]:
    if not util.perm_ids:
        return []
    candidates = PermNode.objects.filter(value__icontains=keyword).order_by('value', 'key')
    keys = list(candidates.values_list('key', flat=True)[:limit + 1])
    if not keys or util.is_current_org_root_fully_granted():
        return keys
    if len(keys) <= limit:
        pending = {key for key in keys if not util.is_node_fully_granted(key)}
        for key in util.direct_node_keys:
            pending.difference_update(Node.get_node_ancestor_keys(key))
        if not pending or settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE:
            return [key for key in keys if key not in pending]
        if util.all_branches_have_direct_mounts(pending):
            return keys
    # Apply the limit after visibility when there may be later matches.
    visible = UserPermNodeUtil(util.user, util).visible_nodes().filter(value__icontains=keyword)
    return list(visible.order_by('value', 'key').values_list('key', flat=True)[:limit + 1])


def _filtered_counts(util: UserPermAssetUtil, assets: QuerySet[Asset]) -> Counter[str]:
    """Roll up only granted mounts of list matches, deduplicating each asset per ancestor."""
    allowed = Q(node_id__in=util.get_descendant_nodes().values('pk'))
    if not settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE:
        allowed |= Q(asset_id__in=util.direct_asset_grants)
    links = Asset.nodes.through.objects.filter(
        allowed, asset_id__in=assets.order_by().values('pk'), node__org_id=F('asset__org_id'),
    ).order_by('asset_id').values_list(Cast('asset_id', CharField(max_length=36)), 'node__key')
    counts: Counter[str] = Counter()
    previous = None
    seen: set[str] = set()
    for asset_id, key in projected_pairs(links):
        if asset_id != previous:
            previous = asset_id
            seen.clear()
        while key and key not in seen:
            counts[key] += 1
            seen.add(key)
            key = key.rpartition(':')[0]
    # Organization-wide grants also include assets without a mount.
    if util.granted_root_keys:
        roots = dict(Node.objects.filter(key__in=util.granted_root_keys).values_list('org_id', 'key'))
        totals = assets.filter(org_id__in=roots).order_by().values_list('org_id').annotate(n=Count('pk', distinct=True))
        for owner, total in totals:
            counts[roots[owner]] = total
    return counts


def _apply_custom_values(util: UserPermAssetUtil | FavoriteAssetQuery, page: list[Asset], keyword: str) -> dict[str, str]:
    """Keep a short display hint if a personal override hides the matching text."""
    originals = {a.pk: (a.name, a.comment) for a in page}
    MyAsset.set_asset_custom_value(page, util.user)
    terms = [
        re.compile(re.escape(term), re.IGNORECASE)
        for batch in SearchFilter.split_default_search_batches(keyword) for group in batch for term in group
    ]
    hints = {}
    for asset in page:
        name, comment = originals[asset.pk]
        for term in terms:
            if name != asset.name and term.search(name) and not term.search(asset.name):
                hints[str(asset.pk)] = name
                break
            if comment and comment != asset.comment and not term.search(asset.comment or ''):
                match = term.search(comment)
                if match:
                    hints[str(asset.pk)] = comment[max(0, match.start() - 20):match.end() + 20]
                    break
    return hints


def _asset_row(asset: Asset, parent: str) -> dict:
    pk = str(asset.pk)
    return {
        'id': f'asset:{pk}@{parent}', 'pId': parent, 'isParent': False, 'open': False,
        'name': asset.name, 'title': asset.address, 'chkDisabled': not asset.is_active,
        'meta': {'type': 'asset', 'data': {
            'id': pk, 'name': asset.name, 'address': asset.address, 'comment': asset.comment,
            'org_id': asset.org_id, 'is_active': asset.is_active, 'icon_url': asset.icon_url,
            'platform': asset.platform.name, 'type': asset.platform.type, 'category': asset.platform.category,
            'matched': True,
        }},
    }


def _asset_paths(util: UserPermAssetUtil, hits: list[Asset]) -> tuple[list[dict], bool]:
    """A grant through A must never disclose another mount B of the same asset."""
    if not hits:
        return [], False
    ids = [asset.pk for asset in hits]
    ungrouped = settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE
    direct = set(util.direct_asset_grants.filter(asset_id__in=ids).values_list('asset_id', flat=True))
    links = Asset.nodes.through.objects.filter(asset_id__in=ids, node__org_id=F('asset__org_id'))
    # Usually a page has only a few mounts per asset. Check these short paths
    # against the grant anchors instead of joining every granted descendant.
    pairs = links.order_by('asset_id', 'node__key').values_list('asset_id', 'node__key')
    mounts = list(pairs[:MAX_SEARCH_ASSET_RELATIONS + 1])
    if len(mounts) > MAX_SEARCH_ASSET_RELATIONS:
        # Never let unrelated mounts exhaust the budget before authorized ones.
        allowed = Q(node_id__in=util.get_descendant_nodes().values('pk'))
        if not ungrouped:
            allowed |= Q(asset_id__in=direct)
        links = links.filter(allowed)
        mounts = list(pairs.filter(allowed)[:MAX_SEARCH_ASSET_RELATIONS + 1])
    paths: dict[UUID, list[str]] = defaultdict(list)
    for pk, key in mounts[:MAX_SEARCH_ASSET_RELATIONS]:
        if (not ungrouped and pk in direct) or util.is_node_fully_granted(key):
            paths[pk].append(key)
    truncated = len(mounts) > MAX_SEARCH_ASSET_RELATIONS
    # An over-budget mount is not an orphan. Keep genuinely unmounted assets.
    omitted = set()
    if truncated:
        omitted = set(links.exclude(asset_id__in=paths.keys()).values_list('asset_id', flat=True).distinct())
    rows = []
    for asset in hits:
        parents = paths[asset.pk]
        if ungrouped and asset.pk in direct:
            parents.append(PermNode.UNGROUPED_NODE_KEY)
        if not parents and asset.pk in omitted:
            continue
        rows.extend(_asset_row(asset, parent) for parent in parents or [''])
    return rows, truncated


def _authorization_rows(
    util: UserPermAssetUtil, options: dict[str, Any], hits: list[Asset], filtered: QuerySet[Asset] | None,
) -> tuple[list[dict], int, bool]:
    keyword = options['tree_search']
    limit = options['tree_limit']
    counts = _filtered_counts(util, filtered) if filtered is not None else None
    matches: list[str] = []
    ungrouped = PermNode.UNGROUPED_NODE_KEY
    if options['tree_target'] != 'asset':
        if counts is None:
            matches = _matching_nodes(util, keyword, limit)
        else:
            candidates = PermNode.objects.filter(value__icontains=keyword, key__in=counts.keys())
            matches = list(candidates.order_by('value', 'key').values_list('key', flat=True)[:limit + 1])
        if (settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE
                and keyword.casefold() in str(PermNode.UNGROUPED_NODE_VALUE).casefold()):
            if filtered is None or filtered.filter(pk__in=util.direct_asset_grants).exists():
                matches.insert(0, ungrouped)

    assets, truncated = _asset_paths(util, hits)
    matched = set(matches[:limit])
    parents = {row['pId'] for row in assets if row['pId']}
    keys = set()
    for key in (matched | parents) - {ungrouped}:
        keys.update(Node.get_node_ancestor_keys(key, with_self=True))
    path = list(Node.objects.filter(key__in=keys).only('id', 'key', 'parent_key', 'value', 'org_id', 'full_value')
                .order_by('value', 'key'))
    parents.update(node.parent_key for node in path if node.parent_key)
    amounts = {}
    if options['tree_counts'] and counts is None:
        # Only display totals use the tree's short-lived cache. Visibility
        # above and list-linked totals always use this request's grants.
        amounts = get_authorization_node_counts(
            util.user, {n.key: (n.id, n.org_id) for n in path}, fresh_grants=True,
        )
    if ungrouped in matched or ungrouped in parents:
        if options['tree_counts'] or filtered is not None:
            direct = filtered if filtered is not None else Asset.objects.all()
            amounts[ungrouped] = direct.filter(pk__in=util.direct_asset_grants).order_by().distinct().count()
        if filtered is None or amounts.get(ungrouped):
            path.insert(0, PermNode.get_ungrouped_node(amounts.get(ungrouped, 0)))
        else:
            matched.discard(ungrouped)
    rows = []
    for node in path:
        total = amounts.get(str(node.pk), 0) if counts is None or node.key == ungrouped else counts[node.key]
        row = node_row(node, total, has_children=True, opened=node.key in parents)
        if not options['tree_counts']:
            row.pop('assets_amount')
        row['meta']['data'].update(matched=node.key in matched, is_root=node.key.isdigit(),
                                   org_id=node.org_id, full_value=node.full_value)
        rows.append(row)
    return rows + assets, len(matched), truncated or len(matches) > limit


def _favorite_rows(
    util: FavoriteAssetQuery, options: dict[str, Any], hits: list[Asset], eligible: QuerySet[Asset], linked: bool,
) -> tuple[list[dict], int, bool]:
    from perms.api.user_permission.tree.favorite import UserFavoriteTreeApi, _folder_key

    folders = FavoriteFolder.objects.filter(user=util.user).only('id', 'parent_id', 'name')
    limit = options['tree_limit']
    counts: Counter[UUID] = Counter()
    if not hits and options['tree_target'] == 'asset':
        return [], 0, False
    # Match recursive expansion: a stale foreign parent or a cycle
    # cannot supply a visible path, even when the folder name matches.
    parent_ids = dict(folders.values_list('pk', 'parent_id'))
    roots = (pk for pk, parent in parent_ids.items() if parent is None)
    reachable = FavoriteFolder.subtree_ids(roots, parent_ids.items())
    if len(reachable) < len(parent_ids):
        folders = folders.filter(pk__in=reachable)
    if linked or options['tree_counts']:
        favorites = util.get_favorites(eligible)
        _, counts = favorite_folder_counts(favorites, parent_ids)
        if linked:
            folders = folders.filter(pk__in=counts.keys())
    matches = []
    if options['tree_target'] != 'asset':
        matches = list(
            folders.filter(name__icontains=options['tree_search']).order_by('name', 'id')
            .values_list('pk', flat=True)[:limit + 1]
        )
    locations = dict(FavoriteAsset.saved_for(util.user).filter(asset_id__in=[a.pk for a in hits])
                     .values_list('asset_id', 'folder_id'))
    matched = set(matches[:limit])
    by_id = {f.id: f for f in folders.order_by('name', 'id')} if matched or locations else {}
    included = set()
    parents = set(locations.values())
    for key in matched | parents:
        while key and key in by_id and key not in included:
            included.add(key)
            key = by_id[key].parent_id
            parents.add(key)
    rows = []
    for folder in by_id.values():
        if folder.pk not in included:
            continue
        row = UserFavoriteTreeApi._folder_node(folder)
        if row['pId'] == FAVORITE_ROOT_ID:
            row['pId'] = ''
        row['open'] = folder.pk in parents
        if options['tree_counts']:
            row['assets_amount'] = counts[folder.pk]
        row['meta']['data']['matched'] = folder.pk in matched
        rows.append(row)
    for asset in hits:
        if asset.pk in locations:
            parent = locations[asset.pk]
            rows.append(_asset_row(asset, _folder_key(parent) if parent in included else ''))
    return rows, len(matched), len(matches) > limit


def _type_ids(nodes: list[dict]) -> dict[tuple[str, str], str]:
    return {
        (node['category'], node['type']): node['id']
        for node in nodes if node['meta'].get('type') == 'type'
    }


def _type_rows(
    util: UserPermAssetUtil, options: dict[str, Any], hits: list[Asset], filtered: QuerySet[Asset] | None,
) -> tuple[list[dict], int, bool]:
    """Group each asset once under its platform type, independent of its node mounts."""
    if not util.perm_ids or (not hits and options['tree_target'] == 'asset'):
        return [], 0, False
    if filtered is None:
        nodes = util.get_type_nodes_tree_or_cached(util.user)
    else:
        totals = filtered.order_by().values_list('platform_id').annotate(total=Count('pk', distinct=True))
        nodes = util.build_type_nodes_tree(dict(totals))
    types = _type_ids(nodes)
    # Live asset grants can introduce a type not yet in the cached totals.
    if filtered is None and any((a.platform.category, a.platform.type) not in types for a in hits):
        nodes = util.get_type_nodes_tree()
        types = _type_ids(nodes)
    nodes = [node for node in nodes if node['id'] != 'ROOT']
    assets = [
        _asset_row(asset, types.get((asset.platform.category, asset.platform.type), ''))
        for asset in hits
    ]
    matches = []
    if options['tree_target'] != 'asset':
        keyword = options['tree_search'].casefold()
        # The display name includes the count. Match only the localized label.
        matches = [node['id'] for node in nodes if keyword in str(node['title']).casefold()]
    limit = options['tree_limit']
    matched = set(matches[:limit])
    parents = {row['pId'] for row in assets}
    paths = matched | parents
    parents.update(node['pId'] for node in nodes if node['id'] in paths)
    # A category hit without any matching children must still expand into its
    # permitted types. Only type nodes can fetch an asset page on expansion.
    collapsed = matched - parents
    rows = []
    for node in nodes:
        key = node['id']
        if key not in matched and key not in parents and node['pId'] not in collapsed:
            continue
        node['open'] = key in parents
        node['meta']['data']['matched'] = key in matched
        rows.append(node)
    return rows + assets, len(matched), len(matches) > limit


def search_granted_tree(
    util: UserPermAssetUtil | FavoriteAssetQuery, options: dict[str, Any], assets: QuerySet[Asset],
    eligible: QuerySet[Asset], linked: bool,
) -> dict[str, Any]:
    """Limit each target independently. Ancestors and extra mounts never consume a match slot."""
    limit = options['tree_limit']
    page: list[Asset] = []
    hints = {}
    has_more = False
    if options['tree_target'] != 'node':
        order = options['tree_order']
        if order == 'name':
            assets = assets.alias(display_name=Coalesce(NullIf(F('custom_name'), Value('')), F('name')))
            order = 'display_name'
        ids = list(assets.order_by(order, 'pk').values_list('pk', flat=True)[:limit + 1])
        has_more = len(ids) > limit
        if ids:
            by_id = Asset.objects.only(
                'id', 'name', 'address', 'org_id', 'comment', 'is_active', 'platform',
            ).prefetch_related('platform').in_bulk(ids[:limit])
            page = [by_id[pk] for pk in ids[:limit] if pk in by_id]
            hints = _apply_custom_values(util, page, options['tree_search'])
    if options['tree_target'] == 'asset' and options.get('tree_flat'):
        rows = [_asset_row(asset, '') for asset in page]
        nodes, more = 0, False
    elif isinstance(util, FavoriteAssetQuery):
        rows, nodes, more = _favorite_rows(util, options, page, eligible, linked)
    elif options['tree_view'] == 'types':
        rows, nodes, more = _type_rows(util, options, page, eligible if linked else None)
    else:
        rows, nodes, more = _authorization_rows(util, options, page, eligible if linked else None)
    more = more or has_more
    asset_ids = set()
    for row in rows:
        if row['meta']['type'] == 'asset':
            data = row['meta']['data']
            asset_ids.add(data['id'])
            if data['id'] in hints:
                data['search_match'] = hints[data['id']]
    asset_count = len(asset_ids)
    return {
        'results': rows, 'matched_count': nodes + asset_count, 'limit': limit,
        'matched_node_count': nodes, 'matched_asset_count': asset_count,
        'truncated': more, 'has_more': more,
    }
