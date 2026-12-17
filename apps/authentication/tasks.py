# -*- coding: utf-8 -*-
#
import datetime
import logging
from collections import defaultdict
from time import monotonic

from celery import shared_task
from django.conf import settings
from django.contrib.sessions.models import Session
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _
from oauth2_provider.models import get_access_token_model

from authentication.models import AccessKey, ConnectionToken, Passkey, PrivateToken, TempToken
from authentication.notifications import CredentialActivityDigestMessage
from common.const.crontab import CRONTAB_AT_AM_TEN, CRONTAB_AT_AM_TWO
from ops.celery.decorator import register_as_period_task
from ops.celery.task_logging import TaskLog
from orgs.utils import tmp_to_root_org
from users.models import User

logger = logging.getLogger(__name__)


# Celery accepts custom task attributes such as verbose_name; its stubs omit them.
@shared_task(  # pyright: ignore[reportCallIssue]
    verbose_name=_('Authenticate with RADIUS push'), ignore_result=True, time_limit=130,
)
def authenticate_radius_push(key, attempt_id):
    from authentication.services.radius_push import RadiusPushAttempt
    RadiusPushAttempt(key).run(attempt_id)


def _recent(value, start):
    return value if value and value >= start else None


def _add_activity(items, user, credential_type, identifier, created, used, start):
    if not user or user.is_service_account:
        return
    created = _recent(created, start)
    used = _recent(used, start)
    if not created and not used:
        return
    activity = {
        'credential_type': credential_type,
        'identifier': str(identifier) if identifier else '-',
        'date_created': created,
        'date_last_used': used,
    }
    items[user.id].append(activity)
    return activity


def _credential_activity_queries(start):
    sources = (
        ('access_key', AccessKey, 'date_created', 'date_last_used', {}),
        ('passkey', Passkey, 'date_created', 'date_last_used', {}),
        ('private_token', PrivateToken, 'created', 'date_last_used', {}),
        ('temp_token', TempToken, 'date_created', 'date_verified', {}),
        ('connection_token', ConnectionToken, 'date_created', 'date_last_used', {
            'is_reusable': True, 'user__isnull': False,
        }),
        ('access_token', get_access_token_model(), 'created', 'updated', {
            'user__isnull': False,
        }),
    )
    return [
        (credential_type, model.objects.filter(
            Q(**{f'{created}__gte': start}) | Q(**{f'{used}__gte': start}),
            **filters,
        ), created, used)
        for credential_type, model, created, used, filters in sources
    ]


def _iter_activity_user_batches(sources, batch_size=100):
    recent_activity = Q(pk__in=[])
    for credential_type, queryset, __, ___ in sources:
        if credential_type == 'temp_token':
            recent_activity |= Q(username__in=queryset.order_by().values('username'))
        else:
            recent_activity |= Q(pk__in=queryset.order_by().values('user_id'))
    users = User.objects.filter(is_service_account=False).filter(recent_activity).only(
        'id', 'name', 'username', 'is_service_account',
    ).order_by('pk')
    last_pk = None
    while True:
        page = users if last_pk is None else users.filter(pk__gt=last_pk)
        batch = list(page[:batch_size])
        if not batch:
            return
        last_pk = batch[-1].pk
        yield batch
        if len(batch) < batch_size:
            return
        del batch


def _iter_credential_activity_rows(queryset, fields, *, cursor_field='pk', batch_size=500):
    # SQL LIMIT bounds mysqlclient's result buffer too. A private token's
    # primary key is its secret, so use its unique user_id as the cursor instead.
    selected = tuple(dict.fromkeys((cursor_field, *fields)))
    rows = queryset.order_by(cursor_field).values(*selected)
    cursor = None
    while True:
        page = rows
        if cursor is not None:
            page = rows.filter(**{f'{cursor_field}__gt': cursor[cursor_field]})
        batch = list(page[:batch_size])
        if not batch:
            return
        cursor = batch[-1]
        yield from batch
        if len(batch) < batch_size:
            return
        del batch


