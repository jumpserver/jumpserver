"""Describe list comparisons without changing their SQL or exposing schema names."""
from collections.abc import Collection, Mapping
from typing import NamedTuple

from django.db import DatabaseError, connection, models

from common.db.fields import CaseSensitiveCharField


class TextFilter(NamedTuple):
    field: models.CharField | models.TextField
    lookup: str
    operators: list[str]


def _mysql_columns(filters: Mapping[str, TextFilter]) -> dict[tuple[str, str], bool]:
    # A column can override the table and database defaults. Resolve all the
    # tables used by this list in one read, including related model fields.
    tables = {item.field.model._meta.db_table for item in filters.values()}
    if not tables:
        return {}
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT TABLE_NAME, COLUMN_NAME, COLLATION_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN %s AND COLLATION_NAME IS NOT NULL",
                [tuple(tables)],
            )
            return {
                (table, column): not collation.endswith('_ci')
                for table, column, collation in cursor.fetchall()
                if collation.endswith(('_ci', '_cs', '_bin'))
            }
    except DatabaseError:
        # A compatible server may not expose the catalog to the application.
        return {}


def _comparisons(
    item: TextFilter, columns: Mapping[tuple[str, str], bool],
) -> dict[str, bool | None]:
    field = item.field
    postgres = connection.vendor == 'postgresql'
    if postgres:
        # Do not make assumptions about a custom PostgreSQL collation.
        if field.db_parameters(connection).get('collation'):
            return {}
        sensitive = True
    else:
        sensitive = columns.get((field.model._meta.db_table, field.column))
    # Django folds i-lookups on PostgreSQL. MySQL uses the column collation,
    # except for explicit LOWER lookups on identity fields.
    folded = False if postgres or isinstance(field, CaseSensitiveCharField) else sensitive
    return {
        'icontains': folded,
        'icontains_any': folded,
        'icontains_all': folded,
        'startswith': True,  # Django uses LIKE BINARY on MySQL.
        'istartswith': folded,
        'iexact': folded,
        'exact': sensitive,
        # LookupFilterBackend uses UPPER on both sides for iexact lists.
        'in': False if item.lookup == 'iexact' else sensitive,
    }


def add_case_sensitivity(
    metadata: Mapping[str, dict[str, object]], filters: Mapping[str, TextFilter],
    declared: Collection[str],
) -> None:
    """Map only comparisons with known semantics. Absent is different from False."""
    if connection.vendor not in ('postgresql', 'mysql'):
        return
    columns = _mysql_columns(filters) if connection.vendor == 'mysql' else {}
    comparisons = {name: _comparisons(item, columns) for name, item in filters.items()}
    for name, item in filters.items():
        rules = {}
        for operator in item.operators:
            # LookupFilterBackend skips dynamic lookups for declared parameters.
            # A custom method or hidden override has no reliable SQL hint.
            param = name if operator == 'exact' or name.endswith('__' + operator) else f'{name}__{operator}'
            if param in declared:
                if param not in filters:
                    continue
                case_sensitive = comparisons[param].get(filters[param].lookup)
            else:
                case_sensitive = comparisons[name].get(operator)
            if case_sensitive is not None:
                rules[operator] = case_sensitive
        if rules:
            metadata[name]['case_sensitive'] = rules
