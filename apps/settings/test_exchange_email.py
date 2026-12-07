from django.test import SimpleTestCase, override_settings

from jumpserver.rewriting.exchange import EmailBackend


@override_settings(EMAIL_HOST='https://mail.example.org/EWS/Exchange.asmx')
class ExchangeEmailBackendTestCase(SimpleTestCase):
    def test_login_name_and_mailbox(self):
        for username, sender, mailbox in (
            ('mailer', 'mailbox@example.org', 'mailbox@example.org'),
            (r'EXAMPLE\mailer', 'mailbox@example.org', 'mailbox@example.org'),
            ('mailer@example.org', 'alias@example.org', 'mailer@example.org'),
            ('mailer@example.org', '', 'mailer@example.org'),
        ):
            with self.subTest(username=username, sender=sender), self.settings(EMAIL_FROM=sender):
                backend = EmailBackend(username=username, password='test')
                backend.open()
                self.assertEqual(backend._connection.protocol.credentials.username, username)
                self.assertEqual(backend._connection.primary_smtp_address, mailbox)

    @override_settings(EMAIL_FROM='')
    def test_short_login_requires_sender_address(self):
        backend = EmailBackend(username='mailer', password='test')
        with self.assertRaisesRegex(ValueError, 'sender email address'):
            backend.open()

    @override_settings(EMAIL_FROM='saved@example.org')
    def test_short_login_uses_requested_mailbox(self):
        backend = EmailBackend(username='mailer', password='test', mailbox='edited@example.org')
        backend.open()
        self.assertEqual(backend._connection.primary_smtp_address, 'edited@example.org')
