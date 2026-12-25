import importlib.machinery
import importlib.util
import os
import sqlite3
import subprocess
import sys
import threading
import types
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from common.signal_handlers import clear_response_cache
from settings.models import Setting
from settings.signal_handlers import init_sqlite_db, update_site_url
from terminal.models import Applet


def _load_jms_module() -> Any:
    jms_path = Path(settings.PROJECT_DIR) / 'jms'
    loader = importlib.machinery.SourceFileLoader('jms_bootstrap_test', str(jms_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, 'argv', ['jms', 'status']), patch('django.setup'), patch('os.chdir'):
        loader.exec_module(module)
    return module


class CommonReadyGuardTests(SimpleTestCase):
    def test_skips_django_ready_when_bootstrap_env_set(self) -> None:
        probe = (
            "import os, sys\n"
            "from unittest.mock import patch\n"
            "import django\n"
            "from django.apps import apps\n"
            "from common import signals\n"
            "os.environ['JMS_BOOTSTRAP_SKIP_READY'] = '1'\n"
            "with patch.object(signals.django_ready, 'send') as send:\n"
            "    django.setup()\n"
            "    assert not send.called, 'django_ready should be skipped during bootstrap'\n"
            "common_cfg = apps.get_app_config('common')\n"
            "os.environ.pop('JMS_BOOTSTRAP_SKIP_READY', None)\n"
            "with patch.object(sys, 'argv', ['jms', 'prepare']), patch.object(signals.django_ready, 'send') as send:\n"
            "    common_cfg.ready()\n"
            "    assert not send.called, 'django_ready should be skipped for prepare'\n"
            "with (\n"
            "    patch.object(sys, 'argv', ['jms', 'start', 'web']),\n"
            "    patch.object(signals.django_ready, 'send') as send,\n"
            "    patch('common.apps.close_old_connections'),\n"
            "):\n"
            "    common_cfg.ready()\n"
            "    assert send.call_count == 1, f'expected 1 django_ready send, got {send.call_count}'\n"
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


class StartupBootstrapTests(SimpleTestCase):
    def setUp(self) -> None:
        self.jms = _load_jms_module()

    def test_collect_static_omits_clear_and_skips_current_version(self) -> None:
        with TemporaryDirectory() as tmp_dir, override_settings(STATIC_ROOT=tmp_dir, VERSION='v9.9.9-test'):
            def fake_call_command(command: str, *args: object, **kwargs: object) -> None:
                self.assertEqual(command, 'collectstatic')
                self.assertNotIn('-c', args)
                self.assertNotIn('--clear', args)
                (Path(tmp_dir) / 'app.css').write_text('body {}', encoding='utf-8')

            with patch.object(self.jms.management, 'call_command', side_effect=fake_call_command) as call_cmd:
                self.jms.collect_static()
                self.assertEqual(call_cmd.call_count, 1)
                self.assertEqual((Path(tmp_dir) / '.version').read_text(encoding='utf-8'), 'v9.9.9-test')

                # Same version skips redundant collectstatic.
                self.jms.collect_static()
                self.assertEqual(call_cmd.call_count, 1)

                # Explicit force runs again without --clear.
                self.jms.collect_static(force=True)
                self.assertEqual(call_cmd.call_count, 2)

            # New version runs again.
            with override_settings(VERSION='v9.9.10-test'), patch.object(
                self.jms.management, 'call_command', side_effect=fake_call_command
            ) as call_cmd:
                self.jms.collect_static()
                self.assertEqual(call_cmd.call_count, 1)
                self.assertEqual((Path(tmp_dir) / '.version').read_text(encoding='utf-8'), 'v9.9.10-test')

    def test_prepare_gates_expire_caches_by_version_under_lock(self) -> None:
        version_key = self.jms.LAST_PREPARED_VERSION_CACHE_KEY
        marker_key = f'{self.jms.RESPONSE_CACHE_CLEARED_KEY_PREFIX}:v9.9.8-test'
        cache.delete(version_key)
        cache.delete(marker_key)
        self.addCleanup(cache.delete, version_key)
        self.addCleanup(cache.delete, marker_key)

        events: list[str] = []

        with (
            override_settings(VERSION='v9.9.8-test'),
            patch.object(self.jms, 'check_database_connection', side_effect=lambda: events.append('db')),
            patch.object(self.jms, 'check_redis_connection', return_value=True),
            patch.object(self.jms, '_upgrade_db_unlocked', side_effect=lambda: events.append('upgrade')),
            patch.object(self.jms, 'install_builtin_applets', side_effect=lambda: events.append('applets')),
            patch.object(self.jms, 'init_oauth2_provider', side_effect=lambda: events.append('oauth2')),
            patch.object(self.jms, 'download_ip_db', side_effect=lambda: events.append('ipdb')),
            patch.object(self.jms.management, 'call_command') as call_cmd,
        ):
            self.jms.prepare()
            self.assertEqual(events, ['db', 'upgrade', 'applets', 'oauth2', 'ipdb'])
            call_cmd.assert_called_once_with('expire_caches')
            self.assertEqual(cache.get(version_key), 'v9.9.8-test')

            call_cmd.reset_mock()
            self.jms.prepare()
            call_cmd.assert_not_called()

            # Version bump triggers expire_caches again.
            with override_settings(VERSION='v9.9.9-test'):
                self.addCleanup(cache.delete, f'{self.jms.RESPONSE_CACHE_CLEARED_KEY_PREFIX}:v9.9.9-test')
                self.jms.prepare()
                call_cmd.assert_called_once_with('expire_caches')

    def test_clear_response_cache_runs_once_per_version(self) -> None:
        version_a = 'v8.1.0-test'
        version_b = 'v8.2.0-test'
        key_a = f'core:response_cache_cleared:{version_a}'
        key_b = f'core:response_cache_cleared:{version_b}'
        cache.delete(key_a)
        cache.delete(key_b)
        self.addCleanup(cache.delete, key_a)
        self.addCleanup(cache.delete, key_b)

        with override_settings(DEBUG=False, VERSION=version_a), patch.object(
            cache, 'delete_pattern', create=True,
        ) as delete_pattern:
            clear_response_cache(sender=None)
            clear_response_cache(sender=None)
            delete_pattern.assert_called_once_with('views.decorators.cache.cache_page:*')

        with override_settings(DEBUG=False, VERSION=version_b), patch.object(
            cache, 'delete_pattern', create=True,
        ) as delete_pattern:
            clear_response_cache(sender=None)
            delete_pattern.assert_called_once_with('views.decorators.cache.cache_page:*')

    def test_skip_prepare_bypasses_prepare_steps(self) -> None:
        self.jms.action = 'start'
        self.jms.args = types.SimpleNamespace(services=['web'], daemon=False, force=False, worker=None)
        with (
            patch.dict(os.environ, {'SKIP_PREPARE': 'true', 'JMS_BOOTSTRAP_SKIP_READY': '1'}),
            patch.object(self.jms, 'check_database_connection') as check_db,
            patch.object(self.jms, 'download_ip_db') as download_ip,
            patch.object(self.jms, 'prepare') as prepare_mock,
            patch.object(self.jms.management, 'call_command') as call_cmd,
        ):
            self.jms.start_services()
            check_db.assert_called_once_with()
            download_ip.assert_called_once_with()
            prepare_mock.assert_not_called()
            call_cmd.assert_called_once_with('start', 'web')
            self.assertNotIn('JMS_BOOTSTRAP_SKIP_READY', os.environ)

    def test_prepare_lock_serializes_concurrent_calls(self) -> None:
        active = 0
        max_active = 0
        guard = threading.Lock()
        errors: list[BaseException] = []

        def work() -> None:
            nonlocal active, max_active
            try:
                with self.jms._startup_lock(name='test:startup:prepare:serial', timeout=30):
                    with guard:
                        active += 1
                        max_active = max(max_active, active)
                    threading.Event().wait(0.1)
                    with guard:
                        active -= 1
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(max_active, 1)


class PostMigrateSafetyTests(TestCase):
    def test_update_site_url_is_idempotent(self) -> None:
        for obj in list(Setting.objects.filter(name='SITE_URL')):
            obj.delete()
        with patch.dict(os.environ, {'HOST_IP': '10.0.0.10', 'HTTPS_PORT': '443'}):
            update_site_url()
            update_site_url()
        self.assertEqual(Setting.objects.get(name='SITE_URL').cleaned_value, 'https://10.0.0.10')

    def test_init_sqlite_db_concurrent_and_idempotent(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, 'leak_passwords.db')
            app_config = types.SimpleNamespace(name='settings')
            errors: list[BaseException] = []

            def run_init() -> None:
                try:
                    with override_settings(LEAK_PASSWORD_DB_PATH=db_path):
                        init_sqlite_db(sender=None, app_config=app_config)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=run_init) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(errors, [])
            self.assertTrue(os.path.isfile(db_path))
            with closing(sqlite3.connect(db_path)) as conn:
                index = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='uniq_passwords_password'"
                ).fetchone()
            self.assertIsNotNone(index)


