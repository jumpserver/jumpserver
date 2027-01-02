# -*- coding: utf-8 -*-
#
import json
import os
import shutil
import sys
import uuid
from django.db import connections
from django.conf import LazySettings, settings
from django.db.models.signals import post_save
from django.db.utils import ProgrammingError, OperationalError
from django.dispatch import receiver
from django.db.models.signals import post_migrate
from django.utils._os import safe_join
from django.utils.functional import LazyObject, SimpleLazyObject
from django.apps import apps

from jumpserver.const import BASE_DIR, PROJECT_DIR
from common.decorators import on_transaction_commit
from common.signals import django_ready
from common.utils import get_logger, ssh_key_gen
from common.utils.connection import RedisPubSub
from .models import Setting
from .signals import setting_changed
from .weak_passwords import ensure_unique_passwords

logger = get_logger(__file__)

_LDAP_CERT_SETTINGS: dict[str, tuple[str, str]] = {
    'AUTH_LDAP_CACERT_CONTENT': ('ldap', 'ldap_ca.pem'),
    'AUTH_LDAP_CERT_CONTENT': ('ldap', 'ldap_cert.pem'),
    'AUTH_LDAP_KEY_CONTENT': ('ldap', 'ldap_cert.key'),
    'AUTH_LDAP_HA_CACERT_CONTENT': ('ldap_ha', 'ldap_ha_ca.pem'),
    'AUTH_LDAP_HA_CERT_CONTENT': ('ldap_ha', 'ldap_ha_cert.pem'),
    'AUTH_LDAP_HA_KEY_CONTENT': ('ldap_ha', 'ldap_ha_cert.key'),
}

_LDAP_GLOBAL_OPTION_SETTINGS: dict[str, tuple[str, ...]] = {
    'VERIFY_EXTERNAL_SSL': ('ldap', 'ldap_ha'),
    'AUTH_LDAP_OPTIONS_OPT_REFERRALS': ('ldap',),
    'AUTH_LDAP_HA_OPTIONS_OPT_REFERRALS': ('ldap_ha',),
}


def _lazy_ldap_global_options(category: str) -> dict[int, object]:
    from .ldap_tls import LDAPTLSUtil

    return LDAPTLSUtil(category).build_global_options()


def _refresh_ldap_global_options_lazy(category: str) -> None:
    if 'ldap' in sys.modules:
        from .ldap_tls import LDAPTLSUtil

        LDAPTLSUtil(category).refresh_global_options()
    else:
        attr = f'AUTH_{category.upper()}_GLOBAL_OPTIONS'
        setattr(settings, attr, SimpleLazyObject(lambda cat=category: _lazy_ldap_global_options(cat)))


