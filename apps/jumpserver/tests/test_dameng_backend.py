from importlib.util import find_spec
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, Mock, call, patch

from django.core.exceptions import EmptyResultSet
from django.db import IntegrityError
from django.db.models.constants import OnConflict
from django.db.utils import load_backend


class DamengSettingsTests(TestCase):
    def test_tls_and_schema_settings_without_driver(self):
        import json
        import os
        import subprocess
        import sys
        from pathlib import Path

        probe = '''
import json, os, sys
from unittest.mock import patch
from jumpserver.conf import Config, ConfigCrypto, ConfigManager
config = Config(dict(SECRET_KEY='test-key', BOOTSTRAP_TOKEN='test-token', DB_ENGINE='dameng',
                     DB_DAMENG_SCHEMA='APP', DB_USE_SSL=True, **json.loads(sys.stdin.read())))
config['DB_DAMENG_SSL_PASSWORD'] = ConfigCrypto(os.environ['SECRET_ENCRYPT_KEY']).encrypt('0012')
with patch.object(ConfigManager, 'load_user_config', return_value=config):
    from jumpserver.settings.base import DATABASES
print(json.dumps(DATABASES['default']['OPTIONS']))
'''
        env = {k: v for k, v in os.environ.items() if not k.startswith('DB_')}
        env['SECRET_ENCRYPT_KEY'] = 'test-config-key'
        absolute = str(Path.cwd().resolve())
        for path in (None, 'relative/certs', absolute):
            with self.subTest(path=path):
                result = subprocess.run(
                    [sys.executable, '-c', probe], cwd=Path(__file__).resolve().parents[2], env=env,
                    input=json.dumps({'DB_DAMENG_SSL_PATH': path} if path else {}),
                    capture_output=True, text=True, timeout=30,
                )
                if path != absolute:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('ImproperlyConfigured: DB_USE_SSL requires an absolute', result.stderr)
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                options = json.loads(result.stdout.splitlines()[-1])
                self.assertEqual(options['schema'], 'APP')
                self.assertEqual(options['ssl_path'], {'ssl_path': absolute})
                self.assertEqual(options['ssl_pwd'], {'ssl_pwd': '0012'})


