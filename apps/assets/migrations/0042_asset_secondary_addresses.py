from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('assets', '0041_favoriteasset_removed_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='asset',
            name='secondary_addresses',
            field=models.JSONField(blank=True, default=dict, verbose_name='Secondary addresses'),
        ),
    ]
