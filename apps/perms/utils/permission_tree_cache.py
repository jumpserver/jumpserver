"""Short-lived counts for the permission tree, scoped to an authorized request."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from time import monotonic
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

from django.core.cache import cache

from assets.utils.tree_counts import publish_tree_counts
from common.utils.lock import DistributedLock
from orgs.utils import current_org

if TYPE_CHECKING:
    from .tree_metrics import PermissionMetricItem


class PermissionMetricResult(TypedDict):
    type: str
    id: str
    metrics: dict[str, int]


def user_tree_scope(user_id: str, org_id: str) -> str:
    """Display only. Grants and derived tree entries share one fixed expiry."""
    return f'perms:user-tree:v2:{user_id}:{org_id}'


def cached_permission_metrics(
    items: Sequence[PermissionMetricItem],
    metrics: Sequence[str],
    *,
    filters: dict[str, list[str]],
    fresh: bool,
    user_id: str,
    compute: Callable[[Sequence[PermissionMetricItem]], list[PermissionMetricResult]],
) -> list[PermissionMetricResult]:
    """Cache complete metric vectors, never a partial count or a missing resource."""
    if not items:
        return []

    org_id = str(current_org.id)
    scope = json.dumps([org_id, user_id, filters, sorted(metrics)], sort_keys=True)
    prefix = 'perms:tree:' + hashlib.sha256(scope.encode()).hexdigest()
    resources = {f"{prefix}:{item['type']}:{item['id']}": item for item in items}
    initial = cache.get_many(list(resources))
    if not fresh and len(initial) == len(resources):
        return [initial[key][1] for key in resources]

    # Concurrent requests can overlap (e.g. expansion and a scroll). Share
    # their completed work, including a refresh that finished while waiting.
    with DistributedLock(prefix):
        entries = cache.get_many(list(resources))
        if fresh:
            entries = {
                key: entry for key, entry in entries.items()
                if entry[0] and (key not in initial or initial[key][0] != entry[0])
            }
        missing = [item for key, item in resources.items() if key not in entries]
        if missing:
            started = monotonic()
            token = uuid4().hex if fresh else ''
            updates = {
                f"{prefix}:{row['type']}:{row['id']}": (token, row)
                for row in compute(missing)
            }
            entries.update(updates)
            removed = initial.keys() - entries.keys() if fresh else ()
            if updates or removed:
                publish_tree_counts(updates, started, remove=removed)
        return [entries[key][1] for key in resources if key in entries]
