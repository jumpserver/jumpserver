# -*- coding: utf-8 -*-
#

from collections.abc import Iterable
from typing import Any

from django.db import transaction
from django.db.models.signals import (
    post_save, post_delete, m2m_changed
)
from django.dispatch import receiver
from django.utils.functional import lazy

from assets.models import Node, Asset
from common.decorators import merge_delay_run
from common.signals import django_ready
from common.utils import get_logger
from common.utils.connection import RedisPubSub
from orgs.models import Organization

logger = get_logger(__name__)

# clear node assets mapping for memory
# ------------------------------------
node_assets_mapping_pub_sub = lazy(lambda: RedisPubSub('fm.node_asset_mapping'), RedisPubSub)()


@merge_delay_run(ttl=30)
def expire_node_assets_mapping(org_ids=()):
    logger.debug("Recv asset nodes changed signal, expire memery node asset mapping")
    # 所有进程清除(自己的 memory 数据)
    root_org_id = Organization.ROOT_ID
    Node.expire_node_all_asset_ids_cache_mapping(root_org_id)
    for org_id in set(org_ids):
        org_id = str(org_id)
        # 当前进程清除(cache 数据)
        Node.expire_node_all_asset_ids_cache_mapping(org_id)
        node_assets_mapping_pub_sub.publish(org_id)


@receiver(post_save, sender=Node)
def on_node_post_create(
    sender: type, instance: Node, created: bool,
    update_fields: Iterable[str] | None, using: str | None = None, **kwargs: Any,
) -> None:
    if created:
        need_expire = True
    elif update_fields and 'key' in update_fields:
        need_expire = True
    elif getattr(instance, '_key_changed', False):
        # Node.save() records key changes for full saves such as node moves.
        need_expire = True
    else:
        need_expire = False

    if need_expire:
        org_id = instance.org_id
        # Expire after commit so other processes cannot reload the mapping
        # before the moved keys are visible in the database.
        transaction.on_commit(
            lambda: expire_node_assets_mapping.delay(org_ids=(org_id,)),
            using=using,
        )


@receiver(post_delete, sender=Node)
def on_node_post_delete(sender, instance, **kwargs):
    expire_node_assets_mapping.delay(org_ids=(instance.org_id,))


@receiver(m2m_changed, sender=Asset.nodes.through)
def on_node_asset_change(
    sender: type, instance: Node | Asset, action: str = 'pre_remove', using: str | None = None, **kwargs: Any,
) -> None:
    if action.startswith('post'):
        expire_node_assets_mapping.delay(org_ids=(instance.org_id,))


@receiver(django_ready)
def subscribe_node_assets_mapping_expire(sender, **kwargs):
    logger.debug("Start subscribe for expire node assets id mapping from memory")

    def handle_node_relation_change(org_id):
        root_org_id = Organization.ROOT_ID
        Node.expire_node_all_asset_ids_memory_mapping(org_id)
        Node.expire_node_all_asset_ids_memory_mapping(root_org_id)

    node_assets_mapping_pub_sub.subscribe(handle_node_relation_change)
