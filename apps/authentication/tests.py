from django.test import RequestFactory, SimpleTestCase, override_settings

from authentication.api.sso import SSOViewSet
from common.utils import reverse
from common.utils.crypto.rsa_aes import RsaAesCryptoSuite
from users.views.profile.password import UserVerifyPasswordView


class RSAEncryptionTests(SimpleTestCase):
    def test_rsa_encrypt_decrypt(self) -> None:
        suite = RsaAesCryptoSuite(None)
        private_key, public_key = suite.gen_key_pair()
        message = 'test-password-$%^&*'
        encrypted = suite.encrypt_with_key_pair(message, public_key)
        self.assertEqual(suite.decrypt_with_key_pair(encrypted, private_key), message)


class SSOLoginRedirectTests(SimpleTestCase):

    def setUp(self):
        self.factory = RequestFactory()

    @override_settings(ALLOWED_HOSTS=['testserver'])
    def test_scheme_relative_next_url_is_rejected(self):
        request = self.factory.get(
            '/api/v1/authentication/sso/login/',
            {'next': '//attacker.example.com'}
        )

        self.assertEqual(SSOViewSet.get_safe_next_url(request), reverse('index'))

    @override_settings(ALLOWED_HOSTS=['testserver'])
    def test_local_next_url_is_preserved(self):
        request = self.factory.get('/api/v1/authentication/sso/login/', {'next': '/ui/#/workbench'})

        self.assertEqual(SSOViewSet.get_safe_next_url(request), '/ui/#/workbench')


class UserVerifyPasswordRedirectTests(SimpleTestCase):

    def setUp(self):
        self.factory = RequestFactory()

    @override_settings(ALLOWED_HOSTS=['testserver'])
    def test_scheme_relative_next_url_is_rejected(self):
        request = self.factory.get(
            '/core/auth/password/verify/',
            {'next': '//attacker.example.com'}
        )
        view = UserVerifyPasswordView()
        view.request = request

        self.assertEqual(view.get_success_url(), '/')

    @override_settings(ALLOWED_HOSTS=['testserver'])
    def test_local_next_url_is_preserved(self):
        request = self.factory.get('/core/auth/password/verify/', {'next': '/ui/#/profile/index'})
        view = UserVerifyPasswordView()
        view.request = request

        self.assertEqual(view.get_success_url(), '/ui/#/profile/index')
