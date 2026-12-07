from uuid import uuid4

from rest_framework.test import APITestCase

from assets.models import Platform
from orgs.models import Organization
from rbac.builtin import BuiltinRole
from users.models import User


class AssetBulkCreateProtocolTests(APITestCase):
    def test_each_asset_keeps_its_protocol_and_port(self):
        user = User.objects.create(username='asset-bulk-admin')
        Organization.default().add_member(user, role=BuiltinRole.org_admin)
        self.client.force_authenticate(user)
        cases = (
            ('hosts', 'host', 'windows', 'rdp', 3389, '192.0.2.1'),
            ('directories', 'ds', 'windows_ad', 'rdp', 3389, '192.0.2.2'),
            ('webs', 'web', 'website', 'http', 80, 'https://example.test/'),
        )
        for resource, category, kind, protocol, default_port, address in cases:
            with self.subTest(resource=resource):
                platform = Platform.objects.create(name=f'Test {kind}', category=category, type=kind)
                platform.protocols.create(name=protocol, port=default_port, primary=True)
                assets = [
                    {
                        'id': str(uuid4()), 'name': f'{kind}-{port}', 'address': address,
                        'platform': platform.pk, 'protocols': [{'name': protocol, 'port': port}],
                    }
                    for port in (default_port, default_port + 1)
                ]
                url = f'/api/v1/assets/{resource}/'
                response = self.client.post(url, assets, format='json')
                self.assertEqual(response.status_code, 201, response.data)
                for asset in assets:
                    detail = self.client.get(f"{url}{asset['id']}/")
                    self.assertEqual(detail.status_code, 200, detail.data)
                    self.assertEqual(detail.data['protocols'], asset['protocols'])
