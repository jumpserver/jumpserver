from rest_framework.test import APITestCase

from assets.models import Database, Platform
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
