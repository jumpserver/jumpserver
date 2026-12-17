import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import TestCase

from django.db import NotSupportedError, models
from jumpserver.db.backends.mysql.base import DatabaseWrapper as MySQLDatabaseWrapper

from jumpserver.db.backends.mysql57.base import DatabaseWrapper


SETTINGS_PROBE = '''
import json
import sys
from unittest.mock import patch
from jumpserver.conf import Config, ConfigManager

config = Config({
    'SECRET_KEY': 'mysql57-test-key',
    'BOOTSTRAP_TOKEN': 'mysql57-test-token',
    **json.loads(sys.stdin.read()),
})
with patch.object(ConfigManager, 'load_user_config', return_value=config):
    from jumpserver.settings.base import DATABASES
print(json.dumps(DATABASES['default']))
'''


class MySQL57SettingsTests(TestCase):
    def probe(self, config=None, environment=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith('DB_')}
        result = subprocess.run(
            [sys.executable, '-c', SETTINGS_PROBE], input=json.dumps(config or {}),
            cwd=Path(__file__).resolve().parents[2], env={**env, **(environment or {})},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_compatibility_requires_explicit_opt_in(self):
        for config, environment, expected in (
            ({}, {}, 'jumpserver.db.backends.mysql'),
            ({'DB_MYSQL57_COMPAT': True}, {}, 'jumpserver.db.backends.mysql57'),
            ({}, {'DB_MYSQL57_COMPAT': 'true'}, 'jumpserver.db.backends.mysql57'),
            ({}, {'DB_MYSQL57_COMPAT': 'false'}, 'jumpserver.db.backends.mysql'),
            ({}, {'DB_MYSQL57_COMPAT': '0'}, 'jumpserver.db.backends.mysql'),
            ({'DB_MYSQL57_COMPAT': False}, {'DB_MYSQL57_COMPAT': 'true'}, 'jumpserver.db.backends.mysql'),
        ):
            with self.subTest(config=config, environment=environment):
                self.assertEqual(self.probe(config, environment)['ENGINE'], expected)

    def test_non_mysql_backend_is_unchanged(self):
        for engine in ('postgresql', 'sqlite3', 'vastbase'):
            with self.subTest(engine=engine):
                config = {'DB_ENGINE': engine, 'DB_MYSQL57_COMPAT': True}
                expected = 'django_vastbase_backend' if engine == 'vastbase' else f'django.db.backends.{engine}'
                self.assertEqual(self.probe(config)['ENGINE'], expected)

    def test_mysql_connection_options_are_preserved(self):
        config = {'DB_MYSQL57_COMPAT': True, 'DB_USE_SSL': True, 'DB_HOST': 'db.example.test'}
        database = self.probe(config)
        self.assertEqual(database['HOST'], 'db.example.test')
        self.assertTrue(database['ATOMIC_REQUESTS'])
        self.assertEqual(database['OPTIONS']['init_command'], "SET sql_mode='STRICT_TRANS_TABLES'")
        self.assertIn('ssl', database['OPTIONS'])


class MySQL57BackendTests(TestCase):
    @staticmethod
    def connection(version, backend=DatabaseWrapper):
        connection = backend({})
        connection.mysql_server_data = {
            'version': version,
            'default_storage_engine': 'InnoDB',
            'sql_mode': 'STRICT_TRANS_TABLES',
        }
        return connection

    def test_only_opt_in_backend_accepts_mysql57(self):
        self.connection('5.7.36').check_database_version_supported()
        with self.assertRaises(NotSupportedError):
            self.connection('5.7.36', MySQLDatabaseWrapper).check_database_version_supported()
        for version in ('5.6.51', '5.7.12', '8.0.10', '10.4.34-MariaDB'):
            with self.subTest(version=version), self.assertRaises(NotSupportedError):
                self.connection(version).check_database_version_supported()

    def test_mysql57_capabilities_exclude_unsupported_sql(self):
        features = self.connection('5.7.36').features
        self.assertTrue(features.has_select_for_update)
        self.assertTrue(features.supports_json_field)
        for name in (
            'has_select_for_update_nowait', 'has_select_for_update_skip_locked',
            'has_select_for_update_of', 'supports_over_clause',
            'supports_frame_range_fixed_distance', 'supports_index_column_ordering',
            'supports_expression_indexes', 'supports_column_check_constraints',
        ):
            with self.subTest(feature=name):
                self.assertFalse(getattr(features, name))

    def test_mysql57_uses_plain_regexp_for_both_lookups(self) -> None:
        for version in ('5.7.36', '5.7.25-OceanBase-v4.1.0.0'):
            connection = self.connection(version)
            for lookup in ('regex', 'iregex'):
                with self.subTest(version=version, lookup=lookup):
                    self.assertEqual(connection.ops.regex_lookup(lookup), '%s REGEXP %s')

    def test_mysql57_uses_legacy_column_rename(self) -> None:
        connection = self.connection('5.7.36')
        old_field = models.CharField(max_length=32, null=True)
        old_field.set_attributes_from_name('domain')
        new_field = models.CharField(max_length=32, null=True)
        new_field.set_attributes_from_name('zone')
        editor = connection.SchemaEditorClass(connection, collect_sql=True)
        sql = editor._rename_field_sql('assets_asset', old_field, new_field, 'varchar(32)')
        self.assertEqual(sql, 'ALTER TABLE `assets_asset` CHANGE `domain` `zone` varchar(32) NULL')

    def test_early_mysql57_groups_by_all_selected_columns(self):
        self.assertFalse(self.connection('5.7.13').features.allows_group_by_selected_pks)
        self.assertTrue(self.connection('5.7.15').features.allows_group_by_selected_pks)

    def test_modern_mysql_and_mariadb_keep_upstream_behavior(self):
        for version in ('8.0.11', '8.0.36', '8.4.0', '10.5.1-MariaDB', '10.11.6-MariaDB'):
            with self.subTest(version=version):
                compat = self.connection(version)
                upstream = self.connection(version, MySQLDatabaseWrapper)
                compat.check_database_version_supported()
                for name in (
                    'minimum_database_version', 'has_select_for_update_nowait',
                    'has_select_for_update_skip_locked', 'has_select_for_update_of',
                    'supports_over_clause', 'supports_frame_range_fixed_distance',
                    'supports_index_column_ordering',
                ):
                    self.assertEqual(getattr(compat.features, name), getattr(upstream.features, name), name)
                for lookup in ('regex', 'iregex'):
                    self.assertEqual(compat.ops.regex_lookup(lookup), upstream.ops.regex_lookup(lookup))
                self.assertEqual(
                    compat.SchemaEditorClass(compat, collect_sql=True).sql_rename_column,
                    upstream.SchemaEditorClass(upstream, collect_sql=True).sql_rename_column,
                )
