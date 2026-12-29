# ~*~ coding: utf-8 ~*~

from collections.abc import Callable
import json
import os
import re
import time
from urllib.parse import urlparse, quote

import pytz
from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed
from django.db.utils import OperationalError
from django.http import HttpRequest
from django.http.response import HttpResponseBase, HttpResponseForbidden, JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.shortcuts import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from rest_framework import status

from common.utils import get_logger
from .utils import set_current_request

logger = get_logger(__name__)

IGNORE_CSRF_CHECK = '*' in os.getenv("DOMAINS", "").split(',')


class TimezoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tzname = request.META.get('HTTP_X_TZ')
        if not tzname or tzname == 'undefined':
            return self.get_response(request)
        try:
            tz = pytz.timezone(tzname)
            timezone.activate(tz)
        except pytz.UnknownTimeZoneError:
            pass
        response = self.get_response(request)
        return response


class DemoMiddleware:
    DEMO_MODE_ENABLED = os.environ.get("DEMO_MODE", "") in ("1", "ok", "True")
    UUID_PATTERN = (
        r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
    )
    SAFE_METHOD = ("GET", "HEAD")
    SAFE_REQUEST_RULES: tuple[tuple[frozenset[str], re.Pattern[str]], ...] = (
        # Web login and MFA verification
        (
            frozenset({"POST"}),
            re.compile(
                r'^/core/auth/login'
                r'(?:/(?:mfa(?:/(?:radius-push|face/capture))?|wait-confirm))?/?$'
            ),
        ),
        # API token authentication, MFA verification, and passkey login
        (
            frozenset({"POST"}),
            re.compile(
                r'^/api/v1/authentication/'
                r'(?:auth|tokens|mfa/(?:verify|challenge|select|send-code)|passkeys/auth)/$'
            ),
        ),
        # User connection token creation and connect actions
        (
            frozenset({"POST"}),
            re.compile(
                rf'^/api/v1/(?:authentication|users)/connection-token/'
                rf'(?:(?:exchange|acl/batch|{UUID_PATTERN}/(?:rdp-file|client-url|svnc-file|acl))/)?$'
            ),
        ),
        # Component connection-token create, secret exchange, and connect helpers
        (
            frozenset({"POST"}),
            re.compile(
                r'^/api/v1/authentication/super-connection-token/'
                r'(?:(?:secret|applet-option|virtual-app-option|applet-account/release)/)?$'
            ),
        ),
        (
            frozenset({"POST"}),
            re.compile(
                rf'^/api/v1/authentication/super-connection-token/{UUID_PATTERN}/acl/$'
            ),
        ),
        (
            frozenset({"PATCH"}),
            re.compile(r'^/api/v1/authentication/super-connection-token/renewal/$'),
        ),
        # Face verification callbacks used while connecting
        (
            frozenset({"POST"}),
            re.compile(
                r'^/api/v1/authentication/'
                r'(?:face/(?:callback|context)|face-monitor/(?:callback|context))/$'
            ),
        ),
        # Terminal component session creation, replay/lifecycle upload, and join validation
        (
            frozenset({"POST"}),
            re.compile(
                rf'^/api/v1/terminal/sessions/'
                rf'(?:(?:join/validate|{UUID_PATTERN}/(?:replay|lifecycle_log))/)?$'
            ),
        ),
        # Terminal component session updates (e.g. marking a session finished)
        (
            frozenset({"PATCH"}),
            re.compile(rf'^/api/v1/terminal/sessions/{UUID_PATTERN}/$'),
        ),
        # Terminal component command logging and alert reporting
        (
            frozenset({"POST"}),
            re.compile(r'^/api/v1/terminal/commands/(?:insecure-command/)?$'),
        ),
        # Terminal component heartbeat reporting
        (
            frozenset({"POST"}),
            re.compile(rf'^/api/v1/terminal/(?:terminals/{UUID_PATTERN}/)?status/$'),
        ),
        # Session sharing used by terminal components
        (
            frozenset({"POST"}),
            re.compile(r'^/api/v1/terminal/session-(?:sharings|join-records)/$'),
        ),
        (
            frozenset({"PATCH"}),
            re.compile(
                rf'^/api/v1/terminal/session-join-records/{UUID_PATTERN}/finished/$'
            ),
        ),
        # Component task completion after connect-side session control
        (
            frozenset({"PATCH"}),
            re.compile(rf'^/api/v1/terminal/tasks/{UUID_PATTERN}/$'),
        ),
        # File-transfer audit records created during SFTP connections
        (
            frozenset({"POST"}),
            re.compile(
                rf'^/api/v1/audits/ftp-logs/(?:{UUID_PATTERN}/upload/)?$'
            ),
        ),
        (
            frozenset({"PATCH"}),
            re.compile(rf'^/api/v1/audits/ftp-logs/{UUID_PATTERN}/$'),
        ),
        # Connect-time ACL checks and ticket-session binding
        (
            frozenset({"POST"}),
            re.compile(
                r'^/api/v1/(?:'
                r'acls/(?:login-asset/check|command-filter-acls/command-review)|'
                r'tickets/ticket-session-relation'
                r')/$'
            ),
        ),
    )

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response

        if not self.DEMO_MODE_ENABLED:
            raise MiddlewareNotUsed
        print("Demo mode enabled, reject unsafe method and url")

    def is_safe_request(self, request: HttpRequest) -> bool:
        if request.method in self.SAFE_METHOD:
            return True
        return any(
            request.method in methods and pattern.fullmatch(request.path) is not None
            for methods, pattern in self.SAFE_REQUEST_RULES
        )

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        if self.DEMO_MODE_ENABLED and not self.is_safe_request(request):
            return HttpResponse("Demo mode, only safe request accepted", status=403)
        return self.get_response(request)


class RequestMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        set_current_request(request)
        response = self.get_response(request)
        return response


class RefererCheckMiddleware:
    def __init__(self, get_response):
        if not settings.REFERER_CHECK_ENABLED:
            raise MiddlewareNotUsed
        self.get_response = get_response
        self.http_pattern = re.compile('https?://')

    def check_referer(self, request):
        referer = request.META.get('HTTP_REFERER', '')
        referer = self.http_pattern.sub('', referer)
        if not referer:
            return True
        remote_host = request.get_host()
        return referer.startswith(remote_host)

    def __call__(self, request):
        match = self.check_referer(request)
        if not match:
            return HttpResponseForbidden('CSRF CHECK ERROR')
        response = self.get_response(request)
        return response


class SQLCountMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        if not settings.DEBUG_DEV:
            raise MiddlewareNotUsed

    def __call__(self, request):
        from django.db import connection
        response = self.get_response(request)
        response['X-JMS-SQL-COUNT'] = len(connection.queries) - 2
        return response


class StartMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        if not settings.DEBUG_DEV:
            raise MiddlewareNotUsed

    def __call__(self, request):
        request._s_time_start = time.time()
        response = self.get_response(request)
        request._s_time_end = time.time()
        if request.path == '/api/health/':
            data = response.data
            data['pre_middleware_time'] = request._e_time_start - request._s_time_start
            data['api_time'] = request._e_time_end - request._e_time_start
            data['post_middleware_time'] = request._s_time_end - request._e_time_end
            response.content = json.dumps(data)
            response.headers['Content-Length'] = str(len(response.content))
            return response
        return response


class EndMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        if not settings.DEBUG_DEV:
            raise MiddlewareNotUsed

    def __call__(self, request):
        request._e_time_start = time.time()
        response = self.get_response(request)
        request._e_time_end = time.time()
        return response

    def process_exception(self, request, exception):
        if isinstance(exception, OperationalError):
            logger.debug("Database operational error: %s", exception)
            return JsonResponse({
                'error': gettext('Service temporarily unavailable'),
                'message': gettext('Database operation failed, please try again later.'),
                'code': 'DB_ERROR'
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return None


class SafeRedirectMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        if not (300 <= response.status_code < 400):
            return response
        if (
                request.resolver_match and
                request.resolver_match.namespace.startswith('authentication') and
                not request.resolver_match.namespace.startswith('authentication:oauth2-provider')
        ):
            # 认证相关的路由跳过验证 /core/auth/..., 
            # 但 oauth2-provider 除外, 因为它会重定向到第三方客户端, 希望给出更友好的提示
            return response
        location = response.get('Location')
        if not location:
            return response
        parsed = urlparse(location)
        if parsed.scheme and parsed.netloc:
            target_host = parsed.netloc
            if target_host in [*settings.ALLOWED_HOSTS]:
                return response
            target_host, target_port = self._split_host_port(parsed.netloc)
            origin_host, origin_port = self._split_host_port(request.get_host())
            if self.check_proxy_origin_verified(request, origin_host):
                return response
            if target_host != origin_host:
                safe_redirect_url = '%s?%s' % (reverse('redirect-confirm'), f'next={quote(location)}')
                return redirect(safe_redirect_url)
        return response

    @staticmethod
    def _split_host_port(netloc):
        if ':' in netloc:
            host, port = netloc.split(':', 1)
            return host, port
        return netloc, '80'

    def check_proxy_origin_verified(self, request, origin_host):
        if settings.USE_X_FORWARDED_HOST and ("HTTP_X_FORWARDED_HOST" in request.META):
            proxy_host, proxy_port = self._split_host_port(request.META["HTTP_X_FORWARDED_HOST"])
            return proxy_host == origin_host
        return False


class CsrfCheckMiddleware(CsrfViewMiddleware):
    def _origin_verified(self, request):
        if IGNORE_CSRF_CHECK:
            request._dont_enforce_csrf_checks = True
            return True
        return super()._origin_verified(request)
