from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def soft_delete_chen_terminals(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    terminal_model = apps.get_model('terminal', 'Terminal')
    terminal_model._default_manager.using(schema_editor.connection.alias).filter(
        type='chen', is_deleted=False,
    ).update(is_deleted=True)


class Migration(migrations.Migration):
    dependencies = [
        ('terminal', '0019_permission_display_names'),
    ]

    operations = [
        # A rollback cannot distinguish retired terminals from previously deleted ones.
        migrations.RunPython(soft_delete_chen_terminals, migrations.RunPython.noop),
    ]
