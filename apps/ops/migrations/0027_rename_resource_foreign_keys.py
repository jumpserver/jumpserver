# Job center resource layer (design 11.2, R2): rename the foreign keys R1 left with
# their old names. Only column names change; ids and data stay.
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('ops', '0026_rename_resources'),
    ]

    operations = [
        migrations.RenameField('jobtemplate', 'playbook', 'project'),
        migrations.RenameField('historicaljobtemplate', 'playbook', 'project'),
        migrations.RenameField('jobexecution', 'job', 'job_template'),
        migrations.RenameField('variable', 'adhoc', 'script'),
        migrations.RenameField('variable', 'playbook', 'project'),
        migrations.RenameField('variable', 'job', 'job_template'),
        migrations.AlterField(
            model_name='historicaljobtemplate', name='project',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True,
                                    on_delete=django.db.models.deletion.DO_NOTHING, related_name='+',
                                    to='ops.project', verbose_name='Playbook project'),
        ),
        migrations.AlterField(
            model_name='jobtemplate', name='project',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to='ops.project',
                                    verbose_name='Playbook project'),
        ),
        migrations.AlterField(
            model_name='jobexecution', name='job_template',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='executions', to='ops.jobtemplate', verbose_name='Job template'),
        ),
        migrations.AlterField(
            model_name='variable', name='script',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='variable', to='ops.script', verbose_name='Script'),
        ),
        migrations.AlterField(
            model_name='variable', name='project',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='variable', to='ops.project', verbose_name='Playbook project'),
        ),
        migrations.AlterField(
            model_name='variable', name='job_template',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='variable', to='ops.jobtemplate', verbose_name='Job template'),
        ),
    ]
