import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from common.management.commands.services.services import (
    CeleryAnsibleService, CeleryCombineService, CeleryDefaultService, CeleryNotificationsService,
)


# A fresh interpreter catches accidental imports masked by Django's test runner.
# Exercise the actual worker command up to (but not including) broker connection.
WORKER_PROBE = """
import sys
import unittest
from unittest.mock import patch

from celery.apps.worker import Worker
from common.signals import django_ready
from jumpserver.const import CONFIG
from celery_worker import main

CONFIG.DEBUG = CONFIG.DEBUG_DEV = False
test = unittest.TestCase()
sys.argv = sys.argv[1:]
queue = sys.argv[sys.argv.index('-Q') + 1]
embedded = '--jms-embed-beat' in sys.argv
with patch.object(django_ready, 'send'), patch.object(Worker, 'start', autospec=True) as start:
    with test.assertRaises(SystemExit) as exit:
        main()
    test.assertIn(exit.exception.code, (None, 0))
    start.assert_called_once()
    worker = start.call_args.args[0]

test.assertEqual(set(worker.app.amqp.queues.consume_from), set(queue.split(',')))
test.assertEqual(worker.hostname, queue + '@test-worker')
test.assertEqual(worker.concurrency, int(sys.argv[sys.argv.index('-c') + 1]))
test.assertEqual(worker.options['heartbeat_interval'], 10)
test.assertTrue(worker.options['without_mingle'])
test.assertIn('ops.tasks.run_ops_job', worker.app.tasks)
test.assertIn('accounts.tasks.vault.sync_secret_to_vault', worker.app.tasks)
test.assertIn('ops.celery.monitor_control', sys.modules)
test.assertIn('ops.celery.signal_handler', sys.modules)
if 'celery' in queue.split(','):
    from terminal.startup import CeleryTerminal
from tickets.plugins import ticket_plugins
test.assertIn('view_secret', {plugin.type for plugin in ticket_plugins.all()})
test.assertFalse({
    'celery.bin.celery', 'prompt_toolkit', 'ops.ansible.runner',
    'audits.serializers', 'terminal.serializers', 'settings.serializers', 'users.serializers',
    'tickets.serializers', 'accounts.serializers', 'common.serializers.dynamic',
    'authentication.backends.oidc.backends', 'authentication.backends.radius.backends',
    'ldap', 'django_auth_ldap', 'bs4', 'markdownify', 'premailer',
} & sys.modules.keys())

if 'notifications' in queue.split(','):
    from ops.celery import NOTIFICATION_TASKS

    test.assertFalse(set(NOTIFICATION_TASKS) - worker.app.tasks.keys())
    for name in NOTIFICATION_TASKS:
        test.assertEqual(worker.app.amqp.router.route({}, name)['queue'].name, 'notifications')

if queue == 'notifications':
    from celery.concurrency.prefork import TaskPool

    test.assertEqual(worker.prefetch_multiplier, 1)
else:
    from celery.concurrency.thread import TaskPool
test.assertIs(worker.pool_cls, TaskPool)
test.assertNotIn('--jms-embed-beat', sys.argv)
test.assertEqual('ops.celery.beat_leader' in sys.modules, embedded)
"""

