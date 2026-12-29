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
        return super().alter_field(model, old_field, new_field, strict=strict)

    def _unique_sql(self, model, fields, name, **kwargs):
        if not any(f.generated for f in fields):
            return super()._unique_sql(model, fields, name, **kwargs)
        self.deferred_sql.append(self._create_unique_sql(model, fields, name, **kwargs))
        return None

    def _create_unique_sql(self, model, fields, name=None, **kwargs):
        if not any(f.generated for f in fields):
            return super()._create_unique_sql(model, fields, name, **kwargs)
        if not name or any(kwargs.values()) or kwargs.get('nulls_distinct') is not None:
            raise NotSupportedError('Expected a plain named generated-field unique constraint.')
        columns = [self.quote_name(f.column) for f in fields]
        # DM8 treats partially NULL keys as equal. Include the PK only when
        # any key part is NULL, preserving uniqueness for fully populated keys.
        missing = ' OR '.join(f'{column} IS NULL' for column in columns)
        columns.append(f'CASE WHEN {missing} THEN {self.quote_name(model._meta.pk.column)} ELSE NULL END')
        return (f'CREATE UNIQUE INDEX {self.quote_name(name)} ON '
                f'{self.quote_name(model._meta.db_table)} ({", ".join(columns)})')

    def remove_constraint(self, model, constraint):
        if any(model._meta.get_field(n).generated for n in getattr(constraint, 'fields', ())):
            self.execute(self._delete_index_sql(model, constraint.name))
            return
        return super().remove_constraint(model, constraint)
