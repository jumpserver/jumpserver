from django.core.exceptions import EmptyResultSet
from django.db import IntegrityError, NotSupportedError, transaction
from django.db.models import Count, Max, OuterRef, QuerySet, Subquery
from django.db.models.constants import OnConflict
from django.db.models.expressions import Col
from django.db.models.functions import Coalesce
from django.db.models.lookups import Exact
from django.db.models.sql.constants import GET_ITERATOR_CHUNK_SIZE, LOUTER, MULTI
from dmDjango import compiler  # pyright: ignore[reportMissingImports]
from dmDjango.compiler import SQLAggregateCompiler, SQLDeleteCompiler, SQLUpdateCompiler  # noqa: F401  # pyright: ignore[reportMissingImports]


class SQLInsertCompiler(compiler.SQLInsertCompiler):
    def _duplicate(self, exc):
        cause = exc.__cause__
        args = getattr(cause, 'args', ())
        return isinstance(cause, self.connection.Database.IntegrityError) and bool(args) and (
            getattr(args[0], 'code', None) == -6602
        )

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

        # Common case for automatic M2M tables: one bulk insert and savepoint.
        # DB_CONSTRAINT=0 changes atomic()'s default to savepoint=False.
        # Both retries must isolate duplicates from bulk_create's transaction.
        if len(self.query.objs) > 1:
            batch = self.query.clone()
            batch.on_conflict = None
            try:
                with transaction.atomic(using=self.using, savepoint=True):
                    compiler.SQLInsertCompiler(batch, self.connection, self.using).execute_sql()
            except IntegrityError as exc:
                if not self._duplicate(exc):
                    raise
            else:
                return [(obj.pk,) for obj in self.query.objs] if update and returning_fields else []

        # bulk_create owns the batch transaction. Roll back only duplicate rows.
        for obj in self.query.objs:
            row = self.query.clone()
            row.on_conflict = None
            row.insert_values(list(self.query.fields), [obj], self.query.raw)
            try:
                with transaction.atomic(using=self.using, savepoint=True):
                    compiler.SQLInsertCompiler(row, self.connection, self.using).execute_sql()
            except IntegrityError as exc:
                if not self._duplicate(exc):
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
    def _grouped_annotations(self, q):
        # Preserve the original joins and aggregate filters inside each scalar
        # query. Group by the PK alone, never the eager-loaded JSON/TEXT rows.
        if (q.group_by is not True or not q.default_cols or not q.annotations
                or not any(isinstance(a, Count) for a in q.annotations.values())
                or not (q.select_related or len(q.annotations) > 1
                        or any(getattr(a, 'filter', None) is not None for a in q.annotations.values()))
                or q.distinct_fields or q.extra or q.combinator or q.select_for_update
                or q.subquery or q.extra_order_by or q.annotation_select_mask is not None
                or q.model._meta.parents or q.where.contains_aggregate or q._filtered_relations
                or not all(type(a) in (Count, Max) for a in q.annotations.values())):
            return None
        if not q.select_related and not any(
                f.get_internal_type() in ('JSONField', 'TextField') for f in q.model._meta.concrete_fields):
            return None
        if any(not isinstance(k, str) or '__' in k or k == '?' for k in q.order_by):
            return None
        outer = q.clone()
        outer.group_by = None
        # The outer query now returns one row per PK. Preserve DISTINCT
        # inside Count expressions, not across the full JSON/TEXT projection.
        outer.distinct = False
        # Grouping suppresses Meta.ordering in Django. Do not reintroduce it.
        if not q.order_by:
            outer.clear_ordering(force=True)
        # A related predicate may multiply rows. Preserve eligibility with a
        # PK semi-join rather than projecting the original joins on the outside.
        if q.where:
            eligible = q.clone()
            eligible.clear_limits()
            eligible.clear_ordering(force=True)
            eligible.select_related = False
            eligible.group_by = None
            eligible.set_values(['pk'])
            outer.clear_where()
            outer.add_filter('pk__in', eligible)
        for alias in outer.alias_map:
            if alias != q.base_table:
                outer.alias_refcount[alias] = 0
        for name, aggregate in q.annotations.items():
            inner = q.clone()
            inner.clear_limits()
            inner.clear_ordering(force=True)
            # One group per correlated PK; keep DISTINCT only on aggregates.
            inner.distinct = False
            inner.select_related = False
            inner.group_by = None
            inner.set_values(['pk'])
            inner.set_group_by()
            inner.set_annotation_mask([name])
            inner.set_values([name])
            scalar = Subquery(QuerySet(q.model, query=inner, using=self.using).filter(pk=OuterRef('pk')))
            outer.add_annotation(Coalesce(scalar, 0) if isinstance(aggregate, Count) else scalar, name)
        return outer

    def _relation_count_query(self, q):
        # DM8 rejects grouping full rows containing JSON or TEXT (-6116).
        # Only move a single, otherwise unused reverse join into a scalar count.
        if (q.group_by is not True or not q.default_cols or len(q.annotations) != 1
                or q.distinct or q.extra or q.combinator or q.select_related or q.select_for_update
                or q.subquery or q.extra_order_by or q.annotation_select_mask is not None):
            return None
        name, count = next(iter(q.annotations.items()))
        if type(count) is not Count or count.filter is not None:
            return None
        col, = count.source_expressions
        if not isinstance(col, Col) or not any(
                f.get_internal_type() in ('JSONField', 'TextField') for f in q.model._meta.concrete_fields):
            return None
        join = q.alias_map.get(col.alias)
        if (not join or join.join_type != LOUTER or q.alias_refcount[col.alias] != 1
                or join.filtered_relation or not join.join_field.one_to_many):
            return None
        if join.parent_alias != q.base_table and not any(
                link and link.primary_key and parent._meta.db_table == join.parent_alias
                for parent, link in q.model._meta.parents.items()):
            return None
        if any(n and a not in (q.base_table, join.parent_alias, col.alias)
               for a, n in q.alias_refcount.items()):
            return None
        ordering = q.order_by or (q.model._meta.ordering if q.default_ordering else ())
        if any(not isinstance(k, str) or '__' in k or k == '?' for k in ordering or ()):
            return None
        if any(getattr(term, 'contains_aggregate', False) for term in q.where.children):
            return None
        fk = join.join_field.field
        if (not getattr(fk, 'many_to_one', False) or not fk.target_field.primary_key
                or fk.model is not col.target.model
                or join.join_field.get_extra_restriction(col.alias, join.parent_alias) is not None):
            return None
        related = QuerySet(fk.model, using=self.using).filter(**{fk.attname: OuterRef('pk')})
        totals = related.order_by().values(fk.attname).annotate(
            dm_total=Count(col.target.attname, distinct=getattr(count, 'distinct')),
        ).values('dm_total')
        outer = q.clone()
        outer.unref_alias(col.alias)
        outer.group_by = None
        if not q.order_by:
            outer.clear_ordering(force=True)
        outer.add_annotation(Coalesce(Subquery(totals), 0), name)
        return outer

    def as_sql(self, with_limits=True, with_col_aliases=False):
        original = self.query
        query = self._relation_count_query(original)
        if query is None:
            query = self._grouped_annotations(original)
        if query is None:
            return super().as_sql(with_limits, with_col_aliases)
        self.query = query
        try:
            return super().as_sql(with_limits, with_col_aliases)
        finally:
            self.query = original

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
