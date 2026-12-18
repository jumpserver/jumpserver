# -*- coding: utf-8 -*-
#
import os
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import HttpRequest
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework import authentication, exceptions
from rest_framework.request import Request
from oauth2_provider.contrib.rest_framework import OAuth2Authentication as BaseOAuth2Authentication
from oauth2_provider.models import get_access_token_model

from accounts.models import CredentialClientInstance, IntegrationApplication
from common.auth import signature
from common.auth.cache import BEARER_TOKEN_KEY, valid_token_format, valid_uuid
from common.decorators import merge_delay_run
from common.utils import get_object_or_none, get_request_ip_or_data, contains_ip, get_request_ip
from users.models import User
from ..models import AccessKey, PrivateToken

OAuthAccessToken = get_access_token_model()


def date_more_than(d, seconds):
    return d is None or (timezone.now() - d).seconds > seconds


@merge_delay_run(ttl=60)
def update_token_last_used(tokens=()):
    access_keys_ids = [token.id for token in tokens if isinstance(token, AccessKey)]
    private_token_keys = [token.key for token in tokens if isinstance(token, PrivateToken)]
    oauth_token_ids = [token.id for token in tokens if isinstance(token, OAuthAccessToken)]
    if len(access_keys_ids) > 0:
        AccessKey.objects.filter(id__in=access_keys_ids).update(date_last_used=timezone.now())
    if len(private_token_keys) > 0:
        PrivateToken.objects.filter(key__in=private_token_keys).update(date_last_used=timezone.now())
    if len(oauth_token_ids) > 0:
        OAuthAccessToken.objects.filter(id__in=oauth_token_ids).update(updated=timezone.now())


@merge_delay_run(ttl=60)
def update_user_last_used(users=()):
    User.objects.filter(id__in=users).update(date_api_key_last_used=timezone.now())


@merge_delay_run(ttl=60)
def update_service_integration_last_used(service_integrations=()):
    IntegrationApplication.objects.filter(
        id__in=service_integrations
    ).update(date_last_used=timezone.now())


def after_authenticate_update_date(user, token=None):
    update_user_last_used.delay(users=(user.id,))
    if token:
        update_token_last_used.delay(tokens=(token,))


class AccessTokenAuthentication(authentication.BaseAuthentication):
    keyword = 'Bearer'
    model = get_user_model()

    def authenticate(self, request):
        auth = authentication.get_authorization_header(request).split()
        if not auth or auth[0].lower() != self.keyword.lower().encode():
            return None

        if len(auth) == 1:
            msg = _('Invalid token header. No credentials provided.')
            raise exceptions.AuthenticationFailed(msg)
        elif len(auth) > 2:
            msg = _('Invalid token header. Sign string should not contain spaces.')
            raise exceptions.AuthenticationFailed(msg)

        try:
            token = auth[1].decode()
        except UnicodeError:
            msg = _('Invalid token header. Sign string should not contain invalid characters.')
            raise exceptions.AuthenticationFailed(msg)
        user, header = self.authenticate_credentials(token)
        if not user:
            return None
        after_authenticate_update_date(user)
        return user, header

    @staticmethod
    def authenticate_credentials(token):
        # Other Bearer backends (including OAuth2) must still get a chance.
        if not valid_token_format(token, 36):
            return None, None
        cache_key = BEARER_TOKEN_KEY.format(token=token)
        missing = object()
        user_id = cache.get(cache_key, missing)
        if user_id is missing:
            return None, None
        if not valid_uuid(user_id):
            cache.delete(cache_key)
            raise exceptions.AuthenticationFailed(_('Invalid token.'))
        model = get_user_model()
        user = get_object_or_none(model, id=user_id)
        if user is None or not user.is_valid:
            cache.delete(cache_key)
            raise exceptions.AuthenticationFailed(_('User is inactive or expired.'))
        return user, None

    def authenticate_header(self, request):
        return self.keyword


class PrivateTokenAuthentication(authentication.TokenAuthentication):
    model = PrivateToken

    def authenticate(self, request):
        user_token = super().authenticate(request)
        if not user_token:
            return
        user, token = user_token
        after_authenticate_update_date(user, token)
        return user, token


