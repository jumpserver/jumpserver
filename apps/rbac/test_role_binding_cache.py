from unittest.mock import patch

from django.test import TestCase

from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.models import (
    OrgRoleBinding, Permission, Role, RoleBinding, SystemRoleBinding,
)
from users.models import User


class RoleBindingCacheInvalidationTests(TestCase):
    def setUp(self) -> None:
        self.alice = User.objects.create(username='cache-alice')
        self.bob = User.objects.create(username='cache-bob')
        self.role = Role.objects.create(name='cache-role', scope='system')

    def perm_cache_pattern(self, user: User) -> str:
        return User.PERM_CACHE_KEY.format(user.id, '*')

    def perm_org_key(self, user: User) -> str:
        return User.PERM_ORG_KEY.format(user.id)

    def delete_patterns(self, cache) -> list[str]:
        return [call.args[0] for call in cache.delete_pattern.call_args_list]

    def delete_keys(self, cache) -> list[str]:
        return [call.args[0] for call in cache.delete.call_args_list]

    def assert_cache_expired_only_for(self, cache, *users: User) -> None:
        self.assertCountEqual(
            self.delete_patterns(cache),
            [self.perm_cache_pattern(user) for user in users],
        )
        self.assertCountEqual(
            self.delete_keys(cache),
            [self.perm_org_key(user) for user in users],
        )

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

            bound_role.permissions.set(permissions[1:])

            patterns = self.delete_patterns(cache)
            self.assertEqual(set(patterns), {
                self.perm_cache_pattern(self.alice),
                self.perm_cache_pattern(self.bob),
            })
            self.assertEqual(cache.delete.call_count, len(patterns))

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
