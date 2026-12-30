from django.urls import reverse
from rest_framework.test import APITestCase

from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.models import OrgRoleBinding, Role, SystemRoleBinding
from users.models import User


class RoleMemberTests(APITestCase):
    def setUp(self) -> None:
        Organization.expire_orgs_mapping()
        self.addCleanup(Organization.expire_orgs_mapping)
        org = Organization.default()
        self.enterContext(tmp_to_org(org))
        admin = User.objects.create(username='role-members-admin', is_superuser=True)
        self.client.force_authenticate(admin)
        self.client.credentials(HTTP_X_JMS_ORG=str(org.pk))

    def assert_members(self, role: Role, *members: User) -> None:
        for route in ('role', f'{role.scope}-role'):
            with self.subTest(route=route, count=len(members)):
                url = reverse(f'api-rbac:{route}-users', args=[role.pk])
                response = self.client.get(url, {'limit': 10})
                self.assertEqual(response.status_code, 200)
                page = response.json()
                self.assertEqual(page['count'], len(members))
                self.assertCountEqual(
                    [row['id'] for row in page['results']], [str(user.pk) for user in members],
                )

    def test_system_role_members_follow_bindings(self) -> None:
        role = Role.objects.create(name='test-system-role', scope=Role.Scope.system)
        member = User.objects.create(username='inactive-member', is_active=False)
        self.assert_members(role)
        binding = SystemRoleBinding.objects.create(role=role, user=member)
        self.assert_members(role, member)
        binding.delete()
        self.assert_members(role)

    def test_org_role_members(self) -> None:
        role = Role.objects.create(name='test-org-role', scope=Role.Scope.org)
        member = User.objects.create(username='org-member')
        OrgRoleBinding.objects.create(role=role, user=member)
        self.assert_members(role, member)

    def test_unpaginated_members_with_explicit_json_format(self) -> None:
        role = Role.objects.create(name='test-json-role', scope=Role.Scope.system)
        member = User.objects.create(username='json-member', name='JSON Member')
        SystemRoleBinding.objects.create(role=role, user=member)

        url = reverse('api-rbac:role-users', args=[role.pk])
        response = self.client.get(url, {'format': 'json'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [
            {'id': str(member.pk), 'name': member.name, 'username': member.username},
        ])

    def test_role_list_includes_member_count(self) -> None:
        role = Role.objects.create(name='test-count-role', scope=Role.Scope.system)
        member = User.objects.create(username='counted-member')
        SystemRoleBinding.objects.create(role=role, user=member)

        url = reverse('api-rbac:role-list')
        response = self.client.get(url, {'name': role.name, 'limit': 10})
        self.assertEqual(response.status_code, 200)
        rows = response.json()['results']
        self.assertEqual([(row['id'], row['users_amount']) for row in rows], [(str(role.pk), 1)])
