"""Schema maintenance for the independently managed weak-password dictionary."""
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from os import PathLike
from typing import TypedDict


def ensure_unique_passwords(db_path: str | bytes | PathLike[str] | PathLike[bytes]) -> int:
    # This database is not managed by Django migrations, and its connection alias
    # is not registered when migrate runs. Upgrade it directly after initialization.
    with closing(sqlite3.connect(db_path)) as connection:
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            removed = connection.execute('''
                DELETE FROM passwords
                WHERE id NOT IN (
                    SELECT MIN(id) FROM passwords GROUP BY password COLLATE BINARY
                )
            ''').rowcount
            connection.execute('''
                CREATE UNIQUE INDEX IF NOT EXISTS uniq_passwords_password
                ON passwords (password COLLATE BINARY)
            ''')
    return removed


class ImportErrorRow(TypedDict):
    row: int
    password: str
    reason: str


def render_import_errors(rows: Iterable[ImportErrorRow], file_format: str = 'xlsx') -> bytes:
    from django.utils.translation import gettext as _
    from common.drf.renders.csv import CSVFileRenderer
    from common.drf.renders.excel import ExcelFileRenderer

    if file_format == 'csv':
        writer = CSVFileRenderer()
        # Preserve the project's CSV text markers and protect additional
        # formula prefixes without changing exports elsewhere in the product.
        writer.escape_chars = (*writer.escape_chars, '+', '-')
    elif file_format == 'xlsx':
        writer = ExcelFileRenderer()
    else:
        raise ValueError('Unsupported import-error report format')
    try:
        writer.initial_writer()
        writer.write_row([_('Serial number'), _('Password'), _('Reason')])
        for row in rows:
            writer.write_row([row['row'], row['password'], row['reason']])
        writer.after_render()
        return writer.get_rendered_value()
    finally:
        writer.close_writer()
