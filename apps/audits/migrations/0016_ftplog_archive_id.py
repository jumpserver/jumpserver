from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('audits', '0015_expand_password_change_log_identity')]

    operations = [
        migrations.AddField(
            model_name='ftplog', name='archive_id',
            field=models.UUIDField(editable=False, null=True),
        ),
    ]
