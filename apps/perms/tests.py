from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.const import AliasAccount
from accounts.models import Account
from assets.models import Host, Node, Platform, Protocol
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.const import ActionChoices
from perms.filters import AssetPermissionFilter
from perms.models import AssetPermission
from perms.serializers import AssetPermissionSerializer
from perms.utils.asset_perm import PermAssetAccountsBatchUtil, PermAssetDetailUtil
from rbac.builtin import BuiltinRole
from users.models import User


class AssetPermissionProtocolTests(SimpleTestCase):
    def test_empty_protocols_rejected_on_create_and_update(self) -> None:
        grant = AssetPermission(name='Grant', protocols=['ssh'])
        for instance, partial in ((None, False), (grant, False), (grant, True)):
            with self.subTest(instance=instance, partial=partial):
                serializer = AssetPermissionSerializer(
                    instance, data={'name': 'Grant', 'protocols': []}, partial=partial,
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn('protocols', serializer.errors)

    def test_omitted_protocols_default_on_create_and_remain_unset_on_patch(self) -> None:
        create = AssetPermissionSerializer()
        self.assertEqual(create.to_internal_value({'name': 'Grant'})['protocols'], ['all'])
        update = AssetPermissionSerializer(AssetPermission(protocols=['ssh']), partial=True)
        self.assertNotIn('protocols', update.to_internal_value({'comment': 'Updated'}))

    def test_wildcard_and_specific_protocols_are_preserved(self) -> None:
        for protocols in (['all'], ['ssh', 'rdp']):
            with self.subTest(protocols=protocols):
                data = AssetPermissionSerializer().to_internal_value({'name': 'Grant', 'protocols': protocols})
                self.assertEqual(data['protocols'], protocols)


class AssetPermissionNoticeClaimTests(SimpleTestCase):
    def test_claim_uses_blocking_row_lock_when_skip_locked_is_unavailable(self):
        from perms.tasks import _claim_one_expire_soon_notice

        for supports_skip_locked in (False, True):
            with self.subTest(supports_skip_locked=supports_skip_locked), \
                    patch('perms.tasks.connection') as connection, \
                    patch('perms.tasks.atomic'), \
                    patch('perms.tasks.AssetPermission') as model:
                connection.features.has_select_for_update_skip_locked = supports_skip_locked
                permission = Mock()
                queryset = model.objects.select_for_update.return_value
                queryset.filter.return_value.order_by.return_value.first.return_value = permission

                self.assertIs(_claim_one_expire_soon_notice(timezone.now()), permission)

                model.objects.select_for_update.assert_called_once_with(skip_locked=supports_skip_locked)
                permission.save.assert_called_once_with(update_fields=['expire_soon_notice_sent_at'])


class AssetPermissionExclusionTests(SimpleTestCase):
    def setUp(self):
        self.expires = timezone.now() + timedelta(days=1)
        self.asset = Mock()
        self.asset.all_valid_accounts.values_list.return_value = ['alice', 'bob']

    def permission(self, alias, actions):
        return SimpleNamespace(
            accounts=[alias], actions=actions, date_expired=self.expires,
        )

    def test_exclusions_only_remove_granted_actions(self):
        connect = ActionChoices.connect
        upload = ActionChoices.upload
        download = ActionChoices.download
        cases = [
            ('absent bit', download, connect, download),
            ('partial overlap', connect | download, connect | upload, download),
            ('subset', connect | download, connect, download),
            ('all granted bits', download, download, 0),
            ('higher absent bit', connect, download, connect),
            ('no grant', 0, connect, 0),
        ]
        for name, allowed, excluded, expected in cases:
            with self.subTest(name=name):
                permissions = [
                    self.permission('alice', allowed),
                    self.permission('!alice', excluded),
                ]
                actions, _ = PermAssetDetailUtil.parse_alias_action_date_expire(
                    permissions, self.asset,
                )
                self.assertEqual(actions, {'alice': expected} if expected else {})

    def test_exclusions_apply_after_all_accounts_expansion(self):
        permissions = [
            self.permission(AliasAccount.ALL, ActionChoices.download),
            self.permission('!alice', ActionChoices.connect),
        ]

        actions, expirations = PermAssetDetailUtil.parse_alias_action_date_expire(
            permissions, self.asset,
        )

        self.assertEqual(actions, {
            'alice': ActionChoices.download,
            'bob': ActionChoices.download,
        })
        self.assertEqual(expirations['alice'], [self.expires])

    def test_exclusions_apply_to_combined_policy_actions(self):
        permissions = [
            self.permission('alice', ActionChoices.connect),
            self.permission('alice', ActionChoices.download),
            self.permission('!alice', ActionChoices.connect),
            self.permission('!alice', ActionChoices.upload),
        ]

        actions, _ = PermAssetDetailUtil.parse_alias_action_date_expire(
            permissions, self.asset,
        )

        self.assertEqual(actions, {'alice': ActionChoices.download})

    def test_action_checks_do_not_accept_synthesized_permissions(self):
        util = PermAssetDetailUtil(SimpleNamespace(username='user'), 'asset-id')
        util.asset = self.asset
        util.user_asset_perms = [
            self.permission('alice', ActionChoices.download),
            self.permission('!alice', ActionChoices.connect),
        ]

        self.assertFalse(util.check_perm_actions('alice', [ActionChoices.connect]))
        self.assertFalse(util.check_perm_actions('alice', [ActionChoices.upload]))
        self.assertTrue(util.check_perm_actions('alice', [ActionChoices.download]))


class AssetPermissionExpiredFilterTests(APITestCase):
    """`is_expired` must be the strict complement of AssetPermission.is_expired."""

    def setUp(self):
        # Organization mapping is process-local and survives test rollbacks.
        Organization.expire_orgs_mapping()
        self.org = Organization.default()
        now = timezone.now()
        with tmp_to_org(self.org):
            AssetPermission.objects.create(
                name='expired-filter-valid',
                date_start=now - timedelta(days=1),
                date_expired=now + timedelta(days=1),
            )
            AssetPermission.objects.create(
                name='expired-filter-expired',
                date_start=now - timedelta(days=10),
                date_expired=now - timedelta(days=1),
            )
            AssetPermission.objects.create(
                name='expired-filter-pending',
                date_start=now + timedelta(days=1),
                date_expired=now + timedelta(days=10),
            )
        self.user = User.objects.create_superuser(
            username='expired-filter-admin', password='password',
            name='Expired filter admin', email='expired-filter-admin@example.com',
        )
        self.client.force_authenticate(self.user)

    def filtered_names(self, is_expired):
        with tmp_to_org(self.org):
            filterset = AssetPermissionFilter(
                data={'is_expired': is_expired},
                queryset=AssetPermission.objects.all(),
            )
            return set(filterset.qs.values_list('name', flat=True))

    def test_is_expired_false_keeps_only_currently_valid_permissions(self):
        self.assertEqual(self.filtered_names('false'), {'expired-filter-valid'})

    def test_is_expired_true_keeps_expired_and_not_started_permissions(self):
        self.assertEqual(
            self.filtered_names('true'),
            {'expired-filter-expired', 'expired-filter-pending'},
        )

    def test_list_api_applies_the_same_complement(self):
        response = self.client.get(
            '/api/v1/perms/asset-permissions/', {'is_expired': 'false', 'limit': 20},
        )

        self.assertEqual(response.status_code, 200)
        names = {item['name'] for item in response.json()['results']}
        self.assertEqual(names, {'expired-filter-valid'})


class PermedAssetDetailProtocolTests(APITestCase):
    def setUp(self) -> None:
        org = Organization.default()
        self.enterContext(tmp_to_org(org))
        self.user = User.objects.create(username='protocol-reader')
        self.user.system_roles.add(BuiltinRole.system_user.get_role())
        org.add_member(self.user)
        self.client.force_authenticate(self.user)
        self.asset = Host.objects.create(
            name='Linux host', address='192.0.2.82', platform=Platform.objects.get(name='Linux', internal=True),
        )
        for protocol in ('ssh', 'sftp'):
            Protocol.objects.create(asset=self.asset, name=protocol, port=22)
        Account.objects.create(asset=self.asset, name='ops', username='ops')
        self.grant('view', ['ssh', 'sftp'], 0)
        self.grant('shell', ['ssh'], ActionChoices.connect)

    def grant(self, name: str, protocols: list[str], actions: int) -> None:
        grant = AssetPermission.objects.create(name=name, protocols=protocols, accounts=['ops'], actions=actions)
        grant.assets.add(self.asset)
        grant.users.add(self.user)

    def accounts(self, **params: str) -> list[dict]:
        response = self.client.get(f'/api/v1/perms/users/self/assets/{self.asset.pk}/', params)
        self.assertEqual(response.status_code, 200)
        detail = response.json()
        self.assertCountEqual([p['name'] for p in detail['permed_protocols']], ['ssh', 'sftp'])
        return detail['permed_accounts']

    def test_view_only_sftp_stays_visible_without_inheriting_ssh_account(self) -> None:
        self.assertEqual([a['username'] for a in self.accounts()], ['ops'])
        self.assertEqual([a['username'] for a in self.accounts(protocol='ssh')], ['ops'])
        for protocol in ('sftp', 'unknown', ''):
            with self.subTest(protocol=protocol):
                self.assertEqual(self.accounts(protocol=protocol), [])

    def test_share_alone_does_not_allow_connection(self) -> None:
        self.grant('share', ['sftp'], ActionChoices.share)
        self.assertEqual(self.accounts(protocol='sftp'), [])

    def test_view_only_ssh_stays_visible_with_connectable_sftp(self) -> None:
        AssetPermission.objects.filter(name='shell').update(actions=0)
        self.grant('files', ['sftp'], ActionChoices.connect)
        self.assertEqual(self.accounts(protocol='ssh'), [])
        self.assertEqual([a['username'] for a in self.accounts(protocol='sftp')], ['ops'])

    def test_sftp_transfer_only_and_ssh_actions_stay_separate(self) -> None:
        self.grant('transfer', ['sftp'], ActionChoices.upload)
        for protocol, expected in [('ssh', ['connect']), ('sftp', ['upload'])]:
            account, = self.accounts(protocol=protocol)
            self.assertCountEqual([action['value'] for action in account['actions']], expected)


class SVNCWildcardGrantTests(APITestCase):
    def test_wildcard_grant_follows_the_assets_configured_protocols(self):
        org = Organization.default()
        with tmp_to_org(org):
            asset = Host.objects.create(name='Desktop', address='192.0.2.81',
                                        platform=Platform.objects.get(name='Windows', internal=True))
            node = Node.org_root().create_child('Desktops')
            asset.nodes.add(node)
            Protocol.objects.create(asset=asset, name='rdp', port=3389)
            user = User.objects.create(username='desktop-owner')
            org.add_member(user)
            account = Account.objects.create(asset=asset, name='Desktop', username='desktop')
            grant = AssetPermission.objects.create(name='Original grant', accounts=[account.username])
            grant.users.add(user)
            grant.nodes.add(node)

            def check(protocol, allowed):
                detail = PermAssetDetailUtil(user, asset)
                self.assertEqual(protocol in detail.get_permed_protocols_for_user(only_name=True), allowed)
                self.assertEqual(detail.validate_permission(str(account.pk), protocol) is not None, allowed)
                self.assertEqual(PermAssetAccountsBatchUtil(user).get_permitted_account_usernames(
                    [asset], ActionChoices.connect, [protocol],
                ), [account.username] if allowed else [])

            check('rdp', True)
            check('svnc', False)
            svnc = Protocol.objects.create(asset=asset, name='svnc', port=5922)
            check('svnc', True)
            svnc.delete()
            check('svnc', False)
            Protocol.objects.create(asset=asset, name='svnc', port=6922)
            check('svnc', True)

            grant.protocols = ['rdp']
            grant.save(update_fields=['protocols'])
            check('rdp', True)
            check('svnc', False)
