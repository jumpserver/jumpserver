from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('assets', '0038_platform_icon_file'),
        ('users', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='pingautomation',
            name='recipients',
            field=models.ManyToManyField(
                blank=True, to='users.user', verbose_name='Recipient'
            ),
        ),
    ]
