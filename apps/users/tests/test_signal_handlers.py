from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django_auth_ldap.backend import populate_user

from authentication.backends.ldap import LDAPAuthorizationBackend, LDAPHAAuthorizationBackend
from users.models import User


class LDAPUserSourceTest(SimpleTestCase):
    @patch('users.signal_handlers.User.objects.filter')
    def test_new_user_source_matches_ldap_category(self, user_filter: Mock) -> None:
        user_filter.return_value.exists.return_value = False

        for source, backend in (
            (User.Source.ldap.value, LDAPAuthorizationBackend),
            (User.Source.ldap_ha.value, LDAPHAAuthorizationBackend),
        ):
            with self.subTest(source=source):
                user = SimpleNamespace(
                    username='new-user', Source=User.Source, save=Mock()
                )
                ldap_user = SimpleNamespace(category=source)

                populate_user.send(backend, user=user, ldap_user=ldap_user)

                self.assertEqual(user.source, source)
                user.save.assert_called_once_with()
