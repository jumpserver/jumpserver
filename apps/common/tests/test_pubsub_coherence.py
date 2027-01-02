import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.conf import settings
from django.db import transaction
from django.test import SimpleTestCase, TestCase

from common import decorators
from common.utils import connection
from orgs.models import Organization
from orgs.signal_handlers.common import orgs_mapping_for_memory_pub_sub
from settings.models import Setting
from settings.signal_handlers import _LDAP_CERT_SETTINGS, sync_ldap_tls_on_setting_changed
from settings.signals import setting_changed


class ForkReinitializationTests(SimpleTestCase):
    def test_reinitialize_pubsubs_after_fork_detaches_parent_socket_and_runs_reconnect(self) -> None:
        old_conn = Mock()
        old_ps = Mock(subscribed=True, connection=old_conn)
        new_ps = Mock(subscribed=True, connection=Mock())
        publisher = Mock(spec=connection.RedisPubSub, ch='test.fork')
        publisher._new_pubsub.side_effect = [old_ps, new_ps]
        publisher.subscribe = lambda *args, **kwargs: connection.RedisPubSub.subscribe(publisher, *args, **kwargs)

        entered = threading.Event()
        reconnect_calls: list[int] = []

        def poll(timeout: float) -> None:
            entered.set()
            threading.Event().wait(0.05)
            return None

        old_ps.get_message.side_effect = poll
        new_ps.get_message.side_effect = poll

        def on_reconnect() -> None:
            reconnect_calls.append(1)

        with patch.object(connection, '_disconnect_redis_pools_after_fork') as disconnect_mock:
            sub = publisher.subscribe(lambda item: None, on_reconnect=on_reconnect, reinit_on_fork=True)
            self.addCleanup(lambda: _cleanup_entry(publisher))
            self.assertTrue(entered.wait(timeout=2))

            # Reinitialize only this test publisher so live django_ready listeners stay untouched.
            with connection._fork_registry_lock:
                live_entries = [e for e in connection._fork_subscriptions if e.pb is not publisher]
                connection._fork_subscriptions[:] = [e for e in connection._fork_subscriptions if e.pb is publisher]
            self.addCleanup(lambda: _restore_fork_entries(live_entries))

            connection.reinitialize_pubsubs_after_fork()

            disconnect_mock.assert_called_once_with()
            self.assertTrue(sub.unsubscribed)
            # Inherited socket must be detached without calling close() on the parent PubSub.
            self.assertIsNone(old_ps.connection)
            old_ps.close.assert_not_called()
            self.assertEqual(len(reconnect_calls), 1)
            with connection._fork_registry_lock:
                matches = [e for e in connection._fork_subscriptions if e.pb is publisher]
            self.assertEqual(len(matches), 1)
            assert matches[0].subscription is not None
            self.assertIsNot(matches[0].subscription, sub)
            matches[0].subscription.unsubscribe()

    def test_reset_debouncer_after_fork_starts_fresh_loop_thread(self) -> None:
        old_thread = decorators._loop_thread
        old_executor = decorators.executor
        decorators._loop_debouncer_func_task_cache['k'] = object()
        decorators._loop_debouncer_func_args_cache['k'] = {'a': {1}}
        decorators._loop_debouncer_func_task_time_cache['k'] = 1.0

        decorators.reset_debouncer_after_fork()

        self.assertIsNone(decorators._loop_thread)
        self.assertIsNot(decorators.executor, old_executor)
        self.assertEqual(decorators._loop_debouncer_func_task_cache, {})
        self.assertEqual(decorators._loop_debouncer_func_args_cache, {})
        self.assertEqual(decorators._loop_debouncer_func_task_time_cache, {})
        new_loop = decorators.get_loop()
        self.assertTrue(new_loop.is_running())
        self.assertIsNot(decorators._loop_thread, old_thread)
        old_executor.shutdown(wait=False)


def _cleanup_entry(publisher: object) -> None:
    with connection._fork_registry_lock:
        for entry in list(connection._fork_subscriptions):
            if entry.pb is publisher:
                if entry.subscription is not None:
                    entry.subscription.unsubscribe()
                if entry in connection._fork_subscriptions:
                    connection._fork_subscriptions.remove(entry)


def _restore_fork_entries(entries: list[connection._ForkSubscriptionEntry]) -> None:
    with connection._fork_registry_lock:
        for entry in entries:
            if entry not in connection._fork_subscriptions:
                connection._fork_subscriptions.append(entry)


class OrgMappingTransactionTests(TestCase):
    def test_publish_deferred_until_commit_and_skipped_on_rollback(self) -> None:
        with (
            patch.object(Organization, 'expire_orgs_mapping') as expire_local,
            patch.object(orgs_mapping_for_memory_pub_sub, 'publish') as publish_mock,
        ):
            with transaction.atomic():
                org = Organization.objects.create(name='org-commit-coherence-test')
                self.assertGreaterEqual(expire_local.call_count, 1)
                publish_mock.assert_not_called()
            # TestCase wraps tests in an outer atomic block; capture and run on_commit hooks explicitly.
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    org.name = 'org-commit-coherence-updated'
                    org.save(update_fields=['name'])
                    publish_mock.assert_not_called()
            publish_mock.assert_called_once_with(str(org.id))

            publish_mock.reset_mock()
            expire_local.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                try:
                    with transaction.atomic():
                        org.name = 'org-rollback-coherence-test'
                        org.save(update_fields=['name'])
                        self.assertGreaterEqual(expire_local.call_count, 1)
                        publish_mock.assert_not_called()
                        raise RuntimeError('rollback')
                except RuntimeError:
                    pass
            publish_mock.assert_not_called()