LDAP_PROBE = """
from types import SimpleNamespace
from unittest.mock import Mock
from django.conf import settings
from settings.models import Setting

for prefix, timeout in [('AUTH_LDAP', 27), ('AUTH_LDAP_HA', 32)]:
    for value in (10, timeout):
        Setting(name=prefix + '_CONNECT_TIMEOUT', value=str(value)).refresh_setting()
test.assertFalse({'ldap', 'django_auth_ldap'} & sys.modules.keys())

from authentication.backends.ldap import LDAPAuthorizationBackend, LDAPHAAuthorizationBackend
from django_auth_ldap.backend import populate_user
from settings.ldap_tls import LDAPTLSUtil
import ldap

for prefix, backend, timeout in [
    ('AUTH_LDAP', LDAPAuthorizationBackend, 27),
    ('AUTH_LDAP_HA', LDAPHAAuthorizationBackend, 32),
]:
    setattr(settings, prefix, True)
    options = backend().settings.CONNECTION_OPTIONS
    test.assertEqual(dict(options.items())[ldap.OPT_TIMEOUT], timeout)
    Setting(name=prefix + '_CONNECT_TIMEOUT', value='42').refresh_setting()
    test.assertEqual(options[ldap.OPT_NETWORK_TIMEOUT], 42)
    test.assertEqual(options[ldap.OPT_TIMEOUT], 42)

    override = {}
    with patch.object(settings, prefix + '_CONNECTION_OPTIONS', override):
        Setting(name=prefix + '_CONNECT_TIMEOUT', value='45').refresh_setting()
    test.assertEqual(override, {ldap.OPT_NETWORK_TIMEOUT: 45, ldap.OPT_TIMEOUT: 45})

    category = prefix.removeprefix('AUTH_').lower()
    with patch.object(LDAPTLSUtil, 'tls_supports_cert_files', return_value=True), patch(
        'settings.ldap_tls.os.path.isfile', return_value=True,
    ):
        tls = LDAPTLSUtil(category)
        options = getattr(settings, prefix + '_GLOBAL_OPTIONS')
        test.assertEqual(options[ldap.OPT_X_TLS_CACERTFILE], tls.get_cert_file_path(category + '_ca.pem'))

    with patch('users.signal_handlers.User.objects.filter') as users:
        users.return_value.exists.return_value = False
        user = SimpleNamespace(username='new-user', save=Mock())
        populate_user.send(backend, user=user, ldap_user=SimpleNamespace(category=category))
        test.assertEqual(user.source, category)
        user.save.assert_called_once_with()
"""


class WorkerStartupTests(SimpleTestCase):
    def test_notification_isolation_configuration(self) -> None:
        probe = """
from unittest.mock import patch
from jumpserver.conf import Config, ConfigManager

config = Config({'SECRET_KEY': 'test-key', 'BOOTSTRAP_TOKEN': 'test-token'})
with patch.object(ConfigManager, 'load_user_config', return_value=config):
    from jumpserver import settings
print(settings.NOTIFICATION_WORKER_ISOLATED)
"""
        key = 'NOTIFICATION_WORKER_ISOLATED'
        for value, expected in (
            (None, False), ('false', False), ('0', False), ('true', True), ('1', True), ('typo', None),
        ):
            with self.subTest(value=value):
                env = os.environ.copy()
                env.pop(key, None)
                if value is not None:
                    env[key] = value
                result = subprocess.run(
                    [sys.executable, '-c', probe], cwd=Path(__file__).resolve().parents[2],
                    env=env, capture_output=True, text=True, timeout=30,
                )
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(key, result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), str(expected))

    def test_worker_commands_and_deferred_dependencies(self) -> None:
        for service, embed, isolated in (
            (CeleryCombineService, True, True), (CeleryCombineService, False, True),
            (CeleryDefaultService, True, True), (CeleryAnsibleService, True, True),
            (CeleryNotificationsService, True, True),
            (CeleryDefaultService, True, False), (CeleryCombineService, False, False),
        ):
            with (
                self.subTest(service=service.__name__, embed=embed, isolated=isolated),
                self.settings(NOTIFICATION_WORKER_ISOLATED=isolated),
                patch.dict(os.environ, SERVER_HOSTNAME='test-worker', CELERY_SKIP_CHECKS='1',
                           NOTIFICATION_WORKER_ISOLATED=str(int(isolated)),
                           CELERY_EMBED_BEAT=str(int(embed)), XPACK_ENABLED='0'),
            ):
                instance = service(name='test-worker')
                cmd = instance.cmd
                index = cmd.index('-m')
                probe = WORKER_PROBE + (LDAP_PROBE if service is CeleryCombineService and embed else '')
                result = subprocess.run(
                    [*cmd[:index], '-c', probe, *cmd[index + 1:]],
                    cwd=instance.cwd, capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
