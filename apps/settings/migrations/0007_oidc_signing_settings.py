from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def encrypt_oidc_signing_key(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    from common.db.utils import Encryptor

    # A legacy Keycloak form does not tell us which algorithm the provider uses.
    # Preserve the configured algorithm and only encrypt the existing signing key.
    setting = apps.get_model('settings', 'Setting')
    signing_key = setting._default_manager.using(schema_editor.connection.alias).filter(
        name='AUTH_OPENID_PROVIDER_SIGNATURE_KEY', encrypted=False,
    )
    value = signing_key.values_list('value', flat=True).first()
    if value:
        # The stored value is already JSON. Encrypt it exactly once, as Setting does.
        signing_key.filter(value=value).update(encrypted=True, value=Encryptor(value).encrypt())


class Migration(migrations.Migration):
    dependencies = [
        ('settings', '0006_permission_display_names'),
    ]

    operations = [
        migrations.RunPython(encrypt_oidc_signing_key, migrations.RunPython.noop),
    ]
