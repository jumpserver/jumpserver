from datetime import datetime
from typing import Any

from django.db import transaction
from django.utils.crypto import constant_time_compare
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.authentication import get_authorization_header
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.backends.drf import OAuth2Authentication
from authentication.services.client_login_session import client_session_control, is_client_application
from authentication.services.private_access import (
    PrivateAccessConfig, PrivateAccessUnavailable, current_peers, issue_lease, release_lease, require_lease_access,
)
from common.permissions import IsValidUser


class LeaseAuthentication(OAuth2Authentication):
    # Renewals are automatic and must not keep an idle user session active.
    record_user_activity = False


@method_decorator(transaction.non_atomic_requests, name='dispatch')
@method_decorator(never_cache, name='dispatch')
class PrivateAccessLeaseView(APIView):
    config: PrivateAccessConfig
    authentication_classes = (LeaseAuthentication,)
    permission_classes = (IsValidUser,)
    renderer_classes = (JSONRenderer,)
    parser_classes = (JSONParser,)
    http_method_names = ('get', 'post', 'delete', 'options')

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if not is_client_application(getattr(request.auth, 'application', None)):
            raise PermissionDenied('Desktop client authorization required.')
        self.config = PrivateAccessConfig.load()

    def get(self, request: Request) -> Response:
        # The only fields that may cross the desktop enrollment boundary.
        config = self.config
        with client_session_control(request.auth) as session:
            require_lease_access(config, session)
        return Response({
            'version': 1,
            'vip': str(config.service_ip),
            'client_pool': str(config.client_network),
            'service_origin': config.service_url,
            'server_public_key': config.server_public_key,
            'endpoint': config.endpoint,
        })

    def post(self, request: Request) -> Response:
        if not isinstance(request.data, dict) or set(request.data) != {'public_key'}:
            raise ValidationError('Only a WireGuard public_key may be supplied.')
        with client_session_control(request.auth) as session:
            expires = getattr(request.auth, 'expires', None)
            if session is None or not isinstance(expires, datetime):
                raise PermissionDenied('Desktop client authorization required.')
            lease = issue_lease(self.config, session, expires, request.data['public_key'])
        return Response(lease)

    def delete(self, request: Request) -> Response:
        with client_session_control(request.auth) as session:
            if session is None:
                raise PermissionDenied('Desktop client authorization required.')
            release_lease(session, 'client_disconnect')
        return Response(status=204)


class GatewaySnapshotPermission(BasePermission):
    def has_permission(self, request: Request, view: APIView) -> bool:
        if not isinstance(view, PrivateAccessPeersView):
            return False
        header = get_authorization_header(request)
        if not 39 <= len(header) <= 263 or header[:7].lower() != b'bearer ':
            return False
        token = header[7:]
        if not token.isascii() or token.split() != [token]:
            return False
        try:
            config = PrivateAccessConfig.load()
        except (NotFound, PrivateAccessUnavailable):
            return False
        if not constant_time_compare(token, config.gateway_token.encode('ascii')):
            return False
        view.config = config
        return True


@method_decorator(never_cache, name='dispatch')
class PrivateAccessPeersView(APIView):
    config: PrivateAccessConfig
    authentication_classes = ()
    permission_classes = (GatewaySnapshotPermission,)
    renderer_classes = (JSONRenderer,)
    http_method_names = ('get',)

    def get(self, request: Request) -> Response:
        return Response({'peers': current_peers(self.config)})
