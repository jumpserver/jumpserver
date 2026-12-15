from django.db import migrations

from common.db.fields import CaseSensitiveCharField


class Migration(migrations.Migration):
    dependencies = [
        ('audits', '0016_permission_display_names'),
    ]

    operations = [
        migrations.AlterField(
            model_name='userloginlog',
            name='username',
            field=CaseSensitiveCharField(max_length=128, verbose_name='Username'),
        ),
    ]
