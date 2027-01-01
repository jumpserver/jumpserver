import re

from django.db import NotSupportedError
from django.db.models.expressions import Col
from dmDjango.schema import DatabaseSchemaEditor as DamengSchemaEditor  # pyright: ignore[reportMissingImports]

from .compiler import SQLCompiler


class TriggerCompiler(SQLCompiler):
    def compile(self, node, *args, **kwargs):
        if isinstance(node, Col):
            return ':NEW.' + self.connection.ops.quote_name(node.target.column), []
        return super().compile(node, *args, **kwargs)


class DatabaseSchemaEditor(DamengSchemaEditor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._renamed_unique_names = {}

    def alter_db_table(self, model, old_db_table, new_db_table):
        if old_db_table == new_db_table:
            return
        # Django only rewrites Statement objects. Our nullable workaround is
        # intentionally rendered as a string, so update pending SQL ourselves.
        old_quoted = self.quote_name(old_db_table)
        new_quoted = self.quote_name(new_db_table)
        pattern = self._index_target_pattern(old_quoted)
        for i, sql in enumerate(self.deferred_sql):
            match = isinstance(sql, str) and pattern.search(sql)
            if match:
                self.deferred_sql[i] = sql[:match.start()] + f'ON {new_quoted} (' + sql[match.end():]
        for fields, old_name in self._nullable_unique_names(old_db_table, model):
            self._renamed_unique_names[(new_db_table, tuple(f.column for f in fields))] = old_name
        return super().alter_db_table(model, old_db_table, new_db_table)

    def delete_model(self, model):
        pattern = self._index_target_pattern(self.quote_name(model._meta.db_table))
        self.deferred_sql[:] = [
            sql for sql in self.deferred_sql
            if not (isinstance(sql, str) and pattern.search(sql))
        ]
        return super().delete_model(model)

    @staticmethod
    def _index_target_pattern(quoted_table):
        # Match only the table after ON, not a same-named column in another
        # table's pending CREATE UNIQUE INDEX statement.
        return re.compile(r'\bON\s+' + re.escape(quoted_table) + r'\s*\(', re.IGNORECASE)

    def _nullable_unique_names(self, table, model):
        for fields, explicit in self._unique_sets(model):
            if self._uses_function_index(fields):
                yield fields, explicit or str(self._unique_constraint_name(
                    table, [field.column for field in fields], quote=False
                ))

    # DM8 rejects STORED and doesn't allow a virtual column in a table UNIQUE
    # constraint. Materialize generated values for every writer, including RunSQL.
    def _column_generated_sql(self, field):
        if not field.db_persist:
            return super()._column_generated_sql(field)
        if not field.null:
            raise NotSupportedError('Dameng only emulates nullable stored generated fields.')
        return 'NULL', []

    def create_model(self, model):
        from django.db.models.sql import Query

        triggers = []
        for field in model._meta.local_fields:
            if not field.generated or not field.db_persist:
                continue
            query = Query(model, alias_cols=False)
            expr = field.expression.resolve_expression(query, allow_joins=False)
            sql, params = TriggerCompiler(query, self.connection, self.connection.alias).compile(expr)
            expression = sql % tuple(self.quote_value(p) for p in params)
            table = model._meta.db_table
            name = self._create_index_name(table, [field.column], suffix='_generated')
            triggers.append(
                f'CREATE TRIGGER {self.quote_name(name)} BEFORE INSERT OR UPDATE ON {self.quote_name(table)} '
                f'FOR EACH ROW BEGIN :NEW.{self.quote_name(field.column)} := {expression}; END;'
            )
        super().create_model(model)
        # Deferred SQL would run after a data migration in the same migration.
        for trigger in triggers:
            self.execute(trigger, params=None)

    def add_field(self, model, field):
        if field.generated and field.db_persist:
            raise NotSupportedError('Adding a stored generated field requires a backfill on Dameng.')
        return super().add_field(model, field)

    def remove_field(self, model, field):
        if not field.column:
            return super().remove_field(model, field)
        # DM8 DROP COLUMN CASCADE also removes unrelated function indexes
        # (ops.0003 drops org_id after creating UNIQUE(name, creator_id)).
        restore = []
        try:
            for fields, name in self._unique_sets(model):
                if field in fields or not self._uses_function_index(fields):
                    continue
                self._drop_or_cancel_unique(model, fields, name)
                restore.append(self._create_unique_sql(model, fields, name))
            return super().remove_field(model, field)
        finally:
            for sql in restore:
                self.execute(sql)

    def _unique_name(self, model, fields):
        key = (model._meta.db_table, tuple(field.column for field in fields))
        return self._renamed_unique_names.get(key, str(self._unique_constraint_name(
            model._meta.db_table, [field.column for field in fields], quote=False
        )))

    def _unique_sets(self, model):
        for names in model._meta.unique_together:
            yield [model._meta.get_field(n) for n in names], None
        for constraint in model._meta.total_unique_constraints:
            yield [model._meta.get_field(n) for n in constraint.fields], constraint.name

    def _find_unique_index_name(self, model, fields):
        # DM8 keeps an index's old name when its table is renamed. Resolve the
        # physical object from the owner-local catalog before issuing DROP.
        # Only function-based indexes can be our nullable/generated workaround;
        # verify both the ordinary column prefix and the discriminator expression.
        if self.connection.connection is None:
            # collect_sql/sqlmigrate without a connection: keep the deterministic
            # Django name rather than opening a connection just to introspect.
            return None
        table = model._meta.db_table.upper()
        wanted = [field.column.upper() for field in fields]
        expected = self._normalize_expression(self._unique_discriminator(model, fields))
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT INDEX_NAME FROM USER_INDEXES WHERE TABLE_NAME = %s "
                "AND UNIQUENESS = 'UNIQUE' AND INDEX_TYPE = 'FUNCTION-BASED NORMAL'",
                [table],
            )
            indexes = [row[0] for row in cursor.fetchall()]
            for index_name in indexes:
                cursor.execute(
                    'SELECT COLUMN_POSITION, COLUMN_NAME FROM USER_IND_COLUMNS '
                    'WHERE TABLE_NAME = %s AND INDEX_NAME = %s '
                    'ORDER BY COLUMN_POSITION', [table, index_name],
                )
                columns = [
                    str(row[1]).upper() for row in cursor.fetchall()
                    if row[0] and row[0] > 0 and row[1] is not None
                ]
                if columns != wanted:
                    continue
                cursor.execute(
                    'SELECT COLUMN_POSITION, COLUMN_EXPRESSION FROM USER_IND_EXPRESSIONS '
                    'WHERE TABLE_NAME = %s AND INDEX_NAME = %s '
                    'ORDER BY COLUMN_POSITION', [table, index_name],
                )
                expressions = {
                    int(row[0]): row[1] for row in cursor.fetchall()
                    if row[0] is not None and row[1] is not None
                }
                expression = expressions.get(len(wanted) + 1)
                if expression is not None and self._normalize_expression(expression) == expected:
                    return index_name
        return None

    @staticmethod
    def _normalize_expression(sql):
        # DM8 rewrites the CASE expression with different spacing and adds
        # parentheses around the OR predicate. Compare tokens, not formatting.
        return re.sub(r'[\s()]', '', sql).upper()

    def _drop_or_cancel_unique(self, model, fields, name):
        # CreateModel defers unique_together as a Django Statement, whereas
        # our function indexes are strings. Match the entire rendered DDL so
        # we cancel only this table, constraint name and ordered column list.
        expected = str(self._create_unique_sql(model, fields, name))
        for i, pending in enumerate(self.deferred_sql):
            if str(pending) == expected:
                del self.deferred_sql[i]
                return
        if self._uses_function_index(fields):
            physical_name = self._find_unique_index_name(model, fields)
            self.execute(self._delete_index_sql(
                model, physical_name or name or self._unique_name(model, fields)
            ))
        else:
            self.execute(self._delete_unique_sql(model, name or self._unique_name(model, fields)))

    def _delete_composed_index(self, model, fields, constraint_kwargs, sql):
        # The extra CASE key prevents Django's exact column-list lookup.
        columns = [model._meta.get_field(n) for n in fields]
        if constraint_kwargs.get('unique') and self._uses_function_index(columns):
            return self._drop_or_cancel_unique(model, columns, None)
        return super()._delete_composed_index(model, fields, constraint_kwargs, sql)

    def alter_field(self, model, old_field, new_field, strict=False):
        # DM8 accepts the rename but invalidates the trigger (-7160 on the next write).
        if old_field.column != new_field.column:
            names = {old_field.name, old_field.attname}
            if old_field.primary_key:
                names.add('pk')
            for field in model._meta.local_fields:
                if not field.generated or not field.db_persist:
                    continue
                refs = model._get_expr_references(field.expression)
                if field.column == old_field.column or any(ref[0] in names for ref in refs):
                    raise NotSupportedError(
                        'Renaming a stored generated column or its dependencies requires '
                        'rebuilding the Dameng trigger.'
                    )
        if not self._field_should_be_altered(old_field, new_field):
            return super().alter_field(model, old_field, new_field, strict=strict)
        # DM8 rejects MODIFY on any column referenced by a function index,
        # including the discriminator PK. Rebuild before subsequent RunPython.
        rebuild = []
        try:
            for fields, name in self._unique_sets(model):
                if not old_field.primary_key and old_field not in fields:
                    continue
                updated = [new_field if f == old_field else f for f in fields]
                if not (self._uses_function_index(fields) or self._uses_function_index(updated)):
                    continue
                self._drop_or_cancel_unique(model, fields, name)
                rebuild.append((fields, updated, name))
            result = super().alter_field(model, old_field, new_field, strict=strict)
        except Exception:
            # Django discards deferred SQL on exception; restore immediately.
            for fields, _, name in rebuild:
                self.execute(self._create_unique_sql(model, fields, name))
            raise
        for _, updated, name in rebuild:
            self.execute(self._create_unique_sql(new_field.model, updated, name))
        return result

    @staticmethod
    def _uses_function_index(fields):
        return any(f.generated for f in fields) or (len(fields) > 1 and any(f.null for f in fields))

    def _unique_sql(self, model, fields, name, **kwargs):
        if not self._uses_function_index(fields):
            return super()._unique_sql(model, fields, name, **kwargs)
        self.deferred_sql.append(self._create_unique_sql(model, fields, name, **kwargs))
        return None

    def _unique_discriminator(self, model, fields):
        # DM8 treats NULL key parts as equal. Include the PK only when any key
        # part is NULL, preserving Django's multiple-NULL uniqueness semantics
        # while keeping fully populated keys genuinely unique.
        columns = [self.quote_name(field.column) for field in fields]
        missing = ' OR '.join(f'{column} IS NULL' for column in columns)
        return (f'CASE WHEN {missing} THEN '
                f'{self.quote_name(model._meta.pk.column)} ELSE NULL END')

    def _create_unique_sql(self, model, fields, name=None, **kwargs):
        if not self._uses_function_index(fields):
            return super()._create_unique_sql(model, fields, name, **kwargs)
        if not name:
            name = self._unique_name(model, fields)
        if any(kwargs.values()) or kwargs.get('nulls_distinct') is not None:
            raise NotSupportedError(
                'Dameng nullable or generated unique constraints must be plain named indexes.'
            )
        columns = [self.quote_name(field.column) for field in fields]
        columns.append(self._unique_discriminator(model, fields))
        return (f'CREATE UNIQUE INDEX {self.quote_name(name)} ON '
                f'{self.quote_name(model._meta.db_table)} ({", ".join(columns)})')

    def remove_constraint(self, model, constraint):
        from django.db.models import UniqueConstraint

        # RemoveConstraint passes the target model without this constraint.
        if isinstance(constraint, UniqueConstraint) and not constraint.condition and constraint.fields:
            fields = [model._meta.get_field(n) for n in constraint.fields]
            if self._uses_function_index(fields):
                return self._drop_or_cancel_unique(model, fields, constraint.name)
        return super().remove_constraint(model, constraint)
