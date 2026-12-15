from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0021_alter_personalassetcredential_protocol'),
    ]

    operations = [
        migrations.AddField(
            model_name=model_name,
            name='account_match_mode',
            field=models.CharField(
                choices=[
                    ('exact', 'Specified accounts'),
                    ('exclude', 'Exclude accounts'),
                    ('regex', 'Match regex'),
                    ('regex_exclude', 'Exclude regex matches'),
                ],
                default='exact',
                max_length=16,
                verbose_name='Account matching',
            ),
        )
        for model_name in (
            'changesecretautomation',
            'pushaccountautomation',
            'verifyaccountautomation',
        )
    ]
