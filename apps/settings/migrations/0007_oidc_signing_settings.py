import json

from django.db import migrations


def secure_oidc_settings(apps, schema_editor):
    from common.db.utils import Encryptor

    settings = apps.get_model('settings', 'Setting').objects.using(schema_editor.connection.alias)
    signing_key = settings.filter(name='AUTH_OPENID_PROVIDER_SIGNATURE_KEY').first()
    if signing_key and not signing_key.encrypted and signing_key.value:
        # The stored value is already JSON. Encrypt it exactly once, as Setting does.
        settings.filter(pk=signing_key.pk).update(
            encrypted=True, value=Encryptor(signing_key.value).encrypt(),
        )

    # The old Keycloak form hid the algorithm but saved its HS256 placeholder
    # along with the realm. Use the OIDC default for those legacy forms only.
    # A visible, explicitly selected algorithm must never trigger a runtime fallback.
    if signing_key and signing_key.value not in (None, '', 'null', '""'):
        return
    if not settings.filter(name='AUTH_OPENID_KEYCLOAK', value='true').exists():
        return
    realms = settings.filter(name='AUTH_OPENID_REALM_NAME', value__isnull=False)
    if not realms.exclude(value__in=['null', '""', '']).exists():
        return
    settings.filter(
        name='AUTH_OPENID_PROVIDER_SIGNATURE_ALG', category='oidc',
        encrypted=False, value=json.dumps('HS256'),
    ).update(value=json.dumps('RS256'))


class Migration(migrations.Migration):
    dependencies = [
        ('settings', '0006_permission_display_names'),
    ]

    operations = [
        migrations.RunPython(secure_oidc_settings, migrations.RunPython.noop),
    ]
