from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from orgs.models import Organization
from orgs.utils import tmp_to_root_org
from rbac.builtin import BuiltinRole
from users.models import User, UserGroup


@override_settings(XPACK_ENABLED=True)
class UserGroupRelationTests(APITestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_root_org())
        self.addCleanup(Organization.expire_orgs_mapping)
        self.org_a, self.org_b = Organization.objects.bulk_create([
            Organization(name='Group org A'), Organization(name='Group org B'),
        ])
        self.admin_a = User.objects.create(username='group-admin-a')
        self.admin_b = User.objects.create(username='group-admin-b')
        self.member = User.objects.create(username='group-member')
        self.org_a.add_member(self.admin_a, role=BuiltinRole.org_admin)
        self.org_b.add_member(self.admin_b, role=BuiltinRole.org_admin)

        # The same user can belong to identically named groups in both organizations.
        self.org_a.add_member(self.member)
        self.org_b.add_member(self.member)
        self.group_a, self.group_b = UserGroup.objects.bulk_create([
            UserGroup(name='Support', org_id=str(org.pk)) for org in (self.org_a, self.org_b)
        ])
        relations = User.groups.through.objects
        self.local = relations.create(user=self.member, usergroup=self.group_a)
        self.foreign = relations.create(user=self.member, usergroup=self.group_b)
        self.list_url = reverse('api-users:users-groups-relation-list')
        self.local_url = reverse('api-users:users-groups-relation-detail', args=[self.local.pk])
        self.foreign_url = reverse('api-users:users-groups-relation-detail', args=[self.foreign.pk])
        self.client.force_authenticate(self.admin_a)
        self.client.credentials(HTTP_X_JMS_ORG=str(self.org_a.pk))

    def test_list_only_includes_current_organization(self) -> None:
        response = self.client.get(self.list_url, {'limit': 10})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data['results']], [self.local.pk])

        response = self.client.get(self.list_url, {'usergroup': str(self.group_b.pk)})
        self.assertEqual(response.status_code, 400)

    def test_other_organization_membership_is_hidden(self) -> None:
        self.assertEqual(self.client.get(self.foreign_url).status_code, 404)

    def test_other_organization_membership_cannot_be_removed(self) -> None:
        self.assertEqual(self.client.delete(self.foreign_url).status_code, 404)

        self.client.force_authenticate(self.admin_b)
        self.client.credentials(HTTP_X_JMS_ORG=str(self.org_b.pk))
        response = self.client.get(self.foreign_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.foreign.pk)
        self.assertTrue(User.objects.filter(pk=self.member.pk, groups=self.group_b).exists())

    def test_bulk_delete_cannot_remove_other_organization_membership(self) -> None:
        response = self.client.delete(f'{self.list_url}?id={self.foreign.pk}')
        self.assertEqual(response.status_code, 400)
        self.assertTrue(User.groups.through.objects.filter(pk=self.foreign.pk).exists())

    def test_cannot_create_membership_in_another_organization(self) -> None:
        response = self.client.post(self.list_url, {
            'user': str(self.admin_a.pk), 'usergroup': str(self.group_b.pk),
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(pk=self.admin_a.pk, groups=self.group_b).exists())

    def test_admin_can_read_and_remove_local_membership(self) -> None:
        self.assertEqual(self.client.get(self.local_url).status_code, 200)
        self.assertEqual(self.client.delete(self.local_url).status_code, 204)
        self.assertFalse(User.objects.filter(pk=self.member.pk, groups=self.group_a).exists())
        self.assertTrue(User.objects.filter(pk=self.member.pk, groups=self.group_b).exists())

    def test_root_organization_can_see_both_memberships(self) -> None:
        admin = User.objects.create(username='group-system-admin')
        admin.system_roles.add_role_system_admin()
        self.client.force_authenticate(admin)
        self.client.credentials(HTTP_X_JMS_ORG=Organization.ROOT_ID)
        response = self.client.get(self.list_url, {'user': str(self.member.pk), 'limit': 10})
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            [row['id'] for row in response.data['results']], [self.local.pk, self.foreign.pk]
        )
