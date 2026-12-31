#!/usr/bin/env python3
"""Copy an offline JumpServer v5.0–v5.2.1 MariaDB database, converting UUIDs to CHAR(32).

Run against a restored pre-upgrade backup with all writers stopped. By default
only inspect the source. --target creates a NEW database on the same server.
Never switch JumpServer to a partial copy. See convert_mariadb_uuid.md.
"""

import argparse
import os
import sys
from collections import defaultdict
from getpass import getpass
from typing import NamedTuple

import MySQLdb


class Column(NamedTuple):
    kind: str
    nullable: bool
    primary: bool
    size: int | None


def quote(name: str) -> str:
    return '`' + name.replace('`', '``') + '`'


def inspect_source(cursor, source: str) -> dict[str, dict[str, Column]]:
    cursor.execute('SELECT VERSION()')
    if 'mariadb' not in cursor.fetchone()[0].lower():
        raise ValueError('This utility is only for MariaDB.')
    cursor.execute("""
        SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_KEY,
               COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT, CHARACTER_MAXIMUM_LENGTH
        FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s
        ORDER BY TABLE_NAME, ORDINAL_POSITION
    """, (source,))
    tables = defaultdict(dict)
    for table, name, kind, nullable, key, default, extra, comment, size in cursor:
        if extra.lower() not in ('', 'auto_increment'):
            raise ValueError(f'Unsupported column attributes on {table}.{name}: {extra}')
        if kind == 'uuid' and (default not in (None, 'NULL') or comment):
            raise ValueError(f'Custom UUID definition on {table}.{name}')
        tables[table][name] = Column(kind, nullable == 'YES', key == 'PRI', size)

    if 'django_migrations' not in tables or 'id' not in tables.get('users_user', {}):
        raise ValueError('Expected a JumpServer database with users_user and django_migrations.')
    count = sum(col.kind == 'uuid' for columns in tables.values() for col in columns.values())
    print(f'{source}: {len(tables)} tables, {count} native UUID columns.')
    user_id = tables['users_user']['id']
    if user_id.kind == 'char' and user_id.size == 32 and not count:
        print('Already using CHAR(32). No conversion needed.')
        return {}
    cursor.execute(f"""
        SELECT 1 FROM {quote(source)}.django_migrations
        WHERE (app, name) IN (('assets', '0037_platform_icon'),
                              ('accounts', '0021_alter_personalassetcredential_protocol'),
                              ('reports', '0004_report_subscription')) LIMIT 1
    """)
    if cursor.fetchone() or {'reports_reportsubscription', 'assets_baseautomation_report_recipients'} & tables.keys():
        raise ValueError('Found v5.3 changes. Restore a pre-upgrade backup into a separate database first.')
    mixed_ids = any(
        col.kind == 'char' and col.size == 32 and (col.primary or name.endswith('_id'))
        for columns in tables.values() for name, col in columns.items()
    )
    if user_id.kind != 'uuid' or mixed_ids:
        raise ValueError('Unexpected or mixed UUID schema. Inspect the source before proceeding.')

    cursor.execute("""
        SELECT TABLE_NAME FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s AND (TABLE_TYPE <> 'BASE TABLE' OR ENGINE <> 'InnoDB')
        UNION ALL SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = %s
        UNION ALL SELECT ROUTINE_NAME FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = %s
        UNION ALL SELECT EVENT_NAME FROM information_schema.EVENTS WHERE EVENT_SCHEMA = %s
    """, (source,) * 4)
    if cursor.fetchone():
        raise ValueError('Only standard InnoDB tables without views, triggers, routines or events are supported.')
    for table, columns in tables.items():
        if not any(col.primary for col in columns.values()):
            raise ValueError(f'Missing primary key on {table}.')
    return tables


def foreign_keys(cursor, source: str, target: str) -> dict[str, list[str]]:
    # CREATE TABLE LIKE copies indexes but omits foreign keys. Add them after
    # loading all tables so MariaDB checks the converted values, including cycles.
    cursor.execute("""
        SELECT k.TABLE_NAME, k.CONSTRAINT_NAME, k.COLUMN_NAME, k.REFERENCED_TABLE_SCHEMA,
               k.REFERENCED_TABLE_NAME, k.REFERENCED_COLUMN_NAME, k.ORDINAL_POSITION,
               r.UPDATE_RULE, r.DELETE_RULE
        FROM information_schema.KEY_COLUMN_USAGE k
        JOIN information_schema.REFERENTIAL_CONSTRAINTS r
          ON r.CONSTRAINT_SCHEMA = k.CONSTRAINT_SCHEMA AND r.TABLE_NAME = k.TABLE_NAME
         AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME
        WHERE k.CONSTRAINT_SCHEMA = %s AND k.REFERENCED_TABLE_NAME IS NOT NULL
    """, (source,))
    constraints = defaultdict(list)
    for table, name, column, schema, parent, ref, pos, update, delete in cursor:
        if schema != source or pos != 1:
            raise ValueError(f'Unsupported cross-database or composite foreign key: {table}.{name}')
        constraints[table].append(
            f'ADD CONSTRAINT {quote(name)} '
            f'FOREIGN KEY ({quote(column)}) REFERENCES {quote(target)}.{quote(parent)} ({quote(ref)}) '
            f'ON UPDATE {update} ON DELETE {delete}'
        )
    return constraints


