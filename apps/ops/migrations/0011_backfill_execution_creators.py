from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Substr


def backfill_execution_creators(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    execution = apps.get_model('ops', 'JobExecution')
    user = apps.get_model('users', 'User')
    db = schema_editor.connection.alias
    name = user.objects.using(db).filter(pk=OuterRef('creator_id')).values('name')[:1]
    linked = execution.objects.using(db).filter(creator_id__isnull=False).alias(
        executor_name=Subquery(name)
    )
    # The request audit hook used at most 30 characters, or "System" outside a request.
    missing = Q(created_by__isnull=True) | Q(created_by__in=['', 'System'])
    truncated = Q(created_by=Substr('executor_name', 1, 30))
    linked.filter(missing | truncated).exclude(created_by=F('executor_name')).update(created_by=F('executor_name'))


class Migration(migrations.Migration):
    dependencies = [('ops', '0010_database_job_modules')]
    operations = [migrations.RunPython(backfill_execution_creators, migrations.RunPython.noop)]
