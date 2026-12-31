from itertools import product

from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from assets.const import AllTypes
from assets.models import Platform, PlatformProtocol
from assets.serializers.platform import PlatformProtocolSerializer
from authentication.serializers.connect_token_secret import _ConnectionTokenPlatformSerializer
from rbac.models import Permission, Role
from users.models import User


class KubernetesProtocolTests(SimpleTestCase):
    def test_legacy_protocol_keeps_its_behavior_without_changing_stored_settings(self) -> None:
        protocol = PlatformProtocol(name='k8s', port=443, setting={'namespace': 'dev'})
        self.assertEqual(PlatformProtocolSerializer(protocol).data['setting'], {
            'namespace': 'dev', 'allow_invalid_cert': True,
        })
        self.assertEqual(protocol.setting, {'namespace': 'dev'})

    def test_namespace_patch_preserves_verification_setting(self) -> None:
        for setting, expected in (({}, True), ({'allow_invalid_cert': False}, False)):
            protocol = PlatformProtocol(name='k8s', port=443, setting=setting)
            serializer = PlatformProtocolSerializer(protocol, data={'setting': {'namespace': 'dev'}}, partial=True)
            serializer.is_valid(raise_exception=True)
            self.assertEqual(serializer.validated_data['setting'], {'namespace': 'dev', 'allow_invalid_cert': expected})

    def test_new_protocol_allows_invalid_certificates_by_default(self) -> None:
        defaults = AllTypes.get_constraints('cloud', 'k8s')['protocols'][0]['setting']
        self.assertIs(defaults['allow_invalid_cert'], True)
        for setting, expected in (({}, True), ({'allow_invalid_cert': False}, False)):
            serializer = PlatformProtocolSerializer(data={'name': 'k8s', 'port': 443, 'setting': setting})
            serializer.is_valid(raise_exception=True)
            self.assertIs(serializer.validated_data['setting']['allow_invalid_cert'], expected)
        invalid = PlatformProtocolSerializer(data={'name': 'k8s', 'setting': {'allow_invalid_cert': 'invalid'}})
        self.assertFalse(invalid.is_valid())


