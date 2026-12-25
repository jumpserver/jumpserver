from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def backfill_workspace(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    jobs = apps.get_model('ops', 'JobTemplate').objects.using(alias)
    executions = apps.get_model('ops', 'JobExecution').objects.using(alias)
    workspace = jobs.filter(pk=models.OuterRef('job_template_id')).values('workspace_id')
    executions.filter(job_template_id__isnull=False).update(workspace_id=models.Subquery(workspace))


class Migration(migrations.Migration):
    dependencies = [('ops', '0039_jobexecution_draft_snapshot')]

    operations = [
        migrations.AddField(
            model_name='jobexecution', name='workspace_id',
            field=models.UUIDField(db_index=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='jobexecution', name='retry_targets',
            field=models.JSONField(editable=False, null=True),
        ),
        migrations.RunPython(backfill_workspace, migrations.RunPython.noop),
    ]
