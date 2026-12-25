from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.utils.translation import gettext, override
from ldap3.core.exceptions import LDAPBindError

from settings.notifications import LDAPImportMessage
from settings.tasks.ldap import perform_import
from settings.utils.ldap import LDAPCacheUtil, LDAPImportUtil, LDAPUserGroupMappingError
from users.models import User


@override_settings(
    XPACK_ENABLED=True, AUTH_LDAP_SYNC_ORG_IDS=[],
    AUTH_LDAP_SYNC_RECEIVERS=['primary'], AUTH_LDAP_HA_SYNC_RECEIVERS=['secondary'],
)
class LDAPImportNotificationTests(SimpleTestCase):
    def setUp(self) -> None:
        self.enterContext(override('en'))
        self.recipients = self.enterContext(patch.object(User.objects, 'filter', return_value=[User()]))
        self.publish = self.enterContext(patch.object(LDAPImportMessage, 'publish_async', autospec=True))
        self.server = Mock()

    def test_directory_failure_notifies_the_configured_recipients_without_exposing_details(self) -> None:
        for category, receiver, error, reason in [
            ('ldap', 'primary', LDAPBindError('sensitive details'), 'bind'),
            ('ldap', 'primary', TimeoutError('sensitive details'), 'search'),
            ('ldap_ha', 'secondary', LDAPUserGroupMappingError('sensitive details'), 'group'),
        ]:
            with self.subTest(category=category):
                self.server.search.side_effect = error
                with self.assertRaises(type(error)) as raised:
                    perform_import(category, self.server)
                self.assertIs(raised.exception, error)
                self.recipients.assert_called_with(id__in=[receiver])
                self.publish.assert_called_once()
                msg = self.publish.call_args.args[0].get_html_msg()
                self.assertIn(category.upper().replace('_', ' '), msg['subject'])
                self.assertIn('failed', msg['subject'].lower())
                self.assertIn(reason, msg['message'].lower())
                self.assertNotIn('sensitive details', str(msg))
                self.assertNotIn(gettext('Sync task finish'), msg['message'])
                self.publish.reset_mock()

    def test_completed_import_keeps_the_report_with_individual_errors(self) -> None:
        self.server.search.return_value = [{'username': 'alice'}, {'username': 'bob'}]
        result = ([User(username='alice', name='Alice')], [{'bob': 'Mapping error'}], [])
        with patch.object(LDAPImportUtil, 'perform_import', return_value=result), \
                patch.object(LDAPCacheUtil, 'set_users') as update:
            perform_import('ldap', self.server)
        self.assertEqual(update.call_args.args[0][1]['status'], {'error': 'Mapping error'})
        self.publish.assert_called_once()
        msg = self.publish.call_args.args[0].get_html_msg()
        self.assertIn(gettext('Sync task finish'), msg['message'])
        self.assertIn('Alice', msg['message'])
        self.assertIn('Mapping error', msg['message'])

    def test_import_exception_sends_only_a_failure_report(self) -> None:
        self.server.search.return_value = []
        with patch.object(LDAPImportUtil, 'perform_import', side_effect=ValueError('sensitive details')):
            with self.assertRaises(ValueError):
                perform_import('ldap', self.server)
        self.publish.assert_called_once()
        msg = self.publish.call_args.args[0].get_html_msg()
        self.assertIn('Import failed', msg['message'])
        self.assertNotIn('sensitive details', str(msg))

    def test_failed_notification_preserves_directory_error(self) -> None:
        self.server.search.side_effect = LDAPBindError()
        self.publish.side_effect = RuntimeError('delivery error')
        with self.assertRaises(LDAPBindError):
            perform_import('ldap', self.server)
        self.publish.assert_called_once()

    @override_settings(AUTH_LDAP_SYNC_RECEIVERS=[])
    def test_no_recipients_skips_notification(self) -> None:
        self.server.search.side_effect = LDAPBindError()
        with self.assertRaises(LDAPBindError):
            perform_import('ldap', self.server)
        self.recipients.assert_not_called()
        self.publish.assert_not_called()
