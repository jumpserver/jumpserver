from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('ops', '0017_execution_queue_index')]

    operations = [
        migrations.AddField(
            model_name='jobexecution',
            name='confirmed_targets',
            field=models.JSONField(null=True, editable=False),
        ),
    ]
