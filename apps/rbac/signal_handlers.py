from collections.abc import Iterable
from typing import Any
from uuid import UUID

from django.apps import apps
from django.db.models.signals import (
    post_migrate, post_save, pre_save, m2m_changed, post_delete,
)
from django.dispatch import receiver

from common.const.signals import POST_ADD, POST_REMOVE, POST_CLEAR
from .models import (
    Permission, Role, RoleBinding, SystemRole, OrgRole, OrgRoleBinding,
    SystemRoleBinding,
)
from .builtin import BuiltinRole


def _expire_role_bound_users_cache(role_ids: Iterable[str | UUID]) -> None:
    from users.models import User

    role_ids = list(role_ids)
    if not role_ids:
        return
    user_ids = RoleBinding.objects_raw.filter(role_id__in=role_ids) \
        .values_list('user_id', flat=True).distinct()
    User.expire_users_rbac_perms_cache_by_ids(user_ids)


@receiver(post_migrate)
def after_migrate_update_builtin_role_permissions(sender, app_config, **kwargs):
    # 最后一个 app migrations 后执行, 更新内置角色的权限
    last_app = list(apps.get_app_configs())[-1]
    if app_config.name == last_app.name:
        print("\nAfter migration, update builtin role permissions")
        BuiltinRole.sync_to_db()


@receiver(post_save, sender=SystemRole)
def on_system_role_update(sender: type, instance: SystemRole, **kwargs: Any) -> None:
    _expire_role_bound_users_cache([instance.pk])


@receiver(m2m_changed, sender=Role.permissions.through)
def on_role_permission_changed(
    sender: type,
    instance: Role | Permission,
    action: str,
    reverse: bool,
    pk_set: set[Any] | None,
    **kwargs: Any,
) -> None:
    if action not in {POST_ADD, POST_REMOVE, POST_CLEAR}:
        return
    if action in {POST_ADD, POST_REMOVE} and not pk_set:
        return
    if reverse:
        if action == POST_CLEAR:
            # Clearing a permission's roles does not expose the affected roles.
            from users.models import User
            User.expire_users_rbac_perms_cache()
            return
        role_ids = pk_set or ()
    else:
        role_ids = (instance.pk,)
    _expire_role_bound_users_cache(role_ids)


@receiver(pre_save, sender=RoleBinding)
@receiver(pre_save, sender=SystemRoleBinding)
@receiver(pre_save, sender=OrgRoleBinding)
def on_role_binding_pre_save(
    sender: type, instance: RoleBinding, **kwargs: Any,
) -> None:
    if instance._state.adding:
        return
    old_user_id = RoleBinding.objects_raw.filter(pk=instance.pk) \
        .values_list('user_id', flat=True).first()
    current_user_id = getattr(instance, 'user_id')
    setattr(
        instance, '_previous_user_id',
        old_user_id if old_user_id != current_user_id else None,
    )


@receiver([post_save, post_delete], sender=RoleBinding)
@receiver([post_save, post_delete], sender=SystemRoleBinding)
@receiver([post_save, post_delete], sender=OrgRoleBinding)
def on_role_binding_update(
    sender: type, instance: RoleBinding, **kwargs: Any,
) -> None:
    if kwargs.get('from_bulk_create'):
        return
    from users.models import User
    user_ids = [getattr(instance, 'user_id')]
    previous_user_id = getattr(instance, '_previous_user_id', None)
    if previous_user_id:
        user_ids.append(previous_user_id)
        setattr(instance, '_previous_user_id', None)
    User.expire_users_rbac_perms_cache_by_ids(user_ids)


@receiver(post_save, sender=OrgRole)
def on_org_role_update(sender: type, instance: OrgRole, **kwargs: Any) -> None:
    _expire_role_bound_users_cache([instance.pk])
