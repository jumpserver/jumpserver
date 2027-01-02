import asyncio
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

            old_lock = connection._fork_registry_lock
            connection.reinitialize_pubsubs_after_fork()
            self.assertIsNot(connection._fork_registry_lock, old_lock)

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
        old_lock = decorators._loop_thread_lock
        decorators._loop_debouncer_func_task_cache['k'] = object()
        decorators._loop_debouncer_func_args_cache['k'] = {'a': {1}}
        decorators._loop_debouncer_func_task_time_cache['k'] = 1.0
        self.addCleanup(lambda: _stop_loop_thread(old_thread))

        decorators.reset_debouncer_after_fork()

        self.assertIsNone(decorators._loop_thread)
        self.assertIsNot(decorators.executor, old_executor)
        self.assertIsNot(decorators._loop_thread_lock, old_lock)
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


def _stop_loop_thread(thread: decorators.EventLoopThread | None) -> None:
    if thread is None:
        return
    loop = thread.get_loop()
    if loop.is_running():
        def _cancel_and_stop() -> None:
            for task in asyncio.all_tasks(loop):
                task.cancel()
            loop.call_later(0.05, loop.stop)

        loop.call_soon_threadsafe(_cancel_and_stop)
    thread.join(timeout=2)
    if not loop.is_closed():
        loop.close()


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

    def test_cold_start_syncs_ldap_tls_files_from_db(self) -> None:
        from settings.signal_handlers import on_django_ready_add_db_config

        Setting.update_or_create(
            name='AUTH_LDAP_CACERT_CONTENT', value='COLD-START-PEM',
            encrypted=True, category='ldap',
        )
        with TemporaryDirectory() as tmp_project:
            with (
                patch('settings.signal_handlers.PROJECT_DIR', tmp_project),
                patch('settings.ldap_tls.PROJECT_DIR', tmp_project),
            ):
                on_django_ready_add_db_config(sender=type(self))
                cert_path = Path(tmp_project) / 'data' / 'certs' / 'ldap_ca.pem'
                self.assertEqual(cert_path.read_text(encoding='utf-8'), 'COLD-START-PEM')
                self.assertEqual(stat.S_IMODE(cert_path.stat().st_mode), 0o600)

    def test_sync_all_ldap_tls_files_removes_stale_files_when_db_rows_missing(self) -> None:
        from settings.signal_handlers import _LDAP_CERT_SETTINGS, _sync_all_ldap_tls_files

        for setting_name in _LDAP_CERT_SETTINGS:
            item = Setting.objects.filter(name=setting_name).first()
            if item is not None and item.pk:
                item.delete()
        with TemporaryDirectory() as tmp_project:
            cert_dir = Path(tmp_project) / 'data' / 'certs'
            cert_dir.mkdir(parents=True)
            stale_paths = []
            for _category, filename in _LDAP_CERT_SETTINGS.values():
                path = cert_dir / filename
                path.write_text('STALE', encoding='utf-8')
                stale_paths.append(path)
            with patch('settings.signal_handlers.PROJECT_DIR', tmp_project):
                _sync_all_ldap_tls_files()
            for path in stale_paths:
                self.assertFalse(path.exists(), path)

    def test_remove_cert_file_ignores_missing_and_concurrent_unlink(self) -> None:
        from settings.ldap_tls import LDAPTLSUtil

        with TemporaryDirectory() as tmp_project:
            with patch('settings.ldap_tls.PROJECT_DIR', tmp_project):
                util = LDAPTLSUtil('ldap')
                util.remove_cert_file('ldap_ca.pem')

                util.write_cert_file('ldap_ca.pem', 'PEM')
                errors: list[BaseException] = []

                def _remove() -> None:
                    try:
                        util.remove_cert_file('ldap_ca.pem')
                    except BaseException as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=_remove) for _ in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=2)
                self.assertEqual(errors, [])
                self.assertFalse((Path(tmp_project) / 'data' / 'certs' / 'ldap_ca.pem').exists())

    def test_settings_reconnect_refreshes_db_settings_and_cert_files(self) -> None:
        from settings.signal_handlers import _on_settings_reconnect

        with (
            patch('settings.signal_handlers.Setting.refresh_all_settings') as refresh_mock,
            patch('settings.signal_handlers._sync_all_ldap_tls_files') as sync_mock,
        ):
            _on_settings_reconnect()
        refresh_mock.assert_called_once_with()
        sync_mock.assert_called_once_with()

    def test_ldap_certificate_clear_api_publishes_when_value_already_empty(self) -> None:
        from rest_framework.test import APIClient
        from users.models import User

        admin = User.objects.create_superuser(
            username='ldap-cert-clear-admin', password='unused-password',
            name='LDAP cert clear admin', email='ldap-cert-clear-admin@example.com',
        )
        Setting.update_or_create(
            name='AUTH_LDAP_CACERT_CONTENT', value='',
            encrypted=True, category='ldap',
        )
        changed, _ = Setting.update_or_create(
            name='AUTH_LDAP_CACERT_CONTENT', value='',
            encrypted=True, category='ldap',
        )
        self.assertFalse(changed)

        client = APIClient()
        client.force_authenticate(admin)
        with TemporaryDirectory() as tmp_project:
            cert_dir = Path(tmp_project) / 'data' / 'certs'
            cert_dir.mkdir(parents=True)
            stale = cert_dir / 'ldap_ca.pem'
            stale.write_text('STALE-CA', encoding='utf-8')
            with (
                patch('settings.ldap_tls.PROJECT_DIR', tmp_project),
                patch('settings.signal_handlers.setting_pub_sub.publish') as publish_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.post(
                    '/api/v1/settings/ldap/certificate/clear/',
                    {'field': 'AUTH_LDAP_CACERT_CONTENT'},
                    format='json',
                )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json(), {'cleared': True})
            self.assertFalse(stale.exists())
            publish_mock.assert_called_once_with('AUTH_LDAP_CACERT_CONTENT')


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
