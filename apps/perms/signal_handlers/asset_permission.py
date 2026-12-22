from collections.abc import Callable
from functools import lru_cache
from typing import Any

from django.db import models, transaction
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import receiver

from assets.models import Asset, Node
from common.const.signals import POST_ADD, POST_CLEAR, POST_REMOVE
from common.signals import label_bindings_changed
from labels.models import Label, LabeledResource
from notifications.webhooks import triggers
from perms.models import AssetPermission
from perms.utils.permission_tree_cache import invalidate_permission_metrics
from users.models import User


@lru_cache(maxsize=128)
def _invalidation_callback(org_id: str) -> Callable[[], None]:
    def invalidate() -> None:
        invalidate_permission_metrics(org_id)

    return invalidate


@receiver([post_save, post_delete], sender=AssetPermission)
@receiver([post_save, post_delete], sender=Label)
@receiver(post_save, sender=LabeledResource)
@receiver(label_bindings_changed, sender=AssetPermission)
@receiver(label_bindings_changed, sender=LabeledResource)
@receiver([post_save, post_delete], sender=Node)
@receiver(post_delete, sender=Asset)
@receiver(m2m_changed, sender=Asset.nodes.through)
@receiver(m2m_changed, sender=AssetPermission.nodes.through)
@receiver(m2m_changed, sender=AssetPermission.assets.through)
@receiver(m2m_changed, sender=AssetPermission.users.through)
@receiver(m2m_changed, sender=AssetPermission.user_groups.through)
@receiver(m2m_changed, sender=User.groups.through)
def invalidate_tree_on_change(
    sender: type[models.Model], instance: models.Model, using: str | None = None,
    action: str | None = None, update_fields: frozenset[str] | None = None, **kwargs: Any,
) -> None:
    if action and action not in (POST_ADD, POST_REMOVE, POST_CLEAR):
        return
    if sender is Node and update_fields and update_fields.isdisjoint({'key', 'value', 'org_id'}):
        return
    # Avoid fetching deferred fields during cascades. A missing org means a
    # reverse or unscoped operation and invalidates across organizations.
    callback = _invalidation_callback(str(instance.__dict__.get('org_id') or ''))
    # One callback per org in a bulk change. Django drops pending callbacks
    # on savepoint rollback, so no separate transaction state is needed.
    pending = getattr(transaction.get_connection(using), 'run_on_commit', ())
    if not any(entry[1] is callback for entry in pending):
        transaction.on_commit(callback, using=using, robust=True)


@receiver(post_save, sender=AssetPermission)
def on_asset_permission_created(
    sender: type[AssetPermission], instance: AssetPermission, created: bool = False, **kwargs: Any,
) -> None:
    if created:
        triggers.permission_changed(instance, created=True)


@receiver(post_delete, sender=AssetPermission)
def on_asset_permission_deleted(sender: type[AssetPermission], instance: AssetPermission, **kwargs: Any) -> None:
    triggers.permission_changed(instance, created=False)
