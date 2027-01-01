from typing import Any

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from notifications.webhooks import triggers
from perms.models import AssetPermission


@receiver(post_save, sender=AssetPermission)
def on_asset_permission_created(
    sender: type[AssetPermission], instance: AssetPermission, created: bool = False, **kwargs: Any,
) -> None:
    if created:
        triggers.permission_changed(instance, created=True)


@receiver(post_delete, sender=AssetPermission)
def on_asset_permission_deleted(sender: type[AssetPermission], instance: AssetPermission, **kwargs: Any) -> None:
    triggers.permission_changed(instance, created=False)
