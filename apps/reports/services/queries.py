"""Bounded queries used by audit reports."""
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import UUID

from django.db.models import Count, Max, QuerySet

if TYPE_CHECKING:
    from assets.models import Asset
    from common.plugins.es import ES
    from terminal.models import Session


class IdentityCount(TypedDict):
    name: str
    count: int


class _IdentityAggregate(IdentityCount):
    latest: datetime | None


def session_identity_counts(sessions: QuerySet[Session], field: str, identity: str) -> list[IdentityCount]:
    """Count resources by identity, displaying their latest non-empty session label.

    Aggregate snapshot variants in SQL first, then fold them into one row per
    identity. This avoids loading individual sessions or running a name lookup
    for every resource. Deleted resources remain part of the historic report.
    """
    grouped = sessions.order_by().values(identity, field).annotate(
        count=Count('id'), latest=Max('date_start'),
    )
    counts: dict[str | None, _IdentityAggregate] = {}
    for row in grouped.iterator():
        item = counts.setdefault(row[identity], {'name': '', 'count': 0, 'latest': None})
        item['count'] += row['count']
        if not row[field]:
            continue
        if item['latest'] is None or (row['latest'], row[field]) > (item['latest'], item['name']):
            item.update(name=row[field], latest=row['latest'])
    ordered = sorted(counts.items(), key=lambda pair: (
        -pair[1]['count'], pair[1]['name'], str(pair[0] or ''),
    ))
    return [{'name': item['name'], 'count': item['count']} for _, item in ordered]


def session_platform_counts(
        sessions: QuerySet[Session], assets: QuerySet[Asset], batch_size: int = 500,
) -> Counter[str | None]:
    """Resolve platforms once per asset, using indexed primary-key lookups.

    Both querysets must already have the caller's organization scope. Grouped
    keyset pages bound memory even on database drivers that buffer results.
    Historic non-UUID IDs and deleted/out-of-scope assets remain unclassified.
    """
    counts = Counter()
    grouped = sessions.order_by('asset_id').values('asset_id').annotate(count=Count('id'))
    last_asset_id = None
    while True:
        page = grouped if last_asset_id is None else grouped.filter(asset_id__gt=last_asset_id)
        rows = list(page[:batch_size])
        if not rows:
            break
        asset_ids = {}
        for row in rows:
            try:
                asset_ids[row['asset_id']] = UUID(row['asset_id'])
            except (ValueError, TypeError, AttributeError):
                continue
        platforms = dict(assets.filter(pk__in=set(asset_ids.values())).order_by().values_list('id', 'platform__name'))
        for row in rows:
            counts[platforms.get(asset_ids.get(row['asset_id']))] += row['count']
        if len(rows) < batch_size:
            break
        last_asset_id = rows[-1]['asset_id']
    return counts


def es_counts(
        store: ES, filters: Sequence[Mapping[str, Any]], categories: Mapping[str, Mapping[str, Any]],
) -> tuple[int, dict[str, int]]:
    """Get exact total/category counts in one request, including on ES 6.

    A filter aggregation for the total avoids the search API's hit-count cap.
    Missing/partial results must fail rather than become misleading zeros.
    """
    response = store.es.search(index=store.query_index, body={
        'query': {'bool': {'filter': filters}}, 'size': 0,
        'aggs': {
            'total': {'filter': {'match_all': {}}},
            'categories': {'filters': {'filters': categories}},
        },
    })
    if response.get('timed_out') or response.get('_shards', {}).get('failed', 0):
        raise RuntimeError('Partial Elasticsearch aggregation')
    aggregations = response['aggregations']
    buckets = aggregations['categories']['buckets']
    return aggregations['total']['doc_count'], {key: buckets[key]['doc_count'] for key in categories}
