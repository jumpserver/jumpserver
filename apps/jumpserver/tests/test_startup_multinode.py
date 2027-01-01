import importlib.machinery
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import types
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import redis
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from common.signal_handlers import RESPONSE_CACHE_CLEARED_TTL, clear_response_cache
from common.utils.lock import AcquireFailed
from settings.models import Setting
from settings.signal_handlers import init_sqlite_db, update_site_url
from terminal.models import Applet


def _load_jms_module() -> Any:
    jms_path = Path(settings.PROJECT_DIR) / 'jms'
    loader = importlib.machinery.SourceFileLoader('jms_bootstrap_test', str(jms_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    previous_skip_ready = os.environ.get('JMS_BOOTSTRAP_SKIP_READY')
    try:
        with patch.object(sys, 'argv', ['jms', 'status']), patch('django.setup'), patch('os.chdir'):
            loader.exec_module(module)
    finally:
        if previous_skip_ready is None:
            os.environ.pop('JMS_BOOTSTRAP_SKIP_READY', None)
        else:
            os.environ['JMS_BOOTSTRAP_SKIP_READY'] = previous_skip_ready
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

    def test_collect_static_omits_clear_and_reruns_for_same_version(self) -> None:
        with TemporaryDirectory() as tmp_dir, override_settings(STATIC_ROOT=tmp_dir, VERSION='v9.9.9-test'):
            collected: list[tuple[str, tuple[object, ...]]] = []
            real_call_command = self.jms.management.call_command

            def tracking_call_command(command: str, *args: object, **kwargs: object) -> None:
                collected.append((command, args))
                self.assertEqual(command, 'collectstatic')
                self.assertNotIn('-c', args)
                self.assertNotIn('--clear', args)
                real_call_command(command, *args, **kwargs)

            with patch.object(self.jms.management, 'call_command', side_effect=tracking_call_command):
                self.jms.collect_static()
                self.assertEqual(len(collected), 1)

                # VERSION is unchanged across a release train, so collect again.
                self.jms.collect_static()
                self.assertEqual(len(collected), 2)

    def test_collect_static_rollback_restores_content_and_keeps_old_files(self) -> None:
        with TemporaryDirectory() as root_str:
            root = Path(root_str)
            static_root = root / 'static'
            source_dir = root / 'src'
            js_dir = source_dir / 'js'
            js_dir.mkdir(parents=True)
            source_js = js_dir / 'jumpserver.js'

            def write_source(content: str, mtime: int) -> None:
                source_js.write_text(content, encoding='utf-8')
                os.utime(source_js, (mtime, mtime))

            with override_settings(
                STATIC_ROOT=str(static_root),
                STATICFILES_DIRS=(str(source_dir),),
            ):
                write_source('console.log("v1")\n', 1_700_000_000)
                self.jms.collect_static()
                published = static_root / 'js' / 'jumpserver.js'
                self.assertEqual(published.read_text(encoding='utf-8'), 'console.log("v1")\n')

                write_source('console.log("v2")\n', 1_800_000_000)
                self.jms.collect_static()
                self.assertEqual(published.read_text(encoding='utf-8'), 'console.log("v2")\n')

                leftover = static_root / 'legacy-only.js'
                leftover.write_text('old-node\n', encoding='utf-8')

                # Rollback to v1 content with an older source mtime.
                write_source('console.log("v1")\n', 1_600_000_000)
                self.jms.collect_static()
                self.assertEqual(published.read_text(encoding='utf-8'), 'console.log("v1")\n')
                self.assertEqual(leftover.read_text(encoding='utf-8'), 'old-node\n')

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
            patch.object(self.jms, '_upgrade_db_unlocked', side_effect=lambda *args, **kwargs: events.append('upgrade')),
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

            # After the prepare wave expires, the same VERSION refreshes caches again.
            cache.delete(version_key)
            self.jms.prepare()
            call_cmd.assert_called_once_with('expire_caches')

            # Version bump triggers expire_caches again.
            call_cmd.reset_mock()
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
            ttl = getattr(cache, 'ttl')(key_a)
            self.assertIsNotNone(ttl)
            self.assertGreater(ttl, 0)
            self.assertLessEqual(ttl, RESPONSE_CACHE_CLEARED_TTL)
            self.assertEqual(RESPONSE_CACHE_CLEARED_TTL, self.jms.STARTUP_PREPARE_WAVE_TTL)

            cache.delete(key_a)
            clear_response_cache(sender=None)
            self.assertEqual(delete_pattern.call_count, 2)

        with override_settings(DEBUG=False, VERSION=version_b), patch.object(
            cache, 'delete_pattern', create=True,
        ) as delete_pattern:
            clear_response_cache(sender=None)
            delete_pattern.assert_called_once_with('views.decorators.cache.cache_page:*')

    def test_clear_response_cache_deletes_marker_on_exception(self) -> None:
        version = 'v8.3.0-test'
        key = f'core:response_cache_cleared:{version}'
        cache.delete(key)
        self.addCleanup(cache.delete, key)

        with override_settings(DEBUG=False, VERSION=version), patch.object(
            cache, 'delete_pattern', create=True, side_effect=RuntimeError('cache down'),
        ):
            clear_response_cache(sender=None)
        self.assertIsNone(cache.get(key))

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

    def test_startup_lock_optional_falls_back_when_acquire_raises(self) -> None:
        lock = types.SimpleNamespace(
            acquire=lambda **kwargs: (_ for _ in ()).throw(redis.RedisError('acquire failed')),
            release=lambda: None,
        )
        with (
            patch.object(self.jms, 'check_redis_connection', return_value=True),
            patch('common.utils.lock.DistributedLock', return_value=lock),
        ):
            with self.jms._startup_lock(name='test:startup:prepare:fallback', required=False) as acquired:
                self.assertFalse(acquired)

    def test_upgrade_db_aborts_when_redis_probe_fails(self) -> None:
        with (
            patch.dict(os.environ, {self.jms.SINGLE_NODE_UPGRADE_ENV: ''}, clear=False),
            patch.object(self.jms, 'check_redis_connection', return_value=False),
            patch.object(self.jms, '_upgrade_db_unlocked') as upgrade,
        ):
            os.environ.pop(self.jms.SINGLE_NODE_UPGRADE_ENV, None)
            with self.assertRaises(SystemExit) as raised:
                self.jms.upgrade_db()
            self.assertEqual(raised.exception.code, 11)
            upgrade.assert_not_called()

    def test_upgrade_db_aborts_when_lock_acquire_fails(self) -> None:
        lock = types.SimpleNamespace(
            acquire=lambda **kwargs: (_ for _ in ()).throw(redis.RedisError('acquire failed')),
            release=lambda: None,
        )
        with (
            patch.object(self.jms, 'check_redis_connection', return_value=True),
            patch('common.utils.lock.DistributedLock', return_value=lock),
            patch.object(self.jms, '_upgrade_db_unlocked') as upgrade,
        ):
            os.environ.pop(self.jms.SINGLE_NODE_UPGRADE_ENV, None)
            with self.assertRaises(redis.RedisError):
                self.jms.upgrade_db()
            upgrade.assert_not_called()

    def test_upgrade_db_single_node_mode_allows_offline_upgrade(self) -> None:
        with (
            patch.dict(os.environ, {self.jms.SINGLE_NODE_UPGRADE_ENV: 'true'}),
            patch.object(self.jms, 'check_redis_connection', return_value=False),
            patch.object(self.jms, '_upgrade_db_unlocked') as upgrade,
        ):
            self.jms.upgrade_db()
            upgrade.assert_called_once()

    def test_expire_caches_skip_does_not_renew_wave_ttl(self) -> None:
        version_key = self.jms.LAST_PREPARED_VERSION_CACHE_KEY
        cache.delete(version_key)
        self.addCleanup(cache.delete, version_key)

        with override_settings(VERSION='v9.9.6-test'):
            cache.set(version_key, 'v9.9.6-test', timeout=30)
            ttl_before = getattr(cache, 'ttl')(version_key)
            self.assertFalse(self.jms.expire_caches())
            ttl_after = getattr(cache, 'ttl')(version_key)
            self.assertIsNotNone(ttl_before)
            self.assertIsNotNone(ttl_after)
            self.assertLessEqual(ttl_after, ttl_before)
            self.assertLessEqual(ttl_after, 30)

            with patch.object(cache, 'set', wraps=cache.set) as cache_set:
                with (
                    patch.object(self.jms, 'check_database_connection'),
                    patch.object(self.jms, 'check_redis_connection', return_value=True),
                    patch.object(self.jms, '_upgrade_db_unlocked'),
                    patch.object(self.jms, 'install_builtin_applets'),
                    patch.object(self.jms, 'init_oauth2_provider'),
                    patch.object(self.jms, 'download_ip_db'),
                    patch.object(self.jms.management, 'call_command') as call_cmd,
                ):
                    self.jms.prepare()
                    call_cmd.assert_not_called()
                written_keys = [call.args[0] for call in cache_set.call_args_list if call.args]
                self.assertNotIn(version_key, written_keys)

    def test_expire_caches_failure_does_not_write_wave_cache(self) -> None:
        version_key = self.jms.LAST_PREPARED_VERSION_CACHE_KEY
        cache.delete(version_key)
        self.addCleanup(cache.delete, version_key)

        with (
            override_settings(VERSION='v9.9.5-test'),
            patch.object(self.jms, 'check_database_connection'),
            patch.object(self.jms, 'check_redis_connection', return_value=True),
            patch.object(self.jms, '_upgrade_db_unlocked'),
            patch.object(self.jms, 'install_builtin_applets'),
            patch.object(self.jms, 'init_oauth2_provider'),
            patch.object(self.jms, 'download_ip_db'),
            patch.object(self.jms.management, 'call_command', side_effect=RuntimeError('expire failed')),
        ):
            self.assertFalse(self.jms.expire_caches())
            self.jms.prepare()
            self.assertIsNone(cache.get(version_key))

    def test_prepare_cache_set_failure_does_not_abort_startup(self) -> None:
        version_key = self.jms.LAST_PREPARED_VERSION_CACHE_KEY
        cache.delete(version_key)
        self.addCleanup(cache.delete, version_key)

        original_set = cache.set

        def flaky_set(
            key: str,
            value: object,
            timeout: float | None = None,
            version: int | None = None,
        ) -> object:
            if key == version_key:
                raise redis.RedisError('set failed')
            return original_set(key, value, timeout=timeout, version=version)

        with (
            override_settings(VERSION='v9.9.4-test'),
            patch.object(self.jms, 'check_database_connection'),
            patch.object(self.jms, 'check_redis_connection', return_value=True),
            patch.object(self.jms, '_upgrade_db_unlocked'),
            patch.object(self.jms, 'install_builtin_applets'),
            patch.object(self.jms, 'init_oauth2_provider'),
            patch.object(self.jms, 'download_ip_db'),
            patch.object(self.jms.management, 'call_command'),
            patch.object(cache, 'set', side_effect=flaky_set),
        ):
            self.jms.prepare()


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
                    init_sqlite_db(sender=None, app_config=app_config)
                except BaseException as exc:
                    errors.append(exc)

            with override_settings(LEAK_PASSWORD_DB_PATH=db_path):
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

    def test_init_sqlite_db_accepts_bare_filename(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            previous_cwd = os.getcwd()
            os.chdir(tmp_dir)
            self.addCleanup(os.chdir, previous_cwd)
            db_path = 'leak_passwords.db'
            app_config = types.SimpleNamespace(name='settings')
            with override_settings(LEAK_PASSWORD_DB_PATH=db_path):
                init_sqlite_db(sender=None, app_config=app_config)
            self.assertTrue(os.path.isfile(db_path))


class SiteUrlConcurrencyTests(TransactionTestCase):
    def test_update_site_url_concurrent_inside_transaction(self) -> None:
        for obj in list(Setting.objects.filter(name='SITE_URL')):
            obj.delete()
        errors: list[BaseException] = []

        def worker() -> None:
            from django.db import close_old_connections
            close_old_connections()
            try:
                with transaction.atomic():
                    update_site_url()
            except BaseException as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        with patch.dict(os.environ, {'HOST_IP': '10.0.0.11', 'HTTPS_PORT': '443'}):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(Setting.objects.get(name='SITE_URL').cleaned_value, 'https://10.0.0.11')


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
                    Applet.install_from_dir(source)
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    close_old_connections()

            with override_settings(MEDIA_ROOT=str(media)):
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

    def test_install_from_dir_lock_timeout_raises(self) -> None:
        import yaml

        with TemporaryDirectory() as root_str:
            root = Path(root_str)
            media = root / 'media'
            source = root / 'source'
            source.mkdir()
            (source / 'manifest.yml').write_text(yaml.safe_dump({
                'name': 'demo_timeout', 'display_name': 'Demo Timeout', 'version': '1.0',
                'author': 'JumpServer', 'type': 'general', 'protocols': ['ssh'],
            }))
            (source / 'setup.yml').write_text('type: exe\n')
            (source / 'icon.png').write_bytes(b'v1')

            lock = types.SimpleNamespace(acquire=lambda **kwargs: False, release=lambda: None)
            with (
                override_settings(MEDIA_ROOT=str(media)),
                patch('common.utils.lock.DistributedLock', return_value=lock),
                self.assertRaises(AcquireFailed) as raised,
            ):
                Applet.install_from_dir(source, lock_timeout=0)
            self.assertIn('Timed out acquiring applet install lock', str(raised.exception))

    def test_install_from_dir_rollback_oserror_does_not_mask_original(self) -> None:
        import yaml

        with TemporaryDirectory() as root_str:
            root = Path(root_str)
            media = root / 'media'
            source = root / 'source'
            source.mkdir()
            (source / 'manifest.yml').write_text(yaml.safe_dump({
                'name': 'demo_rollback', 'display_name': 'Demo Rollback', 'version': '1.0',
                'author': 'JumpServer', 'type': 'general', 'protocols': ['ssh'],
            }))
            (source / 'setup.yml').write_text('type: exe\n')
            (source / 'icon.png').write_bytes(b'v1')

            with override_settings(MEDIA_ROOT=str(media)):
                Applet.install_from_dir(source)
                (source / 'icon.png').write_bytes(b'v2')
                real_rename = os.rename
                calls = {'count': 0}

                def flaky_rename(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
                    calls['count'] += 1
                    if calls['count'] == 2:
                        raise OSError('simulated swap failure')
                    if calls['count'] == 3:
                        raise OSError('simulated rollback failure')
                    real_rename(src, dst)

                with (
                    patch('os.rename', side_effect=flaky_rename),
                    self.assertRaises(OSError) as raised,
                ):
                    Applet.install_from_dir(source)
                self.assertEqual(str(raised.exception), 'simulated swap failure')
                self.assertEqual(list((media / 'applets').glob('.demo_rollback.*.tmp')), [])

    def test_install_from_dir_failure_keeps_db_platform_and_manifest_aligned(self) -> None:
        import yaml
        from assets.models import Platform

        with TemporaryDirectory() as root_str:
            root = Path(root_str)
            media = root / 'media'
            source = root / 'source'
            source.mkdir()

            def write_package(version: str, charset: str) -> None:
                (source / 'manifest.yml').write_text(yaml.safe_dump({
                    'name': 'demo_atomic', 'display_name': 'Demo Atomic', 'version': version,
                    'author': 'JumpServer', 'type': 'general', 'protocols': ['ssh'],
                }))
                (source / 'setup.yml').write_text('type: exe\n')
                (source / 'icon.png').write_bytes(version.encode())
                (source / 'platform.yml').write_text(yaml.safe_dump({
                    'name': 'DemoAtomicPlatform', 'category': 'custom', 'type': 'demo',
                    'charset': charset,
                    'protocols': [{'name': 'ssh', 'port': 22, 'primary': True}],
                }))
                action = source / 'automations' / 'ping'
                action.mkdir(parents=True, exist_ok=True)
                (action / 'main.yml').write_text('---\n', encoding='utf-8')
                (action / 'manifest.yml').write_text(yaml.safe_dump({
                    'id': 'demo_atomic_ping', 'name': 'Ping', 'method': 'ping',
                    'category': ['custom'], 'type': ['demo'],
                }))

            with override_settings(MEDIA_ROOT=str(media)):
                write_package('1.0', 'utf-8')
                Applet.install_from_dir(source)
                applet = Applet.objects.get(name='demo_atomic')
                platform = applet.get_related_platform()
                self.assertIsNotNone(platform)
                assert platform is not None
                self.assertIsNotNone(platform.package)
                assert platform.package is not None
                package_manifest = Path(platform.package.path) / 'platform.yml'
                self.assertTrue(package_manifest.is_file())

                write_package('2.0', 'gbk')
                real_rename = os.rename
                calls = {'count': 0}

                def flaky_rename(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
                    calls['count'] += 1
                    if calls['count'] == 2:
                        raise OSError('simulated swap failure')
                    real_rename(src, dst)

                with (
                    patch('os.rename', side_effect=flaky_rename),
                    self.assertRaises(OSError),
                ):
                    Applet.install_from_dir(source)

                applet = Applet.objects.get(name='demo_atomic')
                related_platform = applet.get_related_platform()
                self.assertIsNotNone(related_platform)
                assert related_platform is not None
                platform = Platform.objects.get(id=related_platform.id)
                disk_manifest = yaml.safe_load((media / 'applets' / 'demo_atomic' / 'manifest.yml').read_text())
                disk_platform = yaml.safe_load(package_manifest.read_text())
                self.assertEqual(applet.version, '1.0')
                self.assertEqual(disk_manifest['version'], '1.0')
                self.assertEqual(platform.charset, 'utf-8')
                self.assertEqual(disk_platform['charset'], 'utf-8')

    def test_platform_package_copytree_failure_cleans_temp_dirs(self) -> None:
        import yaml

        with TemporaryDirectory() as root_str:
            root = Path(root_str)
            media = root / 'media'
            source = root / 'source'
            source.mkdir()
            (source / 'manifest.yml').write_text(yaml.safe_dump({
                'name': 'demo_partial', 'display_name': 'Demo Partial', 'version': '1.0',
                'author': 'JumpServer', 'type': 'general', 'protocols': ['ssh'],
            }))
            (source / 'setup.yml').write_text('type: exe\n')
            (source / 'icon.png').write_bytes(b'icon')
            (source / 'platform.yml').write_text(yaml.safe_dump({
                'name': 'DemoPartialPlatform', 'category': 'custom', 'type': 'demo',
                'protocols': [{'name': 'ssh', 'port': 22, 'primary': True}],
            }))
            action = source / 'automations' / 'ping'
            action.mkdir(parents=True)
            (action / 'main.yml').write_text('---\n', encoding='utf-8')
            (action / 'manifest.yml').write_text(yaml.safe_dump({
                'id': 'demo_partial_ping', 'name': 'Ping', 'method': 'ping',
                'category': ['custom'], 'type': ['demo'],
            }))

            real_copytree = shutil.copytree

            def flaky_copytree(
                src: str | os.PathLike[str],
                dst: str | os.PathLike[str],
                *args: Any,
                **kwargs: Any,
            ) -> Any:
                dst_path = Path(dst)
                if 'platforms' in dst_path.parts and dst_path.name.endswith('.tmp'):
                    dst_path.mkdir(parents=True, exist_ok=True)
                    (dst_path / 'PARTIAL_WRITE.txt').write_text('partial', encoding='utf-8')
                    raise OSError('simulated partial platform copy')
                return real_copytree(src, dst, *args, **kwargs)

            with (
                override_settings(MEDIA_ROOT=str(media)),
                patch('terminal.models.applet.applet.shutil.copytree', side_effect=flaky_copytree),
                self.assertRaises(OSError),
            ):
                Applet.install_from_dir(source)

            self.assertEqual(list((media / 'applets').glob('.demo_partial.*')), [])
            packages_root = media / 'platforms' / 'packages' / 'by-id'
            leftovers = list(packages_root.glob('.*.tmp')) if packages_root.exists() else []
            self.assertEqual(leftovers, [])
            self.assertFalse(any(packages_root.rglob('PARTIAL_WRITE.txt')) if packages_root.exists() else False)


class StartupLockLossTests(TransactionTestCase):
    def setUp(self) -> None:
        self.jms = _load_jms_module()

    def _delete_startup_lock(self) -> None:
        from common.utils.connection import get_redis_client
        get_redis_client(cache_alias='blocking').delete('lock:{core:startup:prepare}')

    def test_lock_loss_during_collectstatic_prevents_second_migrate_overlap(self) -> None:
        collect_started = threading.Event()
        release_collect = threading.Event()
        migrate_windows: list[tuple[str, float, float]] = []
        migrate_active = 0
        max_migrate = 0
        guard = threading.Lock()
        errors: list[BaseException] = []
        migrate_callers: list[str] = []

        def fake_collect() -> None:
            if threading.current_thread().name == 'node-a':
                collect_started.set()
                self.assertTrue(release_collect.wait(10))

        def fake_migrate() -> None:
            nonlocal migrate_active, max_migrate
            started = time.monotonic()
            with guard:
                migrate_active += 1
                max_migrate = max(max_migrate, migrate_active)
                migrate_callers.append(threading.current_thread().name)
            time.sleep(0.2)
            with guard:
                migrate_active -= 1
                migrate_windows.append((threading.current_thread().name, started, time.monotonic()))

        def run_upgrade() -> None:
            from django.db import close_old_connections
            close_old_connections()
            try:
                self.jms.upgrade_db()
            except BaseException as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        with (
            patch.object(self.jms, 'collect_static', side_effect=fake_collect),
            patch.object(self.jms, 'perform_db_migrate', side_effect=fake_migrate),
        ):
            thread_a = threading.Thread(target=run_upgrade, name='node-a')
            thread_a.start()
            self.assertTrue(collect_started.wait(10))
            self._delete_startup_lock()
            thread_b = threading.Thread(target=run_upgrade, name='node-b')
            thread_b.start()
            thread_b.join(timeout=15)
            release_collect.set()
            thread_a.join(timeout=15)

        self.assertFalse(thread_a.is_alive())
        self.assertFalse(thread_b.is_alive())
        self.assertEqual(max_migrate, 1)
        self.assertEqual(migrate_callers, ['node-b'])
        self.assertTrue(any(isinstance(exc, SystemExit) and exc.code == 12 for exc in errors))

    def test_lock_loss_during_migrate_blocks_concurrent_migrate(self) -> None:
        migrate_started = threading.Event()
        release_migrate = threading.Event()
        migrate_active = 0
        max_migrate = 0
        guard = threading.Lock()
        errors: list[BaseException] = []
        migrate_callers: list[str] = []
        real_call_command = self.jms.management.call_command

        def fake_call_command(command: str, *args: object, **kwargs: object) -> object:
            nonlocal migrate_active, max_migrate
            if command != 'migrate':
                return real_call_command(command, *args, **kwargs)
            with guard:
                migrate_active += 1
                max_migrate = max(max_migrate, migrate_active)
                migrate_callers.append(threading.current_thread().name)
            migrate_started.set()
            self.assertTrue(release_migrate.wait(10))
            with guard:
                migrate_active -= 1
            return None

        def run_upgrade() -> None:
            from django.db import close_old_connections
            close_old_connections()
            try:
                self.jms.upgrade_db()
            except BaseException as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        with (
            patch.object(self.jms, 'collect_static'),
            patch.object(self.jms.management, 'call_command', side_effect=fake_call_command),
        ):
            thread_a = threading.Thread(target=run_upgrade, name='node-a')
            thread_a.start()
            self.assertTrue(migrate_started.wait(10))
            self._delete_startup_lock()
            thread_b = threading.Thread(target=run_upgrade, name='node-b')
            thread_b.start()
            time.sleep(0.5)
            with guard:
                self.assertEqual(migrate_active, 1)
                self.assertEqual(max_migrate, 1)
            release_migrate.set()
            thread_a.join(timeout=15)
            thread_b.join(timeout=15)

        self.assertFalse(thread_a.is_alive())
        self.assertFalse(thread_b.is_alive())
        self.assertEqual(max_migrate, 1)
        self.assertEqual(migrate_callers[0], 'node-a')
        self.assertIn('node-b', migrate_callers)
        self.assertTrue(any(isinstance(exc, SystemExit) and exc.code == 12 for exc in errors))
