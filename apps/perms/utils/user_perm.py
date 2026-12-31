import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from functools import cached_property
from itertools import batched
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from django.db import connections, transaction
from django.db.models import CharField, Count, Exists, F, Field, FilteredRelation, Func, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Cast
from django.db.models.lookups import In
from django.utils import timezone

from assets.const import AllTypes
from assets.models import FavoriteAsset, Asset, Node
from common.utils import lazyproperty
from common.utils.common import timeit, get_logger
from orgs.models import Organization
from orgs.utils import get_current_org, get_current_org_id, tmp_to_org, tmp_to_root_org
from perms.models import PermNode, AssetPermission
from perms.utils.permission_tree_cache import user_tree_scope
from users.models import User

__all__ = ['AssetPermissionPermAssetUtil', 'UserPermAssetUtil', 'UserPermNodeUtil', 'FavoriteAssetQuery']

logger = get_logger(__name__)
USER_PERMISSION_IDS_CACHE_TIMEOUT = 15
FAVORITE_RECONCILE_INTERVAL = 24 * 60 * 60
# A large OR of materialized-path prefixes becomes disproportionately expensive
# to plan and execute. Above this size, scan the current org's much smaller node
# key set once and keep the matching node ids.
SUBTREE_QUERY_KEY_LIMIT = 100
MAX_CACHED_PATHS = 4096
MAX_MOUNT_PROBES = 2000
# At this scale MySQL's semijoin plan for direct grants becomes sensitive
# to cardinality estimates after bulk permission changes.
MYSQL_LARGE_GRANT_THRESHOLD = 1000
MYSQL_SMALL_DIRECT_SET = 4096


def _global_scope() -> bool:
    org = get_current_org()
    return org is None or org.is_root()


def _asset_org_in(asset_id: str, org_id: str | OuterRef, pairs: QuerySet) -> In:
    """PostgreSQL must match the asset and its owner in the same grant row."""
    pair = Func(asset_id, org_id, function='ROW', output_field=Field())
    return In(pair, Subquery(pairs))


@contextmanager
def node_tree_scope(key: str | None) -> Iterator[bool]:
    """Resolve the organization from a real parent, never from a client-supplied org."""
    if not key or key in (PermNode.FAVORITE_NODE_KEY, PermNode.UNGROUPED_NODE_KEY):
        yield True
        return
    # The manager also rejects a foreign parent in an explicit org context.
    owner = Node.objects.filter(key=key).order_by().values_list('org_id', flat=True).first()
    org = Organization.get_instance(owner) if owner else None
    if not org or org.is_root() or str(org.id) != owner:
        yield False
        return
    with tmp_to_org(org):
        yield True


def _descendant_filter(keys: Iterable[str]) -> Q:
    # Paths contain only digits and colons. On MySQL, startswith emits LIKE
    # BINARY and prevents an indexed prefix scan. Other backends use LIKE.
    mysql = connections[Node.objects.db].vendor == 'mysql'
    lookup = 'key__istartswith' if mysql else 'key__startswith'
    query = Q()
    for key in keys:
        query |= Q(**{lookup: f'{key}:'})
    return query


