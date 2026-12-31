from rest_framework.test import APITestCase

from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.models import Permission, Role
from users.models import User


class PermissionTreeTests(APITestCase):
    url = '/api/v1/rbac/permissions/tree/'

    def setUp(self):
        Organization.expire_orgs_mapping()
        self.addCleanup(Organization.expire_orgs_mapping)
        self.enterContext(tmp_to_org(Organization.default()))
        self.client.credentials(HTTP_X_JMS_ORG=Organization.DEFAULT_ID)
        user = User.objects.create(username='permission-reader')
        role = Role.objects.create(name='Permission reader', scope=Role.Scope.system)
        role.permissions.add(Permission.objects.get(content_type__app_label='rbac', codename='view_permission'))
        user.system_roles.add(role)
        self.client.force_authenticate(user)

    def test_view_permission_allows_generic_and_role_trees(self):
        for scope in Role.Scope.values:
            with self.subTest(scope=scope):
                response = self.client.get(self.url, {'scope': scope})
                self.assertEqual(response.status_code, 200)
                titles = {node['title'] for node in response.json() if not node['isParent']}
                self.assertIn('rbac.view_permission', titles)
                self.assertEqual('rbac.view_systemrole' in titles, scope == Role.Scope.system)

                role = Role.objects.create(name=f'{scope}-role', scope=scope)
                url = f'/api/v1/rbac/{scope}-roles/{role.pk}/permissions/tree/'
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_role_determines_scope(self):
        role = Role.objects.create(name='Org reader', scope=Role.Scope.org)
        response = self.client.get(self.url, {'role': role.pk, 'scope': 'system', 'format': 'json'})
        self.assertEqual(response.status_code, 200)
        titles = {node['title'] for node in response.json() if not node['isParent']}
        self.assertIn('rbac.view_permission', titles)
        self.assertNotIn('rbac.view_systemrole', titles)

    def test_invalid_scope_and_role(self):
        self.assertEqual(self.client.get(self.url, {'scope': 'invalid'}).status_code, 400)
        self.assertEqual(self.client.get(self.url, {'role': 'invalid'}).status_code, 404)

    def test_access_is_checked_before_role_lookup(self):
        self.client.force_authenticate(User.objects.create(username='no-permission'))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(self.url, {'role': 'invalid'}).status_code, 403)
