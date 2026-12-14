from typing import Any

from django.apps import apps
from django.db import models, transaction
from django.db.models.signals import post_migrate, post_save, m2m_changed, post_delete
from django.dispatch import receiver

from .builtin import BuiltinRole
from .models import (
    Role, SystemRole, OrgRole,
    RoleBinding, SystemRoleBinding, OrgRoleBinding,
)

ROLE_PERMISSION_CACHE_INVALIDATE_ACTIONS = frozenset({
    'post_add', 'post_remove', 'post_clear',
})


@receiver(post_migrate)
def after_migrate_update_builtin_role_permissions(sender, app_config, **kwargs):
    # 最后一个 app migrations 后执行, 更新内置角色的权限
    last_app = list(apps.get_app_configs())[-1]
    if app_config.name == last_app.name:
        print("\nAfter migration, update builtin role permissions")
        BuiltinRole.sync_to_db()


def expire_rbac_perms_cache() -> None:
    from users.models import User
    User.expire_users_rbac_perms_cache()


def invalidate_rbac_perms_cache() -> None:
    expire_rbac_perms_cache()
    # 立即清理一次，保持当前事务内的失效行为；提交后再清理一次，
    # 防止事务未提交期间并发请求用旧数据回填缓存
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(expire_rbac_perms_cache)


@receiver([post_save, post_delete], sender=Role)
@receiver([post_save, post_delete], sender=SystemRole)
@receiver([post_save, post_delete], sender=OrgRole)
@receiver([post_save, post_delete], sender=RoleBinding)
@receiver([post_save, post_delete], sender=SystemRoleBinding)
@receiver([post_save, post_delete], sender=OrgRoleBinding)
def on_role_or_binding_changed(
    sender: type[models.Model], instance: models.Model, **kwargs: Any
) -> None:
    invalidate_rbac_perms_cache()


@receiver(m2m_changed, sender=Role.permissions.through)
def on_role_permission_changed(
    sender: type[models.Model], instance: models.Model, action: str, **kwargs: Any
) -> None:
    if action not in ROLE_PERMISSION_CACHE_INVALIDATE_ACTIONS:
        return
    invalidate_rbac_perms_cache()
