from collections.abc import Iterable, Iterator
from contextlib import contextmanager
import threading
from typing import Any
from uuid import UUID

from django.apps import apps
from django.db import models, transaction
from django.db.models.signals import (
    post_migrate, post_save, pre_save, m2m_changed, post_delete,
)
from django.dispatch import receiver

from common.const.signals import POST_ADD, POST_REMOVE, POST_CLEAR
from .builtin import BuiltinRole
from .const import Scope
from .models import (
    Permission, Role, RoleBinding, SystemRole, OrgRole, OrgRoleBinding,
    SystemRoleBinding,
)

ROLE_PERMISSION_CACHE_INVALIDATE_ACTIONS = frozenset({
    POST_ADD, POST_REMOVE, POST_CLEAR,
})


class _DeferredRBACCacheBatch:
    def __init__(self) -> None:
        self.expire_all: bool = False
        self.user_ids: set[str | UUID] = set()

    @property
    def is_empty(self) -> bool:
        return not self.expire_all and not self.user_ids

    def add_users(self, user_ids: Iterable[str | UUID]) -> None:
        if not self.expire_all:
            self.user_ids.update(user_ids)

    def mark_expire_all(self) -> None:
        self.expire_all = True
        self.user_ids.clear()

    def merge(self, other: "_DeferredRBACCacheBatch") -> None:
        if other.expire_all:
            self.mark_expire_all()
        else:
            self.add_users(other.user_ids)


class _CommitDeduplicator:
    def __init__(self) -> None:
        self.started: bool = False
        self.expired_all: bool = False
        self.expired_user_ids: set[str | UUID] = set()


class _CommitInvalidationCallback:
    def __init__(
        self,
        *,
        dedup: _CommitDeduplicator,
        user_ids: frozenset[str | UUID] = frozenset(),
        expire_all: bool = False,
    ) -> None:
        self.dedup = dedup
        self.user_ids = user_ids
        self.expire_all = expire_all

    def __call__(self) -> None:
        self.dedup.started = True
        if self.dedup.expired_all:
            return
        if self.expire_all:
            expire_rbac_perms_cache()
            self.dedup.expired_all = True
            return
        remaining = self.user_ids - self.dedup.expired_user_ids
        if not remaining:
            return
        expire_users_rbac_perms_cache(remaining)
        self.dedup.expired_user_ids.update(remaining)


_deferred_state = threading.local()


def _get_current_deferred_batch() -> _DeferredRBACCacheBatch | None:
    stack: list[_DeferredRBACCacheBatch] | None = getattr(
        _deferred_state, 'stack', None
    )
    if stack:
        return stack[-1]
    return None


@contextmanager
def defer_rbac_perms_cache_invalidation() -> Iterator[None]:
    stack: list[_DeferredRBACCacheBatch] | None = getattr(
        _deferred_state, 'stack', None
    )
    if stack is None:
        stack = []
        _deferred_state.stack = stack
    batch = _DeferredRBACCacheBatch()
    stack.append(batch)
    try:
        yield
    finally:
        stack.pop()
        if not batch.is_empty:
            if stack:
                stack[-1].merge(batch)
            elif batch.expire_all:
                invalidate_all_rbac_perms_cache()
            else:
                invalidate_users_rbac_perms_cache(batch.user_ids)


def expire_rbac_perms_cache() -> None:
    from users.models import User
    User.expire_users_rbac_perms_cache()


def expire_users_rbac_perms_cache(user_ids: Iterable[str | UUID]) -> None:
    from users.models import User
    User.expire_users_rbac_perms_cache_by_ids(user_ids)


def _get_commit_deduplicator(connection: Any) -> _CommitDeduplicator:
    run_on_commit = getattr(connection, 'run_on_commit', None)
    if isinstance(run_on_commit, list):
        for entry in reversed(run_on_commit):
            if len(entry) < 2:
                continue
            callback = entry[1]
            if (
                isinstance(callback, _CommitInvalidationCallback)
                and not callback.dedup.started
            ):
                return callback.dedup
    return _CommitDeduplicator()


def _schedule_post_commit_invalidation(
    *,
    user_ids: frozenset[str | UUID] = frozenset(),
    expire_all: bool = False,
) -> None:
    connection = transaction.get_connection()
    if not connection.in_atomic_block:
        return
    dedup = _get_commit_deduplicator(connection)
    callback = _CommitInvalidationCallback(
        dedup=dedup,
        user_ids=user_ids,
        expire_all=expire_all,
    )
    transaction.on_commit(callback)


def invalidate_all_rbac_perms_cache() -> None:
    deferred = _get_current_deferred_batch()
    if deferred is not None:
        deferred.mark_expire_all()
        return
    expire_rbac_perms_cache()
    # 立即清理一次，保持当前事务内的失效行为；提交后再清理一次，
    # 防止事务未提交期间并发请求用旧数据回填缓存
    _schedule_post_commit_invalidation(expire_all=True)


