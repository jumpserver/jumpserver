from django.db import connection
from django.test import skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext

from accounts.automations.base.manager import BaseChangeSecretPushManager
from accounts.credential_client.manager import CredentialClientManager
from accounts.credential_rotation.manager import CredentialRotationManager
from accounts.models import ApplicationCredential, AutomationExecution
from accounts.tests.base import CredentialTestCase


@skipUnlessDBFeature('has_select_for_update')
class CredentialLockingTests(CredentialTestCase):
    def assert_plain_row_lock(self, queries):
        locking_sql = [query['sql'] for query in queries if 'FOR UPDATE' in query['sql']]
        self.assertTrue(locking_sql)
        for sql in locking_sql:
            self.assertNotIn('FOR UPDATE OF', sql)
            self.assertNotIn('LEFT OUTER JOIN', sql)

    def test_rotation_locks_policy_without_nullable_account_joins(self):
        with CaptureQueriesContext(connection) as queries:
            credential = CredentialRotationManager(self.credential.id)._get_locked_credential()
        self.assertEqual(credential.pk, self.credential.pk)
        self.assert_plain_row_lock(queries)
        self.assertEqual(credential.account.pk, self.primary.pk)
        self.assertEqual(credential.alternate_account.pk, self.backup.pk)

    def test_policy_with_missing_nullable_accounts_can_be_locked(self):
        ApplicationCredential.objects.filter(pk=self.credential.pk).update(
            account=None, alternate_account=None, active_account=None,
        )
        with CaptureQueriesContext(connection) as queries:
            credential = CredentialRotationManager(self.credential.id)._get_locked_credential()
        self.assertIsNone(credential.active_account)
        self.assert_plain_row_lock(queries)

    def test_credential_fetch_locks_policy_and_still_reads_active_account(self):
        manager = object.__new__(CredentialClientManager)
        manager.application = self.application
        with CaptureQueriesContext(connection) as queries:
            credential, account = manager._get_credential(self.credential.key)
        self.assertEqual(credential.pk, self.credential.pk)
        self.assertEqual(account.pk, self.primary.pk)
        self.assert_plain_row_lock(queries)

    def test_normal_secret_change_reaches_account_lock(self):
        manager = object.__new__(BaseChangeSecretPushManager)
        manager.execution = AutomationExecution.objects.create(type='change_secret')
        manager.account_locks = {}
        try:
            with CaptureQueriesContext(connection) as queries:
                self.assertTrue(manager.acquire_account_lock(self.primary.id))
            self.assert_plain_row_lock(queries)
        finally:
            manager.release_all_account_locks()
