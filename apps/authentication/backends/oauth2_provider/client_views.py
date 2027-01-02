import json
import re
from typing import Any
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth import logout
from django.contrib.auth.views import redirect_to_login
from django.contrib.sessions.backends.base import UpdateError
from django.core import signing
from django.db import transaction
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.http.response import HttpResponseBase
from django.shortcuts import render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import get_application_model
from oauth2_provider.views import AuthorizationView, RevokeTokenView, TokenView

from authentication.services.client_login_session import (
    client_applications, client_login_session_data, client_policy_enabled, client_policy_lock,
    expired_session_from_receipt, is_client_application,
)
from authentication.services.web_session_lock import session_scope
from common.sessions import LOGIN_POLICY_KEY, SessionSaveMixin, normalize_security_state, policy_locked


def _restart_signer(request: HttpRequest) -> signing.TimestampSigner:
    policy = normalize_security_state(request.session[LOGIN_POLICY_KEY])
    scope = session_scope(request.session.session_key)
    return signing.TimestampSigner(salt=f'desktop-reauth:{scope}:{policy["state_version"]}')


def _restart_login(request: HttpRequest) -> HttpResponse:
    # A stale prompt must never log out a newer session or become an OAuth
    # consent POST. The old login stays locked until an explicit, CSRF-checked
    # restart. The ordinary login guard then applies MFA, ACLs and review.
    expired = HttpResponse(
        _('This request has expired. Start sign-in again from the JumpServer client.'),
        status=409, content_type='text/plain; charset=utf-8',
    )
    session = request.session
    if (not request.user.is_authenticated or not isinstance(session, SessionSaveMixin) or request.GET
            or request.POST.keys() - {'csrfmiddlewaretoken', 'client_reauth'}
            or len(request.POST.getlist('client_reauth')) != 1):
        return expired
    try:
        with session.control():
            if not policy_locked(session.login_policy):
                return expired
            query = _restart_signer(request).unsign(request.POST['client_reauth'], max_age=300)
            # The login guard unquotes next once before validating the target.
            target = reverse('authentication:oauth2-provider:authorize') + '?' + quote(query, safe='=&+')
            logout(request)
    except (signing.BadSignature, UpdateError):
        return expired
    return redirect_to_login(target)


@method_decorator(never_cache, name='dispatch')
@method_decorator(csrf_protect, name='dispatch')
@method_decorator(transaction.non_atomic_requests, name='dispatch')
class ClientAuthorizationView(AuthorizationView):
    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method == 'POST' and 'client_reauth' in request.POST:
            return _restart_login(request)
        if request.user.is_authenticated and policy_locked(request.session.get(LOGIN_POLICY_KEY)):
            if request.method == 'GET' and self._can_restart_login(request):
                return render(request, 'authentication/client_reauth.html', {
                    'client_reauth': _restart_signer(request).sign(request.GET.urlencode()),
                })
            return HttpResponse(
                _('The web session is locked. Unlock it before authorizing a client.'),
                status=423, content_type='text/plain; charset=utf-8',
            )
        return super().dispatch(request, *args, **kwargs)

    def _can_restart_login(self, request: HttpRequest) -> bool:
        # Only the native client's interactive authorization-code flow can
        # initiate a new login. Never send a locked identity to an OAuth client.
        params = request.GET
        if ('text/html' not in request.headers.get('Accept', '').lower() or not request.accepts('text/html')
                or not request.session.session_key
                or len(params.urlencode()) > 4096 or any(len(v) != 1 for _, v in params.lists())
                or params.keys() - {'client_id', 'response_type', 'redirect_uri', 'scope', 'state',
                                    'code_challenge', 'code_challenge_method', 'client_login_policy_version'}
                or params.get('response_type') != 'code' or not params.get('state')
                or params.get('redirect_uri') not in settings.OAUTH2_PROVIDER_CLIENT_REDIRECT_URI.split()
                or params.get('code_challenge_method') != 'S256'
                or not re.fullmatch(r'[A-Za-z0-9_-]{43}', params.get('code_challenge', ''))):
            return False
        if not client_applications().filter(client_id=params.get('client_id')).exists():
            return False
        if params.get('client_login_policy_version') != '1' and client_policy_enabled():
            return False
        try:
            self.validate_authorization_request(request)
        except OAuthToolkitError:
            return False
        return True

    def _unsupported_client_response(self, request):
        if not client_policy_enabled():
            return None
        # DOT reads the authorization form's client_id on POST, which need not
        # match the query string. Apply the capability check to that same client.
        data = request.POST if request.method == 'POST' else request.GET
        client_id = data.get('client_id', '')
        if request.method == 'POST':
            client_id = client_id.strip()  # Match DOT AllowForm's CharField normalization.
        application = get_application_model().objects.filter(client_id=client_id).first()
        version = data.get('client_login_policy_version', request.GET.get('client_login_policy_version'))
        if is_client_application(application) and version != '1':
            return HttpResponseBadRequest(_('Please upgrade the JumpServer client to use the configured login policy.'))
        return None

    def get(self, request, *args, **kwargs):
        with client_policy_lock(), transaction.atomic():
            response = self._unsupported_client_response(request)
            if response is not None:
                return response
            return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        with client_policy_lock(), transaction.atomic():
            response = self._unsupported_client_response(request)
            if response is not None:
                return response
            return super().post(request, *args, **kwargs)


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class ClientTokenView(TokenView):
    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if request.POST.get('grant_type') == 'password':
            return JsonResponse(
                {'error': 'unsupported_grant_type'}, status=400,
                headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache'},
            )

        with client_policy_lock(), transaction.atomic():
            response = super().post(request, *args, **kwargs)
            if response.status_code == 400 and request.POST.get('grant_type') == 'refresh_token':
                data = json.loads(response.content)
                if data.get('error') == 'invalid_grant' and not data.get('client_login_reason'):
                    session = expired_session_from_receipt(
                        request.POST.get('client_login_session_receipt'), request.POST.get('refresh_token'),
                        'refresh_token', client_id=request.POST.get('client_id', ''),
                    )
                    if session and session.client_login_reason:
                        data['client_login_reason'] = session.client_login_reason
                        data['client_login_session'] = client_login_session_data(session)
                        response.content = json.dumps(data)
            return response


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class ClientRevokeTokenView(RevokeTokenView):
    def post(self, request, *args, **kwargs):
        with client_policy_lock(), transaction.atomic():
            return super().post(request, *args, **kwargs)
