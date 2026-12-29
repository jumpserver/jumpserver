"""Rename resources in place so existing links, IDs and role grants survive the upgrade."""
from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

# (new model name, old model name, new verbose_name_raw, old verbose_name_raw)
RENAMED = (
    ('script', 'adhoc', 'Script', 'Adhoc'),
    ('project', 'playbook', 'Playbook project', 'Playbook'),
    ('jobtemplate', 'job', 'Job', 'Job'),
    ('historicaljobtemplate', 'historicaljob', 'historical Job', 'historical Job'),
)
ACTIONS = ('add', 'change', 'delete', 'view')


def _rename_permissions(apps: Apps, schema_editor: BaseDatabaseSchemaEditor, forward: bool) -> None:
    content_type_model = apps.get_model('contenttypes', 'ContentType')
    permission_model = apps.get_model('auth', 'Permission')
    alias = schema_editor.connection.alias
    for new, old, new_verbose, old_verbose in RENAMED:
        source, target, verbose = (old, new, new_verbose) if forward else (new, old, old_verbose)
        # The content type carries the new name in both directions: RenameContentType
        # runs right after each RenameModel, and this step runs last forwards and
        # first backwards.
        content_type = content_type_model.objects.using(alias).filter(app_label='ops', model=new).first()
        if not content_type:
            continue
        for action in ACTIONS:
            codename = f'{action}_{target}'
            perms = permission_model.objects.using(alias).filter(content_type=content_type)
            # A fresh post_migrate may already have created the new codename; keep the
            # row roles point to (the old one) and drop the empty duplicate.
            old_perm = perms.filter(codename=f'{action}_{source}').first()
            if not old_perm:
                continue
            perms.filter(codename=codename).exclude(pk=old_perm.pk).delete()
            old_perm.codename = codename
            old_perm.name = f'Can {action} {verbose}'
            old_perm.save(update_fields=['codename', 'name'])


def forwards(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    _rename_permissions(apps, schema_editor, forward=True)


def backwards(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    _rename_permissions(apps, schema_editor, forward=False)


class Migration(migrations.Migration):

    dependencies = [
        ('contenttypes', '0002_remove_content_type_name'),
        ('auth', '0012_alter_user_first_name_max_length'),
        ('ops', '0012_chen_favorite'),
    ]

    operations = [
        migrations.RenameModel('AdHoc', 'Script'),
        migrations.RenameModel('Playbook', 'Project'),
        migrations.RenameModel('Job', 'JobTemplate'),
        migrations.RenameModel('HistoricalJob', 'HistoricalJobTemplate'),
        migrations.RenameField('jobtemplate', 'playbook', 'project'),
        migrations.RenameField('historicaljobtemplate', 'playbook', 'project'),
        migrations.RenameField('jobexecution', 'job', 'job_template'),
        migrations.RenameField('variable', 'adhoc', 'script'),
        migrations.RenameField('variable', 'playbook', 'project'),
        migrations.RenameField('variable', 'job', 'job_template'),
        migrations.RunPython(forwards, backwards),
    ]