@skipUnless(find_spec('dmDjango') and find_spec('dmPython'), 'Requires Dameng drivers')
class DamengBackendTests(TestCase):
    def wrapper(self, port=5236, **options):
        backend = load_backend('jumpserver.db.backends.dameng')
        config = dict(PORT=port, USER='lab', PASSWORD='', HOST='localhost', OPTIONS=options)
        wrapper = backend.DatabaseWrapper(config)
        self.assertEqual(config['PORT'], port)
        return wrapper

    def test_chen_favorite_migration_ddl(self):
        import runpy
        from pathlib import Path

        from django.conf import settings
        from django.db import NotSupportedError, models
        from django.db.migrations.state import ModelState, ProjectState

        # Compile the actual CreateModel without importing ops or starting Celery.
        path = Path(__file__).resolve().parents[2] / 'ops/migrations/0012_chen_favorite.py'
        migration = runpy.run_path(str(path))['Migration']('0012_chen_favorite', 'ops')
        state = ProjectState()
        app, user = settings.AUTH_USER_MODEL.split('.')
        state.add_model(ModelState(app, user, [('id', models.UUIDField(primary_key=True))]))
        migration.operations[0].state_forwards('ops', state)
        favorite = state.apps.get_model('ops', 'ChenFavorite')
        db = self.wrapper()
        self.assertTrue(db.features.supports_stored_generated_columns)
        with db.schema_editor(collect_sql=True, atomic=False) as editor:
            editor.create_model(favorite)
            # The very next operation copies old rows with raw INSERT SELECT.
            ddl = '\n'.join(editor.collected_sql).upper()
            self.assertNotIn(' STORED', ddl)
            self.assertIn('BEFORE INSERT OR UPDATE', ddl)
            self.assertIn(':NEW."SQL_NAME" := CASE', ddl)
            self.assertIn(':NEW."MODULE"', ddl)
            self.assertIn("'MONGODB_FILTER'", ddl)
            self.assertIn('THEN NULL ELSE :NEW."NAME"', ddl)
            with self.assertRaises(NotSupportedError):
                editor.add_field(favorite, favorite._meta.get_field('sql_name'))
            # Both the CASE predicate and the default F() refer to physical columns.
            from django.db.migrations import RenameField

            for name in ('sql_name', 'name', 'module'):
                renamed = state.clone()
                operation = RenameField('ChenFavorite', name, 'renamed')
                operation.state_forwards('ops', renamed)
                with self.assertRaisesRegex(NotSupportedError, 'Dameng trigger'):
                    operation.database_forwards('ops', editor, state, renamed)
            self.assertEqual('\n'.join(editor.collected_sql).upper(), ddl)
        ddl = '\n'.join(editor.collected_sql).upper()
        self.assertIn('CREATE UNIQUE INDEX "OPS_CHEN_SQL_NAME_UNIQ"', ddl)
        self.assertIn('CASE WHEN "ORG_ID" IS NULL OR "CREATOR_ID" IS NULL OR '
                      '"SQL_NAME" IS NULL THEN "ID" ELSE NULL END', ddl)

    def _nullable_unique_model(self, named):
        from django.db import models
        from django.db.migrations.state import ModelState, ProjectState

        fields = ('name', 'owner')
        options = {'unique_together': {fields}}
        if named:
            options = {'constraints': [models.UniqueConstraint(fields=fields, name='demo_name_owner_uniq')]}
        state = ProjectState()
        state.add_model(ModelState('probe', 'Demo', [
            ('id', models.IntegerField(primary_key=True)),
            ('name', models.CharField(max_length=32)),
            ('owner', models.IntegerField(null=True)),
            ('extra', models.IntegerField(null=True)),
        ], options=options))
        return state.apps.get_model('probe', 'Demo')

    def test_nullable_plain_unique_uses_pk_null_discriminator(self):
        db = self.wrapper()
        model = self._nullable_unique_model(named=True)
        with db.schema_editor(collect_sql=True, atomic=False) as editor:
            editor.create_model(model)
        ddl = '\n'.join(editor.collected_sql).upper()
        self.assertIn('CASE WHEN "NAME" IS NULL OR "OWNER" IS NULL THEN "ID" ELSE NULL END', ddl)
        self.assertIn('CREATE UNIQUE INDEX "DEMO_NAME_OWNER_UNIQ"', ddl)

    def test_pending_nullable_unique_follows_table_rename_and_delete(self):
        model = self._nullable_unique_model(named=False)
        renamed = self._nullable_unique_model(named=False)
        renamed._meta.db_table = 'PROBE_RENAMED'
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            editor.create_model(model)
            editor.alter_db_table(model, 'PROBE_DEMO', 'PROBE_RENAMED')
            editor.delete_model(renamed)
            ddl = '\n'.join(editor.collected_sql).upper()
        self.assertIn('RENAME TO "PROBE_RENAMED"', ddl)
        self.assertNotIn('CREATE UNIQUE INDEX', ddl)
        self.assertIn('DROP TABLE "PROBE_RENAMED"', ddl)

    def test_cross_editor_plain_unique_change_uses_constraint_name(self):
        model = self._nullable_unique_model(named=False)
        model._meta.db_table = 'PROBE_RENAMED'
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            editor.alter_field(model, model._meta.get_field('owner'), model._meta.get_field('owner'))
            editor._uses_function_index = lambda fields: False
            editor._drop_or_cancel_unique(model, [model._meta.get_field('name'), model._meta.get_field('owner')], 'DEMO_NAME_OWNER_UNIQ')
            self.assertIn('DROP CONSTRAINT "DEMO_NAME_OWNER_UNIQ"', editor.collected_sql[0].upper())

    def _catalog_cursor(self, fetch_results):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchall.side_effect = fetch_results
        return cursor

    def _discriminator_expression(self):
        return ' CASE WHEN ("NAME" IS NULL OR "OWNER" IS NULL) THEN "ID" ELSE NULL END '

    def test_cross_editor_rename_then_unique_change_uses_catalog_name(self):
        model = self._nullable_unique_model(named=False)
        model._meta.db_table = 'PROBE_RENAMED'
        cursor = self._catalog_cursor([
            [('PROBE_DEMO_NAME_OWNER_OLD',)],
            [(1, 'NAME'), (2, 'OWNER'), (-1, 'ID')],
            [(3, self._discriminator_expression())],
        ])
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            editor.connection.connection = object()
            with patch.object(editor.connection, 'cursor', return_value=cursor):
                editor.alter_unique_together(model, model._meta.unique_together, set())
            self.assertIn('DROP INDEX "PROBE_DEMO_NAME_OWNER_OLD"', editor.collected_sql[0].upper())

    def test_catalog_skips_plain_and_mismatched_function_indexes(self):
        model = self._nullable_unique_model(named=False)
        fields = [model._meta.get_field('name'), model._meta.get_field('owner')]
        cursor = self._catalog_cursor([
            [('PLAIN_IDX',), ('OTHER_EXPR_IDX',), ('DEMO_NAME_OWNER_UNIQ_OLD',)],
            [(1, 'NAME'), (2, 'OWNER')],
            [],
            [(1, 'NAME'), (2, 'OWNER')],
            [(3, 'CASE WHEN "NAME" IS NULL THEN "ID" ELSE NULL END')],
            [(1, 'NAME'), (2, 'OWNER'), (-1, 'ID')],
            [(3, self._discriminator_expression())],
        ])
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            editor.connection.connection = object()
            with patch.object(editor.connection, 'cursor', return_value=cursor):
                name = editor._find_unique_index_name(model, fields)
        self.assertEqual(name, 'DEMO_NAME_OWNER_UNIQ_OLD')
        statements = [c.args[0] for c in cursor.execute.call_args_list]
        self.assertTrue(any(
            "UNIQUENESS = 'UNIQUE'" in sql and "INDEX_TYPE = 'FUNCTION-BASED NORMAL'" in sql
            for sql in statements
        ))
        self.assertTrue(any('USER_IND_EXPRESSIONS' in sql for sql in statements))

    def test_catalog_lookup_does_not_mask_database_errors(self):
        from django.db import DatabaseError

        model = self._nullable_unique_model(named=False)
        fields = [model._meta.get_field('name'), model._meta.get_field('owner')]
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.execute.side_effect = DatabaseError('connection timeout')
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            editor.connection.connection = object()
            with patch.object(editor.connection, 'cursor', return_value=cursor):
                with self.assertRaisesRegex(DatabaseError, 'connection timeout'):
                    editor._find_unique_index_name(model, fields)

    def _shadow_model_with_probe_demo_column(self):
        from django.db import models
        from django.db.migrations.state import ModelState, ProjectState

        state = ProjectState()
        state.add_model(ModelState('probe', 'Shadow', [
            ('id', models.IntegerField(primary_key=True)),
            ('probe_demo', models.IntegerField()),
            ('owner', models.IntegerField(null=True)),
        ], options={
            'db_table': 'OTHER',
            'constraints': [
                models.UniqueConstraint(fields=('probe_demo', 'owner'), name='shadow_uniq'),
            ],
        }))
        return state.apps.get_model('probe', 'Shadow')

    def test_rename_and_delete_only_touch_index_targeting_the_table(self):
        model = self._nullable_unique_model(named=True)
        shadow = self._shadow_model_with_probe_demo_column()
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            editor.create_model(model)
            editor.create_model(shadow)
            editor.alter_db_table(model, 'PROBE_DEMO', 'PROBE_RENAMED')
            renamed = [str(sql) for sql in editor.deferred_sql if 'PROBE_RENAMED' in str(sql).upper()]
            self.assertEqual(len(renamed), 1)
            self.assertIn('ON "PROBE_RENAMED" ("NAME", "OWNER"', renamed[0])
            shadow_sql = next(str(sql) for sql in editor.deferred_sql if 'SHADOW_UNIQ' in str(sql).upper())
            self.assertIn('ON "OTHER" ("PROBE_DEMO", "OWNER"', shadow_sql)
            self.assertNotIn('PROBE_RENAMED', shadow_sql)
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            editor.create_model(shadow)
            editor.create_model(model)
            editor.delete_model(model)
            remaining = [str(sql) for sql in editor.deferred_sql]
            self.assertTrue(any('SHADOW_UNIQ' in sql.upper() for sql in remaining))
            self.assertFalse(any('ON "PROBE_DEMO" (' in sql.upper() for sql in remaining))

    def test_nullable_unique_survives_unrelated_column_drop(self):
        for named in (False, True):
            model = self._nullable_unique_model(named)
            with self.subTest(named=named), self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
                editor.remove_field(model, model._meta.get_field('extra'))
                ddl = '\n'.join(editor.collected_sql).upper()
                self.assertLess(ddl.index('DROP INDEX'), ddl.index('DROP COLUMN'))
                self.assertLess(ddl.index('DROP COLUMN'), ddl.index('CREATE UNIQUE INDEX'))
                self.assertIn('THEN "ID" ELSE NULL END', ddl)

    def test_nullable_unique_removal_handles_pending_and_existing_indexes(self):
        for named in (False, True):
            model = self._nullable_unique_model(named)
            for pending in (False, True):
                with self.subTest(named=named, pending=pending), self.wrapper().schema_editor(
                    collect_sql=True, atomic=False
                ) as editor:
                    if pending:
                        editor.create_model(model)
                    if named:
                        editor.remove_constraint(model, model._meta.constraints[0])
                    else:
                        editor.alter_unique_together(model, model._meta.unique_together, set())
                ddl = '\n'.join(editor.collected_sql).upper()
                self.assertNotIn('CREATE UNIQUE INDEX', ddl)
                self.assertEqual(ddl.count('DROP INDEX'), int(not pending))

    def test_create_and_alter_nullable_unique_in_one_migration(self):
        from django.db import migrations, models
        from django.db.migrations.state import ProjectState

        for nullable in (False, True):
            class CreateAndAlter(migrations.Migration):
                operations = [
                    migrations.CreateModel('Demo', [
                        ('id', models.IntegerField(primary_key=True)),
                        ('a', models.IntegerField()),
                        ('b', models.IntegerField(null=nullable)),
                        ('c', models.IntegerField()),
                    ], options={'unique_together': {('a', 'b'), ('a', 'c')}}),
                    migrations.AlterField('Demo', 'b', models.IntegerField(null=not nullable)),
                ]

            migration = CreateAndAlter('create_and_alter', 'probe')
            with self.subTest(nullable=nullable), self.wrapper().schema_editor(
                collect_sql=True, atomic=False
            ) as editor:
                migration.apply(ProjectState(), editor)
            ddl = '\n'.join(editor.collected_sql).upper()
            self.assertNotIn('DROP CONSTRAINT', ddl)
            self.assertNotIn('DROP INDEX', ddl)
            self.assertEqual(ddl.count('UNIQUE ("A", "C")'), 1)
            self.assertEqual(ddl.count('UNIQUE ("A", "B")'), int(nullable))
            self.assertEqual(ddl.count('CREATE UNIQUE INDEX'), int(not nullable))
            self.assertEqual(ddl.count('CASE WHEN'), int(not nullable))

    def test_nullable_unique_rebuild_uses_new_column(self):
        from django.db import models

        model = self._nullable_unique_model(named=False)
        old = model._meta.get_field('owner')
        new = models.IntegerField(null=True, db_column='new_owner')
        new.set_attributes_from_name('owner')
        new.model = model
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            editor.alter_field(model, old, new)
            sql = editor.collected_sql[-1].upper()
            self.assertIn('CREATE UNIQUE INDEX', sql)
            self.assertIn('"NEW_OWNER" IS NULL', sql)
            self.assertNotIn('"OWNER"', sql)

    def test_nullable_unique_restored_after_failed_alter(self):
        from django.db import models

        model = self._nullable_unique_model(named=True)
        old = model._meta.get_field('name')
        new = models.CharField(max_length=64)
        new.set_attributes_from_name('name')
        new.model = model
        with self.wrapper().schema_editor(collect_sql=True, atomic=False) as editor:
            execute = editor.execute

            def fail_modify(sql, *args, **kwargs):
                if 'MODIFY' in str(sql).upper():
                    raise RuntimeError('modify failed')
                return execute(sql, *args, **kwargs)

            with patch.object(editor, 'execute', side_effect=fail_modify):
                with self.assertRaisesRegex(RuntimeError, 'modify failed'):
                    editor.alter_field(model, old, new)
            self.assertIn('DROP INDEX', editor.collected_sql[0].upper())
            self.assertIn('CREATE UNIQUE INDEX "DEMO_NAME_OWNER_UNIQ"', editor.collected_sql[-1].upper())

    def test_large_field_check_only_classifies_dm_comparison_error(self):
        from django.db import DatabaseError

        db = self.wrapper()
        with patch.object(db, 'cursor') as cursor:
            execute = cursor.return_value.__enter__.return_value.execute
            self.assertEqual(db.validation.check(), [])
            execute.assert_called_once_with("SELECT DISTINCT CAST('x' AS CLOB)")
            for code in (-2685, -608):
                error = DatabaseError('probe failed')
                error.__cause__ = db.Database.DatabaseError(SimpleNamespace(code=code))
                execute.side_effect = error
                if code == -2685:
                    self.assertEqual([e.id for e in db.validation.check()], ['dameng.E001'])
                else:
                    with self.assertRaises(DatabaseError):
                        db.validation.check()

    def test_schema_is_applied_after_connect(self):
        db = self.wrapper(schema='app_owner')
        self.assertNotIn('schema', db.get_connection_params())
        conn = Mock()
        conn.current_schema = 'APP_OWNER'
        conn.cursor.return_value.fetchone.return_value = ('APP_OWNER',)
        with patch.object(db.Database, 'connect', return_value=conn):
            self.assertIs(db.get_new_connection(db.get_connection_params()), conn)
        cursor = conn.cursor.return_value
        cursor.execute.assert_has_calls([
            call('ALTER SESSION SET CURRENT_SCHEMA = "APP_OWNER"'),
            call("SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA')"),
        ])
        conn.close.assert_not_called()

    def test_schema_identifier_is_validated(self):
        db = self.wrapper(schema='APP; DROP TABLE USERS')
        conn = Mock()
        with patch.object(db.Database, 'connect', return_value=conn):
            with self.assertRaisesRegex(Exception, 'Invalid DB_DAMENG_SCHEMA'):
                db.get_new_connection(db.get_connection_params())
        conn.close.assert_called_once()

    def test_tls_options_are_passed_once(self):
        db = self.wrapper(ssl_path={'ssl_path': '/certs'}, ssl_pwd={'ssl_pwd': 'test'})
        params = db.get_connection_params()
        self.assertNotIn('ssl_path', params)
        self.assertNotIn('ssl_pwd', params)
        self.assertEqual(db._connect_params()['ssl_path'], '/certs')
        self.assertEqual(db._connect_params()['ssl_pwd'], 'test')

    def test_numeric_tls_password(self):
        for value in (0, 123456, '0012'):
            with self.subTest(value=value):
                db = self.wrapper(ssl_pwd={'ssl_pwd': value})
                self.assertEqual(db._connect_params()['ssl_pwd'], str(value))

    def test_invalid_tls_option_is_a_configuration_error(self):
        from django.core.exceptions import ImproperlyConfigured
        with self.assertRaises(ImproperlyConfigured):
            self.wrapper(ssl_pwd='invalid')._connect_params()

    def test_missing_or_stale_schema_fails_closed(self):
        from django.db import OperationalError
        db = self.wrapper(schema='APP_OWNER')
        for conn in (None, SimpleNamespace(current_schema=None), SimpleNamespace(current_schema='LAB')):
            db.connection = conn
            with self.assertRaises(OperationalError):
                db.introspection.get_table_list(Mock())
            with self.assertRaises(OperationalError):
                db.introspection._require_owner()

    def test_tls_requires_full_session_encryption(self):
        from django.db import OperationalError
        db = self.wrapper(ssl_path={'ssl_path': '/certs'})
        for row in [None, ('0',), ('2',), ('1',)]:
            conn = Mock()
            conn.cursor.return_value.fetchone.return_value = row
            with patch.object(db.Database, 'connect', return_value=conn):
                if row == ('1',):
                    self.assertIs(db.get_new_connection(db.get_connection_params()), conn)
                    conn.close.assert_not_called()
                else:
                    with self.assertRaises(OperationalError):
                        db.get_new_connection(db.get_connection_params())
                    conn.close.assert_called_once()
                conn.cursor.return_value.close.assert_called_once()

    def test_catalogs_use_bound_active_schema_and_classify_views(self):
        db = self.wrapper()
        owner = "App'Owner"
        db.connection = SimpleNamespace(current_schema=owner)
        cursor = Mock()
        cursor.fetchall.side_effect = [[('BASE',), ('MV',)], [('V',)], [('MV',)]]
        self.assertEqual(db.introspection.get_table_list(cursor),
                         [('base', 't'), ('mv', 'v'), ('v', 'v')])
        self.assertEqual(cursor.execute.call_count, 3)
        for sql, params in (call.args for call in cursor.execute.call_args_list):
            self.assertNotIn(owner, sql)
            self.assertNotIn('NOT EXISTS', sql.upper())
            self.assertEqual(params, [owner])

    def test_catalog_timeout_is_not_an_empty_schema(self):
        from django.db import DatabaseError
        db = self.wrapper()
        db.connection = SimpleNamespace(current_schema='APP')
        cursor = Mock()
        cursor.fetchall.side_effect = [[], DatabaseError('-608')]
        with self.assertRaisesRegex(DatabaseError, '-608'):
            db.introspection.get_table_list(cursor)

    def test_catalog_reloads_after_migration(self):
        db = self.wrapper()
        db.connection = SimpleNamespace(current_schema='APP')
        cursor = Mock()
        cursor.fetchall.side_effect = [[], [], [], [('DJANGO_MIGRATIONS',)], [], []]
        self.assertEqual(db.introspection.table_names(cursor), [])
        self.assertEqual(db.introspection.table_names(cursor), ['django_migrations'])

    def test_only_missing_relation_is_reclassified(self):
        from django.db import DatabaseError, ProgrammingError
        db = self.wrapper()
        for code in (-2106, -608, -5504, -6602):
            cause = db.Database.DatabaseError(SimpleNamespace(code=code))
            error = DatabaseError('catalog error')
            error.__cause__ = cause
            with self.assertRaises(DatabaseError) as caught:
                db.execute_wrappers[-1](Mock(side_effect=error), 'SELECT 1', (), False, {})
            if code == -2106:
                self.assertIsInstance(caught.exception, ProgrammingError)
                self.assertIs(caught.exception.__cause__, cause)
            else:
                self.assertIs(caught.exception, error)

    def test_query_capture_keeps_sql_verb_without_bound_values(self):
        ops = self.wrapper().ops
        sql = 'UPDATE "ACCOUNTS_ACCOUNT" SET "_SECRET" = %s'
        for query in (sql, sql.encode()):
            self.assertEqual(ops.last_executed_query(Mock(), query, ['private-value']), sql)

    def test_lookup_operators_before_first_cursor(self):
        db = self.wrapper()
        self.assertIsNone(db.connection)
        self.assertIn('exact', db.operators)
        self.assertIn('contains', db.pattern_ops)
        self.assertTrue(db.pattern_esc)
        self.assertIsNone(db.connection)

    def test_connection_arguments(self):
        for port, expected in [(5236, 5236), ('5241', 5241), ('', 5236)]:
            with self.subTest(port=port):
                db = self.wrapper(port)
                with patch.object(db.Database, 'connect') as connect:
                    db.get_new_connection(db.get_connection_params())
                args = connect.call_args.kwargs
                self.assertEqual(args['port'], expected)
                self.assertEqual(args['local_code'], 1)
                self.assertNotIn('connection_timeout', args)
                self.assertTrue(db.features.supports_select_for_update_with_limit)
                self.assertEqual(db.settings_dict['OPTIONS'], {})

    def test_numeric_credentials_are_normalized_without_mutating_settings(self):
        config = dict(PORT=5236, USER=123, PASSWORD=456, HOST='localhost', OPTIONS={})
        db = load_backend('jumpserver.db.backends.dameng').DatabaseWrapper(config)
        params = db._connect_params()
        self.assertEqual((params['user'], params['password']), ('123', '456'))
        self.assertEqual(config['PASSWORD'], 456)

    def test_cross_owner_catalogs_fail_closed(self):
        from django.db import NotSupportedError
        db = self.wrapper(schema='APP_OWNER')
        db.connection = SimpleNamespace(current_schema='APP_OWNER')
        for method in ('get_constraints', 'get_table_description', 'get_key_columns', 'get_sequences'):
            with self.subTest(method=method), self.assertRaises(NotSupportedError):
                getattr(db.introspection, method)(Mock(), 'sample')

    def test_compiler_dispatch_after_connect(self):
        db = self.wrapper()
        with patch.object(db.Database, 'connect'):
            db.get_new_connection(db.get_connection_params())
        for name in ('SQLCompiler', 'SQLInsertCompiler'):
            self.assertEqual(db.ops.compiler(name).__module__, 'jumpserver.db.backends.dameng.compiler')
        self.assertTrue(db.features.supports_ignore_conflicts)
        self.assertTrue(db.features.supports_update_conflicts)
        self.assertTrue(db.features.supports_update_conflicts_with_target)
        self.assertTrue(db.features.supports_select_for_update_with_limit)

    def test_sliced_union_preserves_branch_limits(self):
        from jumpserver.db.backends.dameng.compiler import SQLCompiler

        db = self.wrapper()
        branches = [Mock(is_sliced=True, combinator=None, select_for_update=False) for _ in range(2)]
        compiler = SQLCompiler(Mock(combined_queries=branches), db, 'default')
        parts = [('SELECT %s FROM DUAL FETCH FIRST 2 ROWS ONLY', [i]) for i in (7, 9)]
        with patch.object(compiler, '_get_combinator_part_sql', side_effect=parts):
            (sql,), params = compiler.get_combinator_sql('union', True)
        self.assertEqual(sql.count('FETCH FIRST 2 ROWS ONLY'), 2)
        self.assertIn(') dm_part UNION ALL SELECT * FROM (', sql)
        self.assertEqual(params, [7, 9])

    def test_union_with_empty_branch(self):
        from jumpserver.db.backends.dameng.compiler import SQLCompiler

        branches = [Mock(is_sliced=True, combinator=None, select_for_update=False) for _ in range(2)]
        compiler = SQLCompiler(Mock(combined_queries=branches), self.wrapper(), 'default')
        for keep_duplicates in (True, False):
            parts = [EmptyResultSet(), ('SELECT %s FROM DUAL', [7])]
            with patch.object(compiler, '_get_combinator_part_sql', side_effect=parts):
                (sql,), params = compiler.get_combinator_sql('union', keep_duplicates)
            self.assertEqual('SELECT DISTINCT' in sql, not keep_duplicates)
            self.assertEqual(params, [7])
        with patch.object(compiler, '_get_combinator_part_sql', side_effect=EmptyResultSet):
            with self.assertRaises(EmptyResultSet):
                compiler.get_combinator_sql('union', False)

    def test_relation_count_rewrite_boundaries(self):
        from django.db import models
        from django.db.models.functions import Coalesce
        from django.test.utils import isolate_apps
        from jumpserver.db.backends.dameng.compiler import SQLCompiler

        with isolate_apps('jumpserver.tests'):
            class Document(models.Model):
                payload = models.JSONField()

                class Meta:
                    app_label = 'tests'
                    ordering = ['-pk']

            class Folder(models.Model):
                class Meta:
                    app_label = 'tests'

            class Entry(models.Model):
                document = models.ForeignKey(Document, related_name='entries', on_delete=models.CASCADE)
                folder = models.ForeignKey(Folder, related_name='entries', on_delete=models.CASCADE)

                class Meta:
                    app_label = 'tests'

            from django.db import connections
            db = self.wrapper()
            connections['dm_preview'] = db
            compiled = []

            def capture(compiler, *args, **kwargs):
                compiled.append(compiler.as_sql())
                return []

            try:
                preview = models.Prefetch('entries', queryset=Entry.objects.using('dm_preview').order_by('id')[:3],
                                          to_attr='preview')
                with patch.object(SQLCompiler, 'execute_sql', capture):
                    models.prefetch_related_objects([Document(pk=1), Document(pk=2)], preview)
            finally:
                del connections['dm_preview']
            (sql, params), = compiled
            self.assertIn('ROW_NUMBER() OVER (PARTITION BY', sql.upper())
            self.assertIn('QUALIFY', sql.upper())
            self.assertEqual(tuple(params[-2:]), (0, 3))

            ordered = Entry.objects.select_related('document').annotate(n=models.Count('document__entries'))
            compiler = SQLCompiler(ordered.query, db, 'default')
            forward = ordered.order_by('-document__id', 'pk').query
            self.assertEqual(compiler._grouped_annotations(forward).order_by, forward.order_by)
            for key in ('document__entries__id', 'document', '?'):
                self.assertIsNone(compiler._grouped_annotations(ordered.order_by(key).query))

            rows = Document.objects.annotate(total=models.Count('entries'))
            self.assertIsNotNone(compiler._grouped_annotations(rows.distinct().query))
            self.assertIsNotNone(compiler._grouped_annotations(rows.filter(total__gt=0).query))
            mixed = rows.filter(models.Q(total__gt=0) | models.Q(pk=1))
            self.assertIsNone(compiler._grouped_annotations(mixed.query))
            query = rows.query
            compiler = SQLCompiler(query, self.wrapper(), 'default')
            refs = query.alias_refcount.copy()
            rewritten = compiler._relation_count_query(query)
            self.assertIsNotNone(rewritten)
            self.assertIsNone(rewritten.group_by)
            self.assertFalse(rewritten.default_ordering)
            self.assertTrue(query.default_ordering)
            explicit = compiler._relation_count_query(rows.order_by('pk').query)
            self.assertEqual(explicit.order_by, ('pk',))
            self.assertIsInstance(rewritten.annotations['total'], Coalesce)

            multiple = Document.objects.filter(entries__id__gt=0).distinct().annotate(
                total=models.Count('entries', distinct=True), latest=models.Max('entries__id'),
            ).query
            from jumpserver.db.backends.dameng.compiler import SQLAggregateCompiler
            connections['dm_count'] = db
            compiled.clear()

            def capture_count(comp, *args, **kwargs):
                compiled.append(comp.as_sql())
                return (1,)

            try:
                with patch.object(SQLAggregateCompiler, 'execute_sql', capture_count):
                    rows.using('dm_count').distinct().order_by('-total')[1:3].count()
                    rows.using('dm_count').values('payload').distinct().count()
            finally:
                del connections['dm_count']
            self.assertNotIn('PAYLOAD', compiled[0][0].upper())
            self.assertIn('GROUP BY', compiled[0][0].upper())
            self.assertIn('OFFSET', compiled[0][0].upper())
            self.assertIn('PAYLOAD', compiled[1][0].upper())
            grouped = compiler._grouped_annotations(multiple)
            self.assertFalse(grouped.default_ordering)
            self.assertFalse(grouped.distinct)
            self.assertTrue(multiple.distinct)
            self.assertFalse(grouped.annotations['latest'].query.distinct)
            self.assertEqual(grouped.where.children[0].lookup_name, 'in')
            self.assertTrue(getattr(grouped.annotations['total'].get_source_expressions()[0]
                                    .query.annotations['total'], 'distinct'))
            self.assertIsInstance(query.annotations['total'], models.Count)
            self.assertEqual(query.alias_refcount, refs)

            cases = {
                'multiple annotations': rows.annotate(other=models.Count('pk')),
                'filtered count': Document.objects.annotate(
                    total=models.Count('entries', filter=models.Q(entries__id__gt=1)),
                ),
                'no JSON or TEXT': Folder.objects.annotate(total=models.Count('entries')),
                'grouped FK': Entry.objects.values('folder_id').annotate(total=models.Count('pk')),
                'having': rows.filter(total__gt=0),
            }
            for label, queryset in cases.items():
                with self.subTest(label=label):
                    self.assertIsNone(compiler._relation_count_query(queryset.query))

    def test_bulk_ignore_attempts_one_batch_before_fallback(self):
        from jumpserver.db.backends.dameng.compiler import SQLInsertCompiler
        query = Mock(on_conflict=OnConflict.IGNORE, objs=[1, 2])
        with patch('django.db.transaction.atomic') as atomic, patch(
            'dmDjango.compiler.SQLInsertCompiler.execute_sql', return_value=[]
        ) as insert:
            self.assertEqual(SQLInsertCompiler(query, self.wrapper(), 'other').execute_sql(), [])
        atomic.assert_called_once_with(using='other', savepoint=True)
        insert.assert_called_once()
        self.assertIsNone(query.clone.return_value.on_conflict)
        self.assertEqual(query.on_conflict, OnConflict.IGNORE)

    def test_ignore_only_driver_duplicate_errors(self):
        from jumpserver.db.backends.dameng.compiler import SQLInsertCompiler

        db = self.wrapper()
        for code in (-6602, -6609, None):
            query = Mock(on_conflict=OnConflict.IGNORE, objs=[1, 2], fields=[], raw=False)
            error = IntegrityError()
            if code is not None:
                error.__cause__ = db.Database.IntegrityError(SimpleNamespace(code=code))
            compiler = SQLInsertCompiler(query, db, 'other')
            with patch('django.db.transaction.atomic') as atomic, patch(
                'dmDjango.compiler.SQLInsertCompiler.execute_sql', side_effect=[error, error, []]
            ) as insert:
                if code == -6602:
                    self.assertEqual(compiler.execute_sql(), [])
                    self.assertEqual(insert.call_count, 3)
                else:
                    with self.assertRaises(IntegrityError) as caught:
                        compiler.execute_sql()
                    self.assertIs(caught.exception, error)
                    self.assertEqual(insert.call_count, 1)
                self.assertEqual(atomic.call_count, insert.call_count)
                atomic.assert_called_with(using='other', savepoint=True)

    def test_update_conflicts_only_explicit_primary_key(self):
        from django.db import NotSupportedError
        from jumpserver.db.backends.dameng import compiler

        db = self.wrapper()
        pk = Mock()
        query = Mock(on_conflict=OnConflict.UPDATE, objs=[SimpleNamespace(pk=9, status='ok')],
                     fields=[], raw=False, unique_fields=[pk], update_fields=[Mock(attname='status')])
        query.model._meta = SimpleNamespace(pk=pk, parents={})
        insert = compiler.SQLInsertCompiler(query, db, 'other')
        error = IntegrityError()
        error.__cause__ = db.Database.IntegrityError(SimpleNamespace(code=-6602))
        with patch('django.db.transaction.atomic'), patch.object(compiler, 'QuerySet') as qs, patch(
            'dmDjango.compiler.SQLInsertCompiler.execute_sql', side_effect=error
        ):
            update = qs.return_value.filter.return_value.update
            update.return_value = 1
            self.assertEqual(insert.execute_sql([pk]), [(9,)])
            qs.assert_called_with(query.model, using='other')
            qs.return_value.filter.assert_called_with(pk=9)
            update.assert_called_once_with(status='ok')
            update.return_value = 0
            with self.assertRaises(IntegrityError):
                insert.execute_sql()
            for target in ([], [Mock()], [pk, Mock()]):
                query.unique_fields = target
                with self.assertRaises(NotSupportedError):
                    insert.execute_sql()

    def test_skip_locked_rechecks_candidates_and_restores_query(self):
        from jumpserver.db.backends.dameng import compiler

        db = self.wrapper()
        db.in_atomic_block = True
        query = Mock(select_for_update=True, select_for_update_skip_locked=True, select_for_update_nowait=False,
                     low_mark=0, high_mark=1, order_by=('priority',), alias_map={},
                     combinator=None, annotations={}, distinct=False, group_by=None,
                     extra={}, select_related=False, select_for_update_of=(),
                     subquery=False, values_select=())
        query.model._meta.parents = {}
        for results in ([[], [(9,)]], [[], []]):
            candidates, first, second = Mock(), Mock(), Mock()
            query.clone.side_effect = [candidates, first, second]
            sql = compiler.SQLCompiler(query, db, 'other')
            with patch.object(compiler, 'QuerySet') as qs, patch.object(sql, 'setup_query'), patch(
                'dmDjango.compiler.SQLCompiler.execute_sql', side_effect=results
            ):
                qs.return_value.values_list.return_value.iterator.return_value = iter([1, 9])
                self.assertEqual(sql.execute_sql(), results[-1])
            qs.assert_called_once_with(query.model, query=candidates, using='other')
            self.assertFalse(candidates.select_for_update)
            first.add_filter.assert_called_once_with('pk', 1)
            second.add_filter.assert_called_once_with('pk', 9)
            self.assertIs(sql.query, query)

    def blocking_query(self):
        query = Mock(select_for_update=True, select_for_update_skip_locked=False,
                     select_for_update_nowait=False, low_mark=0, high_mark=1,
                     order_by=(), default_ordering=True, base_table='session',
                     alias_map={'session': Mock(), 'user': Mock()},
                     alias_refcount={'session': 2, 'user': 0}, combinator=None,
                     annotations={}, distinct=False, group_by=None, extra={},
                     select_related=False, select_for_update_of=(), subquery=False, values_select=())
        query.model._meta.parents = {}
        query.model._meta.ordering = ['-date_created']
        query.where.connector = 'AND'
        query.where.negated = False
        query.where.children = []
        return query

    def test_blocking_default_order_unused_join_and_error_restore(self):
        from jumpserver.db.backends.dameng import compiler

        db = self.wrapper()
        db.in_atomic_block = True
        query = self.blocking_query()
        sql = compiler.SQLCompiler(query, db, 'other')
        candidate, locked = Mock(), Mock(select_for_update=True, select_for_update_skip_locked=False)
        query.clone.side_effect = [candidate, locked]
        with patch.object(compiler, 'QuerySet') as qs, patch.object(sql, 'setup_query'), patch(
            'dmDjango.compiler.SQLCompiler.execute_sql', side_effect=TimeoutError
        ):
            qs.return_value.values_list.return_value.iterator.return_value = iter([7])
            with self.assertRaises(TimeoutError):
                sql.execute_sql()
        self.assertFalse(candidate.select_for_update)
        self.assertTrue(locked.select_for_update)
        self.assertFalse(locked.select_for_update_skip_locked)
        locked.add_filter.assert_called_once_with('pk', 7)
        self.assertIs(sql.query, query)

    def test_pk_lock_single_statement_with_single_valued_join(self):
        from django.db.models import IntegerField
        from django.db.models.expressions import Col
        from django.db.models.lookups import Exact
        from jumpserver.db.backends.dameng import compiler

        db = self.wrapper()
        db.in_atomic_block = True
        query = self.blocking_query()
        query.alias_refcount['user'] = 1
        for join in query.alias_map.values():
            join.join_field = SimpleNamespace(one_to_many=False, many_to_many=False)
        pk = query.model._meta.pk = IntegerField(primary_key=True)
        query.where.children = [Exact(Col('session', pk), 7)]
        sql = compiler.SQLCompiler(query, db, 'other')
        with patch.object(compiler, 'QuerySet') as qs, patch(
            'dmDjango.compiler.SQLCompiler.execute_sql', return_value=[(7,)]
        ) as execute:
            self.assertEqual(sql.execute_sql(), [(7,)])
        qs.assert_not_called()
        execute.assert_called_once()
        query.clone.return_value.clear_limits.assert_called_once()
        self.assertIs(sql.query, query)

    def test_unsupported_lock_shapes_use_driver_unchanged(self):
        from jumpserver.db.backends.dameng import compiler

        db = self.wrapper()
        db.in_atomic_block = True
        for override in ({'select_for_update_nowait': True}, {'low_mark': 1, 'high_mark': 2},
                         {'order_by': ('?',)}, {'order_by': ('user__name',)}, {'distinct': True},
                         {'alias_refcount': {'session': 2, 'user': 1}}, {'default_ordering': False}):
            with self.subTest(override=override):
                query = self.blocking_query()
                query.configure_mock(**override)
                sql = compiler.SQLCompiler(query, db, 'other')
                with patch('dmDjango.compiler.SQLCompiler.execute_sql', return_value=[]) as execute:
                    self.assertEqual(sql.execute_sql(), [])
                execute.assert_called_once()
                query.clone.assert_not_called()

    def test_json_lob_is_read_before_separator_escaping(self):
        from django.db.models import JSONField, Value

        db = self.wrapper()
        expression = Value(None, output_field=JSONField())
        lob = Mock(spec=db.Database.LOB)
        lob.read.return_value = '{"x":"a\x1fb"}'
        value = lob
        for convert in db.ops.get_db_converters(expression) + expression.get_db_converters(db):
            value = convert(value, expression, db)
        lob.read.assert_called_once_with()
        self.assertEqual(value, {'x': 'a\x1fb'})

    def test_json_unit_separator_roundtrip(self):
        from django.db.models import JSONField, TextField, Value
        from jumpserver.db.backends.dameng.base import escape_json_separator

        db = self.wrapper()
        field = JSONField()
        self.assertIn(escape_json_separator, db.ops.get_db_converters(Mock(output_field=field)))
        self.assertNotIn(escape_json_separator, db.ops.get_db_converters(Mock(output_field=TextField())))
        for raw in ('{"x":"a\x1fb"}', r'{"x":"a\u001fb"}'):
            restored = escape_json_separator(raw, None, db)
            self.assertEqual(field.from_db_value(restored, Value('json'), db), {'x': 'a\x1fb'})
        self.assertIsNone(escape_json_separator(None, None, db))

    def test_explicit_driver_options(self):
        db = self.wrapper(local_code=0, connection_timeout=30)
        self.assertEqual(db.get_connection_params(), {'local_code': 0, 'connection_timeout': 30})
