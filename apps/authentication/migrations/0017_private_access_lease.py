import uuid

from django.db import migrations, models
from django.db.models.deletion import CASCADE


class Migration(migrations.Migration):
    dependencies = [('authentication', '0016_case_sensitive_username')]
    operations = [
        migrations.CreateModel(
            name='PrivateAccessLease',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('public_key', models.CharField(max_length=44, unique=True)),
                ('address', models.GenericIPAddressField(protocol='IPv4', unique=True)),
                ('expires_at', models.DateTimeField(db_index=True)),
                ('session', models.OneToOneField(on_delete=CASCADE, to='authentication.clientloginsession')),
            ],
        ),
    ]
