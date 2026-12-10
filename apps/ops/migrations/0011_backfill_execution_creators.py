from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.models import Case, F, OuterRef, Q, Subquery, When
from django.db.models.functions import Substr


def backfill_execution_creators(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    execution = apps.get_model('ops', 'JobExecution')
    user = apps.get_model('users', 'User')
    db = schema_editor.connection.alias
    creator = user.objects.using(db).filter(pk=OuterRef('creator_id'))
    linked = execution.objects.using(db).filter(creator_id__isnull=False).alias(
        executor_name=Subquery(creator.values('name')[:1])
    )
    # The request audit hook used at most 30 characters, or "System" outside a request.
    missing = Q(created_by__isnull=True) | Q(created_by__in=['', 'System'])
    truncated = Q(created_by=Substr('executor_name', 1, 30))
    linked.update(
        creator_snapshot_id=F('creator_id'),
        creator_username=Subquery(creator.values('username')[:1]),
        created_by=Case(When(missing | truncated, then=F('executor_name')), default=F('created_by')),
    )


class Migration(migrations.Migration):
    dependencies = [('ops', '0010_database_job_modules')]
    operations = [
        migrations.AddField(
            model_name='jobexecution', name='creator_snapshot_id',
            field=models.UUIDField(null=True, editable=False),
        ),
        migrations.AddField(
            model_name='jobexecution', name='creator_username',
            field=models.CharField(max_length=128, default='', editable=False),
        ),
        migrations.RunPython(backfill_execution_creators, migrations.RunPython.noop),
    ]
