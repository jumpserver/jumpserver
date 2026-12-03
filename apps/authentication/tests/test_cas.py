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
        with patch('django_cas_ng.backends.get_cas_client') as client:
            client.return_value.verify_ticket.return_value = (username, attributes, None)
            user = CASBackend().authenticate(request, 'ticket', 'https://testserver/cas/')
        self.assertIsNotNone(user)
        user.refresh_from_db()
        return user

    def test_unmapped_avatar_is_ignored_on_first_and_repeat_login(self):
        for display_name in ('First name', 'Updated name'):
            with self.subTest(display_name=display_name):
                user = self.login({
                    'displayName': display_name, 'avatar': 'https://cdn.example/' + 'a' * 150,
                    'comment': 'unmapped',
                })
                self.assertEqual(user.name, display_name)
                self.assertFalse(user.avatar)
                self.assertEqual(user.comment, 'unmapped')

    @override_settings(CAS_RENAME_ATTRIBUTES={'portrait': 'photo', 'photo': 'avatar', 'displayName': 'name'})
    def test_avatar_aliases_cannot_replace_an_existing_picture(self):
        user = self.login({'displayName': 'Original'})
        user.avatar = 'avatar/local.png'
        user.save(update_fields=['avatar'])

        for source in ('photo', 'portrait'):
            with self.subTest(source=source):
                user = self.login({source: 'avatar/other.png', 'displayName': 'Updated'})
                self.assertEqual(user.avatar.name, 'avatar/local.png')
                self.assertEqual(user.name, 'Updated')

    @override_settings(CAS_RENAME_ATTRIBUTES={'avatar': 'comment'})
    def test_avatar_is_dropped_even_when_renamed(self):
        user = self.login({'avatar': 'avatar/other.png'})
        self.assertFalse(user.comment)
