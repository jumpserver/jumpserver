import re

from django.core import checks
from django.db import DatabaseError, ProgrammingError
from django.db.backends.base.introspection import TableInfo
from dmDjango.base import DatabaseWrapper as DamengDatabaseWrapper  # pyright: ignore[reportMissingImports]
from dmDjango.introspection import DatabaseIntrospection as DamengIntrospection  # pyright: ignore[reportMissingImports]
from dmDjango.operations import DatabaseOperations as DamengOperations  # pyright: ignore[reportMissingImports]
from dmDjango.validation import DatabaseValidation as DamengValidation  # pyright: ignore[reportMissingImports]

from .schema import DatabaseSchemaEditor


class DatabaseValidation(DamengValidation):
    def check(self, **kwargs):
        errors = super().check(**kwargs)
        # Probe the actual operation with no application tables or catalog grants.
        # Only explicit Django database checks run this, not every connection.
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT DISTINCT CAST('x' AS CLOB)")
                cursor.fetchone()
        except DatabaseError as exc:
            args = getattr(exc.__cause__, 'args', ())
            if not args or getattr(args[0], 'code', None) != -2685:
                raise
            errors.append(checks.Error(
                'Dameng cannot compare large fields for DISTINCT.',
                hint='Ask the DBA to review sort resources and enable ENABLE_BLOB_CMP_FLAG=1.',
                id='dameng.E001',
            ))
        return errors


def escape_json_separator(value, expression, connection):
    # DM can return a literal unit separator inside JSON strings. Restore its
    # JSON escape before Django decodes the document; never decode twice.
    return value.replace('\x1f', '\\u001f') if isinstance(value, str) else value


class DatabaseOperations(DamengOperations):
    compiler_module = f'{__package__}.compiler'

    def last_executed_query(self, cursor, sql, params):
        # Keep the SQL verb visible to query instrumentation without logging
        # bound values (which can include account credentials).
        return sql.decode('utf-8', errors='replace') if isinstance(sql, bytes) else str(sql)

    def get_db_converters(self, expression):
        converters = super().get_db_converters(expression)
        if expression.output_field.get_internal_type() == 'JSONField':
            # dmDjango must read the LOB before we can escape separators for JSONField.
            return [*converters, escape_json_separator]
        return converters


class DatabaseIntrospection(DamengIntrospection):
    def _active_schema(self):
        from django.db import OperationalError
        schema = getattr(self.connection.connection, 'current_schema', None)
        expected = self.connection.settings_dict['OPTIONS'].get('schema')
        if not isinstance(schema, str) or not schema or (expected and schema.upper() != expected.upper()):
            raise OperationalError('Missing or inconsistent Dameng session schema.')
        return schema

    def _require_owner(self):
        # dmDjango reads USER_* catalogs. Never let a migration mistake a
        # missing constraint in the login schema for one in the target schema.
        from django.db import NotSupportedError
        db = self.connection
        if self._active_schema().upper() != db.settings_dict['USER'].upper():
            raise NotSupportedError('Dameng migration introspection requires the schema owner login.')

    def get_constraints(self, cursor, table_name):
        self._require_owner()
        return super().get_constraints(cursor, table_name)

    def get_table_description(self, cursor, table_name):
        self._require_owner()
        return super().get_table_description(cursor, table_name)

    def get_key_columns(self, cursor, table_name):
        self._require_owner()
        return super().get_key_columns(cursor, table_name)

    def get_sequences(self, cursor, table_name, table_fields=()):
        self._require_owner()
        return super().get_sequences(cursor, table_name, table_fields)

    def get_table_list(self, cursor):
        # Avoid dmDjango 3.0.10's correlated dictionary scan (-608 on DM8).
        # All three catalogs must refer to the active schema, not the login user.
        owner = self._active_schema()

        def names(sql):
            cursor.execute(sql, [owner])
            return {row[0] for row in cursor.fetchall()}

        tables = names('SELECT table_name FROM all_tables WHERE owner = %s')
        views = names('SELECT view_name FROM all_views WHERE owner = %s')
        views.update(names('SELECT mview_name FROM all_mviews WHERE owner = %s'))
        return [TableInfo(self.identifier_converter(name), kind)
                for kind, objects in (('t', tables - views), ('v', views))
                for name in sorted(objects)]


