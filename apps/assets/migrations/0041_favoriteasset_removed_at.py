from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('assets', '0040_baseautomation_report_recipients'),
    ]

    operations = [
        migrations.AddField(
            model_name='favoriteasset',
            name='removed_at',
            field=models.BigIntegerField(editable=False, null=True),
        ),
    ]
