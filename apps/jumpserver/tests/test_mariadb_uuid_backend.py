from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID

from django.core.exceptions import ImproperlyConfigured
from django.db.models import UUIDField
from django.db.utils import load_backend

from jumpserver.db.backends.mysql import base as mysql_backend
from jumpserver.db.backends.mysql.base import check_mariadb_uuid_compatibility


SETTINGS_PROBE = '''
import json
import sys
from unittest.mock import patch
from jumpserver.conf import Config, ConfigManager

config = Config({
    'SECRET_KEY': 'mariadb-uuid-test-key',
    'BOOTSTRAP_TOKEN': 'mariadb-uuid-test-token',
    **json.loads(sys.stdin.read()),
})
with patch.object(ConfigManager, 'load_user_config', return_value=config):
    from jumpserver.settings.base import DB_MARIADB_NATIVE_UUID
print(json.dumps({'DB_MARIADB_NATIVE_UUID': DB_MARIADB_NATIVE_UUID}))
'''


class FakeCursor:
    def __init__(self, row):
        self.row = row
        self.executed = []

    def execute(self, sql):
        self.executed.append(sql)

    def fetchone(self):
        return self.row


class FakeSettings:
    def __init__(self, native_uuid):
        self.configured = True
        self.DB_MARIADB_NATIVE_UUID = native_uuid


class MariaDBUUIDBackendTests(TestCase):
    @staticmethod
    def _make_connection(name, version=None):
        backend = load_backend(name)
        connection = backend.DatabaseWrapper({'NAME': 'jumpserver'})
        if version is not None:
            connection.mysql_server_data = {
                'version': version,
                'default_storage_engine': 'InnoDB',
                'sql_mode': 'STRICT_TRANS_TABLES',
            }
        return connection

    def test_settings_default_and_opt_in(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith('DB_')}
        for config, environment, expected in (
            ({}, {}, False),
            ({'DB_MARIADB_NATIVE_UUID': True}, {}, True),
            ({}, {'DB_MARIADB_NATIVE_UUID': 'true'}, True),
            ({}, {'DB_MARIADB_NATIVE_UUID': 'false'}, False),
            ({}, {'DB_MARIADB_NATIVE_UUID': '0'}, False),
            ({'DB_MARIADB_NATIVE_UUID': False}, {'DB_MARIADB_NATIVE_UUID': 'true'}, False),
        ):
            with self.subTest(config=config, environment=environment):
                result = subprocess.run(
                    [sys.executable, '-c', SETTINGS_PROBE],
                    input=json.dumps(config),
                    cwd=Path(__file__).resolve().parents[2],
                    env={**env, **environment},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['DB_MARIADB_NATIVE_UUID'], expected)

    def test_uuid_uses_char32_for_ddl_and_query_parameters_without_a_database_probe(self):
        for name in ('jumpserver.db.backends.mysql', 'jumpserver.db.backends.mysql57'):
            with self.subTest(backend=name):
                self.check_uuid_storage(name)

    def check_uuid_storage(self, name):
        connection = self._make_connection(name)
        connection.temporary_connection = Mock(side_effect=AssertionError('Unexpected database probe'))
        field = UUIDField()
        value = UUID('49eaa553-56a5-4cce-ba0f-d706a961a26d')
        self.assertEqual(field.db_type(connection), 'char(32)')
        self.assertEqual(field.get_db_prep_value(value, connection), value.hex)
        connection.temporary_connection.assert_not_called()

    def test_native_uuid_opt_in_follows_django_behavior_by_engine(self):
        field = UUIDField()
        value = UUID('49eaa553-56a5-4cce-ba0f-d706a961a26d')
        cases = (
            ('11.8.6-MariaDB', 'uuid', value),
            ('10.6.18-MariaDB', 'char(32)', value.hex),
            ('8.0.36', 'char(32)', value.hex),
        )
        with patch.object(mysql_backend, 'settings', FakeSettings(True)):
            for name in ('jumpserver.db.backends.mysql', 'jumpserver.db.backends.mysql57'):
                for version, expected_type, expected_value in cases:
                    with self.subTest(backend=name, version=version):
                        connection = self._make_connection(name, version=version)
                        self.assertEqual(field.db_type(connection), expected_type)
                        self.assertEqual(field.get_db_prep_value(value, connection), expected_value)

    def test_preflight_skips_non_mariadb_and_older_mariadb(self):
        for version in ('8.0.36', '10.6.18-MariaDB'):
            with self.subTest(version=version):
                connection = self._make_connection('jumpserver.db.backends.mysql', version=version)
                connection.cursor = Mock(side_effect=AssertionError('Unexpected cursor query'))
                check_mariadb_uuid_compatibility(connection)
                connection.cursor.assert_not_called()

    def _run_preflight(self, version, row, native_uuid):
        connection = self._make_connection('jumpserver.db.backends.mysql', version=version)
        cursor = FakeCursor(row)

        @contextmanager
        def fake_cursor():
            yield cursor

        connection.cursor = fake_cursor
        with patch.object(mysql_backend, 'settings', FakeSettings(native_uuid)):
            check_mariadb_uuid_compatibility(connection)
        return cursor

    def test_preflight_allows_empty_or_matching_schemas(self):
        for row, native_uuid in (
            (None, False),
            (None, True),
            (('char',), False),
            (('uuid',), True),
        ):
            with self.subTest(row=row, native_uuid=native_uuid):
                cursor = self._run_preflight('11.8.6-MariaDB', row, native_uuid)
                self.assertEqual(len(cursor.executed), 1)

    def test_preflight_rejects_mismatched_schemas_with_guidance(self):
        with self.assertRaisesRegex(ImproperlyConfigured, 'DB_MARIADB_NATIVE_UUID=true'):
            self._run_preflight('11.8.6-MariaDB', ('uuid',), False)
        with self.assertRaisesRegex(ImproperlyConfigured, 'DB_MARIADB_NATIVE_UUID=false'):
            self._run_preflight('11.8.6-MariaDB', ('char',), True)
