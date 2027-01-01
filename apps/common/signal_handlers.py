# -*- coding: utf-8 -*-
#
import re
from collections import defaultdict
from typing import Any

from django.conf import settings
from django.core.signals import request_finished
from django.db import connection
from django.db.models.signals import pre_save
from django.dispatch import receiver

from jumpserver.utils import get_current_request
from .local import thread_local
from .signals import django_ready
from .utils import get_logger
from .utils.connection import RedisPubSub, Subscription

pattern = re.compile(r'FROM `(\w+)`')
logger = get_logger(__name__)


class Counter:
    def __init__(self):
        self.counter = 0
        self.time = 0

    def __gt__(self, other):
        return self.counter > other.counter

    def __lt__(self, other):
        return self.counter < other.counter

    def __eq__(self, other):
        return self.counter == other.counter


def digest_sql_query():
    queries = connection.queries
    counters = defaultdict(Counter)
    table_queries = defaultdict(list)

    for query in queries:
        if not query['sql'] or not query['sql'].startswith('SELECT'):
            continue
        tables = pattern.findall(query['sql'])
        table_name = ''.join(tables)
        time = query['time']
        counters[table_name].counter += 1
        counters[table_name].time += float(time)
        counters['total'].counter += 1
        counters['total'].time += float(time)
        table_queries[table_name].append(query)

    counters = sorted(counters.items(), key=lambda x: x[1])
    if not counters:
        return

    method = 'GET'
    path = '/Unknown'
    current_request = get_current_request()
    if current_request:
        method = current_request.method
        path = current_request.get_full_path()

    print(">>>. [{}] {}".format(method, path))
    # for table_name, queries in table_queries.items():
    #     if table_name.startswith('rbac_') or table_name.startswith('auth_permission'):
    #         continue
    #
    #     for query in queries:
    #         sql = query['sql']
    #         print(" # {}: {}".format(query['time'], sql[:1000]))
    #     if len(queries) < 3:
    #         continue
    # print("- Table: {}".format(table_name))
    # for i, query in enumerate(queries, 1):
    #     sql = query['sql']
    #     if not sql or not sql.startswith('SELECT'):
    #         continue
    #     print('\t{}.[{}s] {}'.format(i, round(float(query['time']), 2), sql[:1000]))

    # logger.debug(">>> [{}] {}".format(method, path))
    for name, counter in counters:
        logger.debug("Query {:3} times using {:.2f}s {}".format(
            counter.counter, counter.time, name)
        )


def on_request_finished_logging_db_query(sender, **kwargs):
    digest_sql_query()
    on_request_finished_release_local(sender, **kwargs)


def on_request_finished_release_local(sender, **kwargs):
    thread_local.clear()


def _get_request_user_name():
    user_name = 'System'
    current_request = get_current_request()
    if current_request and current_request.user.is_authenticated:
        user_name = current_request.user.name
        if isinstance(user_name, str):
            user_name = user_name[:30]
    return user_name


@receiver(pre_save)
def on_create_set_created_by(sender, instance=None, **kwargs):
    if getattr(instance, '_ignore_auto_created_by', False):
        return
    if not hasattr(instance, 'created_by') or instance.created_by:
        return
    user_name = _get_request_user_name()
    instance.created_by = user_name


@receiver(pre_save)
def on_update_set_updated_by(sender, instance=None, created=False, **kwargs):
    if getattr(instance, '_ignore_auto_updated_by', False):
        return
    if not hasattr(instance, 'updated_by'):
        return
    user_name = _get_request_user_name()
    instance.updated_by = user_name


if settings.DEBUG_DEV:
    request_finished.connect(on_request_finished_logging_db_query)
else:
    request_finished.connect(on_request_finished_release_local)


@receiver(django_ready)
def subscribe_local_cache_invalidations(sender: type, **kwargs: Any) -> Subscription:
    from accounts.backends import refresh_vault_client
    from accounts.signal_handlers import vault_pub_sub
    from assets.signal_handlers.node_assets_mapping import handle_node_relation_change, node_assets_mapping_pub_sub
    from orgs.models import Organization
    from orgs.signal_handlers.common import orgs_mapping_for_memory_pub_sub
    from terminal.connect_methods import ConnectMethodUtil
    from terminal.signal_handlers.applet import applet_host_change_pub_sub

    # These handlers run serially. Keep database and network work on independent listeners.
    return RedisPubSub.subscribe_invalidations({
        orgs_mapping_for_memory_pub_sub.ch: lambda _: Organization.expire_orgs_mapping(),
        node_assets_mapping_pub_sub.ch: handle_node_relation_change,
        applet_host_change_pub_sub.ch: lambda _: ConnectMethodUtil.refresh_methods(),
        vault_pub_sub.ch: lambda _: refresh_vault_client(),
    })


@receiver(django_ready)
def check_migrations_file_prefix_conflict(*args, **kwargs):
    if not settings.DEBUG_DEV:
        return

    from .migration_checks import check_migration_numbers
    try:
        check_migration_numbers(settings.APPS_DIR)
    except (ValueError, OSError, SyntaxError, UnicodeError) as error:
        # SystemExit bypasses runserver's startup-error recovery in the autoreloader.
        raise SystemExit(f'Migration number validation failed:\n{error}') from error


# Keep in sync with jms.STARTUP_PREPARE_WAVE_TTL so version markers expire with the
# prepare wave and a later restart or VERSION rollback can clear caches again.
RESPONSE_CACHE_CLEARED_TTL = 600


@receiver(django_ready)
def clear_response_cache(sender: object, **kwargs: object) -> None:
    from django.core.cache import cache
    version_key = f'core:response_cache_cleared:{settings.VERSION}'
    try:
        # Concurrent workers collapse onto one clear through cache.add.
        # prepare() clears again on a later restart of the same VERSION.
        should_clear = settings.DEBUG or cache.add(
            version_key, 1, timeout=RESPONSE_CACHE_CLEARED_TTL,
        )
    except Exception:
        logger.warning('Failed to check response cache clear marker %s', version_key, exc_info=True)
        return
    if not should_clear:
        return
    delete_pattern = getattr(cache, 'delete_pattern', None)
    if callable(delete_pattern):
        try:
            delete_pattern('views.decorators.cache.cache_page:*')
        except Exception:
            if not settings.DEBUG:
                try:
                    cache.delete(version_key)
                except Exception:
                    logger.warning('Failed to clear response cache marker %s', version_key, exc_info=True)
            logger.warning('Failed to clear response cache', exc_info=True)