class OAuth2Authentication(BaseOAuth2Authentication):
    allow_locked_client_session = False
    record_user_activity = True

    def authenticate(self, request):
        from authentication.services.client_login_session import (
            ClientSessionExpired, ClientSessionLocked, expired_session_from_receipt, validate_access_token,
        )

        user_token = super().authenticate(request)
        if not user_token:
            auth = authentication.get_authorization_header(request).split()
            if len(auth) == 2 and auth[0].lower() == b'bearer':
                session = expired_session_from_receipt(
                    request.headers.get('X-JMS-Client-Login-Session'), auth[1].decode('utf-8', errors='replace'),
                    'access_token',
                )
                if session:
                    request._request.expired_client_login_session_id = session.pk
                    raise ClientSessionExpired(session)
        if user_token:
            user, token = user_token
            try:
                request.client_login_session = validate_access_token(token)
            except ClientSessionExpired as error:
                request._request.expired_client_login_session_id = error.session_id
                raise
            session = request.client_login_session
            # Identity-only bootstrap is needed to restore a locked account; asset/business APIs remain blocked.
            bootstrap = (
                request.headers.get('X-JMS-Check-Session-Lock') != '1' and request.method == 'GET'
                and request.path_info in (
                    '/api/v1/users/profile/', '/api/v1/users/profile/permissions/',
                    '/api/v1/orgs/orgs/current/', '/api/v1/settings/public/',
                )
            )
            if session and session.is_locked and not (self.allow_locked_client_session or bootstrap):
                raise ClientSessionLocked(session)
            should_record_user_activity = (
                self.record_user_activity
                and user is not None
                and user.is_valid
                and not (session and session.is_locked)
            )
            if should_record_user_activity:
                after_authenticate_update_date(user, token)
            else:
                update_token_last_used.delay(tokens=(token,))
        return user_token


class SessionAuthentication(authentication.SessionAuthentication):
    allow_locked_web_session = False
    def authenticate(self, request):
        """
        Returns a `User` if the request session currently has a logged in user.
        Otherwise, returns `None`.
        """

        # Get the session-based user from the underlying HttpRequest object
        user = getattr(request._request, 'user', None)

        # Unauthenticated, CSRF validation not required
        if not user or not user.is_active or not user.is_valid:
            return None

        ignore_csrf_check = os.environ.get("DOMAINS", "") == "*"
        if not ignore_csrf_check:
            try:
                self.enforce_csrf(request)
            except exceptions.AuthenticationFailed:
                return None

        # Components use strict profile checks; only UI identity bootstrap may bypass the lock.
        bootstrap = (
            request.headers.get('X-JMS-Check-Session-Lock') != '1' and request.method == 'GET'
            and request.path_info in (
                '/api/v1/users/profile/', '/api/v1/users/profile/permissions/',
                '/api/v1/orgs/orgs/current/', '/api/v1/settings/public/',
            )
        )
        if not self.allow_locked_web_session and not bootstrap:
            from authentication.services.web_session_lock import WebSessionLocked
            from common.sessions import policy_locked

            if policy_locked(request.session.login_policy):
                raise WebSessionLocked()
        return user, None


class SignatureAuthentication(signature.SignatureAuthentication):
    # The HTTP header used to pass the consumer key ID.

    # A method to fetch (User instance, user_secret_string) from the
    # consumer key ID, or None in case it is not found. Algorithm
    # will be what the client has sent, in the case that both RSA
    # and HMAC are supported at your site (and also for expansion).
    model = get_user_model()
    access_key = None

    def fetch_user_data(
        self, key_id: str | UUID, algorithm: str | None = "hmac-sha256",
    ) -> tuple[User, str] | tuple[None, None]:
        try:
            key = AccessKey.objects.select_related('user').get(id=key_id)
            if not key.is_valid:
                return None, None
            user, secret = key.user, str(key.secret)
            self.access_key = key
            return user, secret
        except (AccessKey.DoesNotExist, exceptions.ValidationError):
            return None, None

    def after_authenticate_update_date(self, user):
        # Key lookup precedes IP/signature checks; only this success hook records usage.
        after_authenticate_update_date(user, self.access_key)

    def is_ip_allow(self, key_id: str | UUID, request: Request | HttpRequest) -> bool:
        try:
            # Read the current IP policy separately without loading the secret again.
            ip_group = AccessKey.objects.values_list('ip_group', flat=True).get(id=key_id)
            ip = get_request_ip_or_data(request)
            if not contains_ip(ip, ip_group):
                return False
            return True
        except (AccessKey.DoesNotExist, exceptions.ValidationError):
            return False


class ServiceAuthentication(signature.SignatureAuthentication):
    __instance = None
    source = 'jms-pam'

    def get_object(self, key_id):
        if not self.__instance:
            self.__instance = IntegrationApplication.objects.filter(
                id=key_id, is_active=True,
            ).first()
        return self.__instance

    def fetch_user_data(self, key_id, algorithm=None):
        obj = self.get_object(key_id)
        if not obj:
            return None, None
        return obj, obj.secret

    @staticmethod
    def get_ip_group(obj):
        return obj.ip_group

    def is_ip_allow(self, key_id, request):
        obj = self.get_object(key_id)
        if not obj:
            return False
        return contains_ip(get_request_ip(request), self.get_ip_group(obj))

    def after_authenticate_update_date(self, user):
        update_service_integration_last_used.delay((user.id,))


class CredentialAgentAuthentication(ServiceAuthentication):
    source = 'jms-pam-agent'

    def get_object(self, key_id):
        return CredentialClientInstance.objects.filter(
            id=key_id, type=CredentialClientInstance.Type.agent,
            is_active=True, application__is_active=True,
        ).select_related('application').first()

    @staticmethod
    def get_ip_group(obj):
        return obj.application.ip_group

    def after_authenticate_update_date(self, user):
        update_service_integration_last_used.delay((user.application_id,))