def invalidate_users_rbac_perms_cache(
    user_ids: Iterable[str | UUID | None],
) -> None:
    frozen_user_ids = frozenset(uid for uid in user_ids if uid)
    if not frozen_user_ids:
        return
    deferred = _get_current_deferred_batch()
    if deferred is not None:
        deferred.add_users(frozen_user_ids)
        return
    expire_users_rbac_perms_cache(frozen_user_ids)
    # 固定受影响的用户 ID 集合，提交后对同一批用户补清一次，
    # 防止事务未提交期间并发请求用旧数据回填缓存
    _schedule_post_commit_invalidation(user_ids=frozen_user_ids)


def _invalidate_role_bound_users_cache(role_ids: Iterable[str | UUID]) -> None:
    role_id_list = [role_id for role_id in role_ids if role_id]
    if not role_id_list:
        return
    user_ids = RoleBinding.objects_raw.filter(role_id__in=role_id_list) \
        .values_list('user_id', flat=True).distinct()
    invalidate_users_rbac_perms_cache(user_ids)


def reconcile_component_bindings() -> None:
    """Keep one global binding per component, without reactivating unbound accounts."""
    # Previous releases assigned these built-in roles to Kael and Tinker.
    legacy_ids = (UUID(int=8), UUID(int=9))
    component_id = UUID(BuiltinRole.system_component.id)
    bindings = RoleBinding.objects_raw.filter(
        user__is_service_account=True, role_id__in=(component_id, *legacy_ids),
    )
    # Default membership used to create a system role with a non-null org.
    # Such a row never authorized global access. Do not promote it.
    bindings.filter(org__isnull=False).delete()
    # NULL orgs are not protected by the (user, role, org) unique constraint.
    # Prefer an existing SystemComponent row and retain its audit metadata.
    previous_user: UUID | None = None
    duplicates: list[UUID] = []
    replacements: dict[UUID, UUID] = {}
    rows = bindings.filter(scope=Scope.system, org__isnull=True).order_by(
        'user_id', 'role_id', 'id',
    ).values_list('id', 'user_id', 'role_id')
    for pk, user_id, role_id in rows.iterator():
        if user_id == previous_user:
            duplicates.append(pk)
            continue
        previous_user = user_id
        if role_id in legacy_ids:
            replacements[pk] = user_id
    if duplicates:
        bindings.filter(pk__in=duplicates).delete()
    if replacements:
        bindings.filter(pk__in=replacements).update(role_id=component_id)
        # QuerySet.update does not emit role-binding signals.
        invalidate_users_rbac_perms_cache(replacements.values())


@receiver(post_migrate)
def after_migrate_update_builtin_role_permissions(
    sender: Any, app_config: Any, **kwargs: Any,
) -> None:
    # 最后一个 app migrations 后执行, 更新内置角色的权限
    last_app = list(apps.get_app_configs())[-1]
    if app_config.name == last_app.name:
        print("\nAfter migration, update builtin role permissions")
        # Install the restricted permissions before moving any legacy account.
        with transaction.atomic(), defer_rbac_perms_cache_invalidation():
            BuiltinRole.sync_to_db()
            reconcile_component_bindings()


@receiver([post_save, post_delete], sender=Role)
@receiver([post_save, post_delete], sender=SystemRole)
@receiver([post_save, post_delete], sender=OrgRole)
def on_role_changed(
    sender: type[models.Model], instance: Role, **kwargs: Any,
) -> None:
    _invalidate_role_bound_users_cache([instance.pk])


@receiver(m2m_changed, sender=Role.permissions.through)
def on_role_permission_changed(
    sender: type[models.Model],
    instance: Role | Permission,
    action: str,
    reverse: bool,
    pk_set: set[Any] | None,
    **kwargs: Any,
) -> None:
    if action not in ROLE_PERMISSION_CACHE_INVALIDATE_ACTIONS:
        return
    if action in {POST_ADD, POST_REMOVE} and not pk_set:
        return
    if reverse:
        if action == POST_CLEAR:
            # Clearing a permission's roles does not expose the affected roles.
            invalidate_all_rbac_perms_cache()
            return
        role_ids = pk_set or ()
    else:
        role_ids = (instance.pk,)
    _invalidate_role_bound_users_cache(role_ids)


@receiver(pre_save, sender=RoleBinding)
@receiver(pre_save, sender=SystemRoleBinding)
@receiver(pre_save, sender=OrgRoleBinding)
def on_role_binding_pre_save(
    sender: type[models.Model], instance: RoleBinding, **kwargs: Any,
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
def on_role_binding_changed(
    sender: type[models.Model], instance: RoleBinding, **kwargs: Any,
) -> None:
    user_ids: list[str | UUID | None] = [getattr(instance, 'user_id')]
    previous_user_id = getattr(instance, '_previous_user_id', None)
    if previous_user_id:
        user_ids.append(previous_user_id)
        setattr(instance, '_previous_user_id', None)
    invalidate_users_rbac_perms_cache(user_ids)