def copy_table(
    cursor, source: str, target: str, table: str, columns: dict[str, Column], next_id: int | None,
) -> None:
    src = f'{quote(source)}.{quote(table)}'
    dst = f'{quote(target)}.{quote(table)}'
    changes, values, keys, checks = [], [], [], []
    for name, column in columns.items():
        col = quote(name)
        value = f's.{col}'
        if column.kind == 'uuid':
            changes.append(f"MODIFY COLUMN {col} CHAR(32) {'NULL' if column.nullable else 'NOT NULL'}")
            value = f"REPLACE(s.{col}, '-', '')"
            checks.append(f'NOT (BINARY d.{col} <=> BINARY {value})')
        if column.primary:
            keys.append(f'd.{col} = {value}')
        values.append(value)
    if next_id:
        changes.append(f'AUTO_INCREMENT = {int(next_id)}')
    cursor.execute(f'CREATE TABLE {dst} LIKE {src}')
    if changes:
        cursor.execute(f"ALTER TABLE {dst} {', '.join(changes)}")
    names = ', '.join(map(quote, columns))
    cursor.execute(f"INSERT INTO {dst} ({names}) SELECT {', '.join(values)} FROM {src} s")
    inserted = cursor.rowcount
    cursor.execute(f'SELECT (SELECT COUNT(*) FROM {src}), (SELECT COUNT(*) FROM {dst})')
    if cursor.fetchone() != (inserted, inserted):
        raise ValueError(f'Row count mismatch on {table}.')
    if checks and inserted:
        pk = next(quote(name) for name, column in columns.items() if column.primary)
        cursor.execute(
            f"SELECT 1 FROM {src} s LEFT JOIN {dst} d ON {' AND '.join(keys)} "
            f"WHERE d.{pk} IS NULL OR {' OR '.join(checks)} LIMIT 1"
        )
        if cursor.fetchone():
            raise ValueError(f'UUID mismatch on {table}.')


def convert(cursor, source: str, target: str | None) -> None:
    tables = inspect_source(cursor, source)
    if not tables:
        return
    constraints = foreign_keys(cursor, source, target or source)
    count = sum(map(len, constraints.values()))
    print(f'{count} foreign keys. Source must remain offline throughout the copy.')
    if not target:
        print('Check only. Use --target NEW_DATABASE to make a converted copy.')
        return
    cursor.execute("""
        SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME
        FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s
    """, (source,))
    charset, collation = cursor.fetchone()
    cursor.execute('SELECT TABLE_NAME, AUTO_INCREMENT FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s',
                   (source,))
    next_ids = dict(cursor.fetchall())
    cursor.execute("SET SESSION sql_mode = 'STRICT_ALL_TABLES,NO_AUTO_VALUE_ON_ZERO', foreign_key_checks = 1")
    # Deliberately fail if the target exists, even if a previous run left it empty.
    cursor.execute(f'CREATE DATABASE {quote(target)} CHARACTER SET {quote(charset)} COLLATE {quote(collation)}')
    for table, columns in tables.items():
        copy_table(cursor, source, target, table, columns, next_ids[table])
    # Combine constraints to avoid rebuilding a large table once per key.
    for table, clauses in constraints.items():
        cursor.execute(f"ALTER TABLE {quote(target)}.{quote(table)} {', '.join(clauses)}")
    print(f'Copy complete: {target}. Row counts and UUIDs verified, foreign keys rebuilt. '
          'Test the upgrade on this copy before switching over.')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', default=os.getenv('DB_NAME'), required=not os.getenv('DB_NAME'))
    parser.add_argument('--target', help='Create this new database. Omit for a read-only check.')
    parser.add_argument('--host', default=os.getenv('DB_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=os.getenv('DB_PORT', '3306'))
    parser.add_argument('--user', default=os.getenv('DB_USER'), required=not os.getenv('DB_USER'))
    parser.add_argument('--ssl-ca', help='CA certificate for TLS server verification')
    args = parser.parse_args()
    if os.getenv('DB_USE_SSL', '').lower() in ('1', 'true') and not args.ssl_ca:
        parser.error('DB_USE_SSL requires --ssl-ca')
    tls = {'ssl': {'ca': args.ssl_ca}, 'ssl_mode': 'VERIFY_IDENTITY'} if args.ssl_ca else {}
    password = os.getenv('DB_PASSWORD')
    try:
        with MySQLdb.connect(host=args.host, port=args.port, user=args.user, db=args.source,
                             passwd=getpass() if password is None else password,
                             charset='utf8mb4', autocommit=True, **tls) as db:
            with db.cursor() as cursor:
                convert(cursor, args.source, args.target)
    except (ValueError, MySQLdb.Error) as exc:
        print(f'Stopped: {exc}', file=sys.stderr)
        if args.target:
            print('Do not use a partial copy. Inspect the error and retry with a new target name.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
