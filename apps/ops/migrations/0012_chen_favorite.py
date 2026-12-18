import uuid

from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def guard_chen_favorite_rollback(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    favorites = apps.get_model('ops', 'ChenFavorite')._base_manager.using(schema_editor.connection.alias)
    if favorites.filter(org_id__isnull=False).exists():
        raise RuntimeError(
            'Cannot drop Chen favorites created after the upgrade. '
            'Export and remove organization favorites before rolling back.'
        )

    # Compare exact values in bounded batches, even with a case-insensitive MySQL collation.
    adhocs = apps.get_model('ops', 'AdHoc')._base_manager.using(schema_editor.connection.alias)
    fields = ('pk', 'creator_id', 'name', 'scope')
    copies = favorites.order_by('pk').values_list(*fields, 'content', 'module')
    pending = copies
    while batch := list(pending[:64]):
        ids = [row[0] for row in batch]
        originals = adhocs.filter(pk__in=ids).order_by('pk').values_list(*fields, 'args', 'module')
        expected = [
            (*values, 'oceanbase' if module == 'oceanbase-mysql' else module)
            for *values, module in batch
        ]
        if list(originals) != expected:
            raise RuntimeError(
                'Cannot drop legacy Chen favorites whose original SQL snippets changed or were removed. '
                'Export the affected favorites and reconcile the copies before rolling back.'
            )
        pending = copies.filter(pk__gt=ids[-1])


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('ops', '0011_jobexecution_creator_display'),
    ]

    operations = [
        migrations.CreateModel(
            name='ChenFavorite',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('creator', models.ForeignKey(null=True, on_delete=models.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ('org_id', models.UUIDField(editable=False, null=True)),
                ('module', models.CharField(choices=[
                    ('mysql', 'MySQL'), ('mariadb', 'MariaDB'), ('postgresql', 'PostgreSQL'),
                    ('sqlserver', 'SQL Server'), ('oracle', 'Oracle'), ('dameng', 'Dameng'), ('db2', 'Db2'),
                    ('clickhouse', 'ClickHouse'), ('oceanbase-mysql', 'OceanBase MySQL'),
                    ('oceanbase-oracle', 'OceanBase Oracle'), ('mongodb_filter', 'MongoDB filter'),
                ], max_length=32)),
                ('name', models.CharField(blank=True, default='', max_length=128)),
                ('content', models.TextField(blank=True, max_length=262144)),
                ('scope', models.CharField(choices=[('public', 'Public'), ('private', 'Private')],
                                           default='private', max_length=64)),
                ('date_created', models.DateTimeField(auto_now_add=True, null=True)),
                ('date_updated', models.DateTimeField(auto_now=True)),
                ('sql_name', models.GeneratedField(
                    expression=models.Case(
                        models.When(module='mongodb_filter', then=models.Value(None)), default=models.F('name'),
                    ),
                    output_field=models.CharField(max_length=128), db_persist=True, null=True,
                )),
            ],
            options={
                'default_permissions': (),
                'verbose_name': 'Chen favorite',
                'constraints': [
                    models.UniqueConstraint(fields=['org_id', 'creator', 'sql_name'], name='ops_chen_sql_name_uniq'),
                ],
                'indexes': [
                    models.Index(fields=['org_id', 'module', 'creator'], name='ops_chen_favorite_lookup'),
                ],
            },
        ),
        # Copy in the database to preserve the original timestamps, including NULL creation dates.
        migrations.RunSQL(
            """
            INSERT INTO ops_chenfavorite
                (id, creator_id, org_id, name, content, module, scope, date_created, date_updated)
            SELECT id, creator_id, NULL, name, args,
                   CASE WHEN module = 'oceanbase' THEN 'oceanbase-mysql' ELSE module END,
                   scope, date_created, date_updated
              FROM ops_adhoc
             WHERE module IN ('mysql', 'mariadb', 'postgresql', 'sqlserver', 'oracle',
                              'dameng', 'db2', 'clickhouse', 'oceanbase')
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunPython(migrations.RunPython.noop, guard_chen_favorite_rollback),
    ]
