import hashlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, TypedDict, cast
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.utils.crypto import constant_time_compare
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _
from oauth2_provider.models import (
    get_access_token_model, get_application_model, get_grant_model, get_refresh_token_model,
)
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from common.utils import get_log_keep_day
from common.utils.connection import get_redis_client
from common.utils.lock import DistributedLock
from authentication.models.client_login_session import ClientLoginSession
from authentication.services.client_login_types import ClientLoginPolicy

if TYPE_CHECKING:
    from oauth2_provider.models import AbstractAccessToken, AbstractApplication, AbstractRefreshToken
    from ops.celery.task_logging import TaskLog
    from users.models import User


POLICY_FIELDS = (
    'SECURITY_CLIENT_REAUTH_ON_EXIT',
    'SECURITY_CLIENT_IDLE_LOCK_TIME',
    'SECURITY_CLIENT_MAX_SESSION_TIME',
)
CLIENT_ACCESS_TOKEN_EXPIRE_SECONDS = 60 * 60
CLIENT_SESSION_RECEIPT_SALT = 'authentication.client-login-session-receipt'
CLIENT_LOGIN_POLICY_CACHE_KEY = 'client-login-policy:v1'
CLIENT_LOCK_VERSION_TTL = 24 * 60 * 60


type ClientSessionExpiryReason = Literal['policy_changed', 'absolute_timeout']


class ClientLoginSessionData(TypedDict):
    authenticated_at: str
    expires_at: str | None
    policy_expires_at: str | None
    effective_expires_at: str | None
    expiry_reason: ClientSessionExpiryReason | None
    server_time: str
    locked: bool


class ClientSessionExpired(AuthenticationFailed):
    default_detail = _('Client login session expired. Please authenticate again.')
    default_code = 'client_session_expired'

    def __init__(self, session: ClientLoginSession | None = None) -> None:
        super().__init__()
        self.session_id = session.pk if session else None
        self.client_login_reason = getattr(session, 'client_login_reason', None) or 'unknown'
        self.client_login_session = client_login_session_data(session) if session else None


class ClientSessionLocked(PermissionDenied):
    default_code = 'client_locked'
    default_detail = _('Client is locked. Unlock it on the main page.')

    def __init__(self, session: ClientLoginSession) -> None:
        super().__init__()
        # The JSON response requires native boolean session metadata.
        self.detail = {  # pyright: ignore[reportAttributeAccessIssue]
            'code': self.default_code, 'detail': self.default_detail,
            'client_login_session': client_login_session_data(session),
        }


def client_session_deadline(
        session: ClientLoginSession,
) -> tuple[datetime | None, ClientSessionExpiryReason | None]:
    # A shortened lifetime already in the past gets a bounded operation grace.
    if session.policy_expires_at is not None:
        return session.policy_expires_at, 'policy_changed'
    return session.expires_at, 'absolute_timeout' if session.expires_at else None


def client_login_session_data(session: ClientLoginSession) -> ClientLoginSessionData:
    """Serialize the already validated session without another policy/session query."""
    deadline, reason = client_session_deadline(session)
    return {
        'authenticated_at': session.authenticated_at.isoformat(),
        'expires_at': session.expires_at.isoformat() if session.expires_at else None,
        'policy_expires_at': session.policy_expires_at.isoformat() if session.policy_expires_at else None,
        'effective_expires_at': deadline.isoformat() if deadline else None,
        'expiry_reason': reason,
        'server_time': timezone.now().isoformat(),
        'locked': session.is_locked,
    }


def client_session_receipt(application_id: int | str, token_family: UUID | str, token: Mapping[str, str]) -> str:
    """Bind a reason-only receipt to the exact issued credentials, never authorize it."""
    return signing.dumps({
        'application': str(application_id), 'family': str(token_family),
        'access_token': hashlib.sha256(token['access_token'].encode()).hexdigest(),
        'refresh_token': hashlib.sha256(token['refresh_token'].encode()).hexdigest(),
    }, salt=CLIENT_SESSION_RECEIPT_SALT, compress=True)