class AssetPermissionPermAssetUtil:

    def __init__(self, perm_ids):
        # Evaluate this small set once. Reusing a lazy permission queryset in
        # every node and asset subquery otherwise repeats the user/group joins.
        self.perm_ids = set(perm_ids)

    def get_all_assets(self) -> QuerySet[Asset]:
        if self.is_current_org_root_fully_granted():
            return Asset.objects.all().order_by()
        if self.granted_root_keys:
            # In a global query, an organization root also grants its
            # unmounted assets. Other organizations still need their grants.
            return self.get_list_assets()
        node_assets = self.get_perm_nodes_assets()
        direct_assets = self.get_direct_assets()
        # 比原来的查到所有 asset id 再搜索块很多，因为当资产量大的时候，搜索会很慢
        return (node_assets | direct_assets).order_by().distinct()

    def get_perm_nodes(self) -> QuerySet[Node]:
        """ 获取所有授权节点 """
        links = AssetPermission.nodes.through.objects.filter(assetpermission_id__in=self.perm_ids)
        if _global_scope():
            # A global query must not promote a stale foreign root link to
            # a grant on the entire other organization.
            links = links.filter(assetpermission__org_id=F('node__org_id'))
        node_ids = links.values('node_id').distinct()
        # A few direct-only grants need no lookup in the node inventory.
        # Keep a subquery for large grants instead of expanding unbounded INs.
        if len(self.perm_ids) <= SUBTREE_QUERY_KEY_LIMIT:
            ids = list(node_ids.values_list('node_id', flat=True)[:SUBTREE_QUERY_KEY_LIMIT + 1])
            if len(ids) <= SUBTREE_QUERY_KEY_LIMIT:
                return Node.objects.filter(id__in=ids).only('id', 'key')
        return Node.objects.filter(id__in=node_ids).only('id', 'key')

    def get_direct_node_keys(self) -> tuple[str, ...]:
        # The root is a prefix of every other key in its organization. Resolve
        # the permission-node relation once, including for a multi-org request.
        keys = self.get_perm_nodes().order_by().values_list('key', flat=True)
        return tuple(Node.clean_children_keys(keys))

    @lazyproperty
    def direct_node_keys(self):
        return self.get_direct_node_keys()

    @lazyproperty
    def direct_node_key_set(self):
        return set(self.direct_node_keys)

    @staticmethod
    def is_key_in_subtrees(key, subtree_keys):
        current = key
        while current:
            if current in subtree_keys:
                return True
            current = current.rpartition(':')[0]
        return False

    def is_current_org_root_fully_granted(self):
        org = get_current_org()
        if not org or org.is_root():
            return False
        return any(':' not in key for key in self.direct_node_keys)

    @cached_property
    def granted_root_keys(self) -> tuple[str, ...]:
        return tuple(key for key in self.direct_node_keys if key.isdigit()) if self.perm_ids else ()

    def _matching_node_ids(self, keys: Iterable[str]) -> list[UUID]:
        anchors = set(keys)
        nodes = Node.objects.order_by().values_list('id', 'key')
        # Large pages of siblings still belong to a single branch.
        parent = next(iter(anchors), '').rpartition(':')[0]
        if parent and all(key.startswith(parent + ':') for key in anchors):
            nodes = nodes.filter(_descendant_filter([parent]))
        return [
            node_id for node_id, key in nodes.iterator(chunk_size=10000)
            if self.is_key_in_subtrees(key, anchors)
        ]

    def get_descendant_nodes(self, keys: Iterable[str] | None = None) -> QuerySet[Node]:
        keys = Node.clean_children_keys(self.direct_node_keys if keys is None else keys)
        if len(keys) > SUBTREE_QUERY_KEY_LIMIT:
            return Node.objects.filter(id__in=self._matching_node_ids(keys)).order_by()

        if not keys:
            return Node.objects.none()
        return Node.objects.filter(Q(key__in=keys) | _descendant_filter(keys)).order_by()

    @timeit
    def get_perm_nodes_assets(self) -> QuerySet[Asset]:
        """ 获取所有授权节点下的资产 """
        node_ids = self.get_descendant_nodes().values('id')
        mounts = Q(nodes__id__in=node_ids)
        if _global_scope():
            mounts &= Q(nodes__org_id=F('org_id'))
        return Asset.objects.filter(mounts).order_by()

    @lazyproperty
    def direct_asset_ids(self):
        return self.direct_asset_grants.distinct()

    @cached_property
    def direct_asset_grants(self) -> QuerySet:
        # IN/EXISTS already have set semantics. An explicit DISTINCT inside
        # the subquery can force a roll-up over every grant for a single leaf.
        links = AssetPermission.assets.through.objects.filter(assetpermission_id__in=self.perm_ids)
        if _global_scope():
            links = links.filter(assetpermission__org_id=F('asset__org_id'))
        return links.values('asset_id')

    @timeit
    def get_direct_assets(self):
        """ 获取直接授权的资产 """
        return Asset.objects.filter(id__in=self.direct_asset_ids).order_by()

    def get_direct_assets_count(self) -> int:
        """Use the same asset scope as the ungrouped list."""
        if _global_scope():
            return self.direct_asset_ids.count()
        return self.get_direct_assets().count()

    @property
    def large_mysql_grant_set(self) -> bool:
        return len(self.perm_ids) >= MYSQL_LARGE_GRANT_THRESHOLD and connections[Asset.objects.db].vendor == 'mysql'

    def limited_direct_asset_ids(self, limit: int) -> set[str] | None:
        """Return the complete set if it fits, never a truncated grant set."""
        asset_id = Cast('asset_id', CharField(max_length=36))
        ids = self.direct_asset_ids.values_list(asset_id, flat=True)[:limit + 1]
        selected = set(ids.iterator(chunk_size=5000))
        return selected if len(selected) <= limit else None

    @staticmethod
    def asset_mounts() -> QuerySet:
        """Keep the same organization boundary for global pages and tree totals."""
        links = Asset.nodes.through.objects.order_by()
        if _global_scope():
            return links.filter(node__org_id=F('asset__org_id'))
        # Node IDs are already scoped, but the through model has no organization manager.
        return links.filter(asset__org_id=get_current_org_id())

    def get_list_assets(self, *, for_page: bool = False) -> QuerySet[Asset]:
        """Return each permitted asset once without joining wide inventory rows."""
        # Node keys are cached separately and can outlive the last permission.
        if not self.perm_ids:
            return Asset.objects.none()

        assets = Asset.objects.order_by()
        if self.is_current_org_root_fully_granted():
            return assets

        if not self.direct_node_keys:
            return assets.filter(pk__in=self.direct_asset_grants)

        keys = self.direct_node_keys
        full_orgs = Q()
        if self.granted_root_keys and (org := get_current_org()) and org.is_root():
            # All list projections, favorites and metrics must include unmounted
            # assets only for organizations with an explicit root grant.
            org_ids = Node.objects.filter(key__in=self.granted_root_keys).order_by().values('org_id')
            full_orgs = Q(org_id__in=org_ids)
            # The organization filter already covers all mounts under a
            # granted root. Only partial grants need to walk node memberships.
            keys = tuple(key for key in keys if not key.isdigit())
        if len(keys) > SUBTREE_QUERY_KEY_LIMIT:
            node_ids = self._matching_node_ids(keys)
        else:
            node_ids = list(self.get_descendant_nodes(keys).values_list('pk', flat=True))
        memberships = Asset.nodes.through.objects.filter(node_id__in=node_ids)
        direct = AssetPermission.assets.through.objects.filter(assetpermission_id__in=self.perm_ids)
        if for_page and connections[assets.db].vendor == 'postgresql':
            # Pagination needs the exact size of the whole result. Let PostgreSQL
            # join two narrow streams of IDs once, without probing every asset.
            if not _global_scope():
                permitted = memberships.values('asset_id').union(direct.values('asset_id'))
                return assets.filter(pk__in=permitted)
            # Compare the grant owner to the outer asset, without joining
            # the entire inventory again for each source of permissions.
            pairs = memberships.values('asset_id', 'node__org_id').union(
                direct.values('asset_id', 'assetpermission__org_id')
            )
            if full_orgs:
                pairs = pairs.union(assets.filter(full_orgs).values('pk', 'org_id'))
            return assets.filter(_asset_org_in('pk', 'org_id', pairs))
        # Correlate both routes to the outer asset to avoid a full membership
        # scan per favorite when hash memory is exhausted.
        if _global_scope():
            memberships = memberships.filter(node__org_id=OuterRef('org_id'))
            direct = direct.filter(assetpermission__org_id=OuterRef('org_id'))
        return assets.filter(
            full_orgs | Exists(memberships.filter(asset_id=OuterRef('pk'))) |
            Exists(direct.filter(asset_id=OuterRef('pk')))
        )


