from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.backends.mysql.base import DatabaseWrapper as MySQLDatabaseWrapper
from django.db.backends.mysql.features import DatabaseFeatures as MySQLDatabaseFeatures
from django.utils.functional import cached_property


class DatabaseFeatures(MySQLDatabaseFeatures):
    @cached_property
    def has_native_uuid_field(self):
        # Default to CHAR(32) for compatibility with existing schemas unless explicitly enabled.
        if not (settings.configured and getattr(settings, 'DB_MARIADB_NATIVE_UUID', False)):
            return False
        return super().has_native_uuid_field


class DatabaseWrapper(MySQLDatabaseWrapper):
    features_class = DatabaseFeatures


def check_mariadb_uuid_compatibility(connection):
    if not getattr(connection, 'mysql_is_mariadb', False) or connection.mysql_version < (10, 7):
        return

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT DATA_TYPE
            FROM information_schema.columns
            WHERE table_schema = DATABASE()
              AND table_name = 'users_user'
              AND column_name = 'id'
            """
        )
        row = cursor.fetchone()

    if not row or not row[0]:
        return

    data_type = str(row[0]).lower()
    use_native_uuid = bool(connection.features.has_native_uuid_field)
    if data_type == 'uuid' and not use_native_uuid:
        raise ImproperlyConfigured(
            'Detected native MariaDB uuid column on users_user.id, but '
            'DB_MARIADB_NATIVE_UUID is false. Set DB_MARIADB_NATIVE_UUID=true '
            'before running migrations to avoid foreign key errors.'
        )
    if data_type == 'char' and use_native_uuid:
        raise ImproperlyConfigured(
            'Detected char(32) column on users_user.id, but '
            'DB_MARIADB_NATIVE_UUID is true. Set DB_MARIADB_NATIVE_UUID=false '
            'before running migrations to avoid foreign key errors.'
        )
