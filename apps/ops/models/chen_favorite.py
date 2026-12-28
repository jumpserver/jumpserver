import uuid

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from ..const import Scope

__all__ = ['ChenFavorite']


class ChenFavorite(models.Model):
    class Module(models.TextChoices):
        mysql = 'mysql', 'MySQL'
        mariadb = 'mariadb', 'MariaDB'
        postgresql = 'postgresql', 'PostgreSQL'
        sqlserver = 'sqlserver', 'SQL Server'
        oracle = 'oracle', 'Oracle'
        dameng = 'dameng', 'Dameng'
        db2 = 'db2', 'Db2'
        clickhouse = 'clickhouse', 'ClickHouse'
        oceanbase_mysql = 'oceanbase-mysql', 'OceanBase MySQL'
        oceanbase_oracle = 'oceanbase-oracle', 'OceanBase Oracle'
        mongodb_filter = 'mongodb_filter', _('MongoDB filter')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creator_id: uuid.UUID | None
    creator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    # Only the read-only copies of pre-existing SQL snippets have no organization.
    org_id = models.UUIDField(null=True, editable=False)
    module = models.CharField(max_length=32, choices=Module.choices)
    name = models.CharField(max_length=128, blank=True, default='')
    content = models.TextField(max_length=256 * 1024, blank=True)
    scope = models.CharField(max_length=64, choices=Scope.choices, default=Scope.private)
    date_created = models.DateTimeField(auto_now_add=True, null=True)
    date_updated = models.DateTimeField(auto_now=True)

    # MySQL has no partial unique indexes. NULL lets MongoDB filters share a name.
    sql_name = models.GeneratedField(
        expression=models.Case(
            models.When(module=Module.mongodb_filter, then=models.Value(None)),
            default=models.F('name'),
        ),
        output_field=models.CharField(max_length=128), db_persist=True, null=True,
    )

    class Meta:
        default_permissions = ()
        verbose_name = _('Chen favorite')
        constraints = [
            models.UniqueConstraint(fields=['org_id', 'creator', 'sql_name'], name='ops_chen_sql_name_uniq'),
        ]
        indexes = [
            models.Index(fields=['org_id', 'module', 'creator'], name='ops_chen_favorite_lookup'),
        ]

    @property
    def is_legacy(self) -> bool:
        return self.org_id is None