class LDAPTLSSettingSyncTests(TestCase):
    def test_cert_setting_map_matches_ldap_tls_util(self) -> None:
        from settings.ldap_tls import LDAPTLSUtil

        expected = {
            content_attr: (category, filename)
            for category, entries in LDAPTLSUtil.FILE_MAP.items()
            for content_attr, filename, _opt in entries.values()
        }
        self.assertEqual(_LDAP_CERT_SETTINGS, expected)

    def test_setting_changed_writes_and_removes_cert_without_importing_ldap(self) -> None:
        with TemporaryDirectory() as tmp_project:
            probe = (
                "import os, stat, sys\n"
                "from pathlib import Path\n"
                "from unittest.mock import patch\n"
                "import django\n"
                "sys.argv = ['manage.py', 'check']\n"
                "django.setup()\n"
                "assert 'ldap' not in sys.modules, 'ldap should not be loaded on setup'\n"
                "from settings.models import Setting\n"
                "from settings.signals import setting_changed\n"
                f"tmp_project = {tmp_project!r}\n"
                "with patch('settings.signal_handlers.PROJECT_DIR', tmp_project):\n"
                "    item = Setting(name='AUTH_LDAP_CACERT_CONTENT', value='\"PEM-DATA\"', encrypted=False)\n"
                "    setting_changed.send(sender=Setting, name='AUTH_LDAP_CACERT_CONTENT', item=item)\n"
                "    cert_path = Path(tmp_project) / 'data' / 'certs' / 'ldap_ca.pem'\n"
                "    assert cert_path.read_text(encoding='utf-8') == 'PEM-DATA'\n"
                "    assert stat.S_IMODE(cert_path.stat().st_mode) == 0o600\n"
                "    assert 'ldap' not in sys.modules, 'ldap should stay deferred after cert write'\n"
                "    cleared = Setting(name='AUTH_LDAP_CACERT_CONTENT', value='\"\"', encrypted=False)\n"
                "    setting_changed.send(sender=Setting, name='AUTH_LDAP_CACERT_CONTENT', item=cleared)\n"
                "    assert not cert_path.exists()\n"
                "    assert 'ldap' not in sys.modules, 'ldap should stay deferred after cert remove'\n"
            )
            result = subprocess.run(
                [sys.executable, '-c', probe],
                cwd=settings.APPS_DIR,
                env=dict(os.environ, DJANGO_SETTINGS_MODULE='jumpserver.settings'),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_direct_signal_atomic_write_and_cleanup(self) -> None:
        with TemporaryDirectory() as tmp_project:
            item = Setting(name='AUTH_LDAP_HA_CERT_CONTENT', value='"CERT-HA"', encrypted=False)
            with (
                patch('settings.signal_handlers.PROJECT_DIR', tmp_project),
                patch('settings.ldap_tls.PROJECT_DIR', tmp_project),
            ):
                sync_ldap_tls_on_setting_changed(sender=Setting, name='AUTH_LDAP_HA_CERT_CONTENT', item=item)
                cert_path = Path(tmp_project) / 'data' / 'certs' / 'ldap_ha_cert.pem'
                self.assertEqual(cert_path.read_text(encoding='utf-8'), 'CERT-HA')
                self.assertEqual(stat.S_IMODE(cert_path.stat().st_mode), 0o600)
                self.assertEqual(list((Path(tmp_project) / 'data' / 'certs').glob('.*.tmp')), [])

                empty = Setting(name='AUTH_LDAP_HA_CERT_CONTENT', value='""', encrypted=False)
                setting_changed.send(sender=Setting, name='AUTH_LDAP_HA_CERT_CONTENT', item=empty)
                self.assertFalse(cert_path.exists())


class LocalCacheInvalidationRegistrationTests(SimpleTestCase):
    def test_cache_channels_are_registered_once_on_the_shared_reader(self) -> None:
        import accounts.signal_handlers as account_handlers
        import assets.signal_handlers.node_assets_mapping as node_handlers
        import orgs.signal_handlers.common as org_handlers
        import terminal.signal_handlers.applet as applet_handlers
        from common.signal_handlers import subscribe_local_cache_invalidations

        self.assertFalse(hasattr(account_handlers, 'subscribe_vault_change'))
        self.assertFalse(hasattr(node_handlers, 'subscribe_node_assets_mapping_expire'))
        self.assertFalse(hasattr(org_handlers, 'subscribe_orgs_mapping_expire'))
        self.assertFalse(hasattr(applet_handlers, 'subscribe_applet_host_change'))
        self.assertTrue(hasattr(org_handlers, 'initialize_debug_org'))

        with patch.object(connection.RedisPubSub, 'subscribe_invalidations') as subscribe:
            subscribe_local_cache_invalidations(sender=type(self))
        subscribe.assert_called_once()
        handlers = subscribe.call_args.args[0]
        self.assertEqual(set(handlers), {
            'fm.orgs_mapping', 'fm.node_asset_mapping', 'fm.applet_host_change', 'refresh_vault',
        })

    def test_shared_invalidation_reader_registers_for_fork_reinit(self) -> None:
        handlers = {
            'fm.orgs_mapping': Mock(),
            'refresh_vault': Mock(),
        }
        subscription = Mock()
        with (
            patch.object(connection.RedisPubSub, '__init__', return_value=None),
            patch.object(connection.RedisPubSub, 'subscribe', return_value=subscription) as subscribe,
        ):
            result = connection.RedisPubSub.subscribe_invalidations(handlers)
        self.assertIs(result, subscription)
        subscribe.assert_called_once_with(handlers, reinit_on_fork=True)
        self.assertNotIn('on_reconnect', subscribe.call_args.kwargs)
