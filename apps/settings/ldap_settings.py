from common.utils.lock import DistributedLock
from .ldap_tls import LDAPTLSUtil
from .models import Setting


LDAP_TLS_FILES = {
    category: {field: filename for field, filename, _ in files.values()}
    for category, files in LDAPTLSUtil.FILE_MAP.items()
}


def get_ldap_secret_overrides(category):
    # An explicit clear overrides config and a worker's stale settings cache.
    names = [*LDAP_TLS_FILES[category], f'AUTH_{category.upper()}_BIND_PASSWORD']
    return {item.name: item.cleaned_value for item in Setting.objects.filter(name__in=names)}


def ldap_settings_lock(category):
    # Serialize ordinary edits and explicit clears, even before a DB row exists.
    return DistributedLock(f'settings-{category}', reentrant=True)
