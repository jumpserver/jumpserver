"""Opt-in, unsupported MySQL 5.7 compatibility for installations unable to upgrade."""

from jumpserver.db.backends.mysql.base import DatabaseWrapper as MySQLDatabaseWrapper
from jumpserver.db.backends.mysql.base import DatabaseFeatures as MySQLDatabaseFeatures
from django.db.backends.mysql.operations import DatabaseOperations as MySQLDatabaseOperations
from django.db.backends.mysql.schema import DatabaseSchemaEditor as MySQLDatabaseSchemaEditor
from django.utils.functional import cached_property


class DatabaseFeatures(MySQLDatabaseFeatures):
    @cached_property
    def minimum_database_version(self):
        if self.connection.is_mysql57:
            # Django's JSON text lookups use ->>, introduced in MySQL 5.7.13.
            return (5, 7, 13)
        return super().minimum_database_version

    @cached_property
    def has_select_for_update_nowait(self):
        return not self.connection.is_mysql57 and super().has_select_for_update_nowait

    @cached_property
    def has_select_for_update_skip_locked(self):
        return not self.connection.is_mysql57 and super().has_select_for_update_skip_locked

    @cached_property
    def has_select_for_update_of(self):
        return not self.connection.is_mysql57 and super().has_select_for_update_of

    @cached_property
    def supports_over_clause(self):
        return not self.connection.is_mysql57 and super().supports_over_clause

    @cached_property
    def supports_frame_range_fixed_distance(self):
        return not self.connection.is_mysql57 and super().supports_frame_range_fixed_distance

    @cached_property
    def supports_index_column_ordering(self):
        return not self.connection.is_mysql57 and super().supports_index_column_ordering

    @cached_property
    def allows_group_by_selected_pks(self):
        if self.connection.is_mysql57 and self.connection.mysql_version < (5, 7, 15):
            return False
        return super().allows_group_by_selected_pks


class DatabaseOperations(MySQLDatabaseOperations):
    def regex_lookup(self, lookup_type: str) -> str:
        if self.connection.is_mysql57:
            # OceanBase rejects REGEXP BINARY. Let the database handle case sensitivity.
            return '%s REGEXP %s'
        return super().regex_lookup(lookup_type)


class DatabaseSchemaEditor(MySQLDatabaseSchemaEditor):
    @property
    def sql_rename_column(self):
        if self.connection.is_mysql57:
            return 'ALTER TABLE %(table)s CHANGE %(old_column)s %(new_column)s %(type)s'
        return super().sql_rename_column


class DatabaseWrapper(MySQLDatabaseWrapper):
    features_class = DatabaseFeatures
    ops_class = DatabaseOperations
    SchemaEditorClass = DatabaseSchemaEditor

    @cached_property
    def is_mysql57(self):
        return not self.mysql_is_mariadb and self.mysql_version[:2] == (5, 7)
