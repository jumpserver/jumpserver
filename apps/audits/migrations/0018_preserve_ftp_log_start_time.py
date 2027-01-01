import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('audits', '0017_case_sensitive_username'),
    ]

    operations = [
        migrations.AlterField(
            model_name='ftplog',
            name='date_start',
            field=models.DateTimeField(blank=True, default=django.utils.timezone.now, editable=False, verbose_name='Date start'),
        ),
    ]
