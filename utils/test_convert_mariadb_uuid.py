"""Integration tests. Set JMS_TEST_MARIADB_PORT for a disposable local MariaDB 10.7+."""

import os
import unittest
from uuid import uuid4

import MySQLdb

from utils.convert_mariadb_uuid import convert


@unittest.skipUnless(os.getenv('JMS_TEST_MARIADB_PORT'), 'requires a disposable local MariaDB')
class ConvertMariaDBUUIDTests(unittest.TestCase):
    def setUp(self) -> None:
        db = MySQLdb.connect(
            host='127.0.0.1', port=int(os.environ['JMS_TEST_MARIADB_PORT']),
            user=os.getenv('DB_USER', 'root'), passwd=os.environ['DB_PASSWORD'], autocommit=True,
        )
        self.addCleanup(db.close)
        self.cursor = db.cursor()
        self.addCleanup(self.cursor.close)
        self.source = 'test_jms_' + uuid4().hex
        self.target = self.source + '_copy'
        execute = self.cursor.execute
        execute(f'CREATE DATABASE {self.source} CHARACTER SET utf8mb3 COLLATE utf8mb3_unicode_ci')
        self.addCleanup(execute, f'DROP DATABASE {self.source}')
        self.addCleanup(execute, f'DROP DATABASE IF EXISTS {self.target}')
        execute(f'USE {self.source}')
        execute('CREATE TABLE django_migrations (id INT PRIMARY KEY, app TEXT, name TEXT)')
        execute('CREATE TABLE users_user (id UUID PRIMARY KEY, parent_id UUID NULL, '
                'FOREIGN KEY (parent_id) REFERENCES users_user(id) ON DELETE SET NULL)')
        execute('CREATE TABLE recipients (id INT PRIMARY KEY AUTO_INCREMENT, user_id UUID NOT NULL, '
                'payload JSON, FOREIGN KEY (user_id) REFERENCES users_user(id) ON DELETE CASCADE)')
        self.user = uuid4()
        execute('INSERT INTO users_user VALUES (%s, NULL), (UUID(), %s)', (str(self.user), str(self.user)))
        execute("INSERT INTO recipients VALUES (1, %s, JSON_OBJECT('ref', %s))", (str(self.user), str(self.user)))
        execute('ALTER TABLE recipients AUTO_INCREMENT = 17')

    def query(self, sql: str) -> tuple:
        self.cursor.execute(sql)
        return self.cursor.fetchall()

    def test_conversion_preserves_values_and_constraints(self) -> None:
        convert(self.cursor, self.source, None)
        self.assertEqual(self.query(f"SHOW DATABASES LIKE '{self.target}'"), ())
        convert(self.cursor, self.source, self.target)
        self.assertEqual(self.query('SELECT user_id FROM recipients'), ((str(self.user),),))
        self.assertEqual(self.query(
            f"SELECT user_id, JSON_VALUE(payload, '$.ref') FROM {self.target}.recipients"
        ), ((self.user.hex, str(self.user)),))
        self.assertEqual(self.query(f"SELECT AUTO_INCREMENT FROM information_schema.TABLES "
                                    f"WHERE TABLE_SCHEMA='{self.target}' AND TABLE_NAME='recipients'"), ((17,),))
        self.cursor.execute(f"DELETE FROM {self.target}.users_user WHERE id = %s", (self.user.hex,))
        self.assertEqual(self.query(f'SELECT parent_id FROM {self.target}.users_user'), ((None,),))
        self.assertEqual(self.query(f'SELECT * FROM {self.target}.recipients'), ())
        self.assertEqual(self.query('SELECT COUNT(*) FROM users_user'), ((2,),))
        convert(self.cursor, self.target, None)

    def test_existing_target_is_never_reused(self) -> None:
        self.cursor.execute(f'CREATE DATABASE {self.target}')
        with self.assertRaises(MySQLdb.Error) as caught:
            convert(self.cursor, self.source, self.target)
        self.assertEqual(caught.exception.args[0], 1007)
        self.assertEqual(self.query(f'SHOW TABLES FROM {self.target}'), ())

    def test_failed_upgrade_without_migration_record_is_rejected(self) -> None:
        self.cursor.execute('CREATE TABLE reports_reportsubscription (id CHAR(32) PRIMARY KEY)')
        with self.assertRaisesRegex(ValueError, 'pre-upgrade backup'):
            convert(self.cursor, self.source, self.target)
        self.assertEqual(self.query(f"SHOW DATABASES LIKE '{self.target}'"), ())

    def test_earlier_upgrade_steps_are_rejected(self) -> None:
        self.cursor.execute("INSERT INTO django_migrations VALUES (1, 'assets', '0037_platform_icon')")
        with self.assertRaisesRegex(ValueError, 'pre-upgrade backup'):
            convert(self.cursor, self.source, self.target)

    def test_mixed_schema_is_rejected(self) -> None:
        self.cursor.execute('ALTER TABLE recipients ADD COLUMN other_id CHAR(32)')
        with self.assertRaisesRegex(ValueError, 'mixed UUID schema'):
            convert(self.cursor, self.source, self.target)
        self.assertEqual(self.query(f"SHOW DATABASES LIKE '{self.target}'"), ())
