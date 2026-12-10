import socket
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pyzipper
from django.test import SimpleTestCase, override_settings
from django.utils import translation

from accounts.automations.change_secret.manager import ChangeSecretManager
from common.const import Status


class ChangeSecretReportTests(SimpleTestCase):
    def test_mail_failures_allow_other_recipients_and_clean_up_reports(self):
        users = [
            SimpleNamespace(email='first@example.org', secret_key='first-key', lang='en'),
            SimpleNamespace(email='second@example.org', secret_key='', lang='en'),
            SimpleNamespace(email='third@example.org', secret_key='third-key', lang='en'),
            SimpleNamespace(email='last@example.org', secret_key='last-key', lang='en'),
        ]
        manager = object.__new__(ChangeSecretManager)
        manager.execution = SimpleNamespace(snapshot={'name': 'rotation'}, recipients=users)
        manager.secret_type = None
        manager.record_map = {}
        manager.name_record_mapper = {'host': SimpleNamespace(status='success')}
        manager.status = Status.success
        manager.create_file = lambda records, path: Path(path).write_bytes(b'test report')
        manager.print_log = Mock()

        for protocol in ('smtp', 'exchange'):
            with self.subTest(protocol=protocol), TemporaryDirectory() as root:
                report_dir = Path(root) / 'tmp'
                report_dir.mkdir()
                backend = f'jumpserver.rewriting.{protocol}.EmailBackend.send_messages'
                outcomes = [socket.gaierror(-2, 'DNS'), 0, 1, socket.gaierror(-2, 'DNS')]
                with (
                    override_settings(BASE_DIR=Path(root) / 'apps', EMAIL_PROTOCOL=protocol,
                                      EMAIL_BACKEND='django.core.mail.backends.dummy.EmailBackend'),
                    translation.override('en'),
                    patch(backend, side_effect=outcomes) as send,
                ):
                    manager.print_log.reset_mock()
                    manager.send_report_if_need()

                messages = [call.args[0][0] for call in send.call_args_list]
                self.assertEqual([message.to for message in messages], [[user.email] for user in users])
                self.assertEqual([len(message.attachments) for message in messages], [1, 0, 1, 1])
                with pyzipper.AESZipFile(BytesIO(messages[2].attachments[0].content)) as archive:
                    self.assertEqual(archive.read(archive.namelist()[0], pwd=b'third-key'), b'test report')
                self.assertEqual([call.args[1] for call in manager.print_log.call_args_list],
                                 ['error', 'error', 'success', 'error'])
                self.assertEqual(manager.status, Status.success)
                self.assertEqual(list(report_dir.iterdir()), [])
