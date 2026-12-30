from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils.translation import override
from ldap3 import MOCK_SYNC, Connection, Server
from ldap3.core.exceptions import LDAPBindError, LDAPExceptionError, LDAPSocketReceiveError

from orgs.models import Organization
from orgs.utils import tmp_to_org
from settings.serializers.auth.ldap import LDAPSettingSerializer
from settings.serializers.auth.ldap_ha import LDAPHASettingSerializer
from settings.utils.ldap import LDAPImportUtil, LDAPServerUtil, LDAPTestUtil, LDAPUserGroupMappingError
from users.models import User, UserGroup

BASE_DN = 'dc=example,dc=test'
PEOPLE = f'ou=People,{BASE_DN}'
MAPPING = {'username': 'uid', 'name': 'cn', 'email': 'mail', 'groups': 'memberOf'}
TEAM = f'cn=Team,{BASE_DN}'
OPS = f'cn=Ops,{BASE_DN}'
DEPT = f'cn=Engineering,{BASE_DN}'
ROOT = f'cn=Company,{BASE_DN}'


@override_settings(
    AUTH_LDAP_SEARCH_OU=PEOPLE, AUTH_LDAP_SEARCH_FILTER='(uid=%(user)s)',
    AUTH_LDAP_USER_ATTR_MAP=MAPPING, AUTH_LDAP_EXPAND_NESTED_GROUPS=True,
    AUTH_LDAP_HA_SEARCH_OU=PEOPLE, AUTH_LDAP_HA_SEARCH_FILTER='(uid=%(user)s)',
    AUTH_LDAP_HA_USER_ATTR_MAP=MAPPING, AUTH_LDAP_HA_EXPAND_NESTED_GROUPS=False,
)
class LDAPGroupSearchTests(SimpleTestCase):
    def setUp(self) -> None:
        self.conn = Connection(Server('example.test'), client_strategy=MOCK_SYNC)
        self.conn.bind()
        self.addCleanup(self.conn.unbind)
        for name, groups in [('alice', [TEAM, OPS]), ('bob', [OPS]), ('carol', [])]:
            self.conn.strategy.add_entry(f'uid={name},{PEOPLE}', {
                'objectClass': 'person', 'uid': name, 'cn': name,
                'mail': f'{name}@example.test', 'memberOf': groups,
            })
        for dn, parents in [(TEAM, [DEPT]), (OPS, [DEPT]), (DEPT, [ROOT]), (ROOT, [])]:
            self.conn.strategy.add_entry(dn, {'objectClass': 'group', 'memberOf': parents})

    def search(self, category: str = 'ldap') -> dict[str, list[str]]:
        server = LDAPServerUtil(category=category)
        server._conn = self.conn
        return {user['username']: user['groups'] for user in server.search()}

    def test_shared_parents_are_read_once_per_search(self) -> None:
        with patch.object(self.conn, 'search', wraps=self.conn.search) as search:
            groups = self.search()
        self.assertCountEqual(groups['alice'], [TEAM, OPS, DEPT, ROOT])
        self.assertCountEqual(groups['bob'], [OPS, DEPT, ROOT])
        self.assertEqual(groups['carol'], [])
        self.assertEqual(search.call_count, 6)  # Users, four unique groups, one reverse lookup.
        self.conn.strategy.remove_entry(DEPT)
        self.conn.strategy.add_entry(DEPT, {'objectClass': 'group'})
        self.assertNotIn(ROOT, self.search()['bob'])

    @override_settings(AUTH_LDAP_USER_ATTR_MAP={**MAPPING, 'groups': ' MEMBEROF '})
    def test_mapping_recognition_matches_the_settings_form(self) -> None:
        self.assertCountEqual(self.search()['bob'], [OPS, DEPT, ROOT])

    def test_cycle_does_not_repeat_membership(self) -> None:
        self.conn.strategy.remove_entry(ROOT)
        self.conn.strategy.add_entry(ROOT, {'objectClass': 'group', 'memberOf': [DEPT]})
        self.assertCountEqual(self.search()['bob'], [OPS, DEPT, ROOT])

    def test_missing_parent_rejects_partial_group_data(self) -> None:
        self.conn.strategy.remove_entry(DEPT)
        with self.assertRaises(LDAPUserGroupMappingError):
            self.search()

    def test_successful_group_lookup_without_readable_attributes_is_rejected(self) -> None:
        server = LDAPServerUtil()
        entry = Mock()
        entry.objectClass.values = entry.memberOf.values = []
        server._conn = Mock(result={'result': 0}, entries=[entry])
        with self.assertRaises(LDAPUserGroupMappingError):
            server._expand_nested_groups([{'groups': [DEPT]}], [], deadline=float('inf'))

    def test_user_with_hidden_memberof_is_not_treated_as_leaving_all_groups(self) -> None:
        dn = f'uid=carol,{PEOPLE}'
        self.conn.strategy.remove_entry(dn)
        self.conn.strategy.add_entry(dn, {'objectClass': 'user', 'uid': 'carol'})
        with patch.object(self.conn, 'search', wraps=self.conn.search) as search:
            self.assertEqual(self.search()['carol'], [])
        # A user with no groups and a top-level group share the same lookup.
        self.assertEqual(search.call_count, 6)
        reverse_filter = search.call_args.kwargs['search_filter']
        self.assertIn(f'(member={dn})', reverse_filter)
        self.assertIn(f'(member={ROOT})', reverse_filter)
        self.conn.strategy.add_entry(f'cn=Other,{BASE_DN}', {'objectClass': 'group', 'member': [dn]})
        with self.assertRaises(LDAPUserGroupMappingError):
            self.search()

    def test_reverse_lookup_batches_by_domain_and_escapes_dns(self) -> None:
        server = LDAPServerUtil()
        server._conn = self.conn
        special = f'cn=Dev (*),{BASE_DN}'
        other = 'cn=Ops,dc=other,dc=test'
        self.conn.strategy.add_entry(other, {'objectClass': 'group'})
        dns = [f'cn=Team{i},{BASE_DN}' for i in range(100)] + [special, other]
        with patch.object(self.conn, 'search', wraps=self.conn.search) as search:
            server._check_empty_memberships(dns, deadline=float('inf'))
        self.assertEqual([call.kwargs['search_base'] for call in search.call_args_list],
                         [BASE_DN, BASE_DN, 'dc=other,dc=test'])
        self.conn.strategy.add_entry(f'cn=Parent,{BASE_DN}', {'objectClass': 'group', 'member': [special]})
        with self.assertRaises(LDAPUserGroupMappingError):
            server._check_empty_memberships(dns, deadline=float('inf'))

    def test_reverse_lookup_failure_is_not_a_group_removal(self) -> None:
        server = LDAPServerUtil()
        server._conn = Mock(result={'result': 50}, entries=[])
        with self.assertRaises(LDAPUserGroupMappingError):
            server._check_empty_memberships([DEPT], deadline=float('inf'))
        with self.assertRaises(LDAPSocketReceiveError):
            server._check_empty_memberships([DEPT], deadline=0)

    @override_settings(AUTH_LDAP_HA_EXPAND_NESTED_GROUPS=True)
    def test_hidden_memberof_is_not_a_group_removal(self) -> None:
        self.conn.strategy.remove_entry(DEPT)
        self.conn.strategy.add_entry(DEPT, {'objectClass': 'group'})
        self.conn.strategy.remove_entry(ROOT)
        self.conn.strategy.add_entry(ROOT, {'objectClass': 'group', 'member': [DEPT]})
        for category in ('ldap', 'ldap_ha'):
            with self.subTest(category=category), self.assertRaises(LDAPUserGroupMappingError):
                self.search(category)
        self.conn.strategy.remove_entry(ROOT)
        self.assertCountEqual(self.search()['bob'], [OPS, DEPT])

    def test_unsuccessful_user_search_is_not_an_empty_directory(self) -> None:
        with self.settings(AUTH_LDAP_SEARCH_OU=f'ou=Missing,{BASE_DN}'):
            with self.assertRaises(LDAPExceptionError):
                self.search()

    @override_settings(AUTH_LDAP_SERVER_URI='ldap://example.test', AUTH_LDAP_HA_SERVER_URI='ldap://example.test')
    def test_rejected_bind_closes_connection_before_search(self) -> None:
        for category in ('ldap', 'ldap_ha'):
            with self.subTest(category=category), patch('settings.utils.ldap.Connection') as connection:
                conn = connection.return_value
                conn.bind.return_value = False
                with self.assertRaises(LDAPBindError):
                    LDAPServerUtil(category=category).search()
                conn.search.assert_not_called()
                conn.unbind.assert_called_once_with()

    @override_settings(AUTH_LDAP_SERVER_URI='ldap://example.test')
    def test_rejected_bind_keeps_configuration_error_message(self) -> None:
        with override('en'), patch('settings.utils.ldap.Connection') as connection:
            connection.return_value.bind.return_value = False
            with self.assertRaisesMessage(LDAPBindError, 'Please enter correct Bind DN and Password'):
                LDAPTestUtil().test_bind_dn()

    def test_nested_lookup_respects_search_timeout(self) -> None:
        server = LDAPServerUtil()
        server._conn = self.conn
        with self.assertRaises(LDAPSocketReceiveError):
            server._expand_nested_groups([{'groups': [TEAM]}], [], deadline=0)

    def test_ha_and_primary_are_independent(self) -> None:
        with patch.object(self.conn, 'search', wraps=self.conn.search) as search:
            self.assertEqual(self.search('ldap_ha')['bob'], [OPS])
            self.assertEqual(search.call_count, 1)
        with self.settings(AUTH_LDAP_HA_EXPAND_NESTED_GROUPS=True, AUTH_LDAP_EXPAND_NESTED_GROUPS=False):
            self.assertCountEqual(self.search('ldap_ha')['bob'], [OPS, DEPT, ROOT])
            self.assertEqual(self.search()['bob'], [OPS])

    @override_settings(AUTH_LDAP_USER_ATTR_MAP={**MAPPING, 'groups': 'distinguishedName'})
    def test_ou_mapping_is_not_expanded(self) -> None:
        with patch.object(self.conn, 'search', wraps=self.conn.search) as search:
            self.assertEqual(self.search()['bob'], [f'uid=bob,{PEOPLE}'])
            self.assertEqual(search.call_count, 1)

    def test_toggle_invalidates_the_matching_preview_cache(self) -> None:
        for category, cls in [('ldap', LDAPSettingSerializer), ('ldap_ha', LDAPHASettingSerializer)]:
            field = f'AUTH_{category.upper()}_EXPAND_NESTED_GROUPS'
            serializer = cls(data={field: True}, partial=True)
            serializer.is_valid(raise_exception=True)
            self.assertTrue(serializer.validated_data[field])
            with patch('settings.utils.ldap.cache.delete') as delete:
                serializer.post_save()
            delete.assert_called_once_with(f'CACHE_KEY_{category.upper()}_USERS_V2')


