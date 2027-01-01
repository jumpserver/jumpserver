# coding: utf-8
import time
from typing import TYPE_CHECKING

from celery import shared_task
from django.conf import settings
from django.utils.translation import gettext, gettext_lazy as _

from common.utils import get_logger
from common.utils.timezone import local_now_display
from ops.celery.decorator import after_app_ready_start
from ops.celery.utils import (
    create_or_update_celery_periodic_tasks, disable_celery_periodic_task
)
from orgs.models import Organization
from settings.notifications import LDAPImportMessage
from users.models import User

if TYPE_CHECKING:
    from ..utils.ldap import LDAPServerUtil

__all__ = [
    'sync_ldap_user', 'import_ldap_user_periodic', 'import_ldap_ha_user_periodic',
    'import_ldap_user', 'import_ldap_ha_user'
]

logger = get_logger(__file__)


def sync_ldap_user(category: str = User.Source.ldap.value) -> None:
    from ..utils.ldap import LDAPSyncUtil

    LDAPSyncUtil(category=category).perform_sync()


def _notify_import(category: str, **report: object) -> None:
    user_ids = getattr(settings, f"AUTH_{category.upper()}_SYNC_RECEIVERS", None)
    if not user_ids:
        return
    for user in User.objects.filter(id__in=list(user_ids)):
        LDAPImportMessage(user, report).publish_async()


def perform_import(category: str, util_server: 'LDAPServerUtil') -> None:
    from ldap3.core.exceptions import LDAPBindError

    from ..utils.ldap import LDAPCacheUtil, LDAPImportUtil, LDAPUserGroupMappingError

    start_time = time.time()
    time_start_display = local_now_display()
    logger.info(f"Start import {category} ldap user task")

    failure = _('LDAP user search failed')
    try:
        users = util_server.search()
        failure = _('Import failed')
        if settings.XPACK_ENABLED:
            org_ids = getattr(settings, f"AUTH_{category.upper()}_SYNC_ORG_IDS")
            default_org = None
        else:
            org_ids = [Organization.DEFAULT_ID]
            default_org = Organization.default()

        orgs = list(set([Organization.get_instance(org_id, default=default_org) for org_id in org_ids]))
        new_users, errors, _disabled = LDAPImportUtil(category).perform_import(users, orgs)
        LDAPCacheUtil(category).update_after_import(users, errors, is_sync_all=True)
    except Exception as exc:
        # LDAP server diagnostics can include directory data. Report only known failure reasons.
        if isinstance(exc, LDAPBindError):
            failure = _('Bind DN or Password incorrect')
        elif isinstance(exc, LDAPUserGroupMappingError):
            failure = _('Failed to read LDAP group memberships')
        try:
            _notify_import(
                category, time_start_display=time_start_display, failure=failure,
                source=category.upper().replace('_', ' '),
            )
        except Exception as notification_error:
            logger.error(
                'Failed to send %s import failure notification: %s', category, type(notification_error).__name__,
            )
        raise

    end_time = time.time()
    _notify_import(
        category, orgs=orgs, start_time=start_time, end_time=end_time,
        time_start_display=time_start_display, new_users=new_users, errors=errors, cost_time=end_time - start_time,
    )


@shared_task(
    verbose_name=_('Periodic import ldap user'),
    description=_(
        "When LDAP auto-sync is configured, this task will be invoked to synchronize users"
    )
)
def import_ldap_user() -> None:
    from ..utils.ldap import LDAPServerUtil

    perform_import(User.Source.ldap.value, LDAPServerUtil())


@shared_task(
    verbose_name=_('Periodic import ldap ha user'),
    description=_(
        "When LDAP auto-sync is configured, this task will be invoked to synchronize users"
    )
)
def import_ldap_ha_user() -> None:
    from ..utils.ldap import LDAPServerUtil

    category = User.Source.ldap_ha.value
    perform_import(category, LDAPServerUtil(category=category))


def register_periodic_task(task_name, task_func, interval_key, enabled_key, crontab_key, **kwargs):
    logger.info(gettext('Checking LDAP periodic sync configuration: %(name)s.'), {'name': task_name})
    interval = kwargs.get(interval_key, getattr(settings, interval_key))
    enabled = kwargs.get(enabled_key, getattr(settings, enabled_key))
    crontab = kwargs.get(crontab_key, getattr(settings, crontab_key))

    if not enabled:
        count = disable_celery_periodic_task(task_name)
        logger.info(gettext(
            'Skipped registration: LDAP periodic sync is disabled; schedules kept disabled: %(count)s.'
        ), {'count': count})
        return

    if isinstance(interval, int):
        interval = interval * 3600
    else:
        interval = None

    if crontab:
        interval = None  # 优先使用 crontab

    tasks = {
        task_name: {
            'task': task_func.name,
            'interval': interval,
            'crontab': crontab,
            'enabled': enabled
        }
    }
    create_or_update_celery_periodic_tasks(tasks)


@shared_task(
    verbose_name=_('Registration periodic import ldap user task'),
    description=_(
        """When LDAP auto-sync parameters change, such as Crontab parameters, the LDAP sync task 
        will be re-registered or updated, and this task will be invoked"""
    )
)
@after_app_ready_start
def import_ldap_user_periodic(**kwargs):
    register_periodic_task(
        'import_ldap_user_periodic', import_ldap_user,
        'AUTH_LDAP_SYNC_INTERVAL', 'AUTH_LDAP_SYNC_IS_PERIODIC',
        'AUTH_LDAP_SYNC_CRONTAB', **kwargs
    )


@shared_task(
    verbose_name=_('Registration periodic import ldap ha user task'),
    description=_(
        """When LDAP HA auto-sync parameters change, such as Crontab parameters, the LDAP HA sync task 
        will be re-registered or updated, and this task will be invoked"""
    )
)
@after_app_ready_start
def import_ldap_ha_user_periodic(**kwargs):
    register_periodic_task(
        'import_ldap_ha_user_periodic', import_ldap_ha_user,
        'AUTH_LDAP_HA_SYNC_INTERVAL', 'AUTH_LDAP_HA_SYNC_IS_PERIODIC',
        'AUTH_LDAP_HA_SYNC_CRONTAB', **kwargs
    )