class DatabaseWrapper(DamengDatabaseWrapper):
    SchemaEditorClass = DatabaseSchemaEditor

    def __init__(self, settings_dict, alias='default'):
        # YAML may supply integers; dmDjango calls strip() on these values.
        numeric = {k: str(settings_dict[k]) for k in ('PORT', 'USER', 'PASSWORD')
                   if type(settings_dict.get(k)) is int}
        if numeric:
            settings_dict = {**settings_dict, **numeric}
        super().__init__(settings_dict, alias)
        # dmDjango constructs concrete ops/features instances in its initializer.
        self.execute_wrappers.append(self.classify_missing_table)
        self.validation = DatabaseValidation(self)
        self.ops = DatabaseOperations(self)
        self.introspection = DatabaseIntrospection(self)
        # DM8 accepts FETCH FIRST ... FOR UPDATE, unlike the driver default.
        self.features.supports_select_for_update_with_limit = True
        # Sliced Prefetch uses ROW_NUMBER() partitioned by the parent key.
        self.features.supports_over_clause = True
        # The schema editor maintains stored values via BEFORE row triggers.
        self.features.supports_stored_generated_columns = True
        self.features.supports_ignore_conflicts = True
        self.features.supports_update_conflicts = True
        self.features.supports_update_conflicts_with_target = True
        # Django may compile lookups before the first cursor opens. dmDjango
        # refreshes these defaults when it negotiates the connection dialect.
        dialect = self.features.parse_module
        self.operators = dialect.operators
        self.pattern_esc = dialect.pattern_esc
        self.pattern_ops = dialect.pattern_ops

    def schema_editor(self, *args, **kwargs):
        if self.settings_dict['OPTIONS'].get('schema'):
            self.ensure_connection()
            self.introspection._require_owner()
        return super().schema_editor(*args, **kwargs)

    def classify_missing_table(self, execute, sql, params, many, context):
        # Before initial migrations, missing relations must be ProgrammingError.
        try:
            return execute(sql, params, many, context)
        except DatabaseError as exc:
            cause = exc.__cause__
            cause_args = getattr(cause, 'args', ())
            if (isinstance(cause, self.Database.DatabaseError) and cause_args
                    and getattr(cause_args[0], 'code', None) == -2106):
                raise ProgrammingError(*exc.args) from cause
            raise

    def get_new_connection(self, conn_params):
        from contextlib import closing
        from django.db import OperationalError

        conn = super().get_new_connection(conn_params)
        options = self.settings_dict['OPTIONS']
        schema = options.get('schema')
        ssl_enabled = 'ssl_path' in options
        if not schema and not ssl_enabled:
            return conn
        try:
            with closing(conn.cursor()) as cursor:
                if schema:
                    if not isinstance(schema, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_$#]*', schema):
                        raise OperationalError('Invalid DB_DAMENG_SCHEMA identifier.')
                    cursor.execute(f'ALTER SESSION SET CURRENT_SCHEMA = "{schema.upper()}"')
                    cursor.execute("SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA')")
                    row = cursor.fetchone()
                    current = getattr(conn, 'current_schema', None)
                    if (not row or str(row[0]).upper() != schema.upper()
                            or not isinstance(current, str) or current.upper() != schema.upper()):
                        raise OperationalError('Dameng schema switch failed.')
                if ssl_enabled:
                    # dmPython accepts a certificate path even on plaintext listeners.
                    # Check the running value, not the value pending a server restart.
                    cursor.execute("SELECT PARA_VALUE FROM SYS.V$DM_INI WHERE PARA_NAME='ENABLE_ENCRYPT'")
                    row = cursor.fetchone()
                    if not row or str(row[0]) != '1':
                        raise OperationalError('Dameng TLS requires ENABLE_ENCRYPT=1.')
            return conn
        except Exception:
            conn.close()
            raise

    def _connect_params(self):
        from django.core.exceptions import ImproperlyConfigured
        password = self.settings_dict['OPTIONS'].get('ssl_pwd', {})
        if not isinstance(password, dict):
            raise ImproperlyConfigured('Dameng ssl_pwd must be a nested option.')
        params = super()._connect_params()
        option = password.get('ssl_pwd')
        if type(option) is int:
            params['ssl_pwd'] = str(option)
        return params

    def get_connection_params(self):
        params = super().get_connection_params()
        # dmDjango passes these explicitly from _connect_params(), too.
        params.pop('ssl_path', None)
        params.pop('ssl_pwd', None)
        # dmPython otherwise applies the raw name before the first cursor opens.
        params.pop('schema', None)
        params.setdefault('local_code', 1)
        # connection_timeout limits statement execution, not login. Keep driver defaults.
        return params
