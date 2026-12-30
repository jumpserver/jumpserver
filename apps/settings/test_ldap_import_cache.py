from unittest.mock import patch

from django.core.cache.backends.locmem import LocMemCache
from django.test import TestCase, override_settings

from orgs.models import Organization
from orgs.utils import tmp_to_org
from settings.const import ImportStatus
from settings.tasks.ldap import perform_import
from settings.utils.ldap import LDAPCacheUtil, LDAPServerUtil
from settings.ws import LdapWebsocket
from users.models import User


@override_settings(
    AUTH_LDAP_USER_ATTR_MAP={'groups': 'memberOf'}, AUTH_LDAP_STRICT_SYNC=False,
    AUTH_LDAP_HA_USER_ATTR_MAP={'groups': 'memberOf'}, AUTH_LDAP_HA_STRICT_SYNC=False,
    AUTH_LDAP_HA_SYNC_RECEIVERS=[], XPACK_ENABLED=False,
)
class LDAPImportCacheTests(TestCase):
    group = 'cn=Ops,dc=example,dc=test'

    def setUp(self) -> None:
        org = Organization.default()
        self.enterContext(tmp_to_org(org))
        self.socket = LdapWebsocket()
        self.socket.category = 'ldap'
        self.enterContext(patch('settings.utils.ldap.cache', LocMemCache(self.id(), {})))
        self.search = self.enterContext(patch.object(LDAPServerUtil, 'search'))
        self.cache = LDAPCacheUtil()
        self.alice = {'username': 'alice', 'name': 'Alice', 'email': 'alice@example.test'}

    def import_users(self, *names: str) -> None:
        ok, message = self.socket.run_import_user({'username_list': list(names)})
        self.assertTrue(ok, message)

    def test_selected_import_requires_checked_nested_group_preview(self) -> None:
        self.cache.set_users([{**self.alice, 'groups': []}])
        with self.settings(AUTH_LDAP_EXPAND_NESTED_GROUPS=True):
            ok, _ = self.socket.run_import_user({'username_list': ['alice']})
            self.assertFalse(ok)
            self.assertFalse(User.objects.filter(username='alice').exists())
            LDAPCacheUtil().set_users([{**self.alice, 'groups': [self.group]}])
            self.import_users('alice')
        self.assertTrue(User.objects.get(username='alice').groups.filter(name='AD Ops').exists())
        self.search.assert_not_called()

    def test_full_import_replaces_stale_preview_before_selected_import(self) -> None:
        self.cache.set_users([{**self.alice, 'groups': [self.group]}, {'username': 'removed'}])
        self.search.return_value = [{**self.alice, 'groups': []}]
        self.import_users('*')
        self.import_users('alice')
        self.search.assert_called_once_with()
        self.assertFalse(User.objects.get(username='alice').groups.exists())
        self.assertEqual(self.cache.get_users(), [{**self.alice, 'groups': [], 'status': ImportStatus.ok}])

    def test_scheduled_ha_sync_replaces_empty_memberships_without_touching_primary(self) -> None:
        self.socket.category = 'ldap_ha'
        self.cache.set_users([{'username': 'primary'}])
        LDAPCacheUtil('ldap_ha').set_users([{**self.alice, 'groups': []}])
        self.search.return_value = [{**self.alice, 'groups': [self.group]}]
        perform_import('ldap_ha', LDAPServerUtil(category='ldap_ha'))
        self.import_users('alice')
        self.search.assert_called_once_with()
        self.assertTrue(User.objects.get(username='alice').groups.filter(name='AD Ops').exists())
        self.assertEqual(self.cache.get_users(), [{'username': 'primary'}])

    def test_full_import_rebuilds_missing_preview_and_keeps_other_rows_on_selection(self) -> None:
        bob = {'username': 'bob', 'name': 'Bob', 'email': 'bob@example.test', 'groups': []}
        self.search.return_value = [{**self.alice, 'groups': [self.group]}, bob]
        self.import_users('*')
        expected = [
            {**self.alice, 'groups': [self.group], 'status': ImportStatus.ok},
            {**bob, 'status': ImportStatus.ok},
        ]
        self.assertEqual(self.cache.get_users(), expected)
        self.import_users('alice')
        self.assertEqual(self.cache.get_users(), expected)
        self.search.assert_called_once_with()

    @override_settings(AUTH_LDAP_STRICT_SYNC=True)
    def test_empty_full_result_still_disables_missing_users_and_clears_preview(self) -> None:
        alice = User.objects.create(**self.alice, source='ldap')
        self.cache.set_users([self.alice])
        self.search.return_value = []
        self.import_users('*')
        alice.refresh_from_db()
        self.assertFalse(alice.is_active)
        self.assertEqual(self.cache.get_users(), [])

    def test_failed_search_does_not_replace_last_preview(self) -> None:
        self.cache.set_users([self.alice])
        self.search.side_effect = TimeoutError('timeout')
        ok, _ = self.socket.run_import_user({'username_list': ['*']})
        self.assertFalse(ok)
        self.assertEqual(self.cache.get_users(), [self.alice])