class UserPermAssetUtil(AssetPermissionPermAssetUtil):

    def __init__(
        self, user: User, perm_ids: Iterable[str | UUID] | None = None, *,
        use_cache: bool = False, fresh_grants: bool = False,
    ) -> None:
        self.user = user
        # Only node and count views opt in. Asset queries and jobs use live grants.
        self.use_cache = use_cache and perm_ids is None
        self.fresh_grants = fresh_grants
        self.cache_until = timezone.now() + timedelta(seconds=USER_PERMISSION_IDS_CACHE_TIMEOUT)
        if perm_ids is None:
            reuse = self.use_cache and not fresh_grants
            perm_ids = self.get_permission_ids() if reuse else self._current_permission_ids
        else:
            perm_ids = tuple(perm_ids)
            self._current_permission_ids = tuple(str(pk) for pk in perm_ids)
        super().__init__(perm_ids)

    @cached_property
    def cache_scope(self) -> str:
        org_id = str(get_current_org_id() or Organization.ROOT_ID)
        return user_tree_scope(str(self.user.id), org_id)

    def cache_tree_data(self, entries: Mapping[str, object]) -> None:
        """Publish only committed display data, with the original snapshot deadline."""
        if not self.use_cache or not entries:
            return

        def publish() -> None:
            timeout = int((self.cache_until - timezone.now()).total_seconds())
            if timeout > 0:
                cache.set_many(dict(entries), timeout=timeout)

        transaction.on_commit(publish, robust=True)

    def get_permission_ids(self) -> tuple[str, ...]:
        cache_key = f'{self.cache_scope}:permissions'
        snapshot = cache.get(cache_key)
        if snapshot is not None and snapshot[0] > timezone.now():
            self.cache_until, perm_ids = snapshot
            return perm_ids
        perm_ids = self._current_permission_ids
        self.cache_tree_data({cache_key: (self.cache_until, perm_ids)})
        return perm_ids

    @cached_property
    def _current_permission_ids(self) -> tuple[str, ...]:
        orgs = self.user.orgs
        org = get_current_org()
        if org and not org.is_root():
            orgs = orgs.filter(pk=org.id)
        joined_org_ids = tuple(str(pk) for pk in orgs.values_list('id', flat=True))
        if not joined_org_ids:
            return ()

        group_ids = self.user.groups.through.objects.filter(user_id=self.user.id).values('usergroup_id')
        now = timezone.now()
        # Include imminent starts in this same indexed lookup. A scheduled
        # transition has no write signal, so don't cache across that boundary.
        permissions = AssetPermission.objects.filter(
            org_id__in=joined_org_ids, is_active=True, date_expired__gt=now,
            date_start__lt=self.cache_until if self.use_cache else now,
        ).order_by().values_list(Cast('id', CharField(max_length=36)), 'date_start', 'date_expired')
        # Start each path at its indexed user/group binding. UNION deduplicates
        # overlapping assignments without sending the IDs back as a large IN.
        direct = permissions.filter(users=self.user)
        grouped = permissions.filter(user_groups__in=group_ids)
        ids = []
        for pk, start, end in direct.union(grouped):
            if start >= now or end <= self.cache_until:
                self.use_cache = False
            if start < now:
                ids.append(pk)
        return tuple(ids)

    def get_direct_node_keys(self) -> tuple[str, ...]:
        if not self.use_cache or self.fresh_grants:
            return super().get_direct_node_keys()
        # Intermediate paths may outlive an evicted permission key. Never
        # carry them forward into the next snapshot's counts or visible edges.
        cache_key = f'{self.cache_scope}:node-grants:{self.cache_until.isoformat()}'
        keys = cache.get(cache_key)
        if keys is None:
            keys = super().get_direct_node_keys()
            self.cache_tree_data({cache_key: keys})
        return keys

    def get_ungroup_assets(self):
        return self.get_direct_assets()

    @cached_property
    def favorite_candidates(self) -> QuerySet[Asset]:
        # Favorites outlive grants. Reuse a live permission snapshot within this
        # request, never the shared permission-ID or ancestor-key caches.
        grants = AssetPermissionPermAssetUtil(self._current_permission_ids)
        return grants.get_list_assets().filter(is_active=True)

    @timeit
    def get_favorite_assets(self) -> QuerySet[Asset]:
        favorites = FavoriteAsset.saved_for(self.user).order_by().values('asset_id')
        return self.favorite_candidates.filter(pk__in=favorites)

    def get_type_nodes_tree(self, *, use_cache: bool = False) -> list[dict]:
        # Only cache platform totals. Labels and platform classifications are
        # resolved live, independently of the language of the previous request.
        key = None
        if use_cache and self.use_cache:
            key = f'perms:type-nodes-tree:{self.user.id}:{get_current_org_id()}:{self.cache_scope}'
        counts = cache.get(key) if key else None
        if counts is None:
            counts = dict(self.get_list_assets().values_list('platform_id').annotate(total=Count('pk')))
            if key:
                self.cache_tree_data({key: counts})
        return self.build_type_nodes_tree(counts)

    @staticmethod
    def build_type_nodes_tree(counts: Mapping[int, int]) -> list[dict]:
        node_all = AllTypes.get_tree_nodes(counts, get_root=True)
        pattern = re.compile(r'\(0\)?')
        nodes = []
        for node in node_all:
            meta = node.get('meta', {})
            if pattern.search(node['name']) or meta.get('type') == 'platform':
                continue
            _type = meta.get('_type')
            if _type:
                node['type'] = _type
                node['category'] = meta.get('category')
            meta.setdefault('data', {})
            node['meta'] = meta
            nodes.append(node)
        return nodes

    @classmethod
    def get_type_nodes_tree_or_cached(cls, user: User) -> list[dict]:
        return cls(user, use_cache=True).get_type_nodes_tree(use_cache=True)

    @classmethod
    def refresh_type_nodes_tree_cache(cls, user_ids=None, org_id=None):
        if user_ids is None:
            user_ids = []

        if org_id is None:
            org_id = get_current_org_id()

        logger.debug("Refresh type nodes tree cache")
        for user_id in user_ids:
            key = f'perms:type-nodes-tree:{user_id}:{org_id}*'
            cache.delete_pattern(key)

    @classmethod
    def reconcile_favorites(cls, user: User, *, force: bool = False) -> dict[str, int] | None:
        """Check the owner's favorites across organizations, once per day or on demand."""
        key = f'perms:favorites:last-reconciled:{user.pk}'

        def recent() -> bool:
            last = cache.get(key)
            if not isinstance(last, (int, float)):
                return False
            return 0 <= timezone.now().timestamp() - last < FAVORITE_RECONCILE_INTERVAL

        def remember() -> None:
            cache.set(key, timezone.now().timestamp(), timeout=FAVORITE_RECONCILE_INTERVAL)

        # Check before constructing the permission utility. Even its constructor
        # loads grants, which a warm tree request should not need.
        if not force and recent():
            return None

        with tmp_to_root_org(), transaction.atomic():
            # The tree, list and counters can open together. Wait for a slow
            # reconciliation in the same row order as refresh_favorite_assets.
            favorites = FavoriteAsset.objects.filter(user=user).select_for_update().order_by('pk')
            if favorites.values_list('pk', flat=True).first() is None:
                transaction.on_commit(remember, robust=True)
                return {'removed': 0, 'restored': 0, 'deleted': 0}

            # The row lock is released just before on_commit publishes the
            # timestamp. Bridge that gap without blocking on a rolled-back request.
            make_lock = getattr(cache, 'lock', None)
            lock = make_lock(cache.make_key(key), expire=10) if make_lock else None
            if lock and not lock.acquire(timeout=1):
                lock = None
            try:
                if not force and recent():
                    return None
                result = cls(user).refresh_favorite_assets()
                transaction.on_commit(remember, robust=True)
                if lock:
                    transaction.on_commit(lock.release, robust=True)
                    lock = None
                return result
            finally:
                if lock:
                    lock.release()

    @transaction.atomic
    def refresh_favorite_assets(self) -> dict[str, int]:
        """Reconcile this user's saved rows against current grants in the active scope."""
        favorites = FavoriteAsset.objects.filter(user=self.user)
        if not _global_scope():
            favorites = favorites.filter(asset__org_id=get_current_org_id())
        allowed = self.favorite_candidates.filter(pk=OuterRef('asset_id'))
        rows = favorites.select_for_update().order_by('pk').annotate(
            authorized=Exists(allowed),
        ).values_list('pk', 'removed_at', 'authorized')
        now = int(timezone.now().timestamp())
        cutoff = now - 30 * 86400
        remove, restore, delete = [], [], []
        for pk, removed_at, authorized in rows.iterator(chunk_size=1000):
            if authorized:
                if removed_at is not None:
                    restore.append(pk)
            elif removed_at is None:
                remove.append(pk)
            elif removed_at < cutoff:
                delete.append(pk)

        for batch in batched(restore, 1000):
            favorites.filter(pk__in=batch).update(removed_at=None)
        for batch in batched(remove, 1000):
            favorites.filter(pk__in=batch).update(removed_at=now)
        for batch in batched(delete, 1000):
            favorites.filter(pk__in=batch).delete()
        return {'removed': len(remove), 'restored': len(restore), 'deleted': len(delete)}

    def all_branches_have_direct_mounts(self, keys: set[str]) -> bool:
        """Prove visibility with one authorized mount per branch, or let the caller check all paths."""
        if len(keys) > SUBTREE_QUERY_KEY_LIMIT:
            return False
        mount = Asset.nodes.through.objects.filter(node_id=OuterRef('pk')).order_by().values('asset_id')[:1]
        nodes = self.get_descendant_nodes(keys).annotate(mount=Subquery(mount))
        samples = list(nodes.values_list('pk', 'mount')[:MAX_MOUNT_PROBES + 1])
        if len(samples) > MAX_MOUNT_PROBES:
            return False
        # Samples are only candidates. Check the current mount and its
        # grant together in case an asset moved between the two queries.
        direct = AssetPermission.assets.through.objects.filter(
            assetpermission_id__in=self.perm_ids, assetpermission__org_id=F('asset__org_id'),
            asset_id__in={pk for _, pk in samples if pk},
            asset__nodes__in=[node for node, _ in samples], asset__nodes__org_id=F('asset__org_id'),
        )
        pending = keys.copy()
        for key in direct.order_by().values_list('asset__nodes__key', flat=True).distinct():
            pending.difference_update(Node.get_node_ancestor_keys(key, with_self=True))
        # A missing or ungranted sample proves nothing about the other mounts.
        return not pending

    def get_asset_node_paths(self, asset_ids: set[str]) -> dict[str, list[list[dict[str, str]]]]:
        """Return only the authorized mounts of this page, including their visible ancestors."""
        if not asset_ids or not self.perm_ids:
            return {}
        direct = set()
        if not settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE and not self.is_current_org_root_fully_granted():
            direct = set(self.direct_asset_grants.filter(asset_id__in=asset_ids).values_list('asset_id', flat=True))

        links = Asset.nodes.through.objects.filter(asset_id__in=asset_ids, node__org_id=F('asset__org_id'))
        mounts: dict[str, list[str]] = defaultdict(list)
        for pk, key in links.order_by('node__key').values_list('asset_id', 'node__key'):
            if pk in direct or self.is_node_fully_granted(key):
                mounts[str(pk)].append(key)

        # A grant on an organization root also covers assets with no node link.
        missing = asset_ids - mounts.keys()
        if missing and self.granted_root_keys:
            roots = dict(Node.objects.filter(key__in=self.granted_root_keys).values_list('org_id', 'key'))
            assets = Asset.objects.filter(pk__in=missing, org_id__in=roots.keys())
            for pk, owner in assets.values_list('pk', 'org_id'):
                mounts[str(pk)].append(roots[owner])

        keys = {key for values in mounts.values() for key in values}
        branches = {key: Node.get_node_ancestor_keys(key, with_self=True)[::-1] for key in keys}
        ancestors = {key for branch in branches.values() for key in branch}
        names = dict(Node.objects.filter(key__in=ancestors).values_list('key', 'value'))
        paths = {
            key: [{'key': k, 'name': names[k]} for k in branch if k in names]
            for key, branch in branches.items() if key in names
        }
        return {pk: [paths[key] for key in keys if key in paths] for pk, keys in mounts.items()}

    def get_node_assets(self, key: str) -> QuerySet[Asset]:
        if not self.perm_ids:
            return Asset.objects.none()
        # Only this node and its exact ancestors can grant every direct mount.
        # Avoid loading the user's other granted paths for a single expansion.
        mounts = Q(nodes__key=key)
        grants = Q(granted_by_permissions__in=self.perm_ids)
        if _global_scope():
            mounts &= Q(nodes__org_id=F('org_id'))
            grants &= Q(granted_by_permissions__org_id=F('org_id'))
        members = Asset.objects.filter(mounts).order_by()
        ancestors = Node.get_node_ancestor_keys(key, with_self=True)
        if Node.objects.filter(grants, key__in=ancestors).exists():
            return members
        if settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE:
            return Asset.objects.none()
        # A mount is unique per node, and IN ignores overlapping direct grants.
        return members.filter(pk__in=self.direct_asset_grants)

    @classmethod
    def get_node_list_assets(cls, user: User, node_id: str | UUID) -> tuple[PermNode, QuerySet[Asset]]:
        """Resolve the branch owner before loading live user and group grants."""
        node = PermNode.objects.get(pk=node_id)
        org = Organization.get_instance(node.org_id)
        if not org or org.is_root() or str(org.id) != node.org_id:
            return node, Asset.objects.none()
        with tmp_to_org(org):
            return node, cls(user)._node_assets_in_subtree(node, include_unmounted=True)

    def get_node_all_assets(
        self, node_id: str | UUID, *, include_unmounted: bool = False,
    ) -> tuple[PermNode, QuerySet[Asset]]:
        node = PermNode.objects.get(id=node_id)
        return node, self._node_assets_in_subtree(node, include_unmounted=include_unmounted)

    def _node_assets_in_subtree(self, node: PermNode, *, include_unmounted: bool) -> QuerySet[Asset]:
        """Match grants to paths within this branch, returning each asset once."""
        if not self.perm_ids:
            return Asset.objects.none()
        if include_unmounted and node.key.isdigit() and self.is_node_fully_granted(node.key):
            # Match the full organization count, even in a global workbench.
            return Asset.objects.filter(org_id=node.org_id).order_by()

        # A grant on another mount of the same asset must not expose this
        # branch. Only a direct grant can make a remaining mount visible.
        granted, remaining = [], []
        nodes = self.get_descendant_nodes([node.key]).values_list('pk', 'key')
        for pk, key in nodes:
            if self.is_node_fully_granted(key):
                granted.append(pk)
            elif not settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE:
                remaining.append(pk)

        # In the all-organizations view a branch still has a single owner.
        # Scope the outer rows and both grant paths to that owner.
        assets = Asset.objects.filter(org_id=node.org_id).order_by()
        links = Asset.nodes.through.objects.order_by()
        members = links.filter(node_id__in=granted)
        if remaining:
            grants = AssetPermission.assets.through.objects.filter(
                assetpermission_id__in=self.perm_ids, assetpermission__org_id=node.org_id,
            )
            direct = links.filter(node_id__in=remaining, asset_id__in=grants.values('asset_id'))
            if not granted:
                members = direct
            elif connections[links.db].vendor == 'postgresql':
                # The two paths overlap. Deduplicate IDs before joining assets
                # to avoid a wide DISTINCT and a repeated direct-grant lookup.
                ids = members.values('asset_id').union(direct.values('asset_id'))
                return assets.filter(pk__in=ids)
            else:
                members = members | direct
        return assets.filter(pk__in=members.values('asset_id'))

    def is_node_fully_granted(self, key):
        return self.is_key_in_subtrees(
            key, self.direct_node_key_set
        )


