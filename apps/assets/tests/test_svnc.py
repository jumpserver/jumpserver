import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APITestCase

from accounts.backends import vault_client
from accounts.const import SecretType, Source
from accounts.exceptions import VaultUnavailableException
from accounts.models import Account, AccountTemplate
from assets.const import Protocol
from assets.const.host import HostTypes
from assets.models import Asset, Host, Node, Platform, PlatformProtocol
from assets.models import Protocol as AssetProtocol
from assets.serializers.platform import PlatformProtocolSerializer
from authentication.models import ConnectionToken
from authentication.serializers import ConnectionTokenSecretSerializer
from authentication.services.connection_token import ConnectionTokenService, get_connection_token_secret
from authentication.services.svnc import select_agent_credentials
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

    def test_platform_rejects_invalid_backend_ports(self):
        for port in (True, 0, -1, 65536, 'not-a-port'):
            with self.subTest(port=port), self.assertRaises(ValidationError):
                PlatformProtocolSerializer().validate({'name': 'svnc', 'setting': {'vnc_port': port}})

    @patch('authentication.services.svnc.select_agent_credentials', return_value=('vncuser', 'fixture-key'))
    def test_component_credentials_are_distinct_and_scoped(self, _select: Mock) -> None:
        platform = Mock()
        platform.protocols.filter.return_value.first.return_value.setting = {'vnc_port': 5907}
        asset = SimpleNamespace(pk='a', org_id='org', platform=platform, protocols=Mock())
        token = Mock(spec=ConnectionToken, asset=asset, org_id='org', protocol=Protocol.svnc, connect_method='web_gui',
                                account_object=SimpleNamespace(secret_type=SecretType.PASSWORD))
        caller = SimpleNamespace(is_service_account=True, has_perm=lambda _: True,
                                 terminal=SimpleNamespace(type='koko', is_deleted=False, is_active=True))
        serializer = ConnectionTokenSecretSerializer(context={'request': SimpleNamespace(user=caller)})
        with patch.object(OrgResourceModelSerializerMixin, 'to_representation',
                          side_effect=lambda _: {'account': {'secret': 'desktop-password'}}):
            result = serializer.to_representation(token)
            self.assertEqual(result['account']['secret'], 'desktop-password')
            self.assertEqual(result['svnc'], {'ssh_username': 'vncuser', 'ssh_private_key': 'fixture-key',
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
            with self.assertRaises(PermissionDenied):
                serializer.to_representation(token)
            account = Account(secret_type=SecretType.SSH_KEY)
            account._state.adding = False
            token.account_object = account
            result = serializer.to_representation(token)
            self.assertEqual(result['account']['secret'], '')
            self.assertIs(result['svnc']['desktop_session'], True)
            _select.assert_called_with(token, selected=account)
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
            self.assertEqual([asset.pk for asset in supported], [agent.pk])

    def test_choose_only_usable_transport_keys_by_asset_and_priority(self) -> None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

        def private_key() -> str:
            return Ed25519PrivateKey.generate().private_bytes(
                Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).decode()

        with tmp_to_org(Organization.default()):
            platform = Platform.objects.get(name='Linux', internal=True)
            host = Host.objects.create(name='Auto agent', address='192.0.2.1', platform=platform)
            other = Host.objects.create(name='Other agent', address='192.0.2.2', platform=platform)
            host.protocols.create(name='svnc', port=5922)
            user = User.objects.create(username='some-desktop-user')
            org = Organization.default()
            org.add_member(user)
            desktop = Account.objects.create(asset=host, name='Desktop', username='desktop',
                                             secret_type='password', secret='example')
            permission = AssetPermission.objects.create(name='Desktop only', protocols=['svnc'],
                                                       accounts=['desktop'], actions=ActionChoices.all())
            permission.users.add(user)
            permission.assets.add(host)
            token = ConnectionToken(user=user, asset=host, org_id=host.org_id, protocol=Protocol.svnc,
                                    account=str(desktop.pk), connect_method='web_gui')
            keys = Account.objects
            keys.create(asset=other, name='Remote', username='vncuser', secret_type='ssh_key', secret=private_key())
            keys.create(asset=host, name='Inactive', username='inactive', secret_type='ssh_key',
                        is_active=False, secret=private_key())
            keys.create(asset=host, name='Empty', username='no-key', secret_type='ssh_key')
            keys.create(asset=host, name='Invalid', username='invalid', secret_type='ssh_key', secret='not-a-key')
            root_key = private_key()
            keys.create(asset=host, name='Administrator', username='root', secret_type='ssh_key', secret=root_key)
            keys.create(asset=host, name='Operations', username='ops', privileged=True,
                        secret_type='ssh_key', secret=private_key())
            with self.assertRaises(ValidationError):
                select_agent_credentials(token)
            # Privileged transport must cover the desktop token's file actions too.
            privileged = AssetPermission.objects.create(name='Root connect only', protocols=['svnc'],
                                                        accounts=['root'], actions=ActionChoices.connect)
            privileged.users.add(user)
            privileged.assets.add(host)
            with self.assertRaises(ValidationError):
                select_agent_credentials(token)
            privileged.actions = ActionChoices.all()
            privileged.save(update_fields=['actions'])
            self.assertEqual(select_agent_credentials(token), ('root', root_key))
            privileged.assets.remove(host)
            first_key = private_key()
            keys.create(asset=host, name='First', username='one', secret_type='ssh_key', secret=first_key)
            with self.assertRaises(ValidationError):
                select_agent_credentials(token)
            custom = AssetPermission.objects.create(name='Specific agents', protocols=['svnc'], accounts=['one', 'two'],
                                                   actions=ActionChoices.all())
            custom.users.add(user)
            custom.assets.add(host)
            self.assertEqual(select_agent_credentials(token), ('one', first_key))
            keys.create(asset=host, name='Second', username='two', secret_type='ssh_key', secret=private_key())
            with self.assertRaises(ValidationError):
                select_agent_credentials(token)
            selected = keys.get(asset=host, username='one')
            self.assertEqual(select_agent_credentials(token, selected=selected), ('one', first_key))
            with self.assertRaises(PermissionDenied):
                select_agent_credentials(token, selected=keys.get(asset=host, username='root'))
            custom.users.remove(user)
            with self.assertRaises(PermissionDenied):
                select_agent_credentials(token, selected=selected)
            preferred_key = private_key()
            keys.create(asset=host, name='Preferred', username='vncuser', secret_type='ssh_key', secret=preferred_key)
            self.assertEqual(select_agent_credentials(token), ('vncuser', preferred_key))
            other_org = Organization.objects.create(name='SVNC isolated tenant')
            token.org_id = str(other_org.pk)
            with self.assertRaises(ValidationError):
                select_agent_credentials(token)

    def test_following_account_reads_template_through_vault(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

        key = Ed25519PrivateKey.generate().private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).decode()
        with tmp_to_org(Organization.default()):
            platform = Platform.objects.get(name='Linux', internal=True)
            host = Host.objects.create(name='Vault agent', address='192.0.2.3', platform=platform)
            template = AccountTemplate.objects.create(name='JumpVNC template', username='vncuser',
                                                       secret_type=SecretType.SSH_KEY, secret=key)
            Account.objects.create(asset=host, name='From template', username='vncuser',
                                   secret_type=SecretType.SSH_KEY, source=Source.TEMPLATE,
                                   source_id=str(template.pk), follow_template=True)
            token = ConnectionToken(asset=host, org_id=host.org_id, protocol=Protocol.svnc)
            with patch.object(vault_client, 'get', side_effect=lambda obj: key if obj.pk == template.pk else None):
                self.assertEqual(select_agent_credentials(token), ('vncuser', key))
            with patch.object(vault_client, 'get', side_effect=VaultUnavailableException), self.assertRaises(VaultUnavailableException):
                select_agent_credentials(token)
