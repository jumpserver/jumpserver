from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.db import connection, transaction
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from accounts.const import AliasAccount, SecretType, Source
from accounts.models import Account, AccountTemplate
from assets.models import Asset, DirectoryService, Host, Node, Platform, Protocol
from orgs.models import Organization
from orgs.utils import tmp_to_org
from perms.const import ActionChoices
from perms.filters import AssetPermissionFilter
from perms.models import AssetPermission
from perms.serializers import AssetPermissionSerializer
from perms.utils.asset_perm import PermAssetAccountsBatchUtil, PermAssetDetailUtil
from users.models import User


class PermissionTemplateAccountTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_org(Organization.default()))
        self.platform = Platform.objects.create(name='Grant Linux', category='host', type='linux', su_enabled=True)
        self.assets = Asset.objects.bulk_create([
            Asset(name=f'grant-host-{n}', address=f'host{n}.example.test', platform=self.platform)
            for n in range(4)
        ])
        self.template = AccountTemplate.objects.create(name='Deploy', username='deploy', secret='example')
        self.serializer = AssetPermissionSerializer()

    def test_batch_checks_both_unique_keys_and_deduplicates_node_members(self) -> None:
        first, second, third, fourth = self.assets
        node = Node.org_root().create_child('Permission template hosts')
        node.assets.add(third, fourth)
        Account.objects.bulk_create([
            Account(asset=first, name=self.template.name, username='another'),
            Account(asset=second, name='another', username=self.template.username),
            Account(asset=third, name='key', username=self.template.username, secret_type=SecretType.SSH_KEY),
        ])
        self.serializer.validate_accounts([f'%{self.template.pk}'])
        with patch('perms.serializers.permission.ACCOUNT_BATCH_SIZE', 2), CaptureQueriesContext(connection) as queries:
            self.serializer.create_account_through_template([node], [first, second, third])
        table = connection.ops.quote_name(Account._meta.db_table)
        checks = [q['sql'] for q in queries if f'FROM {table}' in q['sql'] and 'secret_type' in q['sql']]
        self.assertEqual(len(checks), 2)
        created = Account.objects.filter(source=Source.TEMPLATE, source_id=str(self.template.pk))
        self.assertCountEqual(created.values_list('asset_id', flat=True), [third.pk, fourth.pk])
        self.assertEqual(created.get(asset=fourth).secret, self.template.secret)
        with self.assertNumQueries(1):
            self.serializer.create_accounts(self.assets)

    def test_su_from_matches_local_then_directory_and_respects_platform(self) -> None:
        source = AccountTemplate.objects.create(name='Source', username='source')
        self.template.su_from = source
        self.template.save(update_fields=['su_from'])
        ad = Platform.objects.create(name='Grant directory', category='ds', type='windows_ad')
        directories = [
            DirectoryService.objects.create(name=f'dir-{n}', address=f'dir{n}.example.test', platform=ad)
            for n in range(2)
        ]
        local, inherited, missing, disabled = self.assets
        for asset in (local, inherited, disabled):
            asset.directory_services.add(*directories)
        disabled.platform = ad
        disabled.save(update_fields=['platform'])
        Account.objects.bulk_create([
            Account(asset=asset, name='Source', username='source') for asset in [local, *directories]
        ])
        expected = [self.template.get_su_from_account(asset) for asset in self.assets]
        if expected[0] is None or expected[1] is None:
            self.fail('Expected both the local and directory accounts to resolve')
        self.assertEqual(expected[0].asset_id, local.pk)
        self.assertIn(expected[1].asset_id, {directory.pk for directory in directories})
        self.assertEqual(expected[2:], [None, None])
        self.serializer.validate_accounts([f'%{self.template.pk}'])
        self.assertIn('_secret', self.serializer.template_accounts[0].su_from.get_deferred_fields())
        self.serializer.create_accounts(self.assets)
        created = Account.objects.filter(source_id=str(self.template.pk))
        self.assertEqual(dict(created.values_list('asset_id', 'su_from_id')), {
            asset.pk: account.pk if account else None for asset, account in zip(self.assets, expected)
        })

    def test_conflicting_templates_roll_back_the_whole_insert(self) -> None:
        duplicate = AccountTemplate.objects.create(name='Another deploy', username=self.template.username)
        self.serializer.validate_accounts([f'%{self.template.pk}', f'%{duplicate.pk}'])
        with (
            patch('perms.serializers.permission.ACCOUNT_BATCH_SIZE', 1),
            self.assertRaises(ValidationError), transaction.atomic(),
        ):
            self.serializer.create_accounts(self.assets)
        self.assertFalse(Account.objects.filter(asset__in=self.assets).exists())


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
