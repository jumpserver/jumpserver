"""Remove old resource fields after public templates have been copied to the market."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('ops', '0015_migrate_resources')]

    operations = [
        migrations.RemoveField(
            model_name='historicaljobtemplate',
            name='parameters_define',
        ),
        migrations.RemoveField(
            model_name='historicaljobtemplate',
            name='use_parameter_define',
        ),
        migrations.RemoveField(
            model_name='jobtemplate',
            name='parameters_define',
        ),
        migrations.RemoveField(
            model_name='jobtemplate',
            name='use_parameter_define',
        ),
        migrations.RemoveField(
            model_name='project',
            name='create_method',
        ),
        migrations.RemoveField(
            model_name='project',
            name='scope',
        ),
        migrations.RemoveField(
            model_name='project',
            name='vcs_url',
        ),
        migrations.RemoveField(
            model_name='script',
            name='pattern',
        ),
        migrations.RemoveField(
            model_name='script',
            name='scope',
        ),
    ]