@override_settings(AUTH_LDAP_USER_ATTR_MAP=MAPPING, AUTH_LDAP_STRICT_SYNC=False)
class LDAPGroupImportTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.alice = {'username': 'alice', 'name': 'Alice', 'email': 'alice@example.test'}
        self.util = LDAPImportUtil()
        self.sync(groups=[TEAM])
        self.user = User.objects.get(username='alice')
        self.local = UserGroup.objects.create(name='Manual')
        self.local.users.add(self.user)

    def sync(self, **attrs: object) -> None:
        _, errors, _ = self.util.perform_import([{**self.alice, **attrs}], [self.org])
        self.assertFalse(errors)

    def test_last_group_is_removed_only_for_the_imported_user(self) -> None:
        team = UserGroup.objects.get(name='AD Team')
        other = User.objects.create(username='other', name='Other', email='other@example.test')
        team.users.add(other)
        self.sync(groups=[TEAM, DEPT, ROOT])
        self.assertTrue(self.user.groups.filter(name='AD Company').exists())
        self.sync(groups=[TEAM])
        self.assertFalse(self.user.groups.filter(name='AD Company').exists())
        self.sync(groups=[])
        self.assertEqual(list(self.user.groups.all()), [self.local])
        self.assertEqual(list(team.users.all()), [other])

    def test_missing_or_unmapped_groups_are_not_an_empty_membership(self) -> None:
        self.sync()
        self.assertTrue(self.user.groups.filter(name='AD Team').exists())
        with self.settings(AUTH_LDAP_USER_ATTR_MAP={'username': 'uid'}):
            self.sync(groups=[])
        self.assertTrue(self.user.groups.filter(name='AD Team').exists())

    def test_escaped_comma_preserves_existing_group_and_grants(self) -> None:
        legacy = UserGroup.objects.create(name='AD Ops\\')
        legacy.users.add(self.user)
        self.sync(groups=[TEAM, r'CN=Ops\, East,OU=Groups,DC=example,DC=test'])
        self.assertTrue(self.user.groups.filter(pk=legacy.pk).exists())
        self.assertFalse(UserGroup.objects.filter(name='AD Ops, East').exists())

    def test_group_removal_is_scoped_to_selected_organization(self) -> None:
        other_org = Organization.objects.create(name='Other LDAP organization')
        with tmp_to_org(other_org):
            other_team = UserGroup.objects.create(name='AD Team')
            other_team.users.add(self.user)
        self.sync(groups=[])
        self.assertFalse(self.user.groups.filter(name='AD Team').exists())
        with tmp_to_org(other_org):
            self.assertTrue(other_team.users.filter(pk=self.user.pk).exists())

    def test_failed_user_update_keeps_previous_membership(self) -> None:
        with patch.object(self.util, 'update_or_create', side_effect=ValueError('test error')):
            _, errors, _ = self.util.perform_import([{**self.alice, 'groups': []}], [self.org])
        self.assertEqual(errors, [{'alice': 'test error'}])
        self.assertTrue(self.user.groups.filter(name='AD Team').exists())
