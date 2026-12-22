"""Rule sources for the organization, user group and user rows of the permission tree."""
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from itertools import groupby
from operator import itemgetter
from uuid import UUID

from django.db import connections
from django.db.models import CharField, Exists, OuterRef, Q, QuerySet
from django.db.models.functions import Cast

from orgs.utils import current_org
from perms.models import AssetPermission
from users.models import User, UserGroup
from users.tree import get_ungrouped_users
from .permission_tree_cache import PermissionMetricResult
from .tree_metrics import EFFECTIVE, TOTAL, PermissionMetricItem, count_destinations, metric_bits, projected_pairs


def _in_org(permissions: QuerySet[AssetPermission]) -> QuerySet[AssetPermission]:
    if current_org.is_root():
        return permissions
    return permissions.filter(org_id=current_org.id)


def _members(group_ids: Collection[UUID | str], user_ids: Collection[UUID | str]) -> QuerySet[User]:
    """Only users visible in UserGroupTree, including the global view."""
    selected = Q(pk__in=user_ids)
    if group_ids:
        links = User.groups.through.objects.filter(usergroup_id__in=group_ids)
        selected |= Q(pk__in=links.values('user_id'))
    return User.get_org_users(current_org).order_by().filter(selected)


def _memberships(users: QuerySet[User]) -> QuerySet:
    return User.groups.through.objects.filter(
        user_id__in=users.values('pk'),
        usergroup_id__in=UserGroup.objects.order_by().values('pk'),
    )


def _filter_members(
    permissions: QuerySet[AssetPermission], members: QuerySet[User], inherit: bool,
    group_id: UUID | None = None,
) -> QuerySet[AssetPermission]:
    direct = AssetPermission.users.through.objects.filter(
        user_id__in=members.values('pk'),
    ).values('assetpermission_id')
    if not inherit:
        return permissions.filter(pk__in=direct)
    sources = Q(usergroup_id__in=_memberships(members).values('usergroup_id'))
    if group_id is not None:
        # A group can have grants even when no member is visible.
        sources |= Q(usergroup_id=group_id)
    inherited = AssetPermission.user_groups.through.objects.filter(sources).values('assetpermission_id')
    return permissions.filter(pk__in=direct.union(inherited, all=True))


def filter_user_permissions(
    permissions: QuerySet[AssetPermission], user: User, scope: str,
) -> QuerySet[AssetPermission]:
    return _filter_members(_in_org(permissions), _members((), [user.pk]), scope != 'direct')


def filter_group_permissions(
    permissions: QuerySet[AssetPermission], group: UserGroup, scope: str,
) -> QuerySet[AssetPermission]:
    if not current_org.is_root() and str(group.org_id) != str(current_org.id):
        return permissions.none()
    permissions = _in_org(permissions)
    if scope != 'total':
        return permissions.filter(user_groups=group)
    return _filter_members(permissions, _members([group.pk], ()), True, group.pk)


def _counts(
    permissions: QuerySet[AssetPermission],
    users: dict[str, int], groups: dict[str, int],
    inherited: dict[str, int], totals: dict[str, int],
) -> Counter[int]:
    # Each bit selects a requested (row, metric). Resolve all the destinations
    # of a group before reading grants, avoiding a members x group rules join.
    text = CharField(max_length=36)
    if inherited or totals:
        links = _memberships(_members(totals.keys(), inherited.keys()))
        pairs = links.order_by('user_id').values_list(Cast('user_id', text), Cast('usergroup_id', text))
        for uid, rows in groupby(projected_pairs(pairs), itemgetter(0)):
            memberships = [gid for _, gid in rows]
            mask = 0
            for gid in memberships:
                mask |= totals.get(gid, 0)
            users[uid] = users.get(uid, 0) | mask
            mask |= inherited.get(uid, 0)
            for gid in memberships:
                groups[gid] = groups.get(gid, 0) | mask

    matched = permissions.order_by().values('pk')
    destinations: dict[str, int] = defaultdict(int)
    for relation, field, masks in (
        (AssetPermission.users.through, 'user_id', users),
        (AssetPermission.user_groups.through, 'usergroup_id', groups),
    ):
        if not masks:
            continue
        # Avoid a large member IN list, or matching every rule against each
        # visible user when there are only a handful of indexed sources.
        if len(masks) <= 500:
            grants = relation.objects.filter(
                Exists(matched.filter(pk=OuterRef('assetpermission_id'))), **{f'{field}__in': masks.keys()},
            )
        else:
            grants = relation.objects.filter(assetpermission_id__in=matched)
        for pk, source in projected_pairs(grants.values_list(Cast('assetpermission_id', text), Cast(field, text))):
            if mask := masks.get(source):
                destinations[pk] |= mask

    return count_destinations(destinations.values())


def get_user_permission_metrics(
    items: Sequence[PermissionMetricItem], metrics: Sequence[str], permissions: QuerySet[AssetPermission],
) -> list[PermissionMetricResult]:
    permissions = _in_org(permissions)
    native_uuid = connections[permissions.db].features.has_native_uuid_field
    visible = {
        'user': set(_members((), [i['id'] for i in items if i['type'] == 'user']).values_list('pk', flat=True)),
        'user_group': set(UserGroup.objects.filter(
            pk__in=[i['id'] for i in items if i['type'] == 'user_group'],
        ).order_by().values_list('pk', flat=True)),
    }
    users, groups, inherited, totals = {}, {}, {}, {}
    columns: list[tuple[str, UUID, dict[str, int]]] = []
    fixed: dict[str, int] = {}
    for i, item in enumerate(items):
        kind, pk = item['type'], item['id']
        if kind in ('organization', 'ungrouped_users') and str(pk) == str(current_org.id):
            matches = permissions
            if kind == 'ungrouped_users':
                matches = permissions.filter(users__in=get_ungrouped_users())
            fixed[kind] = matches.order_by().values('pk').distinct().count()
            columns.append((kind, pk, {}))
        elif kind in visible and pk in visible[kind]:
            key = str(pk) if native_uuid else pk.hex
            bits = metric_bits(i, metrics)
            columns.append((kind, pk, bits))
            if kind == 'user':
                users[key] = sum(bits.values())
                if mask := bits.get(EFFECTIVE, 0) | bits.get(TOTAL, 0):
                    inherited[key] = mask
            else:
                groups[key] = sum(bits.values())
                if TOTAL in bits:
                    totals[key] = bits[TOTAL]

    counts = _counts(permissions, users, groups, inherited, totals)
    result: list[PermissionMetricResult] = []
    for kind, pk, bits in columns:
        values = (
            {name: fixed[kind] for name in metrics} if kind in fixed
            else {name: counts[bit] for name, bit in bits.items()}
        )
        result.append({'type': kind, 'id': str(pk), 'metrics': values})
    return result