@shared_task(
    verbose_name=_('Send credential activity summary'),
    description=_('Send users a summary of credential creation and successful use in the past 24 hours'),
)
@register_as_period_task(crontab=CRONTAB_AT_AM_TEN)
@tmp_to_root_org()
def send_credential_activity_summary():
    with TaskLog(logger, gettext('Send credential activity summary')) as log:
        start = timezone.now() - datetime.timedelta(hours=24)
        sources = _credential_activity_queries(start)
        category_order = {source[0]: index for index, source in enumerate(sources)}
        for user_batch in _iter_activity_user_batches(sources):
            log.checked += len(user_batch)
            users = {user.id: user for user in user_batch}
            users_by_name = {user.username: user for user in user_batch}
            items = defaultdict(list)
            for credential_type, queryset, created_field, used_field in sources:
                is_temporary = credential_type == 'temp_token'
                owner_field = 'username' if is_temporary else 'user_id'
                owner_values = users_by_name if is_temporary else users
                queryset = queryset.filter(**{f'{owner_field}__in': owner_values})
                cursor_field = 'user_id' if credential_type == 'private_token' else 'pk'
                fields = (owner_field, created_field, used_field)
                if credential_type == 'connection_token':
                    fields += ('date_expired',)
                rows = _iter_credential_activity_rows(
                    queryset, fields,
                    cursor_field=cursor_field,
                )
                for row in rows:
                    # SQL collations may match different username spellings. Keep
                    # the old Python dictionary's exact match for temporary tokens.
                    user = owner_values.get(row[owner_field])
                    identifier = '' if credential_type == 'private_token' else row['pk']
                    if credential_type == 'connection_token':
                        # The full ID is an authentication credential for bootstrap APIs.
                        identifier = f'{str(identifier)[:8]}...{str(identifier)[-4:]}'
                    created, used = row[created_field], row[used_field]
                    if credential_type == 'access_token' and used <= created:
                        used = None
                    activity = _add_activity(items, user, credential_type, identifier, created, used, start)
                    if activity is not None and credential_type == 'connection_token':
                        activity['_date_expired'] = row['date_expired']

            # Gather every category before publishing: each user still receives one
            # complete, sorted digest. Only this batch's activity stays in memory.
            for user in user_batch:
                user_items = items.pop(user.id, [])
                if not user_items:
                    log.skip(gettext('No recent credential activity matched this user.'))
                    continue
                user_items.sort(
                    key=lambda item: (
                        item['date_last_used'] or item['date_created'],
                        -category_order[item['credential_type']],
                        item.get('_date_expired', start),
                    ),
                    reverse=True,
                )
                # Preserve ConnectionToken's default ordering for equal activity
                # times without using its mutable expiry as a pagination cursor.
                for item in user_items:
                    item.pop('_date_expired', None)
                CredentialActivityDigestMessage(user, user_items).publish_async()
                log.processed += 1
                log.metric(gettext('Credential activity records included'), len(user_items))
                log.metric(gettext('Notifications queued'), 1)
            del users, users_by_name, owner_values, items, user_items, user_batch


@shared_task(
    verbose_name=_('Clean expired session'),
    description=_(
        "Since user logins create sessions, the system will clean up expired sessions every 24 hours"
    )
)
@register_as_period_task(interval=3600 * 24)
def clean_django_sessions():
    with TaskLog(logger, gettext('Clean expired session')) as log:
        log.delete(Session.objects.filter(expire_date__lt=timezone.now()), label=gettext('Sessions deleted'))


