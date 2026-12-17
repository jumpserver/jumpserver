from typing import Any

from rest_framework.test import APITestCase

from assets.models import Platform, PlatformProtocol
from rbac.models import Permission, Role
from users.models import User


class RDPLoadBalanceInfoSerializerTests(APITestCase):
    platforms_url = '/api/v1/assets/platforms/'
    protocols_url = '/api/v1/assets/protocol-settings/'

    client: Any

    def setUp(self):
        user = User.objects.create(username='platform-admin')
        role = Role.objects.create(name='platform-admin')
        perms = Permission.objects.filter(
            content_type__app_label='assets',
            codename__in=('add_platform', 'change_platform', 'view_platform'),
        )
        role.permissions.add(*perms)
        user.system_roles.add(role)
        self.client.force_authenticate(user)
        self.platform = Platform.objects.create(name='RDS-Windows', category='host', type='windows')

    def test_rdp_protocol_options_expose_load_balance_info_metadata(self):
        response = self.client.options(self.protocols_url + '?name=rdp')
        self.assertEqual(response.status_code, 200, response.content)
        setting_children = response.data['actions']['POST']['setting']['children']
        self.assertIn('load_balance_info', setting_children)
        field_meta = setting_children['load_balance_info']
        self.assertFalse(field_meta['required'])
        self.assertEqual(field_meta['default'], '')

    def test_accepts_valid_tokens_and_strips_rdp_option_prefix(self):
        for raw, expected in (
            ('', ''),
            ('   ', ''),
            ('loadbalanceinfo:s:   ', ''),
            (
                'tsv://MS Terminal Services Plugin.1.RDS-Lab',
                'tsv://MS Terminal Services Plugin.1.RDS-Lab',
            ),
            (
                '  LOADBALANCEINFO:S: tsv://MS Terminal Services Plugin.1.办公桌面  ',
                'tsv://MS Terminal Services Plugin.1.办公桌面',
            ),
            (
                'Cookie: msts=2134026432.15629.0000',
                'Cookie: msts=2134026432.15629.0000',
            ),
            (
                'mth://localhost/b47b47c1-b81e-4dfa-ac1b-a8a195d43f26',
                'mth://localhost/b47b47c1-b81e-4dfa-ac1b-a8a195d43f26',
            ),
        ):
            with self.subTest(raw=raw):
                response = self.client.patch(
                    f'{self.platforms_url}{self.platform.pk}/',
                    {
                        'protocols': [
                            {
                                'name': 'rdp',
                                'port': 3389,
                                'primary': True,
                                'setting': {'load_balance_info': raw},
                            }
                        ]
                    },
                    format='json',
                )
                self.assertEqual(response.status_code, 200, response.content)
                protocol = PlatformProtocol.objects.get(platform=self.platform, name='rdp')
                self.assertEqual(protocol.setting['load_balance_info'], expected)

    def test_rejects_invalid_load_balance_info_on_nested_and_direct_endpoints(self):
        rdp_protocol = self.platform.protocols.create(name='rdp', port=3389, primary=True)
        invalid_values = (
            'tsv://MS Terminal Services Plugin.1.RDS-Lab\nalternate shell:s:cmd.exe',
            'tsv://MS Terminal Services Plugin.1.RDS-Lab\r',
            'tsv://MS Terminal Services Plugin.1.RDS-Lab\t1',
            'RDS-Lab',
            'tsv://',
            'mth://',
            'Cookie: msts=',
            'tsv://' + 'a' * 4091,
            123,
            ['tsv://RDS-Lab'],
            None,
        )
        for bad_value in invalid_values:
            with self.subTest(endpoint='platforms', value=bad_value):
                response = self.client.patch(
                    f'{self.platforms_url}{self.platform.pk}/',
                    {
                        'protocols': [
                            {
                                'name': 'rdp',
                                'port': 3389,
                                'primary': True,
                                'setting': {'load_balance_info': bad_value},
                            }
                        ]
                    },
                    format='json',
                )
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn('protocols', response.data)

            with self.subTest(endpoint='protocol-settings', value=bad_value):
                response = self.client.patch(
                    f'{self.protocols_url}{rdp_protocol.pk}/?name=rdp',
                    {'setting': {'load_balance_info': bad_value}},
                    format='json',
                )
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn('load_balance_info', response.data.get('setting', {}))
