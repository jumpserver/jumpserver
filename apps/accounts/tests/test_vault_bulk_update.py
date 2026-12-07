import uuid
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.const import ChangeSecretRecordStatusChoice, SecretType, VaultTypeChoices
from accounts.models import Account, AccountTemplate
from accounts.signal_handlers import VaultSignalHandler
from assets.const import Connectivity
from assets.models import Asset, Node, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org


class VaultBulkUpdateTests(TestCase):
    def setUp(self):
        self.org = Organization.default()
        with tmp_to_org(self.org):
            self.platform = (
                Platform.objects.first()
                or Platform.objects.create(name='VaultTestLinux', category='host', type='linux')
            )
            self.asset = Asset.objects.create(
                name=f'vault-bulk-asset-{uuid.uuid4().hex[:8]}',
                address='10.10.0.1',
                platform=self.platform,
            )

    def _create_accounts(self, count=10):
        accounts = []
        with tmp_to_org(self.org):
            for i in range(count):
                accounts.append(
                    Account.objects.create(
                        name=f'vault-acc-{i}-{uuid.uuid4().hex[:6]}',
                        username=f'user{i}',
                        asset=self.asset,
                        secret=f'initial-secret-{i}',
                        secret_type=SecretType.PASSWORD,
                    )
                )
        return accounts

    def test_non_vault_queryset_update_runs_constant_queries_and_skips_vault(self):
        accounts = self._create_accounts(count=20)
        account_ids = [a.id for a in accounts]
        mock_vault = MagicMock()
        mock_vault.type = VaultTypeChoices.openbao

        with tmp_to_org(self.org), patch('accounts.signal_handlers.vault_client', mock_vault):
            with CaptureQueriesContext(connection) as ctx:
                updated = Account.objects.filter(id__in=account_ids).update(
                    change_secret_status=ChangeSecretRecordStatusChoice.unverified.value
                )

        self.assertEqual(updated, 20)
        non_savepoint = [
            q['sql'] for q in ctx
            if not q['sql'].startswith(('SAVEPOINT', 'RELEASE SAVEPOINT'))
        ]
        self.assertEqual(len(non_savepoint), 1, non_savepoint)
        mock_vault.update.assert_not_called()
        mock_vault.save_metadata.assert_not_called()

        with tmp_to_org(self.org):
            statuses = set(
                Account.objects.filter(id__in=account_ids).values_list('change_secret_status', flat=True)
            )
        self.assertEqual(statuses, {ChangeSecretRecordStatusChoice.unverified.value})

    def test_non_vault_bulk_update_skips_history_queries_and_vault(self):
        accounts = self._create_accounts(count=15)
        now = timezone.now()
        for account in accounts:
            account.date_last_login = now
            account.login_by = 'unknown(10.0.0.5)'

        mock_vault = MagicMock()
        mock_vault.type = VaultTypeChoices.openbao

        with tmp_to_org(self.org), patch('accounts.signal_handlers.vault_client', mock_vault):
            with CaptureQueriesContext(connection) as ctx:
                Account.objects.bulk_update(accounts, fields=['date_last_login', 'login_by'])

        history_queries = [q['sql'] for q in ctx if 'historicalaccount' in q['sql'].lower()]
        self.assertEqual(history_queries, [])
        mock_vault.update.assert_not_called()
        mock_vault.save_metadata.assert_not_called()

        with tmp_to_org(self.org):
            login_bys = set(
                Account.objects.filter(id__in=[a.id for a in accounts]).values_list('login_by', flat=True)
            )
        self.assertEqual(login_bys, {'unknown(10.0.0.5)'})

    def test_metadata_queryset_update_skips_refetch_on_local_vault(self):
        accounts = self._create_accounts(count=10)
        account_ids = [a.id for a in accounts]

        with tmp_to_org(self.org):
            with CaptureQueriesContext(connection) as ctx:
                updated = Account.objects.filter(
                    id__in=account_ids, connectivity=Connectivity.UNKNOWN
                ).update(connectivity=Connectivity.OK)

        self.assertEqual(updated, 10)
        non_savepoint = [
            q['sql'] for q in ctx
            if not q['sql'].startswith(('SAVEPOINT', 'RELEASE SAVEPOINT'))
        ]
        self.assertEqual(len(non_savepoint), 1, non_savepoint)

    def test_metadata_queryset_update_syncs_only_metadata_on_external_vault_even_when_filtering_mutated_field(self):
        accounts = self._create_accounts(count=5)
        account_ids = [a.id for a in accounts]
        mock_vault = MagicMock()
        mock_vault.type = VaultTypeChoices.openbao

        with tmp_to_org(self.org), patch('accounts.signal_handlers.vault_client', mock_vault):
            with CaptureQueriesContext(connection) as ctx:
                updated = Account.objects.filter(
                    id__in=account_ids, connectivity=Connectivity.UNKNOWN
                ).update(connectivity=Connectivity.OK)

        self.assertEqual(updated, 5)
        history_queries = [q['sql'] for q in ctx if 'historicalaccount' in q['sql'].lower()]
        self.assertEqual(history_queries, [])
        mock_vault.update.assert_not_called()
        self.assertEqual(mock_vault.save_metadata.call_count, 5)

    def test_credential_queryset_update_syncs_vault_and_history_when_filtering_mutated_field(self):
        account = self._create_accounts(count=1)[0]
        self.assertEqual(account.history.count(), 1)
        mock_vault = MagicMock()
        mock_vault.type = VaultTypeChoices.openbao

        with tmp_to_org(self.org), \
             patch('accounts.signal_handlers.vault_client', mock_vault), \
             patch('accounts.credential_client.audit_signals.publish_subscription_credentials_for_account'):
            updated = Account.objects.filter(
                id=account.id, secret_type=SecretType.PASSWORD
            ).update(secret_type=SecretType.SSH_KEY, secret='rotated-ssh-key')

        self.assertEqual(updated, 1)
        mock_vault.update.assert_called_once()
        self.assertEqual(mock_vault.update.call_args.args[0].id, account.id)
        self.assertEqual(account.history.count(), 2)
        latest_history = account.history.first()
        self.assertEqual(latest_history.secret_type, SecretType.SSH_KEY)
        self.assertEqual(latest_history._secret, 'rotated-ssh-key')

    def test_credential_queryset_update_deduplicates_joined_pks(self):
        with tmp_to_org(self.org):
            root = Node.org_root()
            node_a = root.create_child(f'VaultNodeA-{uuid.uuid4().hex[:6]}')
            node_b = root.create_child(f'VaultNodeB-{uuid.uuid4().hex[:6]}')
            self.asset.nodes.add(node_a, node_b)
        account = self._create_accounts(count=1)[0]
        mock_vault = MagicMock()
        mock_vault.type = VaultTypeChoices.openbao

        with tmp_to_org(self.org), \
             patch('accounts.signal_handlers.vault_client', mock_vault), \
             patch('accounts.credential_client.audit_signals.publish_subscription_credentials_for_account'):
            Account.objects.filter(
                id=account.id, asset__nodes__in=[node_a, node_b]
            ).update(secret='dedup-secret')

        self.assertEqual(mock_vault.update.call_count, 1)
        self.assertEqual(account.history.count(), 2)

    def test_credential_bulk_update_supports_generator_and_syncs_vault_and_history(self):
        accounts = self._create_accounts(count=3)
        for idx, account in enumerate(accounts):
            account.secret = f'bulk-rotated-{idx}'

        mock_vault = MagicMock()
        mock_vault.type = VaultTypeChoices.openbao

        with tmp_to_org(self.org), \
             patch('accounts.signal_handlers.vault_client', mock_vault), \
             patch('accounts.credential_client.audit_signals.publish_subscription_credentials_for_account'):
            Account.objects.bulk_update((a for a in accounts), fields=['secret'])

        self.assertEqual(mock_vault.update.call_count, 3)
        for account in accounts:
            self.assertEqual(account.history.count(), 2)

    def test_account_template_update_only_syncs_relevant_fields_to_vault(self):
        with tmp_to_org(self.org):
            template = AccountTemplate.objects.create(
                name=f'vault-tpl-{uuid.uuid4().hex[:6]}',
                username='tpluser',
                secret='tpl-secret-1',
                secret_type=SecretType.PASSWORD,
            )

        mock_vault = MagicMock()
        mock_vault.type = VaultTypeChoices.openbao

        with tmp_to_org(self.org), patch('accounts.signal_handlers.vault_client', mock_vault):
            AccountTemplate.objects.filter(id=template.id).update(comment='non-vault-field')
            mock_vault.update.assert_not_called()
            mock_vault.save_metadata.assert_not_called()

            AccountTemplate.objects.filter(id=template.id).update(name=f'{template.name}-renamed')
            mock_vault.update.assert_not_called()
            mock_vault.save_metadata.assert_called_once()

            AccountTemplate.objects.filter(id=template.id).update(secret='tpl-secret-2')
            mock_vault.update.assert_called_once()

    def test_save_to_vault_skips_non_vault_update_fields(self):
        account = self._create_accounts(count=1)[0]
        mock_vault = MagicMock()
        mock_vault.type = VaultTypeChoices.openbao

        with patch('accounts.signal_handlers.vault_client', mock_vault):
            VaultSignalHandler.save_to_vault(
                Account, account, False, update_fields={'change_secret_status', 'date_last_login'}
            )
            mock_vault.update.assert_not_called()
            mock_vault.save_metadata.assert_not_called()

            VaultSignalHandler.save_to_vault(
                Account, account, False, update_fields={'connectivity', 'date_verified'}
            )
            mock_vault.update.assert_not_called()
            mock_vault.save_metadata.assert_called_once_with(mock_vault.build_entry.return_value)

            VaultSignalHandler.save_to_vault(
                Account, account, False, update_fields={'_secret'}
            )
            mock_vault.update.assert_called_once_with(account)
