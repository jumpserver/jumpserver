from uuid import uuid4

from rest_framework.test import APITestCase

from assets.models import Database, Host, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


class DatabaseBulkUpdateTests(APITestCase):
    def setUp(self):
        org = Organization.default()
        user = User.objects.create(username='database-admin')
        org.add_member(user, role=BuiltinRole.org_admin)
        self.client.force_authenticate(user)
        with tmp_to_org(org):
            mysql = Platform.objects.create(name='Test MySQL', category='database', type='mysql')
            postgres = Platform.objects.create(name='Test PostgreSQL', category='database', type='postgresql')
            self.mysql = Database.objects.create(name='mysql', platform=mysql, address='192.0.2.1')
            self.postgres = Database.objects.create(
                name='postgres', platform=postgres, address='192.0.2.2', db_name='app'
            )
            self.control = Database.objects.create(name='control', platform=mysql, address='192.0.2.3')
        self.url = f'/api/v1/assets/databases/?ids={self.mysql.pk},{self.postgres.pk}&limit=100'

    def test_bulk_rename_only_updates_selected_databases(self):
        response = self.client.patch(self.url, [
            {'id': str(self.mysql.pk), 'name': 'renamed-mysql'},
            {'id': str(self.postgres.pk), 'name': 'renamed-postgres'},
        ], format='json')
        self.assertEqual(response.status_code, 200, response.data)
        for asset, expected in ((self.mysql, 'renamed-mysql'), (self.postgres, 'renamed-postgres'),
                                (self.control, 'control')):
            asset.refresh_from_db()
            self.assertEqual(asset.name, expected)

    def test_blank_database_name_is_validated_per_platform(self):
        response = self.client.patch(self.url, [
            {'id': str(self.mysql.pk), 'db_name': ''},
            {'id': str(self.postgres.pk), 'db_name': ''},
        ], format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data[0], {})
        self.assertIn('db_name', response.data[1])
        self.postgres.refresh_from_db()
        self.assertEqual(self.postgres.db_name, 'app')

    def test_bulk_create_requires_database_name_only_for_postgres(self):
        response = self.client.post('/api/v1/assets/databases/', [
            {'name': 'new-mysql', 'address': '192.0.2.4', 'platform': self.mysql.platform_id},
            {'name': 'new-postgres', 'address': '192.0.2.5', 'platform': self.postgres.platform_id},
        ], format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data[0], {})
        self.assertEqual(response.data[1]['db_name'][0].code, 'required')

    def test_bulk_create_preserves_each_database_protocol(self):
        self.mysql.platform.protocols.create(name='mysql', port=3306, primary=True)
        url = '/api/v1/assets/databases/'
        assets = [
            {
                'id': str(uuid4()), 'name': f'mysql-{port}', 'address': '192.0.2.4',
                'platform': self.mysql.platform_id, 'protocols': [{'name': 'mysql', 'port': port}],
            }
            for port in (33061, 33062)
        ]
        response = self.client.post(url, assets, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        for asset in assets:
            detail = self.client.get(f"{url}{asset['id']}/")
            self.assertEqual(detail.status_code, 200, detail.data)
            self.assertEqual(detail.data['protocols'], asset['protocols'])

    def test_create_rejects_name_taken_by_host_in_same_org(self) -> None:
        with tmp_to_org(Organization.default()):
            linux = Platform.objects.create(name='Test Linux', category='host', type='linux')
            host = Host.objects.create(name='shared-name', platform=linux, address='192.0.2.4')

        response = self.client.post('/api/v1/assets/databases/', {
            'name': host.name, 'address': '192.0.2.5', 'platform': self.mysql.platform.pk,
        }, format='json')
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn('name', response.data)

    def test_single_create_keeps_multiple_ports_for_the_same_protocol(self):
        self.mysql.platform.protocols.create(name='mysql', port=3306, primary=True)
        protocols = [{'name': 'mysql', 'port': port} for port in (33061, 33062)]
        url = '/api/v1/assets/databases/'
        response = self.client.post(url, {
            'name': 'multi-port', 'address': '192.0.2.5',
            'platform': self.mysql.platform_id, 'protocols': protocols,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        detail = self.client.get(f"{url}{response.data['id']}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertCountEqual(detail.data['protocols'], protocols)