class UserPermNodeUtil:

    node_only_fields = (
        'id', 'key', 'parent_key', 'org_id', 'value',
        'full_value', 'assets_amount',
    )

    def __init__(self, user: User, asset_util: UserPermAssetUtil | None = None) -> None:
        self.user = user
        self._asset_util = asset_util

    @property
    def asset_util(self) -> UserPermAssetUtil:
        if self._asset_util is None:
            self._asset_util = UserPermAssetUtil(self.user, use_cache=True)
        return self._asset_util

    def get_favorite_node(self, with_asset_count: bool = True) -> PermNode:
        amount = self.asset_util.get_favorite_assets().count() if with_asset_count else 0
        return PermNode.get_favorite_node(amount)

    def get_ungrouped_node(self, with_asset_count=True):
        assets_amount = (
            self.asset_util.get_direct_assets_count()
            if with_asset_count else 0
        )
        return PermNode.get_ungrouped_node(assets_amount)

    def get_top_level_nodes(self, with_unfolded_node=False):
        # 是否有节点展开, 展开的节点
        unfolded_node = None
        nodes = self.get_special_nodes()
        real_nodes = list(self._get_visible_node_children(key=''))
        nodes.extend(real_nodes)
        if len(real_nodes) == 1:
            unfolded_node = real_nodes[0]
            children = self.get_node_children(unfolded_node.key)
            nodes.extend(children)
        if with_unfolded_node:
            return nodes, unfolded_node
        else:
            return nodes

    def get_special_nodes(
            self, with_asset_count=True, include_favorites=True
    ):
        nodes = []
        if settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE:
            ung_node = self.get_ungrouped_node(with_asset_count)
            nodes.append(ung_node)
        if include_favorites:
            nodes.append(self.get_favorite_node(with_asset_count))
        return nodes

    def get_root_nodes(
            self, with_asset_count=True, include_favorites=True
    ):
        nodes = self.get_special_nodes(
            with_asset_count=with_asset_count,
            include_favorites=include_favorites,
        )
        nodes.extend(self._get_visible_node_children(''))
        return nodes

    def get_node_children(self, key: str | None) -> list[PermNode] | QuerySet[PermNode]:
        if not key:
            return self.get_root_nodes()

        if key in [PermNode.FAVORITE_NODE_KEY, PermNode.UNGROUPED_NODE_KEY]:
            return PermNode.objects.none()
        return self._get_visible_node_children(key)

    @lazyproperty
    def direct_asset_node_keys(self) -> tuple[str, ...]:
        if settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE or not self.asset_util.perm_ids:
            return ()
        if self.asset_util.is_current_org_root_fully_granted():
            return ()
        if not self.asset_util.use_cache:
            return self._direct_asset_paths('')
        cache_key = f'{self.asset_util.cache_scope}:direct-paths:{self.asset_util.cache_until.isoformat()}'
        keys = cache.get(cache_key)
        if keys is None:
            keys = self._direct_asset_paths('')
            self.asset_util.cache_tree_data({cache_key: keys})
        return keys

    def _direct_asset_paths(self, parent: str) -> tuple[str, ...]:
        nodes = Node.objects.order_by()
        if parent:
            nodes = nodes.filter(_descendant_filter([parent]))
        direct = self.asset_util.direct_asset_grants
        probe_by_node = self.asset_util.large_mysql_grant_set
        if probe_by_node:
            # Thousands of node grants may contain few or no direct assets.
            # In that case start with those IDs instead of probing every node.
            sparse = self.asset_util.limited_direct_asset_ids(MYSQL_SMALL_DIRECT_SET)
            if sparse is not None:
                direct = sparse
                probe_by_node = False
        related = Asset.nodes.through.objects.filter(node_id=OuterRef('pk'))
        if _global_scope() and connections[nodes.db].vendor == 'postgresql':
            # The direct grant query already checks the asset's owner.
            # Compare it to the outer node without a second asset join.
            pairs = self.asset_util.direct_asset_grants.values('asset_id', 'asset__org_id')
            related = related.filter(_asset_org_in('asset_id', OuterRef('org_id'), pairs))
        else:
            owner = OuterRef('org_id') if _global_scope() else get_current_org_id()
            related = related.filter(asset_id__in=direct, asset__org_id=owner)
        if probe_by_node:
            # Stop at the first authorized mount per node. An EXISTS semijoin
            # may instead visit every mount in every organization.
            hit = Subquery(related.values('asset_id')[:1])
            nodes = nodes.alias(direct_hit=hit).filter(direct_hit__isnull=False)
        else:
            nodes = nodes.filter(Exists(related))
        return tuple(
            key for key in nodes.values_list('key', flat=True)
            if not self.asset_util.is_node_fully_granted(key)
        )

    @lazyproperty
    def visible_ancestor_keys(self):
        keys = set()
        anchors = (*self.asset_util.direct_node_keys, *self.direct_asset_node_keys)
        for key in anchors:
            keys.update(Node.get_node_ancestor_keys(key, with_self=True))
        return keys

    def _cached_children(self, parent: str, mode: int) -> set[str] | None:
        # Read the visible edges before loading thousands of permission IDs.
        # Only an exact parent entry in a completed branch can answer a hit.
        if self._asset_util is None:
            org_id = str(get_current_org_id() or Organization.ROOT_ID)
            scope = user_tree_scope(str(self.user.id), org_id)
        elif self._asset_util.use_cache:
            scope = self._asset_util.cache_scope
        else:
            return None
        ancestors = Node.get_node_ancestor_keys(parent, with_self=True)
        cached = cache.get_many([f'{scope}:children:{mode}:{key}' for key in ancestors])
        return next((paths[parent] for paths in cached.values() if parent in paths), None)

    def _visible_roots(self) -> set[str]:
        """A node grant proves root visibility, even for an empty branch."""
        util = self.asset_util
        roots = {key.partition(':')[0] for key in util.direct_node_keys}
        if not roots:
            return {key.partition(':')[0] for key in self.direct_asset_node_keys}
        owners = Node.objects.filter(key__in=roots).order_by().values('org_id')
        # Resolve the remaining rules first. Joining all direct grants to
        # mounts before excluding known roots defeats this shortcut.
        remaining = AssetPermission.objects.filter(pk__in=util.perm_ids).exclude(org_id__in=owners)
        ids = list(remaining.order_by().values_list('pk', flat=True))
        if ids:
            links = AssetPermission.assets.through.objects.filter(
                assetpermission_id__in=ids, assetpermission__org_id=F('asset__org_id'),
                asset__nodes__org_id=F('asset__org_id'),
            )
            keys = links.order_by().values_list('asset__nodes__key', flat=True).distinct()
            roots.update(key.partition(':')[0] for key in keys)
        return roots

    def _known_children(self, parent: str, anchors: list[str]) -> set[str] | None:
        """Return this level only if all siblings can be proven visible."""
        if not anchors:
            return None
        children = {parent + ':' + key[len(parent) + 1:].partition(':')[0] for key in anchors}
        others = Node.objects.filter(parent_key=parent).exclude(key__in=children).order_by()
        if not parent.isdigit():
            return None if others.exists() else children
        pending = set(others.values_list('key', flat=True)[:SUBTREE_QUERY_KEY_LIMIT + 1])
        if pending and not self.asset_util.all_branches_have_direct_mounts(pending):
            return None
        return children | pending

    def _visible_children(self, parent: str, mode: int) -> set[str]:
        """Cache complete partial-grant paths only below the requested parent."""
        util = self.asset_util
        paths: dict[str, set[str]] = defaultdict(set)
        paths[parent] = set()
        if parent:
            anchors = [key for key in util.direct_node_keys if key.startswith(parent + ':')]
            direct = ()
            if not mode:
                known = self._known_children(parent, anchors)
                if known is not None:
                    paths[parent] = known
                    anchors = []
                else:
                    direct = self._direct_asset_paths(parent)
        elif not mode and _global_scope():
            # Only the root level is complete. Children are resolved in
            # their own organization when expanded.
            children = self._visible_roots()
            if util.use_cache:
                util.cache_tree_data({f'{util.cache_scope}:children:{mode}:': {'': children}})
            return children
        else:
            direct = self.direct_asset_node_keys
            anchors = list(util.direct_node_keys)
        for key in (*anchors, *direct):
            while key and key != parent:
                ancestor = key.rpartition(':')[0]
                if key in paths[ancestor]:
                    break
                paths[ancestor].add(key)
                key = ancestor
        children = paths[parent]
        if util.use_cache:
            prefix = f'{util.cache_scope}:children:{mode}:'
            if parent:
                if sum(map(len, paths.values())) <= MAX_CACHED_PATHS:
                    util.cache_tree_data({prefix + parent: dict(paths)})
            else:
                util.cache_tree_data({prefix: {'': children}})
                self._cache_org_paths(paths, mode)
        return children

    def _cache_org_paths(self, paths: dict[str, set[str]], mode: int) -> None:
        """Reuse the global root scan when KoKo next expands an organization."""
        roots = paths.get('', set()) - self.asset_util.direct_node_key_set
        if not roots:
            return
        owners = dict(Node.objects.filter(key__in=roots).order_by().values_list('key', 'org_id'))
        grouped: dict[str, dict[str, set[str]]] = defaultdict(dict)
        for parent, children in paths.items():
            root = parent.partition(':')[0]
            if root in owners:
                grouped[root][parent] = children
        writes = {
            f'{user_tree_scope(str(self.user.id), owners[root])}:children:{mode}:{root}': branch
            for root, branch in grouped.items() if sum(map(len, branch.values())) <= MAX_CACHED_PATHS
        }
        self.asset_util.cache_tree_data(writes)

    def _get_visible_node_children(self, key: str) -> QuerySet[PermNode]:
        nodes = PermNode.objects.filter(parent_key=key).only(*self.node_only_fields).order_by('value', 'id')
        mode = int(settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE)
        children = self._cached_children(key, mode)
        if children is None:
            if not self.asset_util.perm_ids:
                return nodes.none()
            if key and self.asset_util.is_node_fully_granted(key):
                return nodes
            children = self._visible_children(key, mode)
        return nodes.filter(key__in=children)

    def visible_nodes(self) -> QuerySet[PermNode]:
        """Real nodes visible in this user's tree, before display or search limits."""
        if not self.asset_util.perm_ids:
            return PermNode.objects.none()
        if self.asset_util.is_current_org_root_fully_granted():
            return PermNode.objects.all()
        query = Q(key__in=self.visible_ancestor_keys)
        if len(self.asset_util.direct_node_keys) > SUBTREE_QUERY_KEY_LIMIT:
            query |= Q(pk__in=self.asset_util.get_descendant_nodes().values('pk'))
        else:
            query |= _descendant_filter(self.asset_util.direct_node_keys)
        return PermNode.objects.filter(query) if query else PermNode.objects.none()

    @timeit
    def get_whole_tree_nodes(
        self, with_special: bool = True, *, include_favorites: bool = True,
    ) -> list[PermNode]:
        real_nodes = list(self.visible_nodes().only(*self.node_only_fields))
        nodes = []
        if with_special:
            nodes.extend(self.get_special_nodes(include_favorites=include_favorites))
        # Batch consumers ask for counts in response order. Visit org roots
        # first so later batches can reuse their descendants' counts.
        nodes.extend(sorted(real_nodes, key=lambda node: bool(node.parent_key)))
        return nodes


