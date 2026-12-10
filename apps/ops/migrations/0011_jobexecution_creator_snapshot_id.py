from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('ops', '0010_database_job_modules'),
    ]

    operations = [
        migrations.AddField(
            model_name='jobexecution',
            name='creator_snapshot_id',
            field=models.UUIDField(editable=False, null=True),
        ),
    ]
