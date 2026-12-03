import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.http import HttpResponseRedirect
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from authentication.backends.cas import CASBackend
from authentication.backends.cas.views import CASLoginView, LoginView
from common.utils import FlashMessageUtil


@override_settings(
    CACHES={
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        }
    },
    CAS_RETRY_LOGIN=False,
    SESSION_ENGINE='django.contrib.sessions.backends.signed_cookies',
)
class CASLoginViewTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_failed_authentication_redirects_to_direct_login(self):
        request = self.factory.get(
            '/api/v1/authentication/cas/login/', {'ticket': 'invalid'}
        )
        request.user = AnonymousUser()
        request.session = SessionStore()

        with patch('django_cas_ng.views.get_cas_client'), patch(
            'django_cas_ng.views.authenticate', return_value=None
        ):
            response = CASLoginView.as_view()(request)

        location = urlsplit(response.url)
        self.assertEqual(location.path, reverse('common:flash-message'))

        message_code = parse_qs(location.query)['code'][0]
        message_data = FlashMessageUtil.get_message_by_code(message_code)
        self.assertEqual(
            message_data['redirect_url'],
            reverse('authentication:login') + '?admin=1',
        )
        self.assertEqual(str(message_data['error']), 'Login failed.')

    def test_successful_response_is_unchanged(self):
        request = self.factory.get('/api/v1/authentication/cas/login/')
        expected_response = HttpResponseRedirect('/target/')

        with patch.object(LoginView, 'get', return_value=expected_response):
            response = CASLoginView.as_view()(request)

        self.assertIs(response, expected_response)


@override_settings(
    CAS_APPLY_ATTRIBUTES_TO_USER=True,
    CAS_RENAME_ATTRIBUTES={'displayName': 'name'},
    CAS_ORG_IDS=['00000000-0000-0000-0000-000000000002'],
)
class CASAttributeTests(TestCase):
    def login(self, attributes, username='cas-profile'):
        request = RequestFactory().get('/')
        request.session = {}
        self.session = request.session
        with patch('django_cas_ng.backends.get_cas_client') as client:
            client.return_value.verify_ticket.return_value = (username, attributes, None)
            user = CASBackend().authenticate(request, 'ticket', 'https://testserver/cas/')
        self.assertIsNotNone(user)
        user.refresh_from_db()
        return user

    def test_only_mapped_attributes_are_saved_on_first_and_repeat_login(self):
        for display_name in ('First name', 'Updated name'):
            with self.subTest(display_name=display_name):
                user = self.login({
                    'displayName': display_name, 'avatar': 'https://cdn.example/' + 'a' * 150,
                    'comment': 'unmapped',
                })
                self.assertEqual(user.name, display_name)
                self.assertFalse(user.avatar)
                self.assertNotEqual(user.comment, 'unmapped')
                self.assertEqual(self.session['attributes']['comment'], 'unmapped')

    @override_settings(CAS_RENAME_ATTRIBUTES={'photo': 'avatar', 'displayName': 'name'})
    def test_invalid_mapped_avatar_preserves_existing_picture(self):
        user = self.login({'photo': 'avatar/local.png'})
        self.assertEqual(user.avatar.name, 'avatar/local.png')
        for photo in ('avatar/' + 'a' * 100, 'https://cdn.example/a.jpg', ['avatar/p.png'], 'avatar/../image.png'):
            with self.subTest(photo=photo), self.assertLogs('jumpserver.authentication.backends.cas.backends'):
                user = self.login({'photo': photo, 'displayName': 'Updated name'})
                self.assertEqual(user.avatar.name, 'avatar/local.png')
                self.assertEqual(user.name, 'Updated name')

    @override_settings(CAS_USERNAME_ATTRIBUTE='login')
    def test_unmapped_login_attribute_identifies_user(self):
        user = self.login({'login': 'other-user', 'displayName': 'Mapped name'})
        self.assertEqual(user.username, 'other-user')
        self.assertEqual(user.name, 'Mapped name')

    @override_settings(CAS_APPLY_ATTRIBUTES_TO_USER=False)
    def test_disabled_mapping_leaves_profile_untouched(self):
        user = self.login({'displayName': 'Ignored name', 'avatar': 'avatar/ignored.png'})
        self.assertNotEqual(user.name, 'Ignored name')
        self.assertFalse(user.avatar)

    @override_settings(CAS_RENAME_ATTRIBUTES={'photo': 'name', 'name': 'avatar'})
    def test_overlapping_mappings_use_original_attribute_values(self):
        user = self.login({'photo': 'Display name', 'name': 'avatar/local.png'})
        self.assertEqual(user.name, 'Display name')
        self.assertEqual(user.avatar.name, 'avatar/local.png')

    def test_same_name_mapping_from_json(self):
        mapping = json.loads('{"avatar":"avatar"}')
        with override_settings(CAS_RENAME_ATTRIBUTES=mapping):
            user = self.login({'avatar': 'avatar/portrait.png'})
        self.assertEqual(user.avatar.name, 'avatar/portrait.png')

    def test_failed_verification_sends_failure_signal(self):
        backend = CASBackend()
        with patch('django_cas_ng.backends.get_cas_client') as client, patch.object(
            backend, 'send_backend_auth_failed_signal'
        ) as failure:
            client.return_value.verify_ticket.return_value = (None, None, None)
            request = RequestFactory().get('/')
            self.assertIsNone(backend.authenticate(request, 'invalid', 'https://testserver/cas/'))
            failure.assert_called_once_with(request=request)
