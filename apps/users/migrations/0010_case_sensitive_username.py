from django.db import migrations

from common.db.fields import CaseSensitiveCharField


class Migration(migrations.Migration):
    dependencies = [
        ('users', '0009_enforce_user_email_uniqueness'),
        ('authentication', '0016_case_sensitive_username'),
        ('audits', '0017_case_sensitive_username'),
    ]

    operations = [
        migrations.AlterField(
            model_name='user',
            name='username',
            field=CaseSensitiveCharField(max_length=128, unique=True, verbose_name='Username'),
        ),
    ]