def expired_session_from_receipt(
        receipt: object, credential: str | None, token_type: str, *, client_id: str | None = None,
) -> ClientLoginSession | None:
    """Explain failed authentication even after token cleanup; never accept the receipt as auth."""
    if (not isinstance(receipt, str) or len(receipt) > 2048 or not credential
            or token_type not in ('access_token', 'refresh_token')):
        return None
    try:
        payload = signing.loads(receipt, salt=CLIENT_SESSION_RECEIPT_SALT)
    except (signing.BadSignature, TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not all(isinstance(payload.get(key), str)
                                              for key in ('application', 'family', token_type)):
        return None
    if not constant_time_compare(payload[token_type], hashlib.sha256(credential.encode()).hexdigest()):
        return None
    queryset = ClientLoginSession.objects.select_related('user').filter(application__in=client_applications())
    if client_id is not None:
        queryset = queryset.filter(application__client_id=client_id)
    try:
        session = queryset.filter(application_id=payload['application'], token_family=payload['family']).first()
    except (ValidationError, ValueError, TypeError):
        return None
    if session and not _session_is_valid(session, client_login_policy(), timezone.now()):
        return session
    return None


def client_login_policy(*, use_cache: bool = True) -> ClientLoginPolicy:
    from settings.models import Setting

    if use_cache:
        policy = cache.get(CLIENT_LOGIN_POLICY_CACHE_KEY)
        if policy is not None:
            return policy
    values = {name: getattr(settings, name, False if index == 0 else 0)
              for index, name in enumerate(POLICY_FIELDS)}
    for item in Setting.objects.filter(name__in=POLICY_FIELDS):
        values[item.name] = item.cleaned_value
    policy: ClientLoginPolicy = {
        'reauth_on_exit': bool(values[POLICY_FIELDS[0]]),
        'idle_lock_time': int(values[POLICY_FIELDS[1]] or 0),
        'max_session_time': int(values[POLICY_FIELDS[2]] or 0),
    }
    if use_cache:
        # Settings saves invalidate this shared cache on commit. The short TTL
        # also bounds staleness after a missed invalidation; deadlines live in DB.
        cache.set(CLIENT_LOGIN_POLICY_CACHE_KEY, policy, timeout=60)
    return policy


def client_policy_enabled(policy: ClientLoginPolicy | None = None) -> bool:
    return any((policy if policy is not None else client_login_policy()).values())


def client_login_lifetime(policy: ClientLoginPolicy | None = None) -> timedelta | None:
    """Only the page setting limits desktop login; token rotation is internal."""
    policy = policy if policy is not None else client_login_policy()
    return timedelta(minutes=policy['max_session_time']) if policy['max_session_time'] else None


def client_applications() -> QuerySet[AbstractApplication]:
    Application = get_application_model()
    return Application.objects.filter(
        name=settings.OAUTH2_PROVIDER_JUMPSERVER_CLIENT_NAME, client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
    )


def online_device_client_sessions() -> QuerySet[ClientLoginSession]:
    from django.db.models import Exists, OuterRef, Q
    from django.db.models.functions import Coalesce

    now = timezone.now()
    live_refresh = get_refresh_token_model().objects.filter(
        application_id=OuterRef('application_id'), token_family=OuterRef('token_family'),
        revoked__isnull=True, access_token__isnull=False,
    )
    return ClientLoginSession.objects.filter(
        application__in=client_applications(), revoked_at__isnull=True,
    ).annotate(
        date_expired=Coalesce('policy_expires_at', 'expires_at'),
        has_live_refresh=Exists(live_refresh),
        # Last-use writes are batched; allow time for both the write and the client's next sync.
        is_active=Exists(live_refresh.filter(access_token__updated__gte=now - timedelta(minutes=3))),
    ).filter(has_live_refresh=True).filter(Q(date_expired__isnull=True) | Q(date_expired__gt=now))


def is_client_application(application: AbstractApplication | None) -> bool:
    return bool(application is not None
                and application.name == settings.OAUTH2_PROVIDER_JUMPSERVER_CLIENT_NAME
                and application.client_type == application.CLIENT_PUBLIC
                and application.authorization_grant_type == application.GRANT_AUTHORIZATION_CODE)


@contextmanager
def client_policy_lock() -> Iterator[None]:
    # Lock order everywhere: shared policy lock, DB transaction, session/token.
    # Reentrant because token views and settings updates call these services.
    with DistributedLock('client-login-policy', reentrant=True):
        yield


def _revoke_session(session: ClientLoginSession, reason: str) -> None:
    if session.revoked_at is None:
        session.revoked_at = timezone.now()
        session.revoke_reason = reason
        session.save(update_fields=('revoked_at', 'revoke_reason'))
    get_refresh_token_model().revoke_family(session.token_family)


def revoke_session(session: ClientLoginSession, reason: str = 'logout') -> None:
    with client_policy_lock(), transaction.atomic():
        session = ClientLoginSession.objects.select_for_update().get(pk=session.pk)
        _revoke_session(session, reason)


def _session_is_valid(
        session: ClientLoginSession, policy: ClientLoginPolicy, now: datetime, *, mutate: bool = False,
) -> bool:
    session.client_login_policy = policy
    if session.revoked_at is not None:
        session.client_login_reason = (session.revoke_reason if session.revoke_reason in
                                       ClientLoginSession.RevokeReason.values else None)
        return False
    reason = None
    # DOT replay detection/admin revocation can bypass our revoke endpoint.
    # A refresh token may legitimately outlive its access token's expiry.
    live_refresh = get_refresh_token_model().objects.filter(
        application_id=session.application_id, token_family=session.token_family,
        revoked__isnull=True, access_token__isnull=False,
    ).exists()
    if not cast('User', session.user).is_valid or not live_refresh:
        reason = 'security_revoke'
    else:
        deadline, expiry_reason = client_session_deadline(session)
        if deadline and now >= deadline:
            reason = expiry_reason
    session.client_login_reason = reason
    if reason:
        if mutate:
            _revoke_session(session, reason)
        return False
    return True


@contextmanager
def _session_operation(mutate: bool) -> Iterator[None]:
    if mutate:
        with client_policy_lock(), transaction.atomic():
            yield
    else:
        # Generic API views use ATOMIC_REQUESTS. Holding a row lock there while
        # releasing the policy lock would invert lock order later in the view.
        yield


def validate_session(session_id: UUID | str, *, mutate: bool = False, allow_locked: bool = True) -> bool:
    with _session_operation(mutate):
        queryset = ClientLoginSession.objects.select_related('user')
        if mutate:
            queryset = queryset.select_for_update()
        session = queryset.filter(pk=session_id).first()
        return bool(session and (allow_locked or not session.is_locked) and _session_is_valid(
            session, client_login_policy(), timezone.now(), mutate=mutate,
        ))


def _validate_family(
        application: AbstractApplication, user_id: UUID | None, family: UUID | str | None, *, mutate: bool = False,
) -> tuple[ClientLoginSession | None, bool]:
    policy = client_login_policy()
    queryset = ClientLoginSession.objects.select_related('user')
    if mutate:
        queryset = queryset.select_for_update()
    session = queryset.filter(
        application=application, token_family=family,
    ).first() if family else None
    if session is None or session.user_id != user_id:
        # Every desktop authorization needs its own server-owned login record.
        return None, False
    valid = _session_is_valid(session, policy, timezone.now(), mutate=mutate)
    return session, valid


def validate_access_token(token: AbstractAccessToken, *, mutate: bool = False) -> ClientLoginSession | None:
    if not is_client_application(getattr(token, 'application', None)):
        return None
    with _session_operation(mutate):
        refresh = get_refresh_token_model().objects.filter(access_token_id=token.pk).first()
        session, valid = _validate_family(
            token.application, getattr(token, 'user_id'), refresh.token_family if refresh else None, mutate=mutate,
        )
        # A revoked family cannot become valid when all policies are disabled.
        valid = valid and get_access_token_model().objects.filter(pk=token.pk).exists()
    if not valid:
        raise ClientSessionExpired(session)
    return session


@contextmanager
def client_session_control(token: AbstractAccessToken) -> Iterator[ClientLoginSession | None]:
    """Keep validation and the complete state change under the same locks."""
    with client_policy_lock(), transaction.atomic():
        yield validate_access_token(token, mutate=True)


def client_lock_version(session: ClientLoginSession, *, create: bool = False, rotate: bool = False) -> str | None:
    """Caller holds client_session_control; cache loss must invalidate old unlocks."""
    # Read from the primary: a lagging Redis replica could accept an old version.
    client = get_redis_client()
    key = cache.make_key(f'client-session-lock:{session.pk}')
    version = None if rotate else client.get(key)
    if version is None and (create or rotate):
        version = uuid4().hex
        client.set(key, version, ex=CLIENT_LOCK_VERSION_TTL)
    return version.decode('ascii') if isinstance(version, bytes) else version


def clear_client_lock_version(session: ClientLoginSession) -> None:
    # Invalidate before the DB commit. A rollback can require a retry, never reuse
    # an old unlock. Redis failures must not allow the DB unlock to proceed.
    get_redis_client().delete(cache.make_key(f'client-session-lock:{session.pk}'))


def validate_refresh_token_session(refresh: AbstractRefreshToken) -> bool:
    if not is_client_application(refresh.application):
        return True
    with client_policy_lock(), transaction.atomic():
        session, valid = _validate_family(
            refresh.application, getattr(refresh, 'user_id'), refresh.token_family, mutate=True,
        )
        setattr(refresh, 'client_login_session', session)
        return valid


def update_client_session_lifetimes(policy: ClientLoginPolicy, *, user_id: UUID | str | None = None) -> None:
    """Recalculate live logins from their own login times; never revive expired ones."""
    from collections import defaultdict
    from django.db.models import Case, DateTimeField, F, Q, Value, When
    from users.models import Preference
    from authentication.services.idle_lock import effective_idle_lock_time

    now = timezone.now()
    sessions = ClientLoginSession.objects.filter(
        application__in=client_applications(), revoked_at__isnull=True,
    ).filter(
        Q(policy_expires_at__gt=now) |
        (Q(policy_expires_at__isnull=True) & (Q(expires_at__isnull=True) | Q(expires_at__gt=now)))
    )
    if user_id is not None:
        sessions = sessions.filter(user_id=user_id)
    preferences = dict(Preference.objects.filter(
        user_id__in=sessions.values('user_id'), category='security', name='client_max_session_time',
    ).values_list('user_id', 'value'))
    groups = defaultdict(list)
    maximum = policy['max_session_time']
    for account_id, personal in preferences.items():
        groups[effective_idle_lock_time(maximum, int(personal))].append(account_id)

    def apply(queryset: QuerySet[ClientLoginSession], minutes: int) -> None:
        if not minutes:
            queryset.update(expires_at=None, policy_expires_at=None)
            return
        lifetime = timedelta(minutes=minutes)
        grace_deadline = now + timedelta(minutes=10)
        queryset.update(
            expires_at=F('authenticated_at') + lifetime,
            policy_expires_at=Case(
                When(authenticated_at__lte=now - lifetime, then=Case(
                    # Further shortening must not keep extending an existing grace.
                    When(policy_expires_at__lt=grace_deadline, then=F('policy_expires_at')),
                    default=Value(grace_deadline), output_field=DateTimeField(),
                )),
                default=Value(None), output_field=DateTimeField(),
            ),
        )

    # Batch by effective duration; never query personal preferences on ordinary API calls.
    apply(sessions.exclude(user_id__in=preferences), maximum)
    for minutes, account_ids in groups.items():
        apply(sessions.filter(user_id__in=account_ids), minutes)


def revoke_client_authorizations(reason: str = 'policy_changed') -> None:
    """Terminate old and managed authorizations, including unused OAuth codes."""
    with client_policy_lock(), transaction.atomic():
        applications = client_applications()
        now = timezone.now()
        ClientLoginSession.objects.filter(application__in=applications, revoked_at__isnull=True).update(
            revoked_at=now, revoke_reason=reason,
        )
        RefreshToken = get_refresh_token_model()
        refresh_tokens = RefreshToken.objects.filter(application__in=applications, revoked__isnull=True)
        for family in refresh_tokens.exclude(token_family=None).values_list('token_family', flat=True).distinct():
            # DOT handles duplicate live checksums when assigning revoked times.
            RefreshToken.revoke_family(family)
        for refresh in refresh_tokens.filter(token_family=None):
            refresh.revoke()
        get_access_token_model().objects.filter(application__in=applications).delete()
        get_grant_model().objects.filter(application__in=applications).delete()


def clear_client_login_sessions(task_log: TaskLog | None = None) -> None:
    """Keep terminated rows for the login-log retention period and while credentials refer to them."""
    from django.db.models import Exists, OuterRef, Q

    with client_policy_lock(), transaction.atomic():
        # Authentication checks enforce these deadlines even if cleanup never runs.
        # Reclaim expired families here so page-only limits also release token rows.
        policy = client_login_policy()
        now = timezone.now()
        for session in ClientLoginSession.objects.select_related('user').filter(
            Q(policy_expires_at__lte=now) | Q(policy_expires_at__isnull=True, expires_at__lte=now),
            revoked_at__isnull=True,
        ):
            valid = _session_is_valid(session, policy, now, mutate=True)
            if task_log:
                task_log.checked += 1
                if valid:
                    task_log.skip(gettext('The client login session is still valid.'))
                else:
                    task_log.processed += 1
                    task_log.metric(gettext('Client sessions revoked'), 1)
        refresh_tokens = get_refresh_token_model().objects.filter(
            application_id=OuterRef('application_id'), token_family=OuterRef('token_family'),
        )
        sessions = ClientLoginSession.objects.annotate(
            has_refresh=Exists(refresh_tokens),
            has_live_refresh=Exists(refresh_tokens.filter(revoked__isnull=True, access_token__isnull=False)),
        )
        # Tokens may have been revoked by the existing OAuth admin or cleanup path.
        revoked = sessions.filter(revoked_at__isnull=True, has_live_refresh=False).update(
            revoked_at=timezone.now(), revoke_reason='security_revoke',
        )
        if task_log:
            task_log.checked += revoked
            task_log.processed += revoked
            task_log.metric(gettext('Client sessions revoked'), revoked)
        # Also reclaim legacy credentials without a login record and credentials
        # whose session was invalidated by a migration or policy change.
        live_sessions = ClientLoginSession.objects.filter(
            application_id=OuterRef('application_id'), token_family=OuterRef('token_family'),
            revoked_at__isnull=True,
        )
        obsolete = get_refresh_token_model().objects.filter(application__in=client_applications()).annotate(
            has_live_session=Exists(live_sessions),
        ).filter(has_live_session=False)
        access_tokens = get_access_token_model().objects.filter(pk__in=obsolete.values('access_token_id'))
        if task_log:
            task_log.delete(access_tokens, label=gettext('Access tokens deleted'))
            task_log.delete(obsolete, label=gettext('Refresh tokens deleted'))
        else:
            access_tokens.delete()
            obsolete.delete()
        days = get_log_keep_day('LOGIN_LOG_KEEP_DAYS')
        expired = sessions.filter(revoked_at__lt=timezone.now() - timedelta(days=days), has_refresh=False)
        if task_log:
            task_log.delete(expired, label=gettext('Client login sessions deleted'))
        else:
            expired.delete()
