from unittest.mock import call, patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings

from common.local import thread_local
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.const import Scope
from rbac.models import Role, RoleBinding
from users.models import User


@override_settings(XPACK_LICENSE_IS_VALID=False)
class PermissionCacheTests(SimpleTestCase):
    def setUp(self) -> None:
        self.user = User(username='reader')
        self.first = Organization(id=str(uuid4()), name='First')
        self.second = Organization(id=str(uuid4()), name='Second')
        self.enterContext(patch.object(Organization, 'orgs_mapping', {
            str(org.pk): org for org in (self.first, self.second)
        }))
        self.enterContext(patch.object(thread_local, 'current_org_id', self.first.pk, create=True))
        self.cache = self.enterContext(patch('users.models.user._role.cache'))
        self.cache.get.return_value = None
        self.resolve = self.enterContext(patch.object(
            RoleBinding, 'get_user_perms', return_value=['assets.view_asset'],
        ))

    def test_cold_and_warm_cache_store_permissions_without_role_queries(self) -> None:
        key = User.PERM_CACHE_KEY.format(self.user.pk, self.first.pk)
        self.assertEqual(self.user.perms, ['assets.view_asset'])
        self.cache.set.assert_called_once_with(key, {'perms': ['assets.view_asset'], 'licensed': False}, 3600)
        self.cache.get.return_value = self.cache.set.call_args.args[1]
        fresh = User(id=self.user.pk)
        self.assertEqual(fresh.perms, self.user.perms)
        self.assertEqual(self.cache.get.call_args_list, [call(key), call(key)])
        self.resolve.assert_called_once_with(self.user)

    def test_entries_remain_separate_across_org_switches(self) -> None:
        first_key = User.PERM_CACHE_KEY.format(self.user.pk, self.first.pk)
        second_key = User.PERM_CACHE_KEY.format(self.user.pk, self.second.pk)
        self.cache.get.side_effect = {
            first_key: {'perms': ['assets.view_asset'], 'licensed': False},
            second_key: {'perms': [], 'licensed': False},
        }.get
        original = self.user.perms
        self.assertEqual(original, ['assets.view_asset'])
        with tmp_to_org(self.second):
            self.assertEqual(self.user.perms, [])
            self.assertEqual(self.user.cached_role_and_perms['perms'], [])
        self.assertIs(self.user.perms, original)
        self.assertEqual(self.cache.get.call_args_list, [call(first_key), call(second_key)])
        self.cache.set.assert_not_called()
        self.resolve.assert_not_called()

    def test_license_changes_invalidate_local_and_shared_permissions(self) -> None:
        self.cache.get.return_value = {'perms': ['notifications.view_webhook']}
        self.assertEqual(self.user.perms, ['assets.view_asset'])
        self.cache.get.return_value = self.cache.set.call_args.args[1]
        with override_settings(XPACK_LICENSE_IS_VALID=True):
            self.resolve.return_value = ['notifications.view_webhook']
            self.assertEqual(self.user.perms, ['notifications.view_webhook'])
            self.assertEqual(User(id=self.user.pk).perms, ['notifications.view_webhook'])
        self.resolve.return_value = []
        self.assertEqual(self.user.perms, [])

    def test_user_expiry_also_clears_local_org_entries(self) -> None:
        self.assertTrue(self.user.perms)
        with tmp_to_org(self.second):
            self.assertTrue(self.user.perms)
        self.resolve.return_value = []
        self.user.expire_rbac_perms_cache()
        self.cache.delete_pattern.assert_called_once_with(User.PERM_CACHE_KEY.format(self.user.pk, '*'))
        self.cache.delete.assert_called_once_with(User.PERM_ORG_KEY.format(self.user.pk))
        self.assertEqual(self.user.perms, [])
        with tmp_to_org(self.second):
            self.assertEqual(self.user.perms, [])
        self.assertEqual(self.resolve.call_count, 4)


@override_settings(XPACK_ENABLED=True)
class PermissionOrganizationTests(TestCase):
    def setUp(self) -> None:
        self.user = User(username='rbac-query-user', name='Reader', email='rbac-query@example.invalid')
        User.objects.bulk_create([self.user])
        self.orgs = [Organization(name=f'RBAC query {i}') for i in range(5)]
        Organization.objects.bulk_create(self.orgs)
        self.enterContext(patch.object(Organization, 'orgs_mapping', {str(org.pk): org for org in self.orgs}))
        self.enterContext(patch.object(thread_local, 'current_org_id', self.orgs[0].pk, create=True))
        self.role = Role(name='Query reader', scope=Scope.org)
        Role.objects.bulk_create([self.role])
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=self.user, org=org, role=self.role, scope=Scope.org)
            for org in self.orgs[:-1]
        ])
        self.roles = self.enterContext(patch.object(Role, 'get_roles_by_perm', return_value=[self.role]))
        self.enterContext(patch.object(User, 'has_perm', return_value=False))

    def test_org_scoped_permissions_use_one_binding_and_one_org_query(self) -> None:
        other = User(username='rbac-query-other', name='Other', email='rbac-other@example.invalid')
        User.objects.bulk_create([other])
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=other, org=self.orgs[-1], role=self.role, scope=Scope.org),
        ])
        with self.assertNumQueries(2):
            orgs = RoleBinding.get_user_has_the_perm_orgs('rbac.view_console', self.user)
            self.assertCountEqual(orgs, self.orgs[:-1])

    def test_system_workbench_permission_still_requires_membership(self) -> None:
        system = Role(name='Query system reader', scope=Scope.system)
        Role.objects.bulk_create([system])
        RoleBinding.objects_raw.bulk_create([RoleBinding(user=self.user, role=system, scope=Scope.system)])
        self.roles.return_value = [system]
        workbench = RoleBinding.get_user_has_the_perm_orgs('rbac.view_workbench', self.user)
        self.assertCountEqual(workbench, self.orgs[:-1])
        console = RoleBinding.get_user_has_the_perm_orgs('rbac.view_console', self.user)
        self.assertIn(self.orgs[-1], console)
