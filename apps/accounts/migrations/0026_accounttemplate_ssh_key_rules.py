from django.db import migrations, models

from accounts.const import default_ssh_key_rules


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0025_repeated_password_members'),
    ]

    operations = [
        migrations.AddField(
            model_name='accounttemplate',
            name='ssh_key_rules',
            field=models.JSONField(default=default_ssh_key_rules, verbose_name='SSH key rules'),
        ),
    ]