def _sync_ldap_cert_file_stdlib(filename: str, content: str | None) -> None:
    cert_dir = safe_join(PROJECT_DIR, 'data', 'certs')
    filepath = safe_join(cert_dir, filename)
    if content:
        os.makedirs(cert_dir, mode=0o700, exist_ok=True)
        tmp_path = os.path.join(cert_dir, f'.{filename}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(content)
            os.replace(tmp_path, filepath)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    else:
        try:
            os.unlink(filepath)
        except FileNotFoundError:
            pass


def _sync_all_ldap_tls_files() -> None:
    categories: set[str] = set()
    try:
        items = list(Setting.objects.filter(name__in=_LDAP_CERT_SETTINGS))
    except (ProgrammingError, OperationalError):
        return
    values = {item.name: item.cleaned_value for item in items}
    for name, (category, filename) in _LDAP_CERT_SETTINGS.items():
        content = values.get(name)
        _sync_ldap_cert_file_stdlib(filename, content)
        if content:
            categories.add(category)
    for category in ('ldap', 'ldap_ha'):
        if category in categories or 'ldap' in sys.modules:
            _refresh_ldap_global_options_lazy(category)


@receiver(setting_changed)
def sync_ldap_tls_on_setting_changed(
    sender: object, name: str | None = None, item: Setting | None = None, **kwargs: object,
) -> None:
    if not name:
        return
    if name in _LDAP_CERT_SETTINGS:
        category, filename = _LDAP_CERT_SETTINGS[name]
        content = item.cleaned_value if item is not None else getattr(settings, name, '')
        _sync_ldap_cert_file_stdlib(filename, content)
        _refresh_ldap_global_options_lazy(category)
    elif name in _LDAP_GLOBAL_OPTION_SETTINGS:
        for category in _LDAP_GLOBAL_OPTION_SETTINGS[name]:
            _refresh_ldap_global_options_lazy(category)


class SettingSubPub(LazyObject):
    def _setup(self):
        self._wrapped = RedisPubSub('settings')


setting_pub_sub = SettingSubPub()


@receiver(post_save, sender=Setting)
@on_transaction_commit
def refresh_settings_on_changed(sender, instance=None, **kwargs):
    if not instance:
        return
    from authentication.services.client_login_session import CLIENT_LOGIN_POLICY_CACHE_KEY, POLICY_FIELDS
    if instance.name in POLICY_FIELDS:
        from django.core.cache import cache
        cache.delete(CLIENT_LOGIN_POLICY_CACHE_KEY)
    from authentication.services.idle_lock import TIME_SETTINGS, IDLE_LOCK_LIMITS_CACHE_KEY
    if instance.name in TIME_SETTINGS.values():
        from django.core.cache import cache
        cache.delete(IDLE_LOCK_LIMITS_CACHE_KEY)
    setting_pub_sub.publish(instance.name)


@receiver(django_ready)
def on_django_ready_add_db_config(sender: object, **kwargs: object) -> None:
    Setting.refresh_all_settings()
    # Fresh or scaled-out nodes have their own disks; write DB certs without importing ldap.
    _sync_all_ldap_tls_files()


@receiver(django_ready)
def auto_generate_terminal_host_key(sender, **kwargs):
    try:
        if Setting.objects.filter(name='TERMINAL_HOST_KEY').exists():
            return
        private_key, public_key = ssh_key_gen()
        value = json.dumps(private_key)
        Setting.objects.create(name='TERMINAL_HOST_KEY', value=value)
    except:
        pass


def _on_settings_reconnect() -> None:
    Setting.refresh_all_settings()
    _sync_all_ldap_tls_files()


@receiver(django_ready)
def subscribe_settings_change(sender: object, **kwargs: object) -> None:
    logger.debug("Start subscribe setting change")

    setting_pub_sub.subscribe(
        lambda name: Setting.refresh_item(name),
        on_reconnect=_on_settings_reconnect,
        reinit_on_fork=True,
    )


def update_site_url():
    site_url = Setting.objects.filter(name='SITE_URL').first()
    host_ip = os.environ.get('HOST_IP')
    if not host_ip:
        return
    scheme = 'https' if os.environ.get('HTTPS_PORT') else 'http'
    if not site_url:
        site_url = Setting.objects.create(name='SITE_URL')

    if site_url.cleaned_value == f'http://127.0.0.1' or not site_url.cleaned_value:
        site_url.cleaned_value = f'{scheme}://{host_ip}'
        site_url.save()


@receiver(post_migrate)
def after_migrate_some_config(sender, app_config, **kwargs):
    last_app = list(apps.get_app_configs())[-1]
    if app_config.name == last_app.name:
        update_site_url()


@receiver(django_ready)
def monkey_patch_settings(sender, **kwargs):
    def monkey_patch_getattr(self, name):
        val = getattr(self._wrapped, name)
        # 只解析 defaults 中的 callable
        if callable(val) and val.__module__.endswith('jumpserver.conf'):
            val = val()
        return val

    try:
        LazySettings.__getattr__ = monkey_patch_getattr
    except (ProgrammingError, OperationalError):
        pass


@receiver(post_migrate, dispatch_uid='settings.signal_handlers.init_sqlite_db')
def init_sqlite_db(sender, app_config, **kwargs):
    if app_config.name != 'settings':
         return
    db_path = settings.LEAK_PASSWORD_DB_PATH
    if not os.path.isfile(db_path):
        # 这里处理一下历史数据，有可能用户 copy 了旧的文件到 目录下
        src = os.path.join(settings.PROJECT_DIR, 'data', 'leak_passwords.db')
        if not os.path.isfile(src):
            src = os.path.join(
                settings.APPS_DIR, 'accounts', 'automations',
                'check_account', 'leak_passwords.db'
            )
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        shutil.copy(src, db_path)
    ensure_unique_passwords(db_path)
    logger.info(f'init sqlite db {db_path}')
    return db_path


@receiver(django_ready)
def register_sqlite_connection(sender, **kwargs):
    connections.databases['sqlite'] = {
        'ENGINE': 'django.db.backends.sqlite3',
        'ATOMIC_REQUESTS': False,
        'NAME': settings.LEAK_PASSWORD_DB_PATH,
        'TIME_ZONE': None,
        'CONN_HEALTH_CHECKS': False,
        'CONN_MAX_AGE': 0,
        'OPTIONS': {},
        'AUTOCOMMIT': True,
        # Django only fills the TEST defaults for aliases present when the
        # connection handler is configured. This alias is registered later,
        # so the test runner would otherwise fail with KeyError: 'TEST'.
        'TEST': {
            'CHARSET': None,
            'COLLATION': None,
            'MIGRATE': True,
            'MIRROR': None,
            'NAME': None,
        },
    }
