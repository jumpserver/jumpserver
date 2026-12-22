"""Short-lived counts for the permission tree, scoped to an authorized request."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

from django.core.cache import cache

from common.utils.lock import DistributedLock
from orgs.models import Organization
from orgs.utils import current_org

if TYPE_CHECKING:
    from .tree_metrics import PermissionMetricItem


class PermissionMetricResult(TypedDict):
    type: str
    id: str
    metrics: dict[str, int]


_TTL = 5
_VERSION = 'perms:tree:version:'


def invalidate_permission_metrics(org_id: str) -> None:
    # A root view spans all orgs. Reverse relations on a user may also span
    # several orgs, so use a shared generation when the owner is unknown.
    owners = {org_id, Organization.ROOT_ID} if org_id else {'all'}
    cache.set_many(dict.fromkeys((_VERSION + owner for owner in owners), uuid4().hex), timeout=None)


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
    # A commit rotates the namespace, so even a slow in-flight scan can only
    # populate its old keys. The metric entries themselves expire in seconds.
    versions = cache.get_many([_VERSION + org_id, _VERSION + 'all'])
    scope = json.dumps([org_id, user_id, filters, sorted(metrics), versions], sort_keys=True)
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
            token = uuid4().hex if fresh else ''
            updates = {
                f"{prefix}:{row['type']}:{row['id']}": (token, row)
                for row in compute(missing)
            }
            if updates:
                cache.set_many(updates, timeout=_TTL)
            entries.update(updates)
            if fresh:
                removed = initial.keys() - entries.keys()
                if removed:
                    cache.delete_many(list(removed))
        return [entries[key][1] for key in resources if key in entries]
