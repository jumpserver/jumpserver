from django.db import transaction
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from orgs.models import Organization
from orgs.utils import tmp_to_root_org
from rbac.builtin import BuiltinRole
from users.models import User, UserGroup


@override_settings(XPACK_ENABLED=True)
class UserGroupMembershipTests(APITestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_root_org())
        self.addCleanup(Organization.expire_orgs_mapping)
        org, = Organization.objects.bulk_create([Organization(name='Group members org')])
        self.admin, self.member = User.objects.bulk_create([
            User(username='group-editor'), User(username='group-member'),
        ])
        org.add_member(self.admin, role=BuiltinRole.org_admin)
        org.add_member(self.member)
        self.group, = UserGroup.objects.bulk_create([UserGroup(name='Support', org_id=str(org.pk))])
        self.member.groups.add(self.group)
        self.list_url = reverse('api-users:user-group-list')
        self.url = reverse('api-users:user-group-detail', args=[self.group.pk])
        self.client.force_authenticate(self.admin)
        self.client.credentials(HTTP_X_JMS_ORG=str(org.pk))

    def assert_members(self, *members: User) -> None:
        group = self.client.get(self.url)
        self.assertEqual(group.status_code, 200)
        self.assertCountEqual(
            [user['id'] for user in group.json()['users']], [str(user.pk) for user in members],
        )
        user = self.client.get(reverse('api-users:user-detail', args=[self.member.pk]))
        self.assertEqual(user.status_code, 200)
        group_ids = [item['id'] for item in user.json()['groups']]
        self.assertEqual(str(self.group.pk) in group_ids, self.member in members)

    def test_patch_empty_object_does_not_clear_members(self) -> None:
        response = self.client.patch(self.url, {'users': {}}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['users'][0].code, 'not_a_list')
        self.assert_members(self.member)

    def test_patch_rejects_non_arrays_without_changing_group_or_members(self) -> None:
        for value in ({str(self.admin.pk): True}, 'invalid', True, 123, None):
            with self.subTest(users=value), transaction.atomic():
                response = self.client.patch(
                    self.url, {'users': value, 'name': 'Renamed'}, format='json',
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data['users'][0].code, 'not_a_list')
                self.assertTrue(UserGroup.objects.filter(pk=self.group.pk, name='Support').exists())
                self.assert_members(self.member)

    def test_patch_without_users_keeps_members(self) -> None:
        response = self.client.patch(self.url, {'name': 'Renamed'}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['name'], 'Renamed')
        self.assert_members(self.member)

    def test_patch_empty_array_clears_members(self) -> None:
        response = self.client.patch(self.url, {'users': []}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assert_members()

    def test_patch_accepts_user_ids_and_objects(self) -> None:
        response = self.client.patch(self.url, {'users': [str(self.admin.pk)]}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assert_members(self.admin)
        response = self.client.patch(self.url, {'users': [{'id': str(self.member.pk)}]}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assert_members(self.member)

    def test_multipart_patch_accepts_repeated_users(self) -> None:
        response = self.client.patch(self.url, {
            'users': [str(self.member.pk), str(self.admin.pk)],
        }, format='multipart')
        self.assertEqual(response.status_code, 200)
        self.assert_members(self.member, self.admin)

    def test_bulk_patch_rejects_empty_object(self) -> None:
        response = self.client.patch(self.list_url, [
            {'id': str(self.group.pk), 'users': {}},
        ], format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data[0]['users'][0].code, 'not_a_list')
        self.assert_members(self.member)

    def test_create_and_full_update_reject_empty_object(self) -> None:
        payload = {'name': 'New group', 'users': {}}
        for method, url in ((self.client.post, self.list_url), (self.client.put, self.url)):
            with self.subTest(method=method.__name__), transaction.atomic():
                response = method(url, payload, format='json')
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data['users'][0].code, 'not_a_list')
                self.assertFalse(UserGroup.objects.filter(name='New group').exists())
                self.assert_members(self.member)
