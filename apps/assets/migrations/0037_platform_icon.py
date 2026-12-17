from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('assets', '0036_redis_cluster_platforms')]

    operations = [
        migrations.AddField(
            model_name='platform',
            name='icon',
            field=models.CharField(blank=True, default='', max_length=32, verbose_name='Icon'),
        ),
    ]
