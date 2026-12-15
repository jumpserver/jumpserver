from django.db import migrations

from common.db.fields import CaseSensitiveCharField


class Migration(migrations.Migration):
    dependencies = [
        ('authentication', '0015_connection_token_ticket'),
    ]

    operations = [
        migrations.AlterField(
            model_name='temptoken',
            name='username',
            field=CaseSensitiveCharField(max_length=128, verbose_name='Username'),
        ),
    ]
