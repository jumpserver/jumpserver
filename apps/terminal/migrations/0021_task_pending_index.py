from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('terminal', '0020_soft_delete_chen'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='task',
            index=models.Index(fields=['terminal', 'is_finished', 'date_created'], name='terminal_task_pending_idx'),
        ),
    ]
