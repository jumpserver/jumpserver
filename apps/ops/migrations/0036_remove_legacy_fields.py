"""Drop fields nothing uses any more.

`scope`: templates are shared through workspaces and the market (P0-6). `vcs_url` and
`create_method`: Git projects replaced the one-time clone (R5). `pattern`: scripts run
on the targets of the job. `use_parameter_define` / `parameters_define`: replaced by
parameter definitions (P1-4, R2).
"""
from django.db import migrations, models


def restore_create_method(apps, schema_editor):
    Project = apps.get_model('ops', 'Project')
    Project.objects.filter(source_type='git').update(create_method='vcs')


class Migration(migrations.Migration):

    dependencies = [
        ('ops', '0035_library_resource_types'),
    ]

    operations = [
        migrations.RemoveField(model_name='historicaljobtemplate', name='parameters_define'),
        migrations.RemoveField(model_name='historicaljobtemplate', name='use_parameter_define'),
        migrations.RemoveField(model_name='jobtemplate', name='parameters_define'),
        migrations.RemoveField(model_name='jobtemplate', name='use_parameter_define'),
        migrations.RunPython(migrations.RunPython.noop, restore_create_method),
        migrations.RemoveField(model_name='project', name='create_method'),
        migrations.RemoveField(model_name='project', name='scope'),
        migrations.RemoveField(model_name='project', name='vcs_url'),
        migrations.RemoveField(model_name='script', name='pattern'),
        migrations.RemoveField(model_name='script', name='scope'),
    ]
