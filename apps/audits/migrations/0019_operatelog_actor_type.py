from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('audits', '0018_preserve_ftp_log_start_time'),
    ]

    operations = [
        # Keep the constant default for older writers during rolling upgrades.
        # Building actor-only indexes here would scan the entire audit history.
        migrations.AddField(
            model_name='operatelog',
            name='actor_type',
            field=models.CharField(
                choices=[('user', 'User'), ('service_account', 'Service account')],
                db_default='user',
                default='user',
                max_length=32,
                verbose_name='Actor type',
            ),
        ),
    ]
