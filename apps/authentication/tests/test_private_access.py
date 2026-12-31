import base64
import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from django.db import transaction
from django.http import HttpRequest
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone
from oauth2_provider.models import (
    AbstractAccessToken, get_access_token_model, get_application_model, get_refresh_token_model,
)
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.test import APIRequestFactory

from authentication.api.client_login_session import ClientSessionLockView
from authentication.api.private_access import PrivateAccessLeaseView, PrivateAccessPeersView
from authentication.models import ClientLoginSession, PrivateAccessLease
from authentication.services.client_login_session import revoke_session
from authentication.services.private_access import GatewayPeer, PrivateAccessUnavailable
from orgs.models import Organization
from users.models import User, UserGroup


def dispatch(view: type[APIView], request: HttpRequest) -> Response:
    # DRF rolls back failed requests when ATOMIC_REQUESTS is enabled. Give each
    # request its own transaction boundary inside Django TestCase.
    with transaction.atomic():
        return view.as_view()(request)


def key() -> str:
    return base64.b64encode(os.urandom(32)).decode('ascii')


class PrivateAccessTests(TestCase):
    lease_path = '/api/v1/authentication/private-access/lease/'
    peers_path = '/api/v1/authentication/private-access/peers/'

    def setUp(self) -> None:
        self.factory = APIRequestFactory()
        Application = get_application_model()
        self.app = Application.objects.create(
            name='JumpServer Client', client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE, redirect_uris='jms2://auth/callback',
        )
        self.group = UserGroup.objects.create(name='Private access test', org_id=Organization.default().id)
        self.user, self.session, self.token = self.new_login()
        self.secret = uuid4().hex
        self.device = key()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_path = path = Path(tmp.name) / 'config.json'
        path.write_text(json.dumps(dict(
            endpoint='192.0.2.15:443', server_public_key=key(), service_ip='10.203.77.1',
            client_network='10.203.77.0/29', service_url='https://10.203.77.1', group_id=str(self.group.pk),
            lease_seconds=90, gateway_token=self.secret,
        )))
        env = patch.dict(os.environ, JMS_PRIVATE_ACCESS_CONFIG=str(path), JMS_PRIVATE_ACCESS_GATEWAY='192.0.2.7')
        env.start()
        self.addCleanup(env.stop)

    def test_disabled_access_preserves_discovery_and_smart_endpoints(self) -> None:
        from authentication.backends.oauth2_provider.views import OAuthAuthorizationServerView
        from terminal.models import Endpoint

        view = OAuthAuthorizationServerView()
        request = self.factory.get('/', HTTP_HOST='10.203.77.1')
        endpoint = Endpoint(host='external.example.org', ssh_port=10022)
        for env in ({'JMS_PRIVATE_ACCESS_CONFIG': ''}, {'JMS_PRIVATE_ACCESS_MODE': 'off'}):
            with patch.dict(os.environ, env), self.settings(ALLOWED_HOSTS=['10.203.77.1', 'testserver']):
                metadata = view.get_metadata(request)
                self.assertNotIn('private_access_required', metadata)
                self.assertNotIn('private_access_version', metadata)
                self.assertIs(Endpoint.handle_endpoint_host(endpoint, request), endpoint)
                self.assertEqual(self.lease().status_code, 404)
        for mode in ('pilot', 'private', ' PILOT ', 'Private'):
            with patch.dict(os.environ, JMS_PRIVATE_ACCESS_MODE=mode):
                metadata = view.get_metadata(self.factory.get('/'))
                self.assertEqual(metadata['private_access_version'], 1)
                self.assertIs(metadata['private_access_required'], mode.strip().lower() == 'private')
        with patch.dict(os.environ, JMS_PRIVATE_ACCESS_MODE='off '):
            self.assertNotIn('private_access_required', view.get_metadata(request))
        with patch.dict(os.environ, JMS_PRIVATE_ACCESS_MODE='pilto'):
            self.assertEqual(view.get(request).status_code, 503)
            self.assertEqual(self.lease().status_code, 503)

    def test_peer_denial_is_uniform_before_and_after_configuration(self) -> None:
        def status(header: str) -> int:
            req = self.factory.get(self.peers_path, HTTP_AUTHORIZATION=header)
            return dispatch(PrivateAccessPeersView, req).status_code

        with patch('authentication.api.private_access.PrivateAccessConfig.load') as load:
            for value in ('', 'Basic ' + self.secret, 'Bearer short', 'Bearer ' + self.secret + ' extra'):
                self.assertEqual(status(value), 403)
            load.assert_not_called()
        for config in ('', str(self.config_path), str(self.config_path) + '.missing'):
            with patch.dict(os.environ, JMS_PRIVATE_ACCESS_CONFIG=config):
                self.assertEqual(status('Bearer ' + uuid4().hex), 403)

    def test_service_account_conversion_removes_live_peer_and_denies_renewal(self) -> None:
        self.assertEqual(self.lease().status_code, 200)
        self.assertEqual(len(self.snapshot()), 1)
        User.objects.filter(pk=self.user.pk).update(is_service_account=True)
        self.assertEqual(self.snapshot(), [])
        request = self.factory.get(self.lease_path, HTTP_AUTHORIZATION=f'Bearer {self.token.token}')
        self.assertIn(dispatch(PrivateAccessLeaseView, request).status_code, (401, 403))
        self.assertIn(self.lease().status_code, (401, 403))

    def test_private_endpoint_uses_only_local_gateway_ports(self) -> None:
        from terminal.models import Endpoint
        other = Endpoint(host='external.example.org', ssh_port=10022, rdp_port=13389)
        self.assertEqual(self.lease().status_code, 200)
        for host in ('10.203.77.1', '10.203.77.1:443'):
            with self.settings(ALLOWED_HOSTS=['*']):
                req = self.factory.get('/', HTTP_HOST=host, HTTP_X_FORWARDED_HOST=host,
                                       HTTP_X_FORWARDED_PROTO='https', HTTP_X_FORWARDED_FOR='10.203.77.2',
                                       REMOTE_ADDR='192.0.2.7')
                target = Endpoint.handle_endpoint_host(other, req)
                self.assertEqual(target.host, '10.203.77.1')
                self.assertEqual((target.https_port, target.http_port, target.ssh_port, target.rdp_port,
                                  target.web_proxy_port, target.magnus_port, target.vnc_port),
                                 (443, 0, 2222, 3389, 5001, 5525, 15900))
        self.assertIs(Endpoint.handle_endpoint_host(other, self.factory.get('/')), other)
        self.assertEqual(other.host, 'external.example.org')
        self.assertEqual(other.ssh_port, 10022)

    def test_private_endpoint_requires_trusted_ingress_and_live_lease(self) -> None:
        from terminal.models import Endpoint
        vip = '10.203.77.1'
        headers: dict[str, Any] = dict(
            HTTP_HOST=vip, HTTP_X_FORWARDED_HOST=vip, HTTP_X_FORWARDED_PROTO='https',
            HTTP_X_FORWARDED_FOR='10.203.77.2', REMOTE_ADDR='192.0.2.7',
        )
        with self.settings(ALLOWED_HOSTS=['*']), patch.dict(os.environ, JMS_PRIVATE_ACCESS_VIP=vip):
            with self.assertRaises(PermissionDenied):
                Endpoint.handle_endpoint_host(Endpoint(), self.factory.get('/', **headers))
            self.assertEqual(self.lease().status_code, 200)
            for change in ({'REMOTE_ADDR': '192.0.2.8'}, {'HTTP_X_FORWARDED_PROTO': 'http'},
                           {'HTTP_HOST': 'public.example.org'}, {'HTTP_X_FORWARDED_HOST': 'public.example.org'},
                           {'HTTP_X_FORWARDED_FOR': '10.203.77.2, 10.203.77.3'},
                           {'HTTP_X_FORWARDED_FOR': '10.203.77.3'}, {'HTTP_X_FORWARDED_FOR': '192.0.2.10'}):
                with self.subTest(change=change), self.assertRaises(PermissionDenied):
                    Endpoint.handle_endpoint_host(Endpoint(), self.factory.get('/', **{**headers, **change}))
            with patch('socket.getaddrinfo', side_effect=OSError), self.assertRaises(PermissionDenied):
                Endpoint.handle_endpoint_host(Endpoint(), self.factory.get('/', **headers))
            self.config_path.write_text('{')
            with self.assertRaises(PrivateAccessUnavailable) as caught:
                Endpoint.handle_endpoint_host(Endpoint(), self.factory.get('/', **headers))
            self.assertEqual(caught.exception.status_code, 503)
            with patch('authentication.services.private_access.PrivateAccessConfig.load') as load:
                for host in ('public.example.org', '10.10.1.3', '203.0.113.3'):
                    req = self.factory.get('/', HTTP_HOST=host)
                    self.assertEqual(Endpoint.handle_endpoint_host(Endpoint(host=''), req).host, host)
                load.assert_not_called()

    def test_legacy_overlay_preserves_other_hosts_with_broken_configuration(self) -> None:
        from terminal.models import Endpoint
        self.config_path.write_text('[' * 5000)
        with self.settings(ALLOWED_HOSTS=['*']):
            for host in ('10.9.8.7', 'public.example.org'):
                req = self.factory.get('/', HTTP_HOST=host)
                other = Endpoint(host='custom.example.org', rdp_port=13389)
                self.assertIs(Endpoint.handle_endpoint_host(other, req), other)
                self.assertEqual(other.rdp_port, 13389)

    def new_login(self, granted: bool = True) -> tuple[User, ClientLoginSession, AbstractAccessToken]:
        user = User.objects.create(username='pa-' + uuid4().hex)
        if granted:
            User.groups.through.objects.create(user=user, usergroup=self.group)
        access = get_access_token_model().objects.create(
            application=self.app, user=user, token=uuid4().hex, scope='read write',
            expires=timezone.now() + timedelta(hours=1),
        )
        family = uuid4()
        get_refresh_token_model().objects.create(application=self.app, user=user, access_token=access,
                                                token_family=family, token=uuid4().hex)
        session = ClientLoginSession.objects.create(user=user, application=self.app, token_family=family,
                                                   authenticated_at=timezone.now())
        return user, session, access

    def lease(
        self, token: AbstractAccessToken | None = None, data: dict[str, object] | None = None,
    ) -> Response:
        token = token or self.token
        request = self.factory.post(self.lease_path, data if data is not None else {'public_key': self.device},
                                    format='json', HTTP_AUTHORIZATION=f'Bearer {(token or self.token).token}')
        return dispatch(PrivateAccessLeaseView, request)

    def snapshot(self) -> list[GatewayPeer]:
        return dispatch(
            PrivateAccessPeersView,
            self.factory.get(self.peers_path, HTTP_AUTHORIZATION=f'Bearer {self.secret}')
        ).data['peers']

    def test_routes_authorization_and_scope(self) -> None:
        self.assertIs(resolve(self.lease_path).func.view_class, PrivateAccessLeaseView)
        self.assertIs(resolve(self.peers_path).func.view_class, PrivateAccessPeersView)
        self.assertIn(dispatch(PrivateAccessLeaseView, self.factory.post(self.lease_path)).status_code, (401, 403))
        request = self.factory.get(self.peers_path, HTTP_AUTHORIZATION=f'Bearer {self.token.token}')
        self.assertEqual(dispatch(PrivateAccessPeersView, request).status_code, 403)
        _, _, denied = self.new_login(granted=False)
        self.assertEqual(self.lease(denied).status_code, 403)
        self.assertEqual(self.lease(data={'public_key': 'bad'}).status_code, 400)
        self.assertEqual(self.lease(data={'public_key': self.device, 'allowed_ips': ['10.0.0.0/8']}).status_code, 400)
        with patch.dict(os.environ, JMS_PRIVATE_ACCESS_CONFIG=''):
            self.assertEqual(self.lease().status_code, 404)
        self.assertEqual(self.snapshot(), [])

    def test_enrollment_is_scoped_and_does_not_issue_a_lease(self) -> None:
        def discover(token: AbstractAccessToken) -> Response:
            req = self.factory.get(self.lease_path, HTTP_AUTHORIZATION=f'Bearer {(token or self.token).token}')
            return dispatch(PrivateAccessLeaseView, req)

        response = discover(self.token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {
            'version', 'vip', 'client_pool', 'service_origin', 'server_public_key', 'endpoint',
        })
        self.assertNotIn(self.secret, str(response.data))
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(discover(self.new_login(granted=False)[2]).status_code, 403)
        self.assertFalse(PrivateAccessLease.objects.exists())

    def test_renewal_conflicts_and_expiry(self) -> None:
        result = self.lease()
        self.assertEqual(result.status_code, 200)
        first = result.data
        self.assertEqual(first['address'], '10.203.77.2/32')
        self.assertEqual(first['allowed_ips'], ['10.203.77.1/32'])
        self.assertEqual(self.snapshot()[0]['lease_id'], first['lease_id'])
        self.assertEqual(self.lease().data['lease_id'], first['lease_id'])
        self.assertEqual(self.lease(data={'public_key': key()}).status_code, 409)
        _, _, other = self.new_login()
        self.assertEqual(self.lease(other).status_code, 409)
        second = self.lease(other, {'public_key': key()})
        self.assertNotEqual(second.data['address'], first['address'])
        PrivateAccessLease.objects.update(expires_at=timezone.now())
        self.assertEqual(self.snapshot(), [])
        self.assertNotEqual(self.lease().data['lease_id'], first['lease_id'])

    def test_lock_release_and_live_rechecks(self) -> None:
        first = self.lease().data
        path = '/api/v1/authentication/client-login-session/lock/'
        locked = dispatch(ClientSessionLockView, self.factory.post(path, {}, format='json',
                                                  HTTP_AUTHORIZATION=f'Bearer {self.token.token}'))
        self.assertEqual(locked.status_code, 200)
        self.assertEqual(self.snapshot(), [])
        self.assertEqual(self.lease().status_code, 403)
        ClientLoginSession.objects.filter(pk=self.session.pk).update(is_locked=False)
        self.assertEqual(self.snapshot(), [])
        self.assertNotEqual(self.lease().data['lease_id'], first['lease_id'])
        User.groups.through.objects.filter(user=self.user, usergroup=self.group).delete()
        self.assertEqual(self.snapshot(), [])
        User.groups.through.objects.create(user=self.user, usergroup=self.group)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.snapshot(), [])
        User.objects.filter(pk=self.user.pk).update(is_active=True)
        self.assertEqual(len(self.snapshot()), 1)
        get_refresh_token_model().objects.filter(user=self.user).update(revoked=timezone.now())
        self.assertEqual(self.snapshot(), [])

    def test_release_is_session_bound_and_idempotent(self) -> None:
        self.lease()
        _, _, other = self.new_login()
        for token, count in ((other, 1), (self.token, 0), (self.token, 0)):
            response = dispatch(PrivateAccessLeaseView, self.factory.delete(
                self.lease_path, HTTP_AUTHORIZATION=f'Bearer {(token or self.token).token}'))
            self.assertEqual(response.status_code, 204)
            self.assertEqual(len(self.snapshot()), count)

    def test_reject_inconsistent_profiles_without_echoing_secrets(self) -> None:
        base = json.loads(self.config_path.read_text())
        for field, invalid_values in {
            'client_network': ['10.203.77.0/23', '10.203.77.0/31', '10.203.78.0/24', '10.203.77.3/29'],
            'service_ip': ['10.203.77.7', '10.203.77.0', '10.203.78.1'],
            'service_url': ['http://10.203.77.1', 'https://10.203.77.2', 'https://10.203.77.1:8080'],
            'endpoint': ['access.example.test:443', '10.203.77.5:443', '192.0.2.1:0', '192.0.2.1:65536',
                         '127.5.1.2:443', '169.254.0.1:443', '0.0.0.0:443', '0.0.1.2:443', '224.0.0.1:443',
                         '240.1.2.3:443', '192.0.2.1:443/'],
            'gateway_token': ['test', 'x' * 32 + '\n'],
            'server_public_key': [base64.b64encode(bytes(32)).decode('ascii')],
            'lease_seconds': [True, 29, 301],
        }.items():
            for value in invalid_values:
                with self.subTest(field=field, value=value):
                    self.config_path.write_text(json.dumps({**base, field: value}))
                    result = self.lease()
                    self.assertEqual(result.status_code, 503)
                    self.assertNotIn(self.secret, str(result.data))
        self.assertFalse(PrivateAccessLease.objects.exists())

    def test_smallest_pool_and_address_release(self) -> None:
        base = json.loads(self.config_path.read_text())
        self.config_path.write_text(json.dumps({
            **base, 'client_network': '10.203.77.0/30', 'service_ip': '10.203.77.2',
            'service_url': 'https://10.203.77.2/',
        }))
        self.assertEqual(self.lease().data['address'], '10.203.77.1/32')
        _, _, other = self.new_login()
        self.assertEqual(self.lease(other, {'public_key': key()}).status_code, 503)
        revoke_session(self.session)
        self.assertEqual(self.snapshot(), [])
        self.assertEqual(self.lease(other, {'public_key': key()}).data['address'], '10.203.77.1/32')

    def test_pool_reclaims_lost_authorizations_before_ttl(self) -> None:
        base = json.loads(self.config_path.read_text())
        self.config_path.write_text(json.dumps({**base, 'client_network': '10.203.77.0/30'}))
        first = self.lease().data
        User.groups.through.objects.filter(user=self.user, usergroup=self.group).delete()
        second_user, _, second_token = self.new_login()
        second = self.lease(second_token, {'public_key': key()}).data
        self.assertEqual(second['address'], first['address'])
        self.assertNotEqual(second['lease_id'], first['lease_id'])
        User.objects.filter(pk=second_user.pk).update(is_service_account=True)
        third = self.lease(self.new_login()[2], {'public_key': key()}).data
        self.assertEqual(third['address'], first['address'])
        self.assertEqual([p['lease_id'] for p in self.snapshot()], [third['lease_id']])

    def test_lease_cannot_extend_access_token_and_heartbeat_is_not_user_activity(self) -> None:
        self.token.expires = timezone.now() + timedelta(seconds=15)
        self.token.save()
        with patch('authentication.backends.drf.after_authenticate_update_date') as activity:
            response = self.lease()
            activity.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(datetime.fromisoformat(response.data['expires_at']), self.token.expires)
        self.assertTrue(1 <= response.data['ttl_seconds'] <= 15)
        self.assertNotIn('public_key', response.data)
        self.assertNotIn(self.secret, str(response.data))
        self.assertIn('no-store', response['Cache-Control'])

    def test_disabled_or_revoked_principal_cannot_renew(self) -> None:
        self.assertEqual(self.lease().status_code, 200)
        User.groups.through.objects.filter(user=self.user, usergroup=self.group).delete()
        self.assertEqual(self.lease().status_code, 403)
        self.assertEqual(self.snapshot(), [])
        revoke_session(self.session)
        self.assertIn(self.lease().status_code, (401, 403))
        self.assertEqual(self.snapshot(), [])