class FavoriteAssetQuery:
    """Read a user's saved tree without treating a favorite as a live grant."""

    def __init__(self, user: User, *, authorized_only: bool = False) -> None:
        self.user = user
        self.authorized_only = authorized_only

    @classmethod
    def for_tree(cls, user: User, *, authorized_only: bool = False) -> 'FavoriteAssetQuery':
        UserPermAssetUtil.reconcile_favorites(user)
        return cls(user, authorized_only=authorized_only)

    @cached_property
    def candidates(self) -> QuerySet[Asset]:
        if self.authorized_only:
            return UserPermAssetUtil(self.user).favorite_candidates
        # Keep the request's organization scope and exclude organizations the
        # owner has left, even when the sidebar reads all organizations.
        org_ids = [str(pk) for pk in self.user.orgs.values_list('pk', flat=True)]
        return Asset.objects.filter(org_id__in=org_ids).order_by()

    def get_favorites(self, candidates: QuerySet[Asset] | None = None) -> QuerySet[FavoriteAsset]:
        assets = self.candidates if candidates is None else candidates
        return FavoriteAsset.saved_for(self.user).filter(Exists(assets.filter(pk=OuterRef('asset_id'))))

    def get_assets(self, folders: set[UUID] | None = None) -> QuerySet[Asset]:
        saved = FavoriteAsset.saved_for(self.user)
        if folders is not None:
            saved = saved.filter(folder_id__in=folders)
        return self.candidates.filter(pk__in=saved.order_by().values('asset_id'))

    def get_favorites_for_display(self) -> QuerySet[FavoriteAsset]:
        # Many favorites share the same platform. Load it once per platform,
        # and skip the wide inventory fields on each asset.
        return self.get_favorites().alias(
            custom=FilteredRelation('asset__my_assets', condition=Q(asset__my_assets__user=self.user)),
        ).annotate(custom_name=F('custom__name')).select_related('asset').only(
            'id', 'asset', 'user', 'folder', 'asset__org_id', 'asset__name',
            'asset__address', 'asset__is_active', 'asset__platform',
        ).prefetch_related('asset__platform')
