from itertools import batched

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

LEGACY_MODELS = ('ChangeSecretAutomation', 'CheckAccountAutomation', 'GatherAccountsAutomation')
BATCH_SIZE = 1000


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    db = schema_editor.connection.alias
    shared = apps.get_model('assets', 'BaseAutomation_report_recipients')
    # The child and its BaseAutomation parent share the same primary key.
    for name in LEGACY_MODELS:
        legacy = apps.get_model('accounts', f'{name}_recipients')
        pairs = legacy._base_manager.using(db).values_list(f'{name.lower()}_id', 'user_id')
        for batch in batched(pairs.iterator(chunk_size=BATCH_SIZE), BATCH_SIZE):
            shared._base_manager.using(db).bulk_create([
                shared(baseautomation_id=automation_id, user_id=user_id)
                for automation_id, user_id in batch
            ])


def backwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    db = schema_editor.connection.alias
    shared = apps.get_model('assets', 'BaseAutomation_report_recipients')
    for name in LEGACY_MODELS:
        legacy = apps.get_model('accounts', f'{name}_recipients')
        child_ids = apps.get_model('accounts', name)._base_manager.using(db).values('pk')
        rows = shared._base_manager.using(db).filter(baseautomation_id__in=child_ids)
        pairs = rows.values_list('baseautomation_id', 'user_id')
        for batch in batched(pairs.iterator(chunk_size=BATCH_SIZE), BATCH_SIZE):
            legacy._base_manager.using(db).bulk_create([
                legacy(user_id=user_id, **{f'{name.lower()}_id': automation_id})
                for automation_id, user_id in batch
            ])
        # Remove only restored rows so an accounts-only rollback preserves connectivity plans.
        rows.delete()


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0023_alter_personalassetcredential_protocol'),
        ('assets', '0040_baseautomation_report_recipients'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
        *[migrations.RemoveField(model_name=name.lower(), name='recipients') for name in LEGACY_MODELS],
    ]
