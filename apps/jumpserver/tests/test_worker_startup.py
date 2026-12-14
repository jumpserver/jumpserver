import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from common.management.commands.services.services import (
    CeleryAnsibleService, CeleryCombineService, CeleryDefaultService,
)


# Stop before connecting to the broker. Skip application startup jobs and database settings.
WORKER_PROBE = """
import os
import sys
import unittest
from unittest.mock import patch

from celery.apps.worker import Worker
from common.signals import django_ready
from jumpserver.const import CONFIG
from celery_worker import main

CONFIG.DEBUG = CONFIG.DEBUG_DEV = False
test = unittest.TestCase()
queue = sys.argv[1]
sys.argv = sys.argv[2:]
embed_beat = '--jms-embed-beat' in sys.argv
with patch.object(django_ready, 'send'), patch.object(Worker, 'start', autospec=True) as start:
    with test.assertRaises(SystemExit) as exit:
        main()
    test.assertIn(exit.exception.code, (None, 0))
    start.assert_called_once()
    worker = start.call_args.args[0]
    test.assertEqual(set(worker.app.amqp.queues.consume_from), set(queue.split(',')))
    test.assertEqual(worker.pool_cls.__module__, 'celery.concurrency.thread')
    test.assertEqual(worker.concurrency, 3)
    test.assertEqual(worker.hostname, queue + '@test-worker')
    test.assertEqual(worker.options['heartbeat_interval'], 10)
    test.assertTrue(worker.options['without_mingle'])
    test.assertEqual(os.environ['CELERY_SKIP_CHECKS'], 'true')
    test.assertIn('ops.celery.monitor_control', sys.modules)
    test.assertNotIn('--jms-embed-beat', sys.argv)
    test.assertEqual('ops.celery.beat_leader' in sys.modules, embed_beat)
    test.assertFalse({'celery.bin.celery', 'flower', 'prompt_toolkit', 'ldap', 'django_auth_ldap'} & sys.modules.keys())

from django.conf import settings
from settings.models import Setting
for prefix in ('AUTH_LDAP', 'AUTH_LDAP_HA'):
    Setting(name=prefix + '_CONNECT_TIMEOUT', value='27').refresh_setting()
test.assertNotIn('ldap', sys.modules)

from authentication.backends.ldap import LDAPAuthorizationBackend, LDAPHAAuthorizationBackend
from settings.ldap_tls import LDAPTLSUtil
import ldap
for prefix, backend in (('AUTH_LDAP', LDAPAuthorizationBackend), ('AUTH_LDAP_HA', LDAPHAAuthorizationBackend)):
    setattr(settings, prefix, True)
    test.assertTrue(backend.is_enabled())
    options = backend().settings.CONNECTION_OPTIONS
    test.assertEqual(options[ldap.OPT_TIMEOUT], 27)
    Setting(name=prefix + '_CONNECT_TIMEOUT', value='42').refresh_setting()
    test.assertEqual(options[ldap.OPT_NETWORK_TIMEOUT], 42)
    test.assertEqual(options[ldap.OPT_TIMEOUT], 42)
    category = prefix.removeprefix('AUTH_').lower()
    tls = LDAPTLSUtil(category)
    with patch.object(LDAPTLSUtil, 'tls_supports_cert_files', return_value=True), patch(
        'settings.ldap_tls.os.path.isfile', return_value=True,
    ):
        global_options = getattr(settings, prefix + '_GLOBAL_OPTIONS')
        test.assertEqual(dict(global_options), tls.build_global_options())
        test.assertEqual(global_options[ldap.OPT_X_TLS_CACERTFILE], tls.get_cert_file_path(category + '_ca.pem'))
"""


class WorkerStartupTests(SimpleTestCase):
    def test_service_commands(self) -> None:
        for service, queue in (
            (CeleryDefaultService, 'celery'),
            (CeleryAnsibleService, 'ansible'),
            (CeleryCombineService, 'ansible,celery'),
        ):
            with self.subTest(queue=queue), patch.dict(os.environ, SERVER_HOSTNAME='test-worker'):
                instance = service(name='test-worker')
                instance.num = 3
                command = instance.cmd
                self.assertEqual(command[:3], [sys.executable, '-m', 'celery_worker'])
                result = subprocess.run(
                    [sys.executable, '-c', WORKER_PROBE, queue, *command[2:]],
                    cwd=Path(instance.cwd), capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_embedded_beat_follows_default_queue(self) -> None:
        from common.management.commands.services.command import Services

        with patch.dict(os.environ):
            os.environ.pop('CELERY_EMBED_BEAT', None)
            self.assertNotIn(Services.beat, Services.task_services())

        for enabled in (False, True):
            with self.subTest(enabled=enabled), patch.dict(os.environ, CELERY_EMBED_BEAT=str(int(enabled))):
                self.assertEqual(Services.beat in Services.task_services(), not enabled)
                for service, embedded in (
                    (CeleryDefaultService, enabled), (CeleryAnsibleService, False), (CeleryCombineService, enabled),
                ):
                    self.assertEqual('--jms-embed-beat' in service(name='w').cmd, embedded)

        with patch.dict(os.environ, SERVER_HOSTNAME='test-worker', CELERY_EMBED_BEAT='1'):
            instance = CeleryDefaultService(name='test-worker')
            instance.num = 3
            result = subprocess.run(
                [sys.executable, '-c', WORKER_PROBE, 'celery', *instance.cmd[2:]],
                cwd=Path(instance.cwd), capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_beat_skips_system_checks(self) -> None:
        # Beat starts only after `jms` ran checks; running them again imports every URLconf.
        root = Path(__file__).resolve().parents[3]
        env = {key: value for key, value in os.environ.items() if key != 'CELERY_SKIP_CHECKS'}
        result = subprocess.run(
            [sys.executable, '-c', 'import os, start_celery_beat; print(os.environ["CELERY_SKIP_CHECKS"])'],
            cwd=root / 'utils', env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'true')
