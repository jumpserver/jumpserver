from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('audits', '0018_preserve_ftp_log_start_time'),
    ]

    operations = [
        migrations.AddField(
            model_name='operatelog',
            name='actor_type',
            field=models.CharField(
                choices=[('user', 'User'), ('service_account', 'Service account')],
                db_index=True,
                default='user',
                max_length=32,
                verbose_name='Actor type',
            ),
        ),
    ]