class AppletConcurrentInstallTests(TransactionTestCase):
    def test_concurrent_install_and_swap_rollback(self) -> None:
        import yaml

        with TemporaryDirectory() as root_str:
            root = Path(root_str)
            media = root / 'media'
            source = root / 'source'
            source.mkdir()
            (source / 'manifest.yml').write_text(yaml.safe_dump({
                'name': 'demo_parallel', 'display_name': 'Demo Parallel', 'version': '1.0',
                'author': 'JumpServer', 'type': 'general', 'protocols': ['ssh'],
            }))
            (source / 'setup.yml').write_text('type: exe\n')
            (source / 'icon.png').write_bytes(b'v1')

            errors: list[BaseException] = []

            def worker() -> None:
                from django.db import close_old_connections
                close_old_connections()
                try:
                    with override_settings(MEDIA_ROOT=str(media)):
                        Applet.install_from_dir(source)
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    close_old_connections()

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(errors, [])
            target = media / 'applets' / 'demo_parallel'
            self.assertEqual((target / 'icon.png').read_bytes(), b'v1')
            self.assertEqual(list((media / 'applets').glob('.demo_parallel.*')), [])

            # Verify rollback restores previous package if final rename fails.
            (source / 'icon.png').write_bytes(b'v2')
            real_rename = os.rename
            calls = {'count': 0}

            def flaky_rename(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
                calls['count'] += 1
                if calls['count'] == 2:
                    raise OSError('simulated swap failure')
                real_rename(src, dst)

            with (
                override_settings(MEDIA_ROOT=str(media)),
                patch('os.rename', side_effect=flaky_rename),
                self.assertRaises(OSError),
            ):
                Applet.install_from_dir(source)
            self.assertEqual((target / 'icon.png').read_bytes(), b'v1')
            self.assertEqual(list((media / 'applets').glob('.demo_parallel.*')), [])
