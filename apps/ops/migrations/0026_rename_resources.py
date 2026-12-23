# Job center resource layer (design 11.2, R1): rename the models in place.
#   AdHoc -> Script, Playbook -> Project, Job -> JobTemplate (and its history model)
# Ids, foreign keys and table contents stay; Django renames the tables (including
# the auto-created M2M tables) and contenttypes renames the ContentType rows.
# Permissions keep their rows: only codename and name change, so role bindings and
# custom roles keep their grants.
import django.db.models.deletion
from django.db import migrations, models

# (new model name, old model name, new verbose_name_raw, old verbose_name_raw)
RENAMED = (
    ('script', 'adhoc', 'Script', 'Adhoc'),
    ('project', 'playbook', 'Playbook project', 'Playbook'),
    ('jobtemplate', 'job', 'Job template', 'Job'),
    ('historicaljobtemplate', 'historicaljob', 'historical Job template', 'historical Job'),
)
ACTIONS = ('add', 'change', 'delete', 'view')


def _rename_permissions(apps, schema_editor, forward):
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


def forwards(apps, schema_editor):
    _rename_permissions(apps, schema_editor, forward=True)


def backwards(apps, schema_editor):
    _rename_permissions(apps, schema_editor, forward=False)


class Migration(migrations.Migration):

    dependencies = [
        ('contenttypes', '0002_remove_content_type_name'),
        ('auth', '0012_alter_user_first_name_max_length'),
        ('workspaces', '0002_nest_feature_settings'),
        ('ops', '0025_job_parameter_types'),
    ]

    operations = [
        migrations.RenameModel('AdHoc', 'Script'),
        migrations.RenameModel('Playbook', 'Project'),
        migrations.RenameModel('Job', 'JobTemplate'),
        migrations.RenameModel('HistoricalJob', 'HistoricalJobTemplate'),
        migrations.AlterModelOptions(
            name='script',
            options={'verbose_name': 'Script'},
        ),
        migrations.AlterModelOptions(
            name='project',
            options={'ordering': ['date_created'], 'verbose_name': 'Playbook project'},
        ),
        migrations.AlterModelOptions(
            name='jobtemplate',
            options={'ordering': ['date_created'], 'verbose_name': 'Job template'},
        ),
        migrations.AlterModelOptions(
            name='historicaljobtemplate',
            options={
                'get_latest_by': ('history_date', 'history_id'),
                'ordering': ('-history_date', '-history_id'),
                'verbose_name': 'historical Job template',
                'verbose_name_plural': 'historical Job templates',
            },
        ),
        migrations.AlterField(
            model_name='script',
            name='workspace',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='scripts', to='workspaces.workspace', verbose_name='Workspace',
            ),
        ),
        migrations.AlterField(
            model_name='project',
            name='workspace',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='projects', to='workspaces.workspace', verbose_name='Workspace',
            ),
        ),
        migrations.AlterField(
            model_name='jobtemplate',
            name='workspace',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='job_templates', to='workspaces.workspace', verbose_name='Workspace',
            ),
        ),
        migrations.RunPython(forwards, backwards),
    ]
