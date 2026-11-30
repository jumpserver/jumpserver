from django.db.backends.mysql.base import DatabaseWrapper as MySQLDatabaseWrapper
from django.db.backends.mysql.features import DatabaseFeatures as MySQLDatabaseFeatures


class DatabaseFeatures(MySQLDatabaseFeatures):
    # Keep UUID columns and query parameters compatible with existing CHAR(32) schemas.
    has_native_uuid_field = False


class DatabaseWrapper(MySQLDatabaseWrapper):
    features_class = DatabaseFeatures
