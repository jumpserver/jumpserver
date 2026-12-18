from collections.abc import Iterator
from fnmatch import fnmatch
from typing import Any
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, TransactionTestCase

from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.models import (
    OrgRoleBinding, Permission, Role, RoleBinding, SystemRoleBinding,
)
from rbac.signal_handlers import defer_rbac_perms_cache_invalidation
from users.models import User


class _InMemoryPatternCache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.delete_pattern_calls: list[str] = []
        self.delete_calls: list[str] = []

    def get(self, key: str, default: Any = None) -> Any:
        return self.store.get(key, default)

    def set(self, key: str, value: Any, timeout: int | None = None) -> None:
        self.store[key] = value

    def delete(self, key: str) -> None:
        self.delete_calls.append(key)
        self.store.pop(key, None)

    def delete_pattern(self, pattern: str) -> None:
        self.delete_pattern_calls.append(pattern)
        for key in [k for k in self.store if fnmatch(k, pattern)]:
            self.store.pop(key, None)


class RoleBindingCacheInvalidationTests(TestCase):
    def setUp(self) -> None:
        Organization.objects.get_or_create(
            id=Organization.DEFAULT_ID,
            defaults={'name': Organization.DEFAULT_NAME, 'builtin': True},
        )
        self.alice = User.objects.create(username='cache-alice')
        self.bob = User.objects.create(username='cache-bob')
        self.charlie = User.objects.create(username='cache-charlie')
        self.role = Role.objects.create(name='cache-role', scope='system')

    def perm_cache_key(self, user: User, org_id: str = 'default') -> str:
        return User.PERM_CACHE_KEY.format(user.id, org_id)

    def perm_cache_pattern(self, user: User) -> str:
        return User.PERM_CACHE_KEY.format(user.id, '*')

    def perm_org_key(self, user: User) -> str:
        return User.PERM_ORG_KEY.format(user.id)

    def delete_patterns(self, cache) -> list[str]:
        return [call.args[0] for call in cache.delete_pattern.call_args_list]

    def delete_keys(self, cache) -> list[str]:
        return [call.args[0] for call in cache.delete.call_args_list]

    def assert_cache_expired_only_for(self, cache, *users: User) -> None:
        self.assertEqual(cache.delete_pattern.call_count, len(users))
        self.assertEqual(cache.delete.call_count, len(users))
        self.assertCountEqual(
            self.delete_patterns(cache),
            [self.perm_cache_pattern(user) for user in users],
        )
        self.assertCountEqual(
            self.delete_keys(cache),
            [self.perm_org_key(user) for user in users],
        )

    def populate_user_cache(
        self, cache: _InMemoryPatternCache, user: User, marker: str
    ) -> tuple[str, str]:
        perm_key = self.perm_cache_key(user)
        org_key = self.perm_org_key(user)
        cache.set(perm_key, {'perms': [marker]})
        cache.set(org_key, {'console_orgs': [marker]})
        return perm_key, org_key

    def test_single_system_role_binding_only_expires_bound_user(self) -> None:
        with patch('users.models.user._role.cache') as cache:
            binding = SystemRoleBinding.objects.create(
                user=self.alice, role=self.role,
            )
            self.assert_cache_expired_only_for(cache, self.alice)

            cache.reset_mock()
            binding.delete()
            self.assert_cache_expired_only_for(cache, self.alice)

    def test_single_org_role_binding_only_expires_bound_user(self) -> None:
        org = Organization.default()
        other_role = Role.objects.create(name='cache-org-role-2', scope='org')
        org_role = Role.objects.create(name='cache-org-role', scope='org')
        with tmp_to_org(org):
            RoleBinding.objects_raw.bulk_create([
                RoleBinding(
                    user=self.alice, role=org_role, org=org, scope='org',
                ),
                RoleBinding(
                    user=self.alice, role=other_role, org=org, scope='org',
                ),
            ])

        with tmp_to_org(org), patch('users.models.user._role.cache') as cache:
            binding = OrgRoleBinding.objects.get(
                user=self.alice, role=org_role,
            )
            binding.delete()
            self.assert_cache_expired_only_for(cache, self.alice)

            cache.reset_mock()
            OrgRoleBinding.objects.create(user=self.bob, role=org_role)
            self.assert_cache_expired_only_for(cache, self.bob)

    def test_bulk_role_add_expires_only_bound_user_once(self) -> None:
        roles = [
            Role.objects.create(name=f'cache-role-{index}', scope='system')
            for index in range(3)
        ]
        with patch('users.models.user._role.cache') as cache:
            self.alice.system_roles.add(*roles)
            self.assert_cache_expired_only_for(cache, self.alice)

    def test_adding_existing_roles_does_not_expire_cache(self) -> None:
        with patch('users.models.user._role.cache') as cache:
            self.alice.system_roles.add(self.role)
            cache.reset_mock()

            self.alice.system_roles.add(self.role)

            cache.delete_pattern.assert_not_called()
            cache.delete.assert_not_called()

    def test_remove_role_expires_only_bound_user(self) -> None:
        with patch('users.models.user._role.cache') as cache:
            self.alice.system_roles.add(self.role)
            cache.reset_mock()

            self.alice.system_roles.remove(self.role)
            self.assert_cache_expired_only_for(cache, self.alice)

    def test_changing_binding_user_expires_previous_and_new_user(self) -> None:
        with patch('users.models.user._role.cache') as cache:
            binding = SystemRoleBinding.objects.create(
                user=self.alice, role=self.role,
            )
            cache.reset_mock()

            binding.user = self.bob
            binding.save()

            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

    def test_bulk_create_expires_each_user_once(self) -> None:
        other_role = Role.objects.create(name='cache-role-bulk', scope='system')
        with patch('users.models.user._role.cache') as cache:
            RoleBinding.objects.bulk_create([
                RoleBinding(
                    user=self.alice, role=self.role, scope='system',
                ),
                RoleBinding(
                    user=self.alice, role=other_role, scope='system',
                ),
                RoleBinding(
                    user=self.bob, role=self.role, scope='system',
                ),
            ])
            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

    def test_role_permissions_set_expires_only_bound_users_once(self) -> None:
        bound_role = Role.objects.create(
            name='cache-role-permissions', scope='system',
        )
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=self.alice, role=bound_role, scope='system'),
            RoleBinding(user=self.bob, role=bound_role, scope='system'),
        ])
        permissions = list(Permission.objects.all()[:2])
        self.assertEqual(len(permissions), 2)

        with patch('users.models.user._role.cache') as cache:
            bound_role.permissions.set(permissions)
            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

    def test_role_permissions_replace_expires_only_bound_users(self) -> None:
        bound_role = Role.objects.create(
            name='cache-role-permissions-replace', scope='system',
        )
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=self.alice, role=bound_role, scope='system'),
            RoleBinding(user=self.bob, role=bound_role, scope='system'),
        ])
        permissions = list(Permission.objects.all()[:3])
        self.assertEqual(len(permissions), 3)

        with patch('users.models.user._role.cache') as cache:
            bound_role.permissions.set(permissions[:2])
            cache.reset_mock()

            with self.captureOnCommitCallbacks(execute=True):
                bound_role.permissions.set(permissions[1:])

                patterns = self.delete_patterns(cache)
                self.assertEqual(set(patterns), {
                    self.perm_cache_pattern(self.alice),
                    self.perm_cache_pattern(self.bob),
                })
                self.assertEqual(cache.delete.call_count, len(patterns))
                cache.reset_mock()

            # Even though set() emits both post_remove and post_add,
            # post-commit expiry deduplicates to once per affected user.
            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

    def test_setting_same_role_permissions_does_not_expire_cache(self) -> None:
        bound_role = Role.objects.create(
            name='cache-role-permissions-same', scope='system',
        )
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=self.alice, role=bound_role, scope='system'),
        ])
        permissions = list(Permission.objects.all()[:2])

        with patch('users.models.user._role.cache') as cache:
            bound_role.permissions.set(permissions)
            cache.reset_mock()

            bound_role.permissions.set(permissions)

            cache.delete_pattern.assert_not_called()
            cache.delete.assert_not_called()

    def test_bulk_create_in_transaction_deduplicates_immediate_and_commit_expiry(self) -> None:
        other_role = Role.objects.create(name='cache-role-bulk-tx', scope='system')
        with patch('users.models.user._role.cache') as cache:
            with self.captureOnCommitCallbacks(execute=True):
                RoleBinding.objects.bulk_create([
                    RoleBinding(
                        user=self.alice, role=self.role, scope='system',
                    ),
                    RoleBinding(
                        user=self.alice, role=other_role, scope='system',
                    ),
                    RoleBinding(
                        user=self.bob, role=self.role, scope='system',
                    ),
                ])
                # Immediate expiry: once per distinct user (2, not 3).
                self.assert_cache_expired_only_for(cache, self.alice, self.bob)
                cache.reset_mock()

            # Post-commit expiry: once per distinct user (2, not 3).
            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

    def test_bulk_delete_in_transaction_deduplicates_immediate_and_commit_expiry(self) -> None:
        other_role = Role.objects.create(name='cache-role-bulk-del', scope='system')
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=self.alice, role=self.role, scope='system'),
            RoleBinding(user=self.alice, role=other_role, scope='system'),
            RoleBinding(user=self.bob, role=self.role, scope='system'),
        ])
        with patch('users.models.user._role.cache') as cache:
            with self.captureOnCommitCallbacks(execute=True):
                RoleBinding.objects.filter(
                    role__in=[self.role, other_role]
                ).delete()
                # Immediate expiry: once per distinct user (2, not 3).
                self.assert_cache_expired_only_for(cache, self.alice, self.bob)
                cache.reset_mock()

            # Post-commit expiry: once per distinct user (2, not 3).
            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

    def test_bulk_role_remove_and_set_expire_user_once_per_phase(self) -> None:
        roles = [
            Role.objects.create(name=f'cache-role-rm-{index}', scope='system')
            for index in range(3)
        ]
        self.alice.system_roles.add(*roles[:2])

        with patch('users.models.user._role.cache') as cache:
            with self.captureOnCommitCallbacks(execute=True):
                self.alice.system_roles.set(roles[1:])
                self.assert_cache_expired_only_for(cache, self.alice)
                cache.reset_mock()

            self.assert_cache_expired_only_for(cache, self.alice)

        with patch('users.models.user._role.cache') as cache:
            with self.captureOnCommitCallbacks(execute=True):
                self.alice.system_roles.remove(*roles[1:])
                self.assert_cache_expired_only_for(cache, self.alice)
                cache.reset_mock()

            self.assert_cache_expired_only_for(cache, self.alice)

    def test_multiple_changes_in_outer_transaction_deduplicate_on_commit(self) -> None:
        other_role = Role.objects.create(name='cache-role-outer-tx', scope='system')
        binding_a1 = RoleBinding.objects_raw.create(
            user=self.alice, role=self.role, scope='system',
        )
        binding_a2 = RoleBinding.objects_raw.create(
            user=self.alice, role=other_role, scope='system',
        )
        binding_b1 = RoleBinding.objects_raw.create(
            user=self.bob, role=self.role, scope='system',
        )

        with patch('users.models.user._role.cache') as cache:
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    binding_a1.delete()
                    binding_a2.delete()
                    binding_b1.delete()
                cache.reset_mock()

            # On commit, alice and bob are each expired exactly once.
            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

    def test_role_save_and_delete_expire_only_bound_users_once_per_phase(self) -> None:
        org_role = Role.objects.create(name='cache-role-lifecycle', scope='org')
        org_default = Organization.default()
        org_other = Organization.objects.create(name='cache-role-org-2')
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=self.alice, role=org_role, org=org_default, scope='org'),
            RoleBinding(user=self.alice, role=org_role, org=org_other, scope='org'),
            RoleBinding(user=self.bob, role=org_role, org=org_default, scope='org'),
        ])

        with patch('users.models.user._role.cache') as cache:
            with self.captureOnCommitCallbacks(execute=True):
                org_role.comment = 'updated'
                org_role.save()
                self.assert_cache_expired_only_for(cache, self.alice, self.bob)
                cache.reset_mock()

            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

        with patch('users.models.user._role.cache') as cache:
            with self.captureOnCommitCallbacks(execute=True):
                org_role.delete()
                self.assert_cache_expired_only_for(cache, self.alice, self.bob)
                cache.reset_mock()

            self.assert_cache_expired_only_for(cache, self.alice, self.bob)

    def test_role_permission_change_evicts_pre_commit_cache_backfill(self) -> None:
        bound_role = Role.objects.create(
            name='cache-role-backfill-perm', scope='system',
        )
        permissions = list(Permission.objects.all()[:2])
        self.assertEqual(len(permissions), 2)
        bound_role.permissions.set(permissions)
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=self.alice, role=bound_role, scope='system'),
            RoleBinding(user=self.bob, role=bound_role, scope='system'),
        ])

        fake_cache = _InMemoryPatternCache()
        alice_perm, alice_org = self.populate_user_cache(fake_cache, self.alice, 'old')
        bob_perm, bob_org = self.populate_user_cache(fake_cache, self.bob, 'old')
        charlie_perm, charlie_org = self.populate_user_cache(
            fake_cache, self.charlie, 'keep'
        )

        with patch('users.models.user._role.cache', fake_cache):
            with self.captureOnCommitCallbacks(execute=True):
                bound_role.permissions.remove(permissions[0])

                # Immediate invalidation cleared affected users only.
                self.assertNotIn(alice_perm, fake_cache.store)
                self.assertNotIn(alice_org, fake_cache.store)
                self.assertNotIn(bob_perm, fake_cache.store)
                self.assertNotIn(bob_org, fake_cache.store)
                self.assertIn(charlie_perm, fake_cache.store)
                self.assertIn(charlie_org, fake_cache.store)

                # Simulate a concurrent request reading stale uncommitted DB state
                # and backfilling cache before the transaction commits.
                self.populate_user_cache(fake_cache, self.alice, 'stale-backfill')
                self.populate_user_cache(fake_cache, self.bob, 'stale-backfill')
                self.assertIn(alice_perm, fake_cache.store)
                self.assertIn(bob_perm, fake_cache.store)

            # On commit, the snapshotted affected users are cleared again.
            self.assertNotIn(alice_perm, fake_cache.store)
            self.assertNotIn(alice_org, fake_cache.store)
            self.assertNotIn(bob_perm, fake_cache.store)
            self.assertNotIn(bob_org, fake_cache.store)
            self.assertIn(charlie_perm, fake_cache.store)
            self.assertIn(charlie_org, fake_cache.store)

    def test_binding_delete_evicts_pre_commit_cache_backfill(self) -> None:
        binding = RoleBinding.objects_raw.create(
            user=self.alice, role=self.role, scope='system',
        )
        fake_cache = _InMemoryPatternCache()
        alice_perm, alice_org = self.populate_user_cache(fake_cache, self.alice, 'old')
        charlie_perm, charlie_org = self.populate_user_cache(
            fake_cache, self.charlie, 'keep'
        )

        with patch('users.models.user._role.cache', fake_cache):
            with self.captureOnCommitCallbacks(execute=True):
                binding.delete()
                self.assertNotIn(alice_perm, fake_cache.store)
                self.assertNotIn(alice_org, fake_cache.store)

                # Simulate concurrent request backfilling stale cache before commit.
                self.populate_user_cache(fake_cache, self.alice, 'stale-backfill')
                self.assertIn(alice_perm, fake_cache.store)

            self.assertNotIn(alice_perm, fake_cache.store)
            self.assertNotIn(alice_org, fake_cache.store)
            self.assertIn(charlie_perm, fake_cache.store)
            self.assertIn(charlie_org, fake_cache.store)

    def test_bulk_create_evicts_pre_commit_cache_backfill(self) -> None:
        other_role = Role.objects.create(name='cache-role-backfill-bulk', scope='system')
        fake_cache = _InMemoryPatternCache()
        alice_perm, alice_org = self.populate_user_cache(fake_cache, self.alice, 'old')
        bob_perm, bob_org = self.populate_user_cache(fake_cache, self.bob, 'old')
        charlie_perm, charlie_org = self.populate_user_cache(
            fake_cache, self.charlie, 'keep'
        )

        with patch('users.models.user._role.cache', fake_cache):
            with self.captureOnCommitCallbacks(execute=True):
                RoleBinding.objects.bulk_create([
                    RoleBinding(user=self.alice, role=self.role, scope='system'),
                    RoleBinding(user=self.alice, role=other_role, scope='system'),
                    RoleBinding(user=self.bob, role=self.role, scope='system'),
                ])
                self.assertEqual(len(fake_cache.delete_pattern_calls), 2)
                self.assertEqual(len(fake_cache.delete_calls), 2)

                # Simulate concurrent request backfilling stale cache before commit.
                self.populate_user_cache(fake_cache, self.alice, 'stale-backfill')
                self.populate_user_cache(fake_cache, self.bob, 'stale-backfill')

            self.assertEqual(len(fake_cache.delete_pattern_calls), 4)
            self.assertEqual(len(fake_cache.delete_calls), 4)
            self.assertNotIn(alice_perm, fake_cache.store)
            self.assertNotIn(alice_org, fake_cache.store)
            self.assertNotIn(bob_perm, fake_cache.store)
            self.assertNotIn(bob_org, fake_cache.store)
            self.assertIn(charlie_perm, fake_cache.store)
            self.assertIn(charlie_org, fake_cache.store)

    def test_reverse_permission_clear_evicts_pre_commit_cache_backfill(self) -> None:
        bound_role = Role.objects.create(
            name='cache-role-backfill-rev-clear', scope='system',
        )
        permission = Permission.objects.first()
        self.assertIsNotNone(permission)
        assert permission is not None
        bound_role.permissions.add(permission)

        fake_cache = _InMemoryPatternCache()
        alice_perm, alice_org = self.populate_user_cache(fake_cache, self.alice, 'old')
        bob_perm, bob_org = self.populate_user_cache(fake_cache, self.bob, 'old')

        with patch('users.models.user._role.cache', fake_cache):
            with self.captureOnCommitCallbacks(execute=True):
                getattr(permission, 'roles').clear()
                self.assertNotIn(alice_perm, fake_cache.store)
                self.assertNotIn(alice_org, fake_cache.store)
                self.assertNotIn(bob_perm, fake_cache.store)
                self.assertNotIn(bob_org, fake_cache.store)

                # Simulate concurrent request backfilling stale cache before commit.
                self.populate_user_cache(fake_cache, self.alice, 'stale-backfill')
                self.populate_user_cache(fake_cache, self.bob, 'stale-backfill')

            self.assertNotIn(alice_perm, fake_cache.store)
            self.assertNotIn(alice_org, fake_cache.store)
            self.assertNotIn(bob_perm, fake_cache.store)
            self.assertNotIn(bob_org, fake_cache.store)
            self.assertEqual(
                fake_cache.delete_pattern_calls,
                [
                    User.PERM_CACHE_KEY.format('*', '*'),
                    User.PERM_ORG_KEY.format('*'),
                    User.PERM_CACHE_KEY.format('*', '*'),
                    User.PERM_ORG_KEY.format('*'),
                ],
            )

    def test_savepoint_rollback_does_not_expire_rolled_back_user_on_commit(self) -> None:
        with patch('users.models.user._role.cache') as cache:
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    SystemRoleBinding.objects.create(
                        user=self.alice, role=self.role,
                    )
                    try:
                        with transaction.atomic():
                            SystemRoleBinding.objects.create(
                                user=self.bob, role=self.role,
                            )
                            raise RuntimeError('rollback savepoint')
                    except RuntimeError:
                        pass
                cache.reset_mock()

            self.assert_cache_expired_only_for(cache, self.alice)


