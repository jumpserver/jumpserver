from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import importlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from django.apps import apps
from django.db import connection, connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, skipUnlessDBFeature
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
from perms.models import AssetPermission, AssetPermissionQuerySet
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


class AssetPermissionAccountsFilterTests(APITestCase):
    """Accounts filtering must match runtime account resolution, OR semantics, and `!` exclusions."""

    REAL_USERNAMES = ('root', 'bob', 'carol', '@ops', '')
    FIXTURES = {
        'acc-root': ['root'],
        'acc-bob': ['bob'],
        'acc-both': ['root', 'bob'],
        'acc-ops': ['@ops'],
        'acc-empty': [''],
        'acc-empty-exclude-empty': ['', '!'],
        'acc-all': ['@ALL'],
        'acc-all-exclude-root': ['@ALL', '!root'],
        'acc-all-exclude-ops': ['@ALL', '!@ops'],
        'acc-all-exclude-empty': ['@ALL', '!'],
        'acc-all-double-exclude-empty': ['@ALL', '!!'],
        'acc-all-double-exclude-root': ['@ALL', '!!root'],
        'acc-all-dup-exclude-root': ['@ALL', '!root', '!!root'],
        'acc-all-with-exclude-all': ['@ALL', '!@ALL'],
        'acc-root-exclude-root': ['root', '!root'],
        'acc-other': ['carol', '!bob'],
        'acc-input': ['@INPUT'],
        'acc-input-exclude-input': ['@INPUT', '!@INPUT'],
        'acc-user': ['@USER'],
        'acc-anon': ['@ANON'],
        'acc-spec': ['@SPEC'],
    }

    def setUp(self) -> None:
        Organization.expire_orgs_mapping()
        self.org = Organization.default()
        self.user = User.objects.create_superuser(
            username='accounts-filter-admin', password='password',
            name='Accounts filter admin', email='accounts-filter-admin@example.com',
        )
        self.permissions: dict[str, AssetPermission] = {}
        with tmp_to_org(self.org):
            platform = Platform.objects.create(name='Filter Linux', category='host', type='linux')
            self.asset = Host.objects.create(
                name='filter-host', address='192.0.2.90', platform=platform,
            )
            Account.objects.bulk_create([
                Account(asset=self.asset, name=f'acc-{u or "empty"}', username=u, is_active=True)
                for u in self.REAL_USERNAMES
            ])
            for name, accounts in self.FIXTURES.items():
                perm = AssetPermission.objects.create(name=name, accounts=accounts)
                perm.assets.add(self.asset)
                self.permissions[name] = perm
        self.client.force_authenticate(self.user)

    def filtered_names(self, accounts: str) -> set[str]:
        response = self.client.get(
            '/api/v1/perms/asset-permissions/', {'accounts': accounts, 'limit': 100},
        )
        self.assertEqual(response.status_code, 200)
        return {item['name'] for item in response.json()['results']}

    def test_filter_matches_runtime_account_grants_for_every_asset_account(self) -> None:
        with tmp_to_org(self.org):
            for username in self.REAL_USERNAMES:
                expected_by_model = {
                    name
                    for name, perm in self.permissions.items()
                    if perm.get_all_accounts().filter(username=username).exists()
                }
                expected_by_detail = {
                    name
                    for name, perm in self.permissions.items()
                    if any(
                        acc.username == username
                        for acc in PermAssetDetailUtil.get_permed_accounts_from_perms(
                            [perm], self.user, self.asset,
                        )
                    )
                }
                qs_names = set(
                    AssetPermissionQuerySet(AssetPermission)
                    .filter(org_id=self.org.id)
                    .filter_by_accounts([username])
                    .values_list('name', flat=True)
                )
                with self.subTest(username=username):
                    self.assertEqual(expected_by_model, expected_by_detail)
                    self.assertEqual(qs_names, expected_by_detail)
                    if username:
                        self.assertEqual(self.filtered_names(username), expected_by_detail)

    def test_multiple_accounts_use_or_semantics(self) -> None:
        self.assertEqual(
            self.filtered_names('root,bob'),
            self.filtered_names('root') | self.filtered_names('bob'),
        )

    def test_trailing_comma_whitespace_and_blank_only_queries(self) -> None:
        self.assertEqual(self.filtered_names('root,'), self.filtered_names('root'))
        self.assertEqual(self.filtered_names('root, bob'), self.filtered_names('root,bob'))
        self.assertEqual(self.filtered_names(','), set(self.FIXTURES))
        self.assertEqual(self.filtered_names(' , '), set(self.FIXTURES))

    def test_reserved_aliases_match_explicitly_and_honor_exclusions(self) -> None:
        expected = {
            '@INPUT': {'acc-input'},
            '@USER': {'acc-user'},
            '@ANON': {'acc-anon'},
            '@SPEC': {'acc-spec'},
            '@ALL': {
                'acc-all',
                'acc-all-exclude-root',
                'acc-all-exclude-ops',
                'acc-all-exclude-empty',
                'acc-all-double-exclude-empty',
                'acc-all-double-exclude-root',
                'acc-all-dup-exclude-root',
                'acc-all-with-exclude-all',
            },
        }
        for alias, names in expected.items():
            with self.subTest(alias=alias):
                self.assertEqual(self.filtered_names(alias), names)

    def test_virtual_alias_combines_with_real_username_as_or(self) -> None:
        self.assertEqual(
            self.filtered_names('@INPUT,root'),
            self.filtered_names('@INPUT') | self.filtered_names('root'),
        )

    def test_exclusion_prefixed_filter_tokens_never_expand_all(self) -> None:
        expected_excluded_root = {
            'acc-all-exclude-root',
            'acc-all-double-exclude-root',
            'acc-all-dup-exclude-root',
            'acc-root-exclude-root',
        }
        expected_excluded_empty = {
            'acc-empty-exclude-empty',
            'acc-all-exclude-empty',
            'acc-all-double-exclude-empty',
        }
        self.assertEqual(self.filtered_names('!root'), expected_excluded_root)
        self.assertEqual(self.filtered_names('!!root'), expected_excluded_root)
        self.assertEqual(self.filtered_names('!'), expected_excluded_empty)
        self.assertEqual(self.filtered_names('!!'), expected_excluded_empty)
        self.assertEqual(
            self.filtered_names('!,root'),
            expected_excluded_empty | self.filtered_names('root'),
        )

    def test_write_paths_preserve_empty_username_and_normalize_exclusions(self) -> None:
        self.assertEqual(self.permissions['acc-empty'].accounts, [''])
        self.assertEqual(self.permissions['acc-all-exclude-empty'].accounts, ['@ALL', '!'])
        self.assertEqual(self.permissions['acc-all-double-exclude-empty'].accounts, ['@ALL', '!'])
        self.assertEqual(self.permissions['acc-all-double-exclude-root'].accounts, ['@ALL', '!root'])
        self.assertEqual(self.permissions['acc-all-dup-exclude-root'].accounts, ['@ALL', '!root'])

        serializer = AssetPermissionSerializer()
        self.assertEqual(
            serializer.validate_accounts(['@ALL', '!root', '!!root', '!!', '']),
            ['@ALL', '!root', '!', ''],
        )

        # API write with ['@ALL', '!'] and ['@ALL', '!!'] must keep excluding the empty-username account.
        for name, raw_accounts in (
            ('acc-api-exclude-empty', ['@ALL', '!']),
            ('acc-api-double-exclude-empty', ['@ALL', '!!']),
        ):
            with self.subTest(name=name):
                response = self.client.post(
                    '/api/v1/perms/asset-permissions/',
                    {'name': name, 'accounts': raw_accounts, 'assets': [str(self.asset.pk)]},
                    format='json',
                )
                self.assertEqual(response.status_code, 201)
                self.assertEqual(response.json()['accounts'], ['@ALL', '!'])
                with tmp_to_org(self.org):
                    perm = AssetPermission.objects.get(name=name)
                    self.assertFalse(perm.get_all_accounts().filter(username='').exists())
                    granted_usernames = {
                        acc.username
                        for acc in PermAssetDetailUtil.get_permed_accounts_from_perms(
                            [perm], self.user, self.asset,
                        )
                    }
                    self.assertNotIn('', granted_usernames)
                    self.assertIn('root', granted_usernames)

        # API write expanding an empty-username AccountTemplate must preserve [''] and grant that account.
        with tmp_to_org(self.org):
            empty_template = AccountTemplate.objects.create(
                name='Empty username template', username='', secret='secret',
            )
        response = self.client.post(
            '/api/v1/perms/asset-permissions/',
            {
                'name': 'acc-api-empty-template',
                'accounts': [f'%{empty_template.pk}'],
                'assets': [str(self.asset.pk)],
            },
            format='json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['accounts'], [''])
        with tmp_to_org(self.org):
            perm = AssetPermission.objects.get(name='acc-api-empty-template')
            self.assertEqual(list(perm.get_all_accounts().values_list('username', flat=True)), [''])
            granted_usernames = {
                acc.username
                for acc in PermAssetDetailUtil.get_permed_accounts_from_perms(
                    [perm], self.user, self.asset,
                )
            }
            self.assertEqual(granted_usernames, {''})


@skipUnlessDBFeature('has_select_for_update')
class AssetPermissionAccountsMigrationTests(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        Organization.expire_orgs_mapping()

    @staticmethod
    def _run_on_second_connection(callback: Any) -> Any:
        def worker() -> Any:
            try:
                return callback()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(worker).result(timeout=15)

    def _run_migration_with_concurrent_action(
        self,
        initial_accounts: list[str],
        concurrent_action: Any,
        *,
        wrap_in_transaction: bool = False,
    ) -> AssetPermission:
        created = AssetPermission._base_manager.bulk_create([
            AssetPermission(
                name='acc-concurrent-migration-target',
                accounts=initial_accounts,
                org_id=Organization.DEFAULT_ID,
            ),
        ])
        target = created[0]
        migration = importlib.import_module(
            'perms.migrations.0007_normalize_permission_account_exclusions'
        )
        original_update = migration._update_permission_accounts
        interleaved = False

        def intercepted_update(
            queryset: Any, db: str, pk: Any, expected_accounts: list[Any], normalized: list[Any],
        ) -> None:
            nonlocal interleaved
            if pk == target.pk and not interleaved:
                interleaved = True
                self._run_on_second_connection(lambda: concurrent_action(target.pk))
            original_update(queryset, db, pk, expected_accounts, normalized)

        with patch.object(migration, '_update_permission_accounts', side_effect=intercepted_update):
            if wrap_in_transaction:
                with transaction.atomic():
                    migration.forwards(apps, SimpleNamespace(connection=connection))
            else:
                migration.forwards(apps, SimpleNamespace(connection=connection))

        self.assertTrue(interleaved)
        return target

    def test_concurrent_tightening_is_preserved_during_migration(self) -> None:
        for wrap_in_transaction in (False, True):
            with self.subTest(wrap_in_transaction=wrap_in_transaction):
                AssetPermission._base_manager.all().delete()
                target = self._run_migration_with_concurrent_action(
                    ['@ALL', '!!root'],
                    lambda pk: AssetPermission._base_manager.filter(pk=pk).update(accounts=['bob']),
                    wrap_in_transaction=wrap_in_transaction,
                )
                first = AssetPermission._base_manager.get(pk=target.pk).accounts
                second = self._run_on_second_connection(
                    lambda: AssetPermission._base_manager.get(pk=target.pk).accounts
                )
                self.assertEqual(first, ['bob'])
                self.assertEqual(second, ['bob'])

    def test_concurrent_unnormalized_update_is_reread_and_normalized(self) -> None:
        target = self._run_migration_with_concurrent_action(
            ['@ALL', '!!root'],
            lambda pk: AssetPermission._base_manager.filter(pk=pk).update(accounts=['@ALL', '!!bob']),
        )
        first = AssetPermission._base_manager.get(pk=target.pk).accounts
        second = self._run_on_second_connection(
            lambda: AssetPermission._base_manager.get(pk=target.pk).accounts
        )
        self.assertEqual(first, ['@ALL', '!bob'])
        self.assertEqual(second, ['@ALL', '!bob'])

    def test_concurrent_delete_during_migration_is_handled_cleanly(self) -> None:
        target = self._run_migration_with_concurrent_action(
            ['@ALL', '!!root'],
            lambda pk: AssetPermission._base_manager.filter(pk=pk).delete(),
        )
        self.assertFalse(AssetPermission._base_manager.filter(pk=target.pk).exists())

    def test_migration_preserves_empty_username_grants_and_exclusions(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            platform = Platform.objects.create(name='Mig Linux', category='host', type='linux')
            asset = Asset.objects.create(name='mig-host', address='192.0.2.91', platform=platform)
            Account.objects.bulk_create([
                Account(asset=asset, name='root-acc', username='root', is_active=True),
                Account(asset=asset, name='empty-acc', username='', is_active=True),
            ])
            user = User.objects.create(username='mig-user')
            legacy_specs = {
                'legacy-empty-grant': ([''], ['']),
                'legacy-all-exclude-empty': (['@ALL', '!'], ['@ALL', '!']),
                'legacy-all-double-exclude-empty': (['@ALL', '!!'], ['@ALL', '!']),
                'legacy-empty-double-exclude-empty': (['', '!!'], ['', '!']),
                'legacy-all-double-exclude-root': (['@ALL', '!!root'], ['@ALL', '!root']),
            }
            created = AssetPermission._base_manager.bulk_create([
                AssetPermission(name=name, accounts=before, org_id=org.id)
                for name, (before, _) in legacy_specs.items()
            ])
            for perm in created:
                perm.assets.add(asset)

            def snapshot() -> dict[str, tuple[set[str], set[str]]]:
                result: dict[str, tuple[set[str], set[str]]] = {}
                for name in legacy_specs:
                    perm = AssetPermission._base_manager.get(name=name)
                    by_model = set(perm.get_all_accounts().values_list('username', flat=True))
                    by_detail = {
                        acc.username
                        for acc in PermAssetDetailUtil.get_permed_accounts_from_perms([perm], user, asset)
                    }
                    self.assertEqual(by_model, by_detail)
                    result[name] = (by_model, by_detail)
                return result

            before_snapshot = snapshot()
            migration = importlib.import_module(
                'perms.migrations.0007_normalize_permission_account_exclusions'
            )
            migration.forwards(apps, SimpleNamespace(connection=connection))
            after_snapshot = snapshot()

            self.assertEqual(after_snapshot, before_snapshot)
            for name, (_, expected_accounts) in legacy_specs.items():
                perm = AssetPermission._base_manager.get(name=name)
                self.assertEqual(perm.accounts, expected_accounts)

    def test_migration_batches_across_orgs_and_is_idempotent(self) -> None:
        other_org_id = '00000000-0000-0000-0000-000000000099'
        AssetPermission._base_manager.bulk_create([
            AssetPermission(name='batch-1', accounts=['@ALL', '!!root'], org_id=Organization.DEFAULT_ID),
            AssetPermission(
                name='batch-2', accounts=['@ALL', '!root', '!!root', '!!'], org_id=Organization.DEFAULT_ID,
            ),
            AssetPermission(name='batch-3', accounts=['bob'], org_id=Organization.DEFAULT_ID),
            AssetPermission(name='batch-4', accounts=['@ALL', '!!!alice'], org_id=other_org_id),
            AssetPermission(name='batch-5', accounts=['@ALL', '!!@ops'], org_id=other_org_id),
            AssetPermission(name='batch-6', accounts=[''], org_id=other_org_id),
        ])
        migration = importlib.import_module(
            'perms.migrations.0007_normalize_permission_account_exclusions'
        )
        with patch.object(migration, 'BATCH_SIZE', 2):
            migration.forwards(apps, SimpleNamespace(connection=connection))

        expected = {
            'batch-1': ['@ALL', '!root'],
            'batch-2': ['@ALL', '!root', '!'],
            'batch-3': ['bob'],
            'batch-4': ['@ALL', '!alice'],
            'batch-5': ['@ALL', '!@ops'],
            'batch-6': [''],
        }
        actual = dict(AssetPermission._base_manager.values_list('name', 'accounts'))
        self.assertEqual(actual, expected)

        with CaptureQueriesContext(connection) as queries, patch.object(migration, 'BATCH_SIZE', 2):
            migration.forwards(apps, SimpleNamespace(connection=connection))
        updates = [q['sql'] for q in queries if q['sql'].lstrip().upper().startswith('UPDATE')]
        self.assertEqual(updates, [])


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
