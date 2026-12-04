from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0022_automation_account_match_mode'),
        ('users', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='verifyaccountautomation',
            name='recipients',
            field=models.ManyToManyField(
                blank=True, to='users.user', verbose_name='Recipient'
            ),
        ),
    ]