class RoleBindingCacheAutocommitTests(TransactionTestCase):

    @staticmethod
    def _ensure_default_org() -> None:
        Organization.objects.get_or_create(
            id=Organization.DEFAULT_ID,
            defaults={'name': Organization.DEFAULT_NAME, 'builtin': True},
        )

    def setUp(self) -> None:
        self._ensure_default_org()
        self.alice = User.objects.create(username='autocommit-alice')
        self.bob = User.objects.create(username='autocommit-bob')
        self.role = Role.objects.create(name='autocommit-role', scope='system')
        self.other_role = Role.objects.create(
            name='autocommit-role-other', scope='system',
        )

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls._ensure_default_org()

    def _populate_cache(
        self, cache: _InMemoryPatternCache, user: User, marker: str
    ) -> tuple[str, str]:
        perm_key = User.PERM_CACHE_KEY.format(user.id, 'default')
        org_key = User.PERM_ORG_KEY.format(user.id)
        cache.set(perm_key, {'perms': [marker]})
        cache.set(org_key, {'console_orgs': [marker]})
        return perm_key, org_key

    def test_set_clear_with_failing_iterator_without_outer_transaction(self) -> None:
        self.assertFalse(transaction.get_connection().in_atomic_block)
        self.alice.system_roles.add(self.role)

        fake_cache = _InMemoryPatternCache()
        alice_perm, alice_org = self._populate_cache(fake_cache, self.alice, 'old')
        bob_perm, bob_org = self._populate_cache(fake_cache, self.bob, 'keep')

        def failing_roles() -> Iterator[Role]:
            yield self.other_role
            raise RuntimeError('iterator failed')

        with patch('users.models.user._role.cache', fake_cache):
            with self.assertRaisesRegex(RuntimeError, 'iterator failed'):
                self.alice.system_roles.set(failing_roles(), clear=True)

        # clear() was rolled back atomically so the original binding remains intact.
        self.assertTrue(
            RoleBinding.objects_raw.filter(
                user=self.alice, role=self.role, scope='system',
            ).exists()
        )
        # Cache invalidation was still flushed for alice and untouched for bob.
        self.assertNotIn(alice_perm, fake_cache.store)
        self.assertNotIn(alice_org, fake_cache.store)
        self.assertIn(bob_perm, fake_cache.store)
        self.assertIn(bob_org, fake_cache.store)

    def test_deferred_invalidation_flushes_committed_delete_on_exception(self) -> None:
        self.assertFalse(transaction.get_connection().in_atomic_block)
        self.alice.system_roles.add(self.role)

        fake_cache = _InMemoryPatternCache()
        alice_perm, alice_org = self._populate_cache(fake_cache, self.alice, 'old')
        bob_perm, bob_org = self._populate_cache(fake_cache, self.bob, 'keep')

        with patch('users.models.user._role.cache', fake_cache):
            with self.assertRaisesRegex(RuntimeError, 'post-delete failure'):
                with defer_rbac_perms_cache_invalidation():
                    RoleBinding.objects.filter(
                        user=self.alice, role=self.role,
                    ).delete()
                    raise RuntimeError('post-delete failure')

        # Without an outer transaction, delete() already committed; cache must be cleared.
        self.assertFalse(
            RoleBinding.objects_raw.filter(
                user=self.alice, role=self.role,
            ).exists()
        )
        self.assertNotIn(alice_perm, fake_cache.store)
        self.assertNotIn(alice_org, fake_cache.store)
        self.assertIn(bob_perm, fake_cache.store)
        self.assertIn(bob_org, fake_cache.store)