@shared_task(
    verbose_name=_('Clean expired temporary, connection tokens'),
    description=_(
        "When connecting to assets or generating temporary passwords, the system creates corresponding connection "
        "tokens or temporary credential records. To maintain security and manage storage, the system automatically "
        "deletes expired tokens every day at 2:00 AM based on the retention settings configured under System settings "
        "> Security > User password > Token Retention Period"
    )
)
@register_as_period_task(crontab=CRONTAB_AT_AM_TWO)
def clean_expire_token():
    logging.info('Cleaning expired temporary and connection tokens...')
    with tmp_to_root_org():
        now = timezone.now()
        days = settings.SECURITY_EXPIRED_TOKEN_RECORD_KEEP_DAYS
        expired_time = now - datetime.timedelta(days=days)
        from terminal.models import AgentSession, AgentAction
        active_agent_tokens = AgentSession.objects.filter(
            date_closed__isnull=True, date_expires__gt=now,
        ).exclude(connection_token_id=None).values('connection_token_id')
        handoff_tokens = AgentAction.objects.filter(
            kind='open_terminal', status__in=('dispatching', 'awaiting_input'),
            session__date_closed__isnull=True, session__date_expires__gt=now,
        ).exclude(interactive_token_id=None).values('interactive_token_id')
        count = ConnectionToken.objects.filter(date_expired__lt=expired_time).exclude(
            id__in=active_agent_tokens,
        ).exclude(id__in=handoff_tokens).delete()
        logging.info('Deleted %d expired connection tokens.', count[0])
        count = TempToken.objects.filter(date_expired__lt=expired_time).delete()
        logging.info('Deleted %d temporary tokens.', count[0])
    logging.info('Cleaned expired temporary and connection tokens.')


@shared_task(  # pyright: ignore[reportCallIssue]
    verbose_name=_('Clean up expired OAuth tokens and client login sessions'),
)
@register_as_period_task(crontab=CRONTAB_AT_AM_TWO)
def clear_oauth2_provider_expired_tokens():
    """Reclaim obsolete credentials; request-time checks enforce login expiry."""
    from oauth2_provider.models import clear_expired
    from authentication.services.client_login_session import clear_client_login_sessions

    from .oauth_cleanup_logging import OAuthCleanupLog

    with TaskLog(logger, gettext('Client login session cleanup')) as log:
        clear_client_login_sessions(task_log=log)
    with TaskLog(logger, gettext('OAuth credential cleanup categories')) as log:
        with OAuthCleanupLog(log):
            clear_expired()


@shared_task(  # pyright: ignore[reportCallIssue]
    verbose_name=_('Clean up unused Agent OAuth clients and stale bindings'), expires=600,
)
@register_as_period_task(interval=600)
def clear_agent_oauth_clients():
    """Drain bounded Agent batches without changing normal OAuth token cleanup."""
    from authentication.services.agent_clients import (
        AgentClientCleanupBusy, AgentClientCleanupUnavailable, cleanup_agent_oauth_bindings,
        cleanup_agent_oauth_clients,
    )

    deadline = monotonic() + 5
    bindings = {'scanned': 0, 'deleted': 0}
    clients = {'scanned': 0, 'deleted': 0, 'skipped': 0}
    for _ in range(10):
        binding_batch = cleanup_agent_oauth_bindings(limit=500)
        for key in bindings:
            bindings[key] += binding_batch[key]
        try:
            # Each batch releases the registration lock before the next one.
            client_batch = cleanup_agent_oauth_clients(limit=100)
        except (AgentClientCleanupBusy, AgentClientCleanupUnavailable) as exc:
            logger.warning('Skipped unused Agent OAuth client cleanup: %s', exc)
            break
        for key in clients:
            clients[key] += client_batch[key]
        if (monotonic() >= deadline
                or (binding_batch['scanned'] < 500 and client_batch['scanned'] < 100)
                or (binding_batch['deleted'] == 0 and client_batch['deleted'] == 0)):
            break
    logger.info('Agent OAuth binding cleanup: %s', bindings)
    logger.info('Unused Agent OAuth client cleanup: %s', clients)
