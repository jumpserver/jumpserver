from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APITestCase

from assets.models import Asset, Host, Platform
from labels.models import Label, LabeledResource
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from rbac.models import ContentType
from users.models import User, UserGroup


class ApiRegressionTests(APITestCase):
    def setUp(self):
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        admin = User.objects.create(username='api-test-admin')
        admin.system_roles.add(BuiltinRole.system_admin.get_role())
        self.client.force_authenticate(admin)
        self.client.credentials(HTTP_X_JMS_ORG=str(self.org.pk))

    def test_unbinding_label_preserves_host_and_other_bindings(self):
        platform = Platform.objects.create(name='Host test', category='host', type='linux')
        host = Host.objects.create(name='test-host', address='192.0.2.1', platform=platform, is_active=False)
        ct = ContentType.objects.get_for_model(Asset)
        labels = [Label.objects.create(name='test', value=v) for v in ('one', 'two')]
        for label in labels:
            LabeledResource.objects.create(label=label, res_type=ct, res_id=str(host.pk))
        url = f'/api/v1/labels/labels/{labels[0].pk}/resource-types/{ct.pk}/resources/{host.pk}/'
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.get(f'/api/v1/assets/hosts/{host.pk}/').status_code, 200)
        self.assertEqual(LabeledResource.objects.get(res_id=host.pk).label, labels[1])

    def test_group_add_all_is_repeatable(self):
        group = UserGroup.objects.create(name='test-group')
        first = User.objects.create(username='test-first')
        second = User.objects.create(username='test-second')
        self.org.add_member(first)
        self.org.add_member(second)
        group.users.add(first)
        url = f'/api/v1/users/groups/{group.pk}/add-all-users/'
        for _ in range(2):
            self.assertEqual(self.client.post(url, {}, format='json').status_code, 200)
            self.assertCountEqual(group.users.all(), User.get_org_users(org=self.org))

    def test_bulk_email_errors_identify_both_rows(self):
        url = '/api/v1/users/users/'
        rows = [
            {'name': 'First', 'username': 'test-first', 'email': 'Same@example.org'},
            {'name': 'Second', 'username': 'test-second', 'email': 'same@example.org'},
        ]
        response = self.client.post(url, rows, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual([set(row) for row in response.data], [{'email'}, {'email'}])
        original_emails = {}
        for row in rows:
            user = User.objects.create(username=row['username'])
            original_emails[user.pk] = user.email
            self.org.add_member(user)
            row['id'] = str(user.pk)
        ids = ','.join(row['id'] for row in rows)
        response = self.client.patch(f'{url}?id__in={ids}', rows, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual([set(row) for row in response.data], [{'email'}, {'email'}])
        for pk, email in original_emails.items():
            self.assertEqual(User.objects.get(pk=pk).email, email)

    def test_standalone_protocol_requires_platform(self):
        platform = Platform.objects.create(name='SFTP test', category='host', type='linux')
        url = '/api/v1/assets/protocol-settings/'
        data = {'name': 'sftp', 'port': 22, 'setting': {'sftp_home': '/tmp'}}
        for payload in (data, {**data, 'platform': 'invalid'}):
            response = self.client.post(url, payload, format='json')
            self.assertEqual(response.status_code, 400)
            self.assertIn('platform', response.data)
        response = self.client.post(url, {**data, 'platform': platform.pk}, format='json')
        self.assertEqual(response.status_code, 201)
        protocol = platform.protocols.get()
        self.assertEqual((protocol.name, protocol.port, protocol.setting), ('sftp', 22, data['setting']))

    @override_settings(XPACK_LICENSE_IS_VALID=True)
    def test_engine_detail_matches_list(self):
        url = '/api/v1/accounts/account-check-engines/'
        engine = self.client.get(url, {'limit': 1}).data['results'][0]
        response = self.client.get(f"{url}{engine['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, engine)
        self.assertEqual(self.client.get(f'{url}{uuid4()}/').status_code, 404)

    def test_options_without_serializer(self):
        for url in ('/api/v1/notifications/templates/', '/api/v1/terminal/components/metrics/'):
            with self.subTest(url=url):
                response = self.client.options(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Allow'], 'GET, HEAD, OPTIONS')
