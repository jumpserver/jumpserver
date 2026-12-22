"""Shared binding projection for the asset and user permission trees."""
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import TypedDict
from uuid import UUID

from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.models import QuerySet

from perms.models import AssetPermission
from .permission_tree_cache import PermissionMetricResult

__all__ = ['get_permission_tree_metrics', 'get_permission_metrics']

DIRECT = 'permission_direct'
EFFECTIVE = 'permission_effective'
TOTAL = 'permission_total'
MAX_RESOURCES = 200


class PermissionMetricItem(TypedDict):
    type: str
    id: UUID


def projected_pairs(queryset: QuerySet) -> Iterable[tuple[str, str]]:
    """Read two text columns in chunks without caching model instances or parsing UUIDs.

    Each query consumes the whole result. A normal cursor also avoids PostgreSQL
    planning for just the first fraction of a server-side cursor.
    """
    try:
        sql, params = queryset.query.get_compiler(using=queryset.db).as_sql()
    except EmptyResultSet:
        return
    with connections[queryset.db].cursor() as cursor:
        cursor.execute(sql, params)
        while rows := cursor.fetchmany(5000):
            yield from rows


def metric_bits(row: int, metrics: Sequence[str]) -> dict[str, int]:
    # Each bit selects one (row, metric). OR merges all routes to the same rule.
    return {name: 1 << (row * len(metrics) + column) for column, name in enumerate(metrics)}


def count_destinations(destinations: Iterable[int]) -> Counter[int]:
    """Count rules sharing the same destinations together, e.g. broad ancestor grants."""
    counts: Counter[int] = Counter()
    for mask, amount in Counter(destinations).items():
        while mask:
            bit = mask & -mask
            counts[bit] += amount
            mask ^= bit
    return counts


def get_permission_metrics(
    items: Sequence[PermissionMetricItem], metrics: Sequence[str], permissions: QuerySet[AssetPermission],
) -> list[PermissionMetricResult]:
    # Both projectors share the helpers above.
    from .permission_scope import get_asset_permission_metrics
    from .permission_user_scope import get_user_permission_metrics

    assets, users = [], []
    for item in items:
        (assets if item['type'] in ('node', 'asset') else users).append(item)
    results = get_asset_permission_metrics(assets, metrics, permissions) if assets else []
    if users:
        results.extend(get_user_permission_metrics(users, metrics, permissions))
    return results


def get_permission_tree_metrics(
    items: Sequence[PermissionMetricItem], metric: str, *,
    permissions: QuerySet[AssetPermission] | None = None,
) -> list[dict[str, str | int]]:
    """Keep the original single-metric response and order for existing clients."""
    if permissions is None:
        permissions = AssetPermission.objects.all()
    name = EFFECTIVE if metric in (EFFECTIVE, 'effective') else DIRECT
    results: list[dict[str, str | int]] = []
    for start in range(0, len(items), MAX_RESOURCES):
        batch = items[start:start + MAX_RESOURCES]
        rows = get_permission_metrics(batch, [name], permissions)
        counts = {(row['type'], row['id']): row['metrics'][name] for row in rows}
        for item in batch:
            kind, pk = item['type'], str(item['id'])
            if (kind, pk) in counts:
                results.append({'type': kind, 'id': pk, 'count': counts[kind, pk]})
    return results
