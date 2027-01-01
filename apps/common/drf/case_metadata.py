"""Describe list comparisons without changing their SQL or exposing schema names."""
from collections.abc import Mapping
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


def add_case_sensitivity(
    metadata: Mapping[str, dict[str, object]], filters: Mapping[str, TextFilter],
) -> None:
    """Map only comparisons with known semantics. Absent is different from False."""
    vendor = connection.vendor
    if vendor not in ('postgresql', 'mysql'):
        return
    columns = _mysql_columns(filters) if vendor == 'mysql' else {}
    for name, (field, lookup, operators) in filters.items():
        if vendor == 'postgresql':
            # Standard PostgreSQL text comparisons use deterministic collations.
            # Do not make assumptions about a custom column collation.
            if field.db_parameters(connection).get('collation'):
                continue
            sensitive = True
        else:
            sensitive = columns.get((field.model._meta.db_table, field.column))
        # Django folds i-lookups on PostgreSQL. On MySQL they use the column
        # collation, except for the explicit LOWER lookups on identity fields.
        i_lookup_sensitive = (
            False if vendor == 'postgresql' or isinstance(field, CaseSensitiveCharField)
            else sensitive
        )
        comparisons = {
            'icontains': i_lookup_sensitive,
            'icontains_any': i_lookup_sensitive,
            'icontains_all': i_lookup_sensitive,
            'startswith': True,  # Django uses LIKE BINARY on MySQL.
            'istartswith': i_lookup_sensitive,
            'iexact': i_lookup_sensitive,
            'exact': sensitive,
            # LookupFilterBackend uses UPPER on both sides for iexact lists.
            'in': False if lookup == 'iexact' else sensitive,
        }
        rules = {}
        for operator in operators:
            # A bare parameter or an explicitly declared lookup runs its
            # own FilterSet comparison. Other operators use dynamic lookups.
            declared = operator == 'exact' or name.endswith('__' + operator)
            case_sensitive = comparisons.get(lookup if declared else operator)
            if case_sensitive is not None:
                rules[operator] = case_sensitive
        if rules:
            metadata[name]['case_sensitive'] = rules
