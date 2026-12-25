from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def remove_orphan_inventory_revisions(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    inventories = apps.get_model('ops', 'Inventory').objects.using(alias)
    revisions = apps.get_model('ops', 'ResourceRevision').objects.using(alias)
    revisions.filter(resource_type='inventory').exclude(resource_id__in=inventories.values('pk')).delete()


class Migration(migrations.Migration):
    dependencies = [('ops', '0038_execution_environment_bindings')]

    operations = [
        migrations.AddField(
            model_name='jobexecution', name='draft_snapshot',
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
        migrations.RunPython(remove_orphan_inventory_revisions, migrations.RunPython.noop),
    ]
