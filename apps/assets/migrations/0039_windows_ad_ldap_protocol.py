from django.db import migrations

LDAP_SETTING = {
    'security': 'ldaps',
    'allow_invalid_cert': False,
    'tls_server_name': '',
    'ca_cert': '',
}


def add_ldap_protocol(apps, schema_editor):
    # Built-in platforms are read-only, so without this row an AD asset on the
    # built-in platform cannot get the protocol the LDAP automations use.
    db = schema_editor.connection.alias
    platforms = (
        apps.get_model('assets', 'Platform').objects.using(db)
        .filter(internal=True, category='ds', type='windows_ad')
        .exclude(protocols__name='ldap')
    )
    protocols = apps.get_model('assets', 'PlatformProtocol').objects.using(db)
    for platform in platforms:
        # Not public: it only serves automation tasks and has no connect method.
        protocols.create(
            platform=platform, name='ldap', port=636, primary=False,
            required=False, default=False, public=False, setting=dict(LDAP_SETTING),
        )


class Migration(migrations.Migration):
    dependencies = [('assets', '0038_platform_icon_file')]
    operations = [
        # Assets may already use the protocol when downgrading.
        migrations.RunPython(add_ldap_protocol, migrations.RunPython.noop),
    ]
