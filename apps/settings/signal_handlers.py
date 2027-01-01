# -*- coding: utf-8 -*-
#
import json
import os
import shutil
from django.db import connections, transaction
from django.conf import LazySettings, settings
from django.db.models.signals import post_save
from django.db.utils import ProgrammingError, OperationalError
from django.dispatch import receiver
from django.db.models.signals import post_migrate
from django.utils.functional import LazyObject
from django.apps import apps

from jumpserver.const import BASE_DIR
from common.decorators import on_transaction_commit
from common.signals import django_ready
from common.utils import get_logger, ssh_key_gen
from common.utils.connection import RedisPubSub
from .models import Setting
from .weak_passwords import ensure_unique_passwords

logger = get_logger(__file__)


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
def on_django_ready_add_db_config(sender, **kwargs):
    Setting.refresh_all_settings()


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


@receiver(django_ready)
def subscribe_settings_change(sender, **kwargs):
    logger.debug("Start subscribe setting change")

    setting_pub_sub.subscribe(lambda name: Setting.refresh_item(name))


def update_site_url() -> None:
    host_ip = os.environ.get('HOST_IP')
    if not host_ip:
        return
    from django.db import IntegrityError
    scheme = 'https' if os.environ.get('HTTPS_PORT') else 'http'
    try:
        # Nested atomic() uses a savepoint so IntegrityError does not poison an
        # outer transaction with TransactionManagementError.
        with transaction.atomic():
            site_url, _ = Setting.objects.get_or_create(name='SITE_URL')
    except IntegrityError:
        site_url = Setting.objects.get(name='SITE_URL')

    if site_url.cleaned_value == 'http://127.0.0.1' or not site_url.cleaned_value:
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
def init_sqlite_db(sender: object, app_config: object, **kwargs: object) -> str | None:
    if getattr(app_config, 'name', None) != 'settings':
        return None
    import fcntl
    import uuid

    db_path = settings.LEAK_PASSWORD_DB_PATH
    db_dir = os.path.dirname(db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    lock_path = f'{db_path}.lock'
    with open(lock_path, 'a+') as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if not os.path.isfile(db_path):
                # 这里处理一下历史数据，有可能用户 copy 了旧的文件到 目录下
                src = os.path.join(settings.PROJECT_DIR, 'data', 'leak_passwords.db')
                if not os.path.isfile(src):
                    src = os.path.join(
                        settings.APPS_DIR, 'accounts', 'automations',
                        'check_account', 'leak_passwords.db'
                    )
                tmp_path = os.path.join(
                    db_dir, f'.{os.path.basename(db_path)}.{os.getpid()}.{uuid.uuid4().hex}.tmp'
                )
                try:
                    shutil.copy(src, tmp_path)
                    os.replace(tmp_path, db_path)
                except BaseException:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                    raise
            ensure_unique_passwords(db_path)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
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
