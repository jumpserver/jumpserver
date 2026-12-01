from django.db import migrations
import private_storage.fields


class Migration(migrations.Migration):
    dependencies = [('assets', '0037_platform_icon')]

    operations = [
        migrations.AddField(
            model_name='platform',
            name='icon_file',
            field=private_storage.fields.PrivateImageField(
                blank=True, default='', max_length=160,
                upload_to='img/platform-icons', verbose_name='Uploaded icon',
            ),
        ),
    ]
