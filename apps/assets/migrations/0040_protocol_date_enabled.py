from django.db import migrations, models
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [('assets', '0039_add_builtin_svnc')]

    operations = [
        # Existing endpoints remain covered by their existing wildcard grants.
        migrations.AddField(
            model_name='protocol', name='date_enabled',
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AlterField(
            model_name='protocol', name='date_enabled',
            field=models.DateTimeField(default=timezone.now, editable=False, null=True),
        ),
    ]
