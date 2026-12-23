# Workspace settings are grouped by feature: the job center's settings
# moved from the top level into settings['ops'].
from django.db import migrations

OPS_SETTINGS = ('allow_operator_quick_run',)


def nest_ops_settings(apps, schema_editor):
    workspace_model = apps.get_model('workspaces', 'Workspace')
    for workspace in workspace_model.objects.using(schema_editor.connection.alias).exclude(settings={}):
        settings = dict(workspace.settings or {})
        moved = {key: settings.pop(key) for key in OPS_SETTINGS if key in settings}
        if not moved:
            continue
        current = settings.get('ops')
        ops: dict = current if isinstance(current, dict) else {}
        settings['ops'] = {**moved, **ops}
        workspace.settings = settings
        workspace.save(update_fields=['settings'])


def flatten_ops_settings(apps, schema_editor):
    workspace_model = apps.get_model('workspaces', 'Workspace')
    for workspace in workspace_model.objects.using(schema_editor.connection.alias).exclude(settings={}):
        settings = dict(workspace.settings or {})
        ops = settings.pop('ops', None)
        if not isinstance(ops, dict):
            continue
        settings.update({key: ops[key] for key in OPS_SETTINGS if key in ops})
        workspace.settings = settings
        workspace.save(update_fields=['settings'])


class Migration(migrations.Migration):

    dependencies = [
        ('workspaces', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(nest_ops_settings, flatten_ops_settings),
    ]
