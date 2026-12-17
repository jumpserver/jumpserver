from django.test import SimpleTestCase
from django.urls import path, resolve
from rest_framework.test import APITestCase

from assets.models import Asset, Host, Platform
from jumpserver.views.schema import CustomSchemaGenerator
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


URL = '/api/v1/assets/assets/sync-platform-protocols/'


class SyncPlatformProtocolsTests(APITestCase):
    def setUp(self):
        org = Organization.default()
        user = User.objects.create(username='platform-admin')
        org.add_member(user, role=BuiltinRole.org_admin)
        self.client.force_authenticate(user)
        self.platform = Platform.objects.create(name='Sync platform', category='host', type='linux')
        self.platform.protocols.create(name='ssh', port=2222)
        with tmp_to_org(org):
            self.asset = self.create_asset('First host')

    def create_asset(self, name):
        asset = Asset.objects.create(name=name, address='192.0.2.10', platform=self.platform)
        asset.protocols.create(name='telnet', port=23)
        return asset

    def test_sync_replaces_asset_protocols_in_current_org(self):
        with tmp_to_org(Organization.default()):
            second = self.create_asset('Second host')
        with tmp_to_org(Organization.objects.create(name='Other org')):
            other = self.create_asset('Other host')

        response = self.client.post(URL, {'platform_id': self.platform.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.content, b'')
        for asset in (self.asset, second):
            self.assertEqual(list(asset.protocols.values_list('name', 'port')), [('ssh', 2222)])
        self.assertEqual(list(other.protocols.values_list('name', 'port')), [('telnet', 23)])

    def test_sync_preserves_both_ssh_ports_on_platform(self):
        self.platform.protocols.create(name='ssh', port=22)
        response = self.client.post(URL, {'platform_id': self.platform.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertCountEqual(self.asset.protocols.values_list('name', 'port'), [('ssh', 22), ('ssh', 2222)])

    def test_optional_svnc_keeps_selected_assets_and_custom_agent_ports(self):
        self.platform.protocols.create(name='svnc', port=5922)
        with tmp_to_org(Organization.default()):
            selected = self.create_asset('JumpVNC host')
            selected.protocols.create(name='svnc', port=15922)

        response = self.client.post(URL, {'platform_id': self.platform.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(self.asset.protocols.filter(name='svnc').exists())
        self.assertEqual(selected.protocols.get(name='svnc').port, 15922)

    def test_macos_platform_with_old_svnc_setting_only_syncs_ssh(self):
        self.platform.type = 'macos'
        self.platform.save(update_fields=['type'])
        self.platform.protocols.create(name='svnc', port=5922, default=True)
        self.asset.protocols.create(name='svnc', port=15922)

        response = self.client.post(URL, {'platform_id': self.platform.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(list(self.asset.protocols.values_list('name', 'port')), [('ssh', 2222)])

        created = self.client.post('/api/v1/assets/hosts/', {
            'name': 'macOS host', 'address': '192.0.2.13', 'nodes': [], 'platform': self.platform.pk,
        }, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        self.assertNotIn('svnc', [p['name'] for p in created.data['protocols']])

    def test_sync_assigns_explicit_svnc_defaults_and_preserves_custom_ports(self):
        with tmp_to_org(Organization.default()):
            selected = self.create_asset('Selected agent')
            selected.protocols.create(name='svnc', port=15922)
        svnc = self.platform.protocols.create(name='svnc', port=6922)
        for flag in ('primary', 'required', 'default'):
            with self.subTest(flag=flag):
                self.platform.protocols.filter(pk=svnc.pk).update(**{flag: True})
                response = self.client.post(URL, {'platform_id': self.platform.pk}, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.asset.protocols.get(name='svnc').port, 6922)
                self.assertEqual(selected.protocols.get(name='svnc').port, 15922)
                self.asset.protocols.filter(name='svnc').delete()
                self.platform.protocols.filter(pk=svnc.pk).update(**{flag: False})
        svnc.delete()
        response = self.client.post(URL, {'platform_id': self.platform.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(selected.protocols.filter(name='svnc').exists())

    def test_switch_honors_svnc_flags_and_removes_unsupported_endpoint(self):
        with tmp_to_org(Organization.default()):
            host = Host.objects.create(name='Switching host', address='192.0.2.11', platform=self.platform)
        url = f'/api/v1/assets/hosts/{host.pk}/'
        for flag in (None, 'primary', 'required', 'default'):
            with self.subTest(flag=flag):
                platform = Platform.objects.create(name=f'Platform {flag}', category='host', type='linux')
                flags = {flag: True} if flag else {}
                platform.protocols.create(name='svnc', port=6922, **flags)
                created = self.client.post('/api/v1/assets/hosts/', {
                    'name': f'Created {flag}', 'address': '192.0.2.12', 'nodes': [], 'platform': platform.pk,
                }, format='json')
                self.assertEqual(created.status_code, 201, created.content)
                self.assertEqual([p['port'] for p in created.data['protocols']], [6922] if flag else [])
                response = self.client.patch(url, {'platform': platform.pk}, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(list(host.protocols.filter(name='svnc').values_list('port', flat=True)),
                                 [6922] if flag else [])
                host.protocols.update_or_create(name='svnc', defaults={'port': 15922})
                selected = Platform.objects.create(name=f'Selected {flag}', category='host', type='linux')
                selected.protocols.create(name='svnc', port=8922, **flags)
                response = self.client.patch(url, {'platform': selected.pk}, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(host.protocols.get(name='svnc').port, 15922)
                response = self.client.patch(url, {'platform': self.platform.pk}, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertFalse(host.protocols.filter(name='svnc').exists())

    def test_invalid_input_and_unknown_platform_preserve_protocols(self):
        for body in ({}, {'platform': self.platform.pk}, {'platform_id': None},
                     {'platform_id': 'abc'}, {'platform_id': {'id': self.platform.pk}}):
            with self.subTest(body=body):
                response = self.client.post(URL, body, format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn('platform_id', response.json())

        response = self.client.post(URL, {'platform_id': self.platform.pk + 1000}, format='json')
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(list(self.asset.protocols.values_list('name', 'port')), [('telnet', 23)])


class SyncPlatformProtocolsSchemaTests(SimpleTestCase):
    def test_generated_request_and_response(self):
        patterns = [path(URL.lstrip('/'), resolve(URL).func)]
        schema = CustomSchemaGenerator(patterns=patterns).get_schema(public=True)
        operation = schema['paths'][URL]['post']
        body = operation['requestBody']
        self.assertTrue(body['required'])
        ref = body['content']['application/json']['schema']['$ref']
        fields = schema['components']['schemas'][ref.rsplit('/', 1)[-1]]
        self.assertEqual(fields['required'], ['platform_id'])
        self.assertEqual(set(fields['properties']), {'platform_id'})
        self.assertEqual(fields['properties']['platform_id']['type'], 'integer')
        self.assertNotIn('content', operation['responses']['200'])
