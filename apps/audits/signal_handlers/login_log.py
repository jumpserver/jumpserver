# -*- coding: utf-8 -*-
#

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY
from django.db import DatabaseError, transaction
from django.dispatch import receiver
from django.http import HttpRequest
from django.utils import timezone, translation
from rest_framework.request import Request

from acls.models import LoginACL
from acls.notifications import UserLoginReminderMsg
from audits.models import UserLoginLog
from authentication.errors import reason_incorrect_password, reason_invalid_login, reason_user_not_exist
from authentication.signals import post_auth_failed, post_auth_success
from authentication.utils import check_different_city_login_if_need
from common.utils import get_request_ip_or_data, get_logger
from audits.auth_backends import AUTH_BACKEND_LABEL_MAPPING
from users.models import User
from ..const import LoginTypeChoices
from ..models import UserSession
from ..utils import write_login_log

logger = get_logger(__name__)


def get_login_backend(request):
    backend = request.session.get('auth_backend', '') or \
              request.session.get(BACKEND_SESSION_KEY, '')

    backend_label = AUTH_BACKEND_LABEL_MAPPING.get(backend, None)
    if backend_label is None:
        backend_label = ''
    return backend_label


def generate_data(username, request, login_type=None):
    user_agent = request.META.get('HTTP_USER_AGENT', '')
    login_ip = get_request_ip_or_data(request) or '0.0.0.0'

    if login_type is None and isinstance(request, Request):
        login_type = request.META.get('HTTP_X_JMS_LOGIN_TYPE', 'U')
    if login_type is None:
        login_type = 'W'

    with translation.override('en'):
        backend = str(get_login_backend(request))

    data = {
        'username': username,
        'ip': login_ip,
        'type': login_type,
        'user_agent': user_agent[0:254],
        'datetime': timezone.now(),
        'backend': backend,
    }
    return data


def create_user_session(request, user_id, instance: UserLoginLog):
    # TODO 目前只记录 web 登录的 session
    if instance.type != LoginTypeChoices.web:
        return
    session_key = request.session.session_key
    if not session_key:
        return

    online_session_data = {
        'user_id': user_id,
        'ip': instance.ip,
        'key': session_key,
        'city': instance.city,
        'type': instance.type,
        'backend': instance.backend,
        'user_agent': instance.user_agent,
        'date_created': instance.datetime,
    }
    with transaction.atomic():
        # Concurrent CAS callbacks can all report success for the same session.
        # Lock an existing user row, including when no session row exists yet.
        User.objects.select_for_update().only('id').get(id=user_id)
        sessions = UserSession.objects.select_for_update().filter(
            user_id=user_id, key=session_key,
        )
        user_session = sessions.first()
        if user_session is None:
            user_session = UserSession.objects.create(**online_session_data)
        else:
            sessions.exclude(id=user_session.id).delete()
    request.session['user_session_id'] = str(user_session.id)


def send_login_info_to_reviewers(instance: UserLoginLog | str, auth_acl_id):
    if isinstance(instance, str):
        instance = UserLoginLog.objects.filter(id=instance).first()

    if not instance:
        return

    acl = LoginACL.objects.filter(id=auth_acl_id).first()
    if not acl or not acl.reviewers.exists():
        return

    reviewers = acl.reviewers.all()
    for reviewer in reviewers:
        UserLoginReminderMsg(reviewer, instance, acl).publish_async()


@receiver(post_auth_success)
def on_user_auth_success(sender, user, request, login_type=None, **kwargs):
    logger.debug('User login success: {}'.format(user.username))
    check_different_city_login_if_need(user, request)
    username = f"{user.name}({user.username})"
    data = generate_data(username, request, login_type=login_type)
    request.session['login_time'] = timezone.localtime(data['datetime']).strftime('%Y-%m-%d %H:%M:%S')
    data.update({'mfa': int(user.mfa_enabled), 'status': True})
    instance = write_login_log(**data)
    create_user_session(request, user.id, instance)
    request.session['user_log_id'] = str(instance.id)
    request.session['can_send_notifications'] = True
    auth_notice_required = request.session.get('auth_notice_required')
    if not auth_notice_required:
        return

    auth_acl_id = request.session.get('auth_acl_id')
    send_login_info_to_reviewers(instance, auth_acl_id)


def _password_audit_reason(request: HttpRequest | Request, username: str) -> str | None:
    match = request.resolver_match
    if not username or not match or match.view_name not in (
        'authentication:login', 'api-auth:user-auth', 'api-auth:auth-token',
    ):
        return None
    data = request.data if isinstance(request, Request) else request.POST
    if not data.get('password') or data.get('public_key'):
        return None
    # A failed login has no reliable backend identifier when several accept passwords.
    if settings.AUTH_BACKEND_MODEL not in settings.AUTHENTICATION_BACKENDS or any((
        settings.AUTH_LDAP, settings.AUTH_LDAP_HA, settings.AUTH_RADIUS,
        settings.AUTH_OPENID, settings.AUTH_CUSTOM, settings.AUTH_TEMP_TOKEN,
    )):
        return None
    try:
        user = User.objects.get_by_natural_key(username)
    except User.DoesNotExist:
        return reason_user_not_exist
    except DatabaseError:
        logger.exception('Could not determine the login audit reason')
        return None
    if user.is_local and user.password and user.has_usable_password():
        return reason_incorrect_password
    return None


@receiver(post_auth_failed)
def on_user_auth_failed(
    sender: object, username: str, request: HttpRequest | Request, reason: str = '', **kwargs: object,
) -> None:
    logger.debug('User login failed: {}'.format(username))
    data = generate_data(username, request)
    reason_params = kwargs.get('reason_params') or {}
    if not isinstance(reason_params, dict):
        reason_params = {}
    if kwargs.get('reason_code') == reason_invalid_login:
        audit_reason = _password_audit_reason(request, username)
        if audit_reason:
            reason_params = {**reason_params, 'audit_reason': audit_reason}
    data.update({
        'reason': reason[:128],
        'reason_code': kwargs.get('reason_code') or '',
        'reason_params': reason_params,
        'status': False,
    })
    write_login_log(**data)