class PlatformProtocolCreateTests(APITestCase):
    url = '/api/v1/assets/protocol-settings/'

    def setUp(self):
        self.platform = Platform.objects.create(name='Protocol test platform', category='host', type='linux')
        self.payload = {'platform': self.platform.pk, 'name': 'ssh', 'port': 2200}

    def sign_in_with(self, codename):
        user = User.objects.create(username=codename)
        role = Role.objects.create(name=codename)
        role.permissions.add(Permission.objects.get(content_type__app_label='assets', codename=codename))
        user.system_roles.add(role)
        self.client.force_authenticate(user)

    def test_editor_can_create_protocol_on_existing_platform(self):
        self.sign_in_with('change_platform')
        response = self.client.post(self.url + '?format=json', self.payload, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data['platform'], self.platform.pk)
        protocol = self.platform.protocols.get(pk=response.data['id'])
        self.assertEqual((protocol.name, protocol.port), ('ssh', 2200))

    def test_missing_and_invalid_fields_return_400(self):
        self.sign_in_with('change_platform')
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(set(response.data), {'platform', 'name', 'port'})
        for field, value in (
            ('platform', self.platform.pk + 1000), ('platform', 'invalid'), ('platform', 1.5),
            ('name', ''), ('port', 'invalid'), ('port', -1), ('port', 65536),
        ):
            with self.subTest(field=field, value=value):
                response = self.client.post(self.url, {**self.payload, field: value}, format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn(field, response.data)
        self.assertFalse(self.platform.protocols.exists())

    def test_port_zero_is_rejected_unless_the_address_supplies_it(self) -> None:
        self.sign_in_with('change_platform')
        protocols = PlatformProtocol.objects.filter(platform=self.platform)
        ssh = PlatformProtocol.objects.create(platform=self.platform, name='ssh', port=22, primary=True)
        url = f'/api/v1/assets/platforms/{self.platform.pk}/'
        for name in ('ssh', 'ldap'):
            with self.subTest(name=name):
                response = self.client.post(self.url, {**self.payload, 'name': name, 'port': 0}, format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn('port', response.data)
                response = self.client.patch(url, {'protocols': [
                    {'id': ssh.pk, 'name': 'ssh', 'port': 22, 'primary': True},
                    {'name': name, 'port': 0},
                ]}, format='json')
                self.assertEqual(response.status_code, 400, response.content)
        self.assertCountEqual(protocols.values_list('name', 'port'), [('ssh', 22)])

        website = Platform.objects.create(name='Protocol test website', category='web', type='website')
        response = self.client.post(self.url, {'platform': website.pk, 'name': 'http', 'port': 0}, format='json')
        self.assertEqual(response.status_code, 201, response.content)

        # Renaming a port-0 protocol without sending the port is checked too.
        response = self.client.patch(f"{self.url}{response.data['id']}/", {'name': 'ssh'}, format='json')
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn('port', response.data)
        self.assertEqual(PlatformProtocol.objects.get(platform=website).name, 'http')

    def test_k8s_creation_with_schema_hint_allows_omitting_settings(self) -> None:
        self.sign_in_with('change_platform')
        data = {'platform': self.platform.pk, 'name': 'k8s', 'port': 443}
        response = self.client.post(f'{self.url}?name=k8s', data, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIs(PlatformProtocol.objects.get(platform=self.platform).setting['allow_invalid_cert'], True)

    def test_k8s_updates_preserve_omitted_switch_and_accept_explicit_changes(self) -> None:
        self.sign_in_with('change_platform')
        attrs = {'name': 'k8s-update', 'category': 'cloud', 'type': 'k8s'}
        platform = Platform.objects.create(**attrs)
        protocol = {'name': 'k8s', 'port': 443, 'primary': True}
        PlatformProtocol.objects.create(platform=platform, **protocol, setting={'allow_invalid_cert': False})
        choices = (({}, False), ({'allow_invalid_cert': True}, True), ({'allow_invalid_cert': False}, False))
        for method, nested, (extra, expected) in product((self.client.put, self.client.patch), (True, False), choices):
            with self.subTest(method=method.__name__, nested=nested, setting=extra):
                current = PlatformProtocol.objects.get(platform=platform)
                data = {**protocol, 'setting': {'namespace': 'dev', **extra}}
                url = f'{self.url}{current.pk}/'
                if nested:
                    url = f'/api/v1/assets/platforms/{platform.pk}/'
                    data = {**attrs, 'protocols': [{'id': current.pk, **data}]}
                response = method(url, data, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                saved = PlatformProtocol.objects.get(platform=platform)
                self.assertEqual(saved.setting, {'namespace': 'dev', 'allow_invalid_cert': expected})

    def test_k8s_multipart_create_keeps_namespace_scalar(self) -> None:
        self.sign_in_with('change_platform')
        data = {
            'platform': self.platform.pk, 'name': 'k8s', 'port': 443,
            'setting.namespace': 'dev', 'setting.allow_invalid_cert': 'false',
        }
        response = self.client.post(self.url, data, format='multipart')
        self.assertEqual(response.status_code, 201, response.content)
        protocol = PlatformProtocol.objects.get(platform=self.platform)
        self.assertEqual(protocol.setting, {'namespace': 'dev', 'allow_invalid_cert': False})
        token_protocol, = _ConnectionTokenPlatformSerializer(self.platform).data['protocols']
        self.assertEqual(token_protocol['setting'], protocol.setting)
        change = {'setting': {'allow_invalid_cert': True}}
        response = self.client.patch(f'{self.url}{protocol.pk}/', change, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        protocol.refresh_from_db()
        self.assertEqual(protocol.setting, {'namespace': 'dev', 'allow_invalid_cert': True})

    def test_k8s_protocol_form_put_preserves_verification(self) -> None:
        self.sign_in_with('change_platform')
        platform = Platform.objects.create(name='k8s-form', category='cloud', type='k8s')
        protocol = PlatformProtocol.objects.create(
            platform=platform, name='k8s', port=443, setting={'allow_invalid_cert': False}
        )
        data = {'name': 'k8s', 'port': 443, 'setting.namespace': 'dev'}
        response = self.client.put(f'{self.url}{protocol.pk}/', data, format='multipart')
        self.assertEqual(response.status_code, 200, response.content)
        protocol.refresh_from_db()
        self.assertEqual(protocol.setting, {'namespace': 'dev', 'allow_invalid_cert': False})

    def test_k8s_platform_update_matches_the_retained_protocol_by_id(self) -> None:
        self.sign_in_with('change_platform')
        attrs = {'name': 'k8s-multiple', 'category': 'cloud', 'type': 'k8s'}
        platform = Platform.objects.create(**attrs)
        url = f'/api/v1/assets/platforms/{platform.pk}/'
        PlatformProtocol.objects.create(platform=platform, name='k8s', port=443, setting={'allow_invalid_cert': True})
        retained = PlatformProtocol.objects.create(
            platform=platform, name='k8s', port=6443, setting={'allow_invalid_cert': False}
        )
        protocol = {'name': 'k8s', 'port': 6443, 'setting': {'namespace': 'dev'}}
        response = self.client.put(url, {**attrs, 'protocols': [{'id': retained.pk, **protocol}]}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        saved = PlatformProtocol.objects.get(platform=platform)
        self.assertEqual(saved.port, 6443)
        self.assertEqual(saved.setting, {'namespace': 'dev', 'allow_invalid_cert': False})
        token_protocol, = _ConnectionTokenPlatformSerializer(platform).data['protocols']
        self.assertEqual(token_protocol['setting'], saved.setting)

    def test_k8s_platform_put_can_retry_the_same_legacy_payload(self) -> None:
        self.sign_in_with('change_platform')
        for setting, expected in (({}, True), ({'allow_invalid_cert': False}, False)):
            with self.subTest(setting=setting):
                attrs = {'name': f'k8s-retry-{expected}', 'category': 'cloud', 'type': 'k8s'}
                platform = Platform.objects.create(**attrs)
                protocol = PlatformProtocol.objects.create(platform=platform, name='k8s', port=443, setting=setting)
                row = {'id': protocol.pk, 'name': 'k8s', 'port': 443, 'setting': {'namespace': 'dev'}}
                url = f'/api/v1/assets/platforms/{platform.pk}/'
                for _ in range(2):
                    response = self.client.put(url, {**attrs, 'protocols': [row]}, format='json')
                    self.assertEqual(response.status_code, 200, response.content)
                protocol.refresh_from_db()
                self.assertEqual(protocol.setting, {'namespace': 'dev', 'allow_invalid_cert': expected})

    def test_k8s_platform_update_rejects_ambiguous_or_unrelated_protocol_ids(self) -> None:
        self.sign_in_with('change_platform')
        platform = Platform.objects.create(name='k8s-ambiguous', category='cloud', type='k8s')
        url = f'/api/v1/assets/platforms/{platform.pk}/'
        PlatformProtocol.objects.create(platform=platform, name='k8s', port=443, setting={'allow_invalid_cert': True})
        retained = PlatformProtocol.objects.create(
            platform=platform, name='k8s', port=6443, setting={'allow_invalid_cert': False}
        )
        other = PlatformProtocol.objects.create(platform=self.platform, name='k8s', port=443)
        complete = {'namespace': 'dev', 'allow_invalid_cert': True}
        for extra in ({}, {'id': other.pk}, {'id': other.pk, 'setting': complete}):
            with self.subTest(extra=extra):
                data = {'protocols': [{'name': 'k8s', 'port': 6443, **extra}]}
                response = self.client.patch(url, data, format='json')
                self.assertEqual(response.status_code, 400, response.content)
        row = {'id': retained.pk, 'name': 'k8s', 'port': 6443}
        response = self.client.patch(url, {'protocols': [row, {**row, 'setting': complete}]}, format='json')
        self.assertEqual(response.status_code, 400, response.content)
        retained.refresh_from_db()
        self.assertIs(retained.setting['allow_invalid_cert'], False)

    def test_k8s_put_trims_protocol_name_before_merging_settings(self) -> None:
        self.sign_in_with('change_platform')
        protocol = PlatformProtocol.objects.create(
            platform=self.platform, name='k8s', port=443, setting={'allow_invalid_cert': False}
        )
        data = {'name': 'k8s ', 'port': 443, 'setting': {'namespace': 'dev'}}
        response = self.client.put(f'{self.url}{protocol.pk}/', data, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        protocol.refresh_from_db()
        self.assertEqual(protocol.setting, {'namespace': 'dev', 'allow_invalid_cert': False})

    def test_protocol_switch_uses_the_target_certificate_settings(self) -> None:
        self.sign_in_with('change_platform')
        cases = (
            ('http', 'k8s', 443, {'namespace': 'dev', 'allow_invalid_cert': False}),
            ('k8s', 'ldap', 636, {}),
            ('k8s', 'winrm', 5986, {}),
        )
        methods = (self.client.post, self.client.put, self.client.patch)
        for method, (source, target, port, setting) in product(methods, cases):
            with self.subTest(method=method.__name__, target=target):
                platform = Platform.objects.create(name=f'{method.__name__}-{target}', category='cloud', type='k8s')
                data = {'name': target, 'port': port, 'setting': setting}
                if method == self.client.post:
                    url = f'{self.url}?name={source}'
                    data['platform'] = platform.pk
                else:
                    current = PlatformProtocol.objects.create(
                        platform=platform, name=source, port=443,
                        setting={'allow_invalid_cert': True} if source == 'k8s' else {},
                    )
                    url = f'{self.url}{current.pk}/'
                response = method(url, data, format='json')
                self.assertEqual(response.status_code, 201 if method == self.client.post else 200, response.content)
                protocol = PlatformProtocol.objects.get(platform=platform)
                self.assertEqual(protocol.name, target)
                self.assertIs(protocol.setting['allow_invalid_cert'], False)
                self.assertEqual(protocol.setting.get('namespace'), setting.get('namespace'))
                token_protocol, = _ConnectionTokenPlatformSerializer(platform).data['protocols']
                self.assertEqual(token_protocol['setting'], protocol.setting)

    def test_mixed_protocol_list_round_trip_preserves_each_certificate_policy(self) -> None:
        self.client.force_authenticate(User.objects.create(username='protocol-list', is_superuser=True))
        platform = Platform.objects.create(name='mixed-settings', category='cloud', type='k8s')
        cases = (
            ('k8s', 443, {'namespace': 'dev'}),
            ('ldap', 636, {'security': 'ldaps'}),
            ('winrm', 5986, {'use_ssl': True}),
        )
        details = {}
        for name, port, setting in cases:
            protocol = PlatformProtocol.objects.create(platform=platform, name=name, port=port, setting=setting)
            response = self.client.get(f'{self.url}{protocol.pk}/')
            self.assertEqual(response.status_code, 200, response.content)
            details[protocol.pk] = response.data['setting']
        for order in ('id', '-id'):
            with self.subTest(order=order):
                response = self.client.get(self.url, {'platform__name': platform.name, 'order': order})
                self.assertEqual(response.status_code, 200, response.content)
                rows = response.data if isinstance(response.data, list) else response.data['results']
                self.assertEqual([row['id'] for row in rows], sorted(details, reverse=order == '-id'))
                for row in rows:
                    self.assertEqual(row['setting'], details[row['id']])
                    saved = self.client.put(f"{self.url}{row['id']}/", row, format='json')
                    self.assertEqual(saved.status_code, 200, saved.content)
        for row in _ConnectionTokenPlatformSerializer(platform).data['protocols']:
            self.assertIs(row['setting']['allow_invalid_cert'], row['name'] == 'k8s')

    def test_protocol_writes_require_permission_to_edit_the_platform(self) -> None:
        platform = Platform.objects.create(name='k8s-perms', category='cloud', type='k8s')
        protocol = PlatformProtocol.objects.create(
            platform=platform, name='k8s', port=443, setting={'allow_invalid_cert': False}
        )
        url = f'{self.url}{protocol.pk}/'
        data = {'name': 'k8s', 'port': 443, 'setting': {'allow_invalid_cert': True}}
        for permission, internal in (('add_platform', False), ('change_platform', True)):
            self.sign_in_with(permission)
            platform.internal = internal
            platform.save(update_fields=['internal'])
            for method in (self.client.put, self.client.patch, self.client.delete):
                with self.subTest(permission=permission, method=method.__name__):
                    response = method(url, data, format='json')
                    self.assertEqual(response.status_code, 403, response.content)
            protocol.refresh_from_db()
            self.assertIs(protocol.setting['allow_invalid_cert'], False)

    def test_editor_cannot_add_protocol_to_internal_platform(self):
        self.sign_in_with('change_platform')
        self.platform.internal = True
        self.platform.save(update_fields=['internal'])
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(self.platform.protocols.exists())

    def test_editor_can_add_protocol_to_existing_platform_form(self):
        self.sign_in_with('change_platform')
        ssh = self.platform.protocols.create(name='ssh', port=22, primary=True)
        response = self.client.patch(f'/api/v1/assets/platforms/{self.platform.pk}/', {
            'protocols': [
                {'id': ssh.pk, 'name': 'ssh', 'port': 22, 'primary': True},
                {'name': 'rdp', 'port': 3389},
            ],
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertCountEqual(self.platform.protocols.values_list('name', 'port'), [('ssh', 22), ('rdp', 3389)])

    def test_add_permission_allows_platform_form_but_not_standalone_create(self):
        self.sign_in_with('add_platform')
        metadata = self.client.options(self.url + '?name=ssh')
        self.assertEqual(metadata.status_code, 200, metadata.content)
        self.assertIn('setting', metadata.data['actions']['POST'])
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(self.platform.protocols.exists())

        response = self.client.post('/api/v1/assets/platforms/', {
            'name': 'New platform', 'category': 'host', 'type': 'linux',
            'protocols': [{'name': 'ssh', 'port': 2200}],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        protocol = PlatformProtocol.objects.get(platform_id=response.data['id'])
        self.assertEqual((protocol.name, protocol.port), ('ssh', 2200))
