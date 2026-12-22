import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils.translation import gettext as _
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APITestCase

from accounts.const import SecretType
from accounts.models import Account
from assets.const import Protocol
from assets.const.host import HostTypes
from assets.models import Asset, Host, Node, Platform, PlatformProtocol
from assets.models import Protocol as AssetProtocol
from assets.serializers.platform import PlatformProtocolSerializer
from authentication.models import ConnectionToken
from authentication.serializers import ConnectionTokenSecretSerializer
from authentication.services.connection_token import ConnectionTokenService, get_connection_token_secret
from authentication.services.svnc import desktop_password, get_svnc_credentials
from common.utils import ssh_key_gen
from orgs.mixins.serializers import OrgResourceModelSerializerMixin
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.const import ActionChoices
from perms.models import AssetPermission
from rbac.builtin import BuiltinRole
from users.models import User
from terminal.connect_methods import ConnectMethodUtil


class SVNCPlatformTests(APITestCase):
    platforms_url = '/api/v1/assets/platforms/'
    protocols_url = '/api/v1/assets/protocol-settings/'

    def setUp(self):
        user = User.objects.create(username='svnc-platform-editor')
        user.system_roles.add(BuiltinRole.system_admin.get_role())
        self.client.force_authenticate(user)
        self.svnc = {'name': 'svnc', 'port': 5922}

    def test_new_assets_require_an_opted_in_platform_but_existing_endpoints_can_be_edited(self):
        with tmp_to_org(Organization.default()):
            platform = Platform.objects.get(name='Linux', internal=True)
            required = [{'name': p.name, 'port': p.port} for p in PlatformProtocol.objects.filter(platform=platform)
                        if p.primary or p.required]
            data = {'name': 'Scoped host', 'address': '192.0.2.8', 'platform': platform.pk,
                    'protocols': [*required, self.svnc]}
            url = '/api/v1/assets/hosts/'
            legacy = Host.objects.create(name='Existing host', address='192.0.2.7', platform=platform)
            original = AssetProtocol.objects.create(asset=legacy, **self.svnc)
            self.client.credentials(HTTP_X_JMS_ORG=str(Organization.default().pk))
            self.assertEqual(self.client.post(url, data, format='json').status_code, 400)
            saved = self.client.patch(f'{url}{legacy.pk}/', {'protocols': [*required, {**self.svnc, 'port': 6922}]},
                                      format='json')
            self.assertEqual(saved.status_code, 200, saved.data)
            saved_protocol = AssetProtocol.objects.get(asset=legacy, name='svnc')
            self.assertEqual((saved_protocol.pk, saved_protocol.port), (original.pk, 6922))
            opted_in = Platform.objects.create(name='JumpVNC host', category='host', type='linux')
            PlatformProtocol.objects.create(platform=opted_in, **self.svnc)
            data.update(platform=opted_in.pk, protocols=[self.svnc])
            created = self.client.post(url, data, format='json')
            self.assertEqual(created.status_code, 201, created.data)

    @override_settings(XPACK_LICENSE_IS_VALID=True)
    def test_permission_protocol_options_follow_selected_assets_and_nodes(self):
        with tmp_to_org(Organization.default()):
            platform = Platform.objects.get(name='Linux', internal=True)
            ordinary = Host.objects.create(name='Shell', address='192.0.2.10', platform=platform)
            desktop = Host.objects.create(name='Desktop', address='192.0.2.11', platform=platform)
            AssetProtocol.objects.create(asset=ordinary, name='ssh', port=22)
            AssetProtocol.objects.create(asset=desktop, **self.svnc)
            node = Node.org_root().create_child('Desktop hosts')
            desktop.nodes.add(node)
            url = '/api/v1/assets/assets/protocol-options/'

            def options(scope):
                response = self.client.post(url, scope, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                return {p['value'] for p in response.data}

            default = options({})
            self.assertNotIn('svnc', default)
            self.assertIn('rdp', default)
            self.assertEqual(options({'assets': [str(ordinary.pk)]}), default)
            self.assertEqual(options({'nodes': [str(node.pk)]}), default | {'svnc'})
            self.assertEqual(options({'assets': [str(ordinary.pk)], 'nodes': [str(node.pk)]}), default | {'svnc'})

            acl_url = '/api/v1/terminal/components/connect-methods/'

            def offers_jumpvnc(**params):
                response = self.client.get(acl_url, {'flat': '1', 'acl_options': '1', **params})
                self.assertEqual(response.status_code, 200)
                return any(item['value'] == 'svnc_client' for item in response.data)

            self.assertFalse(offers_jumpvnc())
            self.assertTrue(offers_jumpvnc(search='JumpVNC'))
            result = self.client.get(acl_url, {'flat': '1', 'acl_options': '1', 'search': 'svnc'})
            self.assertEqual([method['value'] for method in result.data], ['svnc_client'])
            self.assertTrue(offers_jumpvnc(selected='svnc_client'))
            for asset, expected in ((desktop, True), (ordinary, False)):
                scope = base64.b64encode(json.dumps({'type': 'ids', 'ids': [str(asset.pk)]}).encode()).decode()
                self.assertEqual(offers_jumpvnc(attr_rules=scope), expected)

            self.client.force_authenticate(User.objects.create(username='protocol-catalog-reader'))
            self.assertEqual(options({'assets': [str(desktop.pk)]}), default)
            self.assertFalse(offers_jumpvnc(attr_rules=base64.b64encode(json.dumps({
                'type': 'ids', 'ids': [str(desktop.pk)],
            }).encode()).decode()))

    @override_settings(XPACK_LICENSE_IS_VALID=False)
    def test_community_user_can_open_web_but_not_nec(self):
        org = Organization.default()
        with tmp_to_org(org):
            user = User.objects.create(username='community-desktop')
            user.system_roles.add(BuiltinRole.system_user.get_role())
            org.add_member(user)
            host = Host.objects.create(name='Desktop', address='192.0.2.12', platform=Platform.objects.get(name='Linux'))
            AssetProtocol.objects.create(asset=host, **self.svnc)
            account = Account.objects.create(asset=host, name='Desktop', username='desktop', secret='sample')
            rule = AssetPermission.objects.create(name='JumpVNC access', protocols=['svnc'], accounts=['desktop'],
                                                 actions=ActionChoices.connect)
            rule.users.add(user)
            rule.assets.add(host)
            self.client.force_authenticate(user)
            self.client.credentials(HTTP_X_JMS_ORG=str(org.pk))
            url = '/api/v1/authentication/connection-token/'
            payload = {'asset': str(host.pk), 'account': str(account.pk), 'protocol': 'svnc',
                       'connect_method': 'svnc_client'}
            self.assertEqual(self.client.post(url, payload, format='json').status_code, 400)
            payload['connect_method'] = 'web_gui'
            self.assertEqual(self.client.post(url, payload, format='json').status_code, 201)

    @override_settings(XPACK_LICENSE_IS_VALID=True, CONNECTION_TOKEN_REUSABLE=True)
    def test_svnc_file_grants_are_scoped_and_rechecked(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            user = User.objects.create(username='svnc-file-user')
            user.system_roles.add(BuiltinRole.system_user.get_role())
            org.add_member(user)
            host = Host.objects.create(name='File desktop', address='192.0.2.13', platform=Platform.objects.get(name='Linux'))
            AssetProtocol.objects.create(asset=host, **self.svnc)
            account = Account.objects.create(asset=host, name='Desktop', username='vncuser', secret='asset-password')
            rule = AssetPermission.objects.create(name='File access', protocols=['svnc'], accounts=['vncuser'],
                                                 actions=ActionChoices.connect)
            rule.users.add(user)
            rule.assets.add(host)
            self.client.force_authenticate(user)
            self.client.credentials(HTTP_X_JMS_ORG=str(org.pk))
            url = '/api/v1/authentication/connection-token/'
            payload = {'asset': str(host.pk), 'account': str(account.pk), 'protocol': 'svnc',
                       'connect_method': 'svnc_client'}
            serializer = Mock(return_value=SimpleNamespace(data={'ok': True}))
            endpoint = SimpleNamespace(host='nec.example.org', get_port=Mock(return_value=15901))
            private_key, public_key = ssh_key_gen(hostname='localhost')
            for reusable in (False, True):
                response = self.client.post(url, payload, format='json')
                self.assertEqual(response.status_code, 201, response.content)
                token = ConnectionToken.objects.get(pk=response.json()['id'])
                original = token.value
                download = f'{url}{token.pk}/svnc-file/'
                with override_settings(XPACK_LICENSE_IS_VALID=False):
                    self.assertEqual(self.client.post(download).status_code, 403)
                with override_settings(CONNECTION_TOKEN_REUSABLE=False):
                    self.assertEqual(self.client.post(download, {'reusable': True}, format='json').status_code, 403)
                with override_settings(TERMINAL_HOST_KEY=private_key), patch(
                    'authentication.api.connection_token.ConnectionTokenViewSet.get_smart_endpoint', return_value=endpoint,
                ):
                    response = self.client.post(download, {'reusable': reusable} if reusable else {}, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response['Cache-Control'], 'no-store')
                self.assertTrue(response['Content-Disposition'].endswith('.svnc'))
                grant = json.loads(response.content)
                self.assertEqual((grant['format'], grant['version']), ('jumpserver-svnc', 1))
                self.assertEqual((grant['host'], grant['port']), (endpoint.host, 15901))
                self.assertEqual(grant['host_key'], public_key)
                self.assertNotIn('asset-password', response.content.decode())
                self.assertNotIn(original, response.content.decode())
                self.assertEqual(self.client.post(download).status_code, 400)
                self.assertEqual(self.client.get(f'{url}{token.pk}/client-url/').status_code, 400)
                token.refresh_from_db()
                self.assertEqual(token.is_reusable, reusable)
                for invalid in (original, token.value, 'wrong'):
                    with self.assertRaises(PermissionDenied):
                        get_connection_token_secret(token, serializer, svnc_ticket=invalid)
                self.assertEqual(get_connection_token_secret(token, serializer, svnc_ticket=grant['value'],
                                                             expire_now=False), {'ok': True})
                if reusable:
                    with override_settings(CONNECTION_TOKEN_REUSABLE=False), self.assertRaises(PermissionDenied):
                        get_connection_token_secret(token, serializer, svnc_ticket=grant['value'])
                    self.assertEqual(get_connection_token_secret(token, serializer, svnc_ticket=grant['value']), {'ok': True})
                    rule.assets.remove(host)
                with self.assertRaises(PermissionDenied):
                    get_connection_token_secret(token, serializer, svnc_ticket=grant['value'])

    def test_platform_and_protocol_creation_follow_the_host_type(self):
        for category, tp, allowed in (
            ('host', 'linux', True), ('host', 'windows', True),
            ('host', 'unix', False), ('database', 'mysql', False),
        ):
            with self.subTest(category=category, tp=tp):
                data = {'name': 'nested-' + tp, 'category': category, 'type': tp, 'protocols': [self.svnc]}
                nested = self.client.post(self.platforms_url, data, format='json')
                platform = Platform.objects.create(name='direct-' + tp, category=category, type=tp)
                direct = self.client.post(self.protocols_url, {**self.svnc, 'platform': platform.pk}, format='json')
                self.assertEqual(nested.status_code, 201 if allowed else 400, nested.content)
                self.assertEqual(direct.status_code, 201 if allowed else 400, direct.content)
                self.assertEqual(Platform.objects.filter(name=data['name'], protocols__name='svnc').exists(), allowed)
                self.assertEqual(platform.protocols.filter(name='svnc').exists(), allowed)
                if not allowed:
                    self.assertIn('protocols', nested.data)
                    self.assertIn('name', direct.data)

    def test_local_vnc_port_round_trips_independently_of_protocol_port(self) -> None:
        data = {'name': 'SVNC ports', 'category': 'host', 'type': 'linux',
                'protocols': [{**self.svnc, 'setting': {'vnc_port': 5900}}]}
        created = self.client.post(self.platforms_url, data, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        url = f"{self.platforms_url}{created.data['id']}/"
        for port in (15900, 5900, 1, 65535):
            with self.subTest(port=port):
                protocol = {**self.svnc, 'setting': {'vnc_port': port}}
                updated = self.client.patch(url, {'protocols': [protocol]}, format='json')
                self.assertEqual(updated.status_code, 200, updated.content)
                saved = self.client.get(url).json()['protocols'][0]
                self.assertEqual((saved['port'], saved['setting']['vnc_port']), (5922, port))

    def test_type_change_can_remove_svnc_in_the_same_patch(self):
        platform = Platform.objects.create(name='changing-type', category='host', type='linux')
        platform.protocols.create(**self.svnc)
        url = f'{self.platforms_url}{platform.pk}/'
        for change in ({'type': 'unix'}, {'category': 'database'}):
            rejected = self.client.patch(url, change, format='json')
            self.assertEqual(rejected.status_code, 400, rejected.content)
            self.assertIn('protocols', rejected.data)
        platform.refresh_from_db()
        self.assertEqual((platform.category, platform.type), ('host', 'linux'))
        updated = self.client.patch(url, {'type': 'unix', 'protocols': [{'name': 'ssh', 'port': 22}]}, format='json')
        self.assertEqual(updated.status_code, 200, updated.content)
        platform.refresh_from_db()
        self.assertEqual(platform.type, 'unix')
        ssh = platform.protocols.get()
        self.assertEqual((ssh.name, ssh.port), ('ssh', 22))
        nested = self.client.patch(url, {'protocols': [self.svnc]}, format='json')
        direct = self.client.patch(f'{self.protocols_url}{ssh.pk}/', self.svnc, format='json')
        self.assertEqual(nested.status_code, 400, nested.content)
        self.assertEqual(direct.status_code, 400, direct.content)
        self.assertEqual(platform.protocols.get().name, 'ssh')


class SVNCWebTests(SimpleTestCase):
    @patch('terminal.connect_methods.AppletMethod.get_methods', return_value={'svnc': [{'value': 'fixture'}]})
    @patch('terminal.connect_methods.VirtualAppMethod.get_methods', return_value={'svnc': [{'value': 'fixture'}]})
    def test_only_web_and_jumpvnc_desktops_are_advertised(self, *_):
        self.addCleanup(ConnectMethodUtil.refresh_methods)
        for licensed in (False, True):
            with self.subTest(licensed=licensed), override_settings(XPACK_LICENSE_IS_VALID=licensed):
                ConnectMethodUtil.refresh_methods()
                methods = ConnectMethodUtil.get_protocols_connect_methods()
                expected = [('lion', 'web_gui')]
                if licensed:
                    expected.append(('nec', 'svnc_client'))
                    self.assertEqual(methods['svnc'][1]['label'], 'JumpVNC')
                self.assertEqual([(m['component'], m['value']) for m in methods['svnc']], expected)
                self.assertEqual(any(m['value'] == 'mstsc' for m in methods['rdp']), licensed)
        with self.assertRaises(ValidationError):
            ConnectionTokenService()._validate(Mock(), Mock(), 'desktop', Protocol.svnc, 'vnc_client')
        with self.assertRaises(ValidationError):
            ConnectionTokenService()._validate(Mock(), Mock(), 'desktop', Protocol.ssh, 'svnc_client')
        for host_type in (HostTypes.LINUX, HostTypes.WINDOWS):
            options = HostTypes.get_constrains()[host_type]['protocols']
            entry = next(p for p in options if p['name'] == 'svnc')
            self.assertEqual((entry['port'], entry['setting']['vnc_port']), (5922, 5900))
            self.assertFalse(entry.get('default'))

    def test_platform_rejects_invalid_backend_ports(self) -> None:
        for ports, message in (
            ((True, '15900', '5900', 'not-a-port', 1.5), _('A valid integer is required.')),
            ((0, -1, 65536), _('Port must be between 1 and 65535.')),
        ):
            for port in ports:
                with self.subTest(port=port):
                    serializer = PlatformProtocolSerializer(data={
                        'name': 'svnc', 'port': 5922, 'setting': {'vnc_port': port},
                    })
                    self.assertFalse(serializer.is_valid())
                    self.assertEqual(serializer.errors['setting']['vnc_port'], message)

    def test_complete_password_derivation(self):
        self.assertEqual(desktop_password('test-access-password-A'), 'dcEgwzCN')
        self.assertEqual(desktop_password('test-access-password-B'), 'ExJCB0Xb')
        self.assertEqual(desktop_password('长口令测试-1234567890AB'), '9sXnYaKC')

    def test_svnc_password_limits(self) -> None:
        asset = Mock(org_id='org')
        asset.platform.protocols.filter.return_value.first.return_value.setting = {}
        token = Mock(asset=asset, org_id='org', connect_method='web_gui')
        token.account_object.secret_type = SecretType.PASSWORD
        caller = Mock(is_service_account=True, terminal=Mock(type='koko', is_deleted=False, is_active=True))
        for password in ('12345678', '连接密码测试八位', 'a' * 1024):
            result = get_svnc_credentials(token, caller, {'username': 'vncuser', 'secret': password})
            self.assertEqual(result['vnc_password'], desktop_password(password))
        for password in ('1234567', '连接密码测试七', 'a' * 1025, '12345678\n'):
            with self.assertRaises(ValidationError) as error:
                get_svnc_credentials(token, caller, {'username': 'vncuser', 'secret': password})
            detail = error.exception.detail
            assert isinstance(detail, dict)
            self.assertEqual(detail['code'], 'svnc_invalid_credentials')

    def test_component_credentials_are_distinct_and_scoped(self):
        platform = Mock()
        platform.protocols.filter.return_value.first.return_value.setting = {'vnc_port': 5907}
        asset = SimpleNamespace(pk='a', org_id='org', platform=platform, protocols=Mock())
        token = SimpleNamespace(asset=asset, org_id='org', protocol=Protocol.svnc, connect_method='web_gui',
                                account_object=SimpleNamespace(secret_type=SecretType.PASSWORD))
        caller = SimpleNamespace(is_service_account=True, has_perm=lambda _: True,
                                 terminal=SimpleNamespace(type='koko', is_deleted=False, is_active=True))
        serializer = ConnectionTokenSecretSerializer(context={'request': SimpleNamespace(user=caller)})
        with patch.object(OrgResourceModelSerializerMixin, 'to_representation',
                          side_effect=lambda _: {'account': {'username': 'vncuser', 'secret': 'test-access-password-A'}}):
            result = serializer.to_representation(token)
            self.assertEqual(result['account']['secret'], 'test-access-password-A')
            self.assertEqual(result['svnc'], {'ssh_username': 'vncuser', 'vnc_password': desktop_password('test-access-password-A'),
                                              'vnc_port': 5907})
            token.connect_method = 'svnc_client'
            with self.assertRaises(PermissionDenied):
                serializer.to_representation(token)
            caller.terminal.type = 'nec'
            self.assertEqual(serializer.to_representation(token)['svnc'], result['svnc'])
            token.protocol = Protocol.vnc
            self.assertNotIn('svnc', serializer.to_representation(token))
            token.protocol = Protocol.svnc
            token.account_object.secret_type = SecretType.SSH_KEY
            with self.assertRaises(ValidationError):
                serializer.to_representation(token)
            token.account_object.secret_type = SecretType.PASSWORD
            token.org_id = 'different-org'
            with self.assertRaises(ValidationError):
                serializer.to_representation(token)
            token.org_id = 'org'
            caller.is_service_account = False
            with self.assertRaises(PermissionDenied):
                serializer.to_representation(token)
            with self.assertRaises(PermissionDenied):
                ConnectionTokenSecretSerializer().to_representation(token)

class SVNCAssetTests(TestCase):
    @override_settings(XPACK_LICENSE_IS_VALID=True)
    def test_native_ticket_can_only_be_redeemed_once(self):
        org = Organization.default()
        with tmp_to_org(org):
            platform = Platform.objects.get(name='Linux', internal=True)
            asset = Host.objects.create(name='Native ticket', address='192.0.2.7', platform=platform)
            asset.protocols.create(name='svnc', port=5922)
            user = User.objects.create(username='ticket-user')
            org.add_member(user)
            account = Account.objects.create(asset=asset, name='Desktop', username='desktop',
                                             secret_type=SecretType.PASSWORD, secret='example')
            permission = AssetPermission.objects.create(name='Native desktop', protocols=['svnc'],
                                                       accounts=['desktop'], actions=ActionChoices.all())
            permission.users.add(user)
            permission.assets.add(asset)
            token = ConnectionToken.objects.create(user=user, asset=asset, account=str(account.pk), org_id=org.pk,
                                                   protocol='svnc', connect_method='svnc_client', value='test-ticket',
                                                   is_reusable=True)
            serializer = Mock(return_value=SimpleNamespace(data={'ok': True}))
            with override_settings(XPACK_LICENSE_IS_VALID=False), self.assertRaises(PermissionDenied):
                get_connection_token_secret(token, serializer, svnc_ticket=token.value)
            with self.assertRaises(PermissionDenied):
                get_connection_token_secret(token, serializer, svnc_ticket='incorrect')
            with self.assertRaises(ValidationError):
                get_connection_token_secret(token, Mock(side_effect=ValidationError('unavailable')),
                                            svnc_ticket=token.value)
            self.assertEqual(get_connection_token_secret(token, serializer, svnc_ticket=token.value,
                                                         expire_now=False), {'ok': True})
            token.refresh_from_db()
            token.set_reusable(True)
            token.renewal()
            with self.assertRaises(PermissionDenied):
                get_connection_token_secret(token, serializer, svnc_ticket=token.value)

    def test_builtin_platform_and_per_asset_transport_identity(self):
        org = Organization.default()
        with tmp_to_org(org):
            platform = Platform.objects.get(name='Linux', internal=True)
            svnc = platform.protocols.get(name=Protocol.svnc)
            self.assertFalse(svnc.required or svnc.default or svnc.primary)
            agent = Host.objects.create(name='SVNC asset', address='192.0.2.1', platform=platform)
            other = Host.objects.create(name='Other asset', address='192.0.2.2', platform=platform)
            self.assertFalse(agent.protocols.filter(name=Protocol.svnc).exists())
            agent.protocols.create(name=Protocol.svnc, port=5922)
            supported = Asset.get_secret_type_assets(
                Asset.objects.filter(id__in=[agent.id, other.id]), SecretType.SSH_KEY
            )
            self.assertEqual(supported, [])
