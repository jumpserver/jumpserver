from unittest import TestCase
from unittest.mock import Mock
from uuid import UUID

from django.db.models import UUIDField
from django.db.utils import load_backend


class MariaDBUUIDBackendTests(TestCase):
    def test_uuid_uses_char32_for_ddl_and_query_parameters_without_a_database_probe(self):
        for name in ('jumpserver.db.backends.mysql', 'jumpserver.db.backends.mysql57'):
            with self.subTest(backend=name):
                self.check_uuid_storage(name)

    def check_uuid_storage(self, name):
        backend = load_backend(name)
        connection = backend.DatabaseWrapper({'NAME': 'jumpserver'})
        connection.temporary_connection = Mock(side_effect=AssertionError('Unexpected database probe'))
        field = UUIDField()
        value = UUID('49eaa553-56a5-4cce-ba0f-d706a961a26d')
        self.assertEqual(field.db_type(connection), 'char(32)')
        self.assertEqual(field.get_db_prep_value(value, connection), value.hex)
        connection.temporary_connection.assert_not_called()
