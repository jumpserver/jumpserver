from django.core.exceptions import EmptyResultSet
from django.db import IntegrityError, NotSupportedError, transaction
from django.db.models import QuerySet
from django.db.models.constants import OnConflict
from django.db.models.expressions import Col
from django.db.models.lookups import Exact
from django.db.models.sql.constants import GET_ITERATOR_CHUNK_SIZE, MULTI
from dmDjango import compiler  # pyright: ignore[reportMissingImports]
from dmDjango.compiler import SQLAggregateCompiler, SQLDeleteCompiler, SQLUpdateCompiler  # noqa: F401  # pyright: ignore[reportMissingImports]


class SQLInsertCompiler(compiler.SQLInsertCompiler):
    def execute_sql(self, returning_fields=None):
        update = self.query.on_conflict == OnConflict.UPDATE
        if not update and self.query.on_conflict != OnConflict.IGNORE:
            return super().execute_sql(returning_fields)
        if update:
            opts = self.query.model._meta
            if (list(self.query.unique_fields or ()) != [opts.pk] or opts.parents
                    or any(obj.pk is None for obj in self.query.objs)
                    or any(f != opts.pk for f in returning_fields or ())):
                raise NotSupportedError('Dameng bulk update requires an explicit primary key target.')

        # bulk_create owns the batch transaction. Roll back only duplicate rows.
        for obj in self.query.objs:
            row = self.query.clone()
            row.on_conflict = None
            row.insert_values(list(self.query.fields), [obj], self.query.raw)
            try:
                with transaction.atomic(using=self.using):
                    compiler.SQLInsertCompiler(row, self.connection, self.using).execute_sql()
            except IntegrityError as exc:
                cause = exc.__cause__
                cause_args = getattr(cause, 'args', ())
                if not (isinstance(cause, self.connection.Database.IntegrityError)
                        and cause_args and getattr(cause_args[0], 'code', None) == -6602):
                    raise
                if update:
                    # Never turn a collision on another unique key into an insert.
                    values = {f.attname: getattr(obj, f.attname) for f in self.query.update_fields}
                    rows = QuerySet(self.query.model, using=self.using).filter(pk=obj.pk)
                    if rows.update(**values) != 1:
                        raise
        if update and returning_fields:
            return [(obj.pk,) for obj in self.query.objs]
        return []


class SQLCompiler(compiler.SQLCompiler):
    def get_combinator_sql(self, combinator, all):
        branches = self.query.combined_queries
        if (combinator != 'union' or not any(q.is_sliced for q in branches)
                or any(q.combinator or q.select_for_update for q in branches)):
            return super().get_combinator_sql(combinator, all)

        # Keep each branch's ordering and slice inside its own derived table.
        parts, params = [], []
        for branch in branches:
            child = branch.get_compiler(self.using, self.connection, self.elide_empty)
            try:
                sql, args = self._get_combinator_part_sql(child)
            except EmptyResultSet:
                continue
            parts.append(f'SELECT * FROM ({sql}) dm_part')
            params.extend(args)
        if not parts:
            raise EmptyResultSet
        if len(parts) == 1 and not all:
            parts[0] = f'SELECT DISTINCT * FROM ({parts[0]}) dm_unique'
        separator = ' UNION ALL ' if all else ' UNION '
        return [separator.join(parts)], params

    def execute_sql(self, result_type=MULTI, chunked_fetch=False, chunk_size=GET_ITERATOR_CHUNK_SIZE):
        q = self.query
        if not (result_type == MULTI and q.select_for_update and self.connection.in_atomic_block
                and q.low_mark == 0 and q.high_mark == 1 and not q.select_for_update_nowait
                and not (q.combinator or q.annotations or q.distinct or q.group_by or q.extra
                         or q.select_related or q.select_for_update_of or q.subquery or q.values_select)):
            return super().execute_sql(result_type, chunked_fetch, chunk_size)
        ordering = q.order_by or (q.default_ordering and q.model._meta.ordering)
        if not ordering or not all(isinstance(k, str) and '__' not in k and k != '?' for k in ordering):
            return super().execute_sql(result_type, chunked_fetch, chunk_size)
        # A direct primary-key equality and only single-valued joins already
        # bound the result to one row. Preserve the original locking statement.
        if (q.where.connector == 'AND' and not q.where.negated
                and any(isinstance(term, Exact) and isinstance(term.lhs, Col)
                        and term.lhs.alias == q.base_table and term.lhs.target is q.model._meta.pk
                        and term.rhs_is_direct_value() for term in q.where.children)
                and all(not getattr(getattr(join, 'join_field', None), 'one_to_many', False)
                        and not getattr(getattr(join, 'join_field', None), 'many_to_many', False)
                        for join in q.alias_map.values())):
            self.query = q.clone()
            self.query.clear_limits()
            try:
                return super().execute_sql(result_type, chunked_fetch, chunk_size)
            finally:
                self.query = q

        # For a simple ordered first(), recheck eligibility under the original
        # blocking or skip-locked lock. Never drop FOR UPDATE from the final read.
        if (any(q.alias_refcount[alias] for alias in q.alias_map if alias != q.base_table)
                or q.model._meta.parents):
            return super().execute_sql(result_type, chunked_fetch, chunk_size)

        candidates = q.clone()
        candidates.clear_limits()
        candidates.select_for_update = candidates.select_for_update_skip_locked = False
        ids = QuerySet(q.model, query=candidates, using=self.using).values_list('pk', flat=True)
        self.setup_query()  # ModelIterable needs the projection even for zero rows.
        try:
            for pk in ids.iterator(chunk_size=64):
                # Recheck the original eligibility predicates while taking the lock.
                self.query = q.clone()
                self.query.clear_limits()
                self.query.add_filter('pk', pk)
                rows = super().execute_sql(MULTI)
                if rows:
                    return rows
            return []
        finally:
            self.query = q
