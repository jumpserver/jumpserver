"""Security and recovery boundaries; uses no network assets or executor workers."""
import base64
import hashlib
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core import signing
from django.core.cache import cache
from django.test import (
    TestCase,
    TransactionTestCase,
    SimpleTestCase,
    RequestFactory,
    override_settings,
)
from django.http import Http404
from django.utils import timezone
from django.utils.translation import gettext, override
from oauthlib.common import Request as OAuthRequest
from oauthlib.oauth2 import InvalidRequestError
from oauth2_provider.models import (
    get_application_model,
    get_access_token_model,
    get_refresh_token_model,
)
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from authentication.backends.oauth2_provider.agent import AgentOAuth2Validator
from common.sessions.cache import SessionStore
from orgs.models import Organization
from orgs.utils import tmp_to_org
from terminal import agent_service as service
from terminal.const import AgentActionKind, AgentActionStatus, AgentSessionStatus
from terminal.models import (
    AgentApplication,
    AgentOAuthBinding,
    AgentSession,
    AgentAction,
    AgentEvent,
    Terminal,
)
from users.models import User


@override_settings(MCP_ENABLED=True)
class AgentActionLockTests(TransactionTestCase):
    def test_polling_does_not_lock_the_parent_session(self):
        from django.db import connection
        from terminal.api.agent import AgentComponentAPI
        if connection.vendor != 'postgresql':
            self.skipTest('Uses PostgreSQL lock_timeout to bound the concurrent lock probe')
        cache.clear()
        self.addCleanup(cache.clear)
        org = Organization.default()
        with tmp_to_org(org):
            user = User.objects.create(username='agent-lock-owner')
            org.add_member(user)
            node = Terminal.objects.create(name='agent-lock-node', type='koko')
            app = get_application_model().objects.create(name='Agent lock client', client_id='agent-lock')
            resource = 'https://jumpserver.example/koko/mcp'
            AgentApplication.objects.create(application=app, resource=resource)
            token = get_access_token_model().objects.create(user=user, application=app, token=uuid.uuid4().hex,
                scope=service.SCOPE, resource=[resource], expires=timezone.now() + timedelta(minutes=5))
            AgentOAuthBinding.objects.create(user=user, application=app, access_token=token)
            session = AgentSession.objects.create(user=user, application=app, terminal=node, oauth_token=token,
                resource=resource, idempotency_key='connection', request_hash='0' * 64,
                date_expires=token.expires)
            action = AgentAction.objects.create(session=session, user=user, application=app,
                kind='connect_asset', idempotency_key='connect', request_hash='1' * 64)
            principal = service.introspect(node, {'access_token': token.token, 'resource': resource,
                'capabilities': {'version': 1, 'protocols': {'ssh': 'shell', 'sftp': 'files'}}})
            parent = connection.copy(alias='agent_parent_lock')
            try:
                parent.set_autocommit(False)
                with parent.cursor() as cursor:
                    cursor.execute('SELECT id FROM terminal_agentsession WHERE id = %s FOR UPDATE', [session.id])
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout TO '200ms'")
                result = AgentComponentAPI(operation='get').action_operation(node, action.id,
                    {'context_token': principal['context_token']})
                self.assertEqual(result['id'], str(action.id))
            finally:
                parent.rollback()
                parent.close()
                with connection.cursor() as cursor:
                    cursor.execute('RESET lock_timeout')


class AgentRequestContractTests(SimpleTestCase):
    def test_stored_connection_errors_use_the_viewers_language(self) -> None:
        from authentication.models import ConnectionToken
        from terminal.agent_views import connection_error

        message = 'Connection controls rejected or cancelled'
        action = AgentAction(status='rejected', result={'error': message})
        token = ConnectionToken(acl_context={'error': 'Connection review was rejected or closed'})
        with override('zh'):
            self.assertEqual(connection_error(None, action, False), '连接请求已被拒绝或取消。')
            self.assertEqual(connection_error(token, None, False), '连接审批已拒绝或关闭。')
        with override('en'):
            self.assertEqual(connection_error(None, action, False), message)

    def test_connection_authorization_and_terminal_handoff_are_translated(self) -> None:
        from types import SimpleNamespace
        from django.template.loader import render_to_string
        from lxml.html import fromstring
        context = {
            'session': SimpleNamespace(requested={'protocol': 'ssh', 'account': 'root'}),
            'controls_available': True,
            'token': SimpleNamespace(from_ticket_id='ticket-id'),
            'pending_step': 'mfa',
            'state': {'mfa_methods': [{'value': 'otp', 'label': 'OTP'}]},
        }
        with override('zh'):
            html = render_to_string('terminal/agent_session.html', context)
            for text in ('Agent 连接授权', '本次连接遵循', 'MFA 验证码', '发送验证码', '查看审批工单'):
                self.assertIn(text, html)
            self.assertNotIn('value="cancel_terminal"', html)
            context.update(token=None, action=SimpleNamespace(id=uuid.uuid4()),
                           pending_step='', authorization_ready=False)
            html = render_to_string('terminal/agent_session.html', context)
            self.assertIn('此操作将打开独立的受控终端', html)
            buttons = fromstring(html).xpath('//div[@class="agent-session-actions"]//button/text()')
            self.assertEqual(buttons, ['继续连接', '取消本次终端连接'])

    def test_text_content_uses_utf8_bytes_and_separate_json_budget(self):
        for content in ('a' * 65536, '\n' * 65536, '\x00' * 65536, '中' * 21845):
            service.validate_action_request('file_write', {'path': '/file', 'content': content})
        for content, code in (
            ('a' * 65537, 'file_content_too_large'),
            ('中' * 21846, 'file_content_too_large'),
            ('\ud800', 'invalid_action_request'),
        ):
            with self.subTest(code=code), self.assertRaises(ValidationError) as raised:
                service.validate_action_request('file_write', {'path': '/file', 'content': content})
            self.assertEqual(raised.exception.get_codes(), [code])

    def test_directory_cursor_does_not_expand_other_action_fields(self):
        service.validate_action_request(
            'file_list', {'path': '/', 'limit': 200, 'cursor': 'position'}
        )
        for kind in ('file_read', 'file_write'):
            with self.assertRaises(ValidationError):
                service.validate_action_request(kind, {'path': '/', 'cursor': 'position'})

    def test_component_errors_keep_stable_codes(self):
        from terminal.api.agent import AgentComponentAPI
        view = AgentComponentAPI()
        view.request = RequestFactory().post('/')
        view.args, view.kwargs = (), {}
        response = view.handle_exception(ValidationError('本地化说明', code='file_content_too_large'))
        self.assertEqual(response.data['code'], 'file_content_too_large')
        self.assertEqual(response['Cache-Control'], 'no-store')
        response = view.handle_exception(service.ResultExpired())
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.data['code'], 'result_expired')


@override_settings(MCP_ENABLED=True)
class AgentBoundaryTests(TestCase):
    capabilities = {'version': 1, 'protocols': {'ssh': 'shell', 'sftp': 'files'}}

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(username='agent-boundary-user', name='Agent boundary user')
        cls.org, _ = Organization.objects.get_or_create(
            id=Organization.DEFAULT_ID, defaults={'name': 'Default'}
        )
        cls.org.add_member(cls.user)
        cls.node = Terminal.objects.create(name='agent-boundary-node', type='koko')
        cls.other_node = Terminal.objects.create(name='agent-boundary-other', type='koko')
        application_model = get_application_model()
        cls.app = application_model.objects.create(
            name='Agent boundary client',
            client_id='agent-boundary',
            client_type='public',
            authorization_grant_type='authorization-code',
            redirect_uris='http://127.0.0.1/callback',
            registration_source='dcr',
        )
        cls.resource = 'https://jumpserver.example/koko/mcp'
        AgentApplication.objects.create(application=cls.app, resource=cls.resource)
        cls.auditor = User.objects.create(username='agent-boundary-auditor')
        from rbac.models import Role, Permission
        cls.audit_role = Role.objects.create(name='Agent audit reader', scope='org')
        cls.audit_role.permissions.add(*Permission.objects.filter(
            content_type__app_label='terminal', codename__in=('view_agentsession', 'view_agentaction'),
        ))
        cls.org.add_member(cls.auditor, role=cls.audit_role)

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.org_context = self.enterContext(tmp_to_org(self.org))
        self.token = get_access_token_model().objects.create(
            user=self.user, application=self.app, token=uuid.uuid4().hex, scope=service.SCOPE,
            expires=timezone.now() + timedelta(minutes=5), resource=[self.resource],
        )
        self.refresh = get_refresh_token_model().objects.create(
            user=self.user, application=self.app, access_token=self.token,
            token=uuid.uuid4().hex, token_family=uuid.uuid4(), resource=[self.resource],
        )
        for subject in (
            {'access_token': self.token},
            {'refresh_family': self.refresh.token_family},
        ):
            AgentOAuthBinding.objects.create(user=self.user, application=self.app, **subject)
        self.session = AgentSession.objects.create(
            user=self.user,
            application=self.app,
            terminal=self.node,
            oauth_token=self.token,
            oauth_family=self.refresh.token_family,
            resource=self.resource,
            idempotency_key='connection',
            request_hash='0' * 64,
            date_expires=timezone.now() + timedelta(hours=1),
            requested={
                'protocol': 'ssh',
                'execution_mode': 'shell',
                'asset_id': str(uuid.uuid4()),
                'account': 'root',
            },
        )
        self.action = AgentAction.objects.create(
            session=self.session,
            user=self.user,
            application=self.app,
            kind='file_read',
            idempotency_key='read',
            request={'path': '/file'},
            request_hash='1' * 64,
            status='dispatching',
        )

    def test_user_deletion_preserves_audit_and_revokes_execution(self):
        from terminal.api.agent import AgentAuditAPI
        display = str(self.user)
        User.objects.filter(pk=self.user.pk).delete()
        self.session.refresh_from_db()
        self.action.refresh_from_db()
        for item in (self.session, self.action):
            self.assertIsNone(item.user_id)
            self.assertEqual(AgentAuditAPI.serialize(item)['user_display'], display)
        self.assertIsNone(AgentAuditAPI.serialize(self.session)['user_id'])
        with self.assertRaises(PermissionDenied):
            service.check_session_authority(self.session, connection=False)
        # Component-bound receipts still deliver evidence after the owner is gone.
        receipt = service.owned_session(
            self.node, self.session.id, service.session_capability(self.session), check=False
        )
        service.append_event(self.action, {'session_token': service.session_capability(receipt),
            'event_id': str(uuid.uuid4()), 'sequence': 1, 'state': 'failed', 'payload': {'error': 'owner deleted'}})
        self.assertEqual(self.action.events.count(), 1)

    def test_koko_deletion_preserves_agent_history(self):
        event = AgentEvent.objects.create(
            event_id=uuid.uuid4(), action=self.action, sequence=1, state='running', payload_hash='0' * 64,
        )
        for node in (self.node, self.other_node):
            with self.subTest(agent_history=node == self.node):
                account = User.objects.create(username=node.name, is_service_account=True)
                account_id = account.pk
                node.user = account
                node.save(update_fields=['user'])
                created = node.date_created

                node.delete()

                node.refresh_from_db()
                self.assertTrue(node.is_deleted)
                self.assertIsNone(node.user_id)
                self.assertEqual(node.date_created, created)
                self.assertFalse(User.objects.filter(pk=account_id).exists())
        self.session.refresh_from_db()
        self.assertEqual(self.session.terminal_id, self.node.pk)
        self.assertTrue(AgentEvent.objects.filter(pk=event.pk, action=self.action).exists())

    def test_component_deletion_failure_restores_service_account_binding(self):
        account = User.objects.create(username='agent-delete-failure', is_service_account=True)
        self.node.user = account
        self.node.save(update_fields=['user'])
        with patch.object(User, 'delete', side_effect=RuntimeError('Account deletion failed')):
            with self.assertRaises(RuntimeError):
                self.node.delete()
        self.node.refresh_from_db()
        self.assertFalse(self.node.is_deleted)
        self.assertEqual(self.node.user_id, account.pk)

    def test_other_component_deletion_keeps_existing_provider_cascade(self):
        from terminal.models import AppProvider

        node = self.other_node
        node.type = 'kael'
        node.user = User.objects.create(username='agent-other-component', is_service_account=True)
        node.save(update_fields=['type', 'user'])
        provider = AppProvider.objects.create(name='Agent unrelated provider', terminal=node)

        node.delete()

        node.refresh_from_db()
        self.assertTrue(node.is_deleted)
        self.assertFalse(AppProvider.objects.filter(pk=provider.pk).exists())

    def test_recovery_is_scoped_and_never_returns_execution_capabilities(self):
        from terminal import agent_queries
        second = Organization.objects.create(name='Agent recovery other')
        second.add_member(self.user)
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        body = {'context_token': principal['context_token']}
        AgentAction.objects.create(session=self.session, user=self.user, application=self.app,
            kind='connect_asset', idempotency_key='connect:recovery', request_hash='1' * 64)
        with tmp_to_org(second):
            other = AgentSession.objects.create(user=self.user, application=self.app, terminal=self.node,
                oauth_token=self.token, resource=self.resource, idempotency_key='connection', request_hash='2' * 64,
                requested=self.session.requested, date_expires=self.session.date_expires)
        wrong_node = AgentSession.objects.create(user=self.user, application=self.app, terminal=self.other_node,
            resource=self.resource, idempotency_key='wrong-node', request_hash='3' * 64,
            requested=self.session.requested, date_expires=self.session.date_expires)
        stranger = User.objects.create(username='agent-recovery-stranger')
        hidden = AgentSession.objects.create(user=stranger, application=self.app, terminal=self.node,
            resource=self.resource, idempotency_key='stranger', request_hash='4' * 64,
            requested=self.session.requested, date_expires=self.session.date_expires)
        other_client = get_application_model().objects.create(name='Other recovery client', client_id='other-recovery')
        foreign = AgentSession.objects.create(user=self.user, application=other_client, terminal=self.node,
            resource=self.resource, idempotency_key='foreign', request_hash='5' * 64,
            requested=self.session.requested, date_expires=self.session.date_expires)
        AgentAction.objects.create(session=foreign, user=self.user, application=other_client,
            kind='file_read', idempotency_key='foreign-read', request_hash='5' * 64)
        page = agent_queries.query(self.node, 'sessions/list', {**body, 'limit': 1})
        self.assertTrue(page['has_more'])
        self.assertEqual(len(agent_queries.query(self.node, 'sessions/list', {**body, 'offset': 1})['results']), 1)
        for identifier in (wrong_node.id, hidden.id, foreign.id):
            with self.assertRaises(Http404):
                agent_queries.query(self.node, 'sessions/get', {**body, 'session_id': str(identifier)})
        with self.assertRaises(service.Conflict):
            agent_queries.query(self.node, 'sessions/get', {**body, 'idempotency_key': 'connection'})
        recovered = agent_queries.query(self.node, 'sessions/get', {**body, 'session_id': str(self.session.id)})
        self.assertTrue(recovered['action_id'])
        self.assertIn('capabilities', recovered)
        for key in ('session_token', 'connection_token_id', 'context_token', 'requested'):
            self.assertNotIn(key, recovered)
        action = agent_queries.query(self.node, 'actions/lookup', {**body, 'idempotency_key': 'read'})
        self.assertEqual(action['id'], str(self.action.id))
        self.assertNotIn('result', action)
        self.assertEqual(len(agent_queries.query(self.node, 'actions/list', {
            **body, 'session_id': str(self.session.id),
        })['results']), 2)
        with self.assertRaises(Http404):
            agent_queries.query(self.node, 'actions/lookup', {**body, 'idempotency_key': 'foreign-read'})
        for operation, extra in (
            ('sessions/list', {'user_id': str(stranger.id)}),
            ('sessions/list', {'session_id': str(self.session.id)}),
            ('actions/list', {'idempotency_key': 'read'}),
            ('actions/lookup', {'action_id': str(self.action.id)}),
        ):
            with self.subTest(operation=operation), self.assertRaises(ValidationError):
                agent_queries.query(self.node, operation, {**body, **extra})
        second.members.through.objects_raw.filter(user=self.user, org_id=second.pk).delete()
        with self.assertRaises(Http404):
            agent_queries.query(self.node, 'sessions/get', {**body, 'session_id': str(other.id)})

    def test_result_pickup_expires_without_extending_for_polling_or_late_evidence(self):
        from terminal import agent_queries
        from terminal.api.agent import AgentComponentAPI
        self.action.status = 'succeeded'
        self.action.date_finished = timezone.now() - timedelta(minutes=14)
        self.action.result = {'content': 'retained output'}
        self.action.save(update_fields=['status', 'date_finished', 'result'])
        deadline = self.action.date_finished + service.RESULT_TTL
        principal = service.introspect(self.node, {'access_token': self.token.token,
            'resource': self.resource, 'capabilities': self.capabilities})
        body = {'context_token': principal['context_token']}
        read = AgentComponentAPI(operation='get')
        self.assertEqual(read.action_operation(self.node, self.action.id, body)['result_expires_at'], deadline.isoformat())
        with patch('terminal.agent_service.timezone.now', return_value=deadline):
            for operation in ('get', 'cancel'):
                with self.subTest(operation=operation), self.assertRaises(service.ResultExpired):
                    AgentComponentAPI(operation=operation).action_operation(self.node, self.action.id, body)
            with self.assertRaises(service.ResultExpired):
                agent_queries.query(self.node, 'actions/lookup', {**body, 'idempotency_key': 'read'})
            self.assertEqual(agent_queries.query(self.node, 'actions/list', {
                **body, 'session_id': str(self.session.id),
            })['results'], [])
            # New OAuth introspection and output pagination cannot renew pickup.
            renewed = service.introspect(self.node, {'access_token': self.token.token,
                'resource': self.resource, 'capabilities': self.capabilities})
            with self.assertRaises(service.ResultExpired):
                read.action_operation(self.node, self.action.id, {'context_token': renewed['context_token'], 'offset': 1})
            self.session.date_closed = deadline
            self.session.save(update_fields=['date_closed'])
            self.refresh.revoked = deadline
            self.refresh.save(update_fields=['revoked'])
            # Component-bound evidence delivery is independent of user result reads.
            service.append_event(self.action, {'session_token': service.session_capability(self.session),
                'event_id': str(uuid.uuid4()), 'sequence': 1, 'state': 'succeeded', 'payload': {'size': 3}})
        self.action.refresh_from_db()
        self.assertEqual(self.action.date_finished + service.RESULT_TTL, deadline)
        self.assertEqual(self.action.events.count(), 1)
        self.assertEqual(self.audit_api('actions', object_id=self.action.id)['result']['content'], 'retained output')

    def test_runtime_lists_require_a_session_and_exclude_inactive_history(self):
        from terminal import agent_queries
        principal = service.introspect(self.node, {'access_token': self.token.token,
            'resource': self.resource, 'capabilities': self.capabilities})
        body = {'context_token': principal['context_token']}
        with self.assertRaises(ValidationError):
            agent_queries.query(self.node, 'actions/list', body)
        self.action.status = 'succeeded'
        self.action.save(update_fields=['status'])
        with self.assertRaises(service.ResultExpired):
            agent_queries.query(self.node, 'actions/lookup', {**body, 'idempotency_key': 'read'})
        self.assertEqual(agent_queries.query(self.node, 'actions/list', {
            **body, 'session_id': str(self.session.id),
        })['results'], [])
        self.session.date_expires = timezone.now() - timedelta(minutes=14)
        self.session.date_closed = timezone.now() - timedelta(minutes=1)
        self.session.save(update_fields=['date_expires', 'date_closed'])
        self.assertEqual(agent_queries.query(self.node, 'sessions/list', body)['results'], [])
        restored = agent_queries.query(self.node, 'sessions/get', {**body, 'session_id': str(self.session.id)})
        deadline = self.session.date_expires + service.RESULT_TTL
        self.assertEqual(restored['result_expires_at'], deadline.isoformat())
        with patch('terminal.agent_service.timezone.now', return_value=deadline):
            with self.assertRaises(service.ResultExpired):
                agent_queries.query(self.node, 'sessions/get', {**body, 'idempotency_key': 'connection'})

    def test_expired_idempotent_action_is_never_returned_or_recreated(self):
        self.handoff_asset()
        principal = service.introspect(self.node, {'access_token': self.token.token,
            'resource': self.resource, 'capabilities': self.capabilities})
        body = {'context_token': principal['context_token'], 'session_id': str(self.session.id),
                'kind': 'open_terminal', 'idempotency_key': 'old-handoff', 'request': {}}
        created = service.create_action(self.node, body)
        self.assertEqual(service.create_action(self.node, body)['id'], created['id'])
        AgentAction.objects.filter(pk=created['id']).update(
            status='succeeded', date_finished=timezone.now() - service.RESULT_TTL,
        )
        with self.assertRaises(service.ResultExpired):
            service.create_action(self.node, body)
        self.assertEqual(self.session.actions.filter(idempotency_key='old-handoff').count(), 1)

    def test_expired_agent_history_preserves_identity_after_rename_and_delete(self):
        display = str(self.user)
        User.objects.filter(pk=self.user.pk).update(name='Renamed')
        self.session.refresh_from_db()
        self.action.refresh_from_db()
        self.session.date_closed = timezone.now()
        self.session.date_expires = timezone.now() - timedelta(days=1)
        self.session.save()
        self.action.save()
        self.user.delete()
        for item in (self.session, self.action):
            item.refresh_from_db()
            self.assertIsNone(item.user_id)
            self.assertEqual(item.user_display, display)

    def test_introspection_binds_resource_scope_and_execution_node(self):
        result = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        context, user = service.context_identity(self.node, result['context_token'])
        self.assertIs(context['all_organizations'], True)
        self.assertNotIn('org_id', context)
        self.assertNotIn('org_id', result)
        self.assertEqual(user.id, self.user.id)
        with self.assertRaises(PermissionDenied):
            service.context_identity(self.other_node, result['context_token'])
        with self.assertRaises(PermissionDenied):
            service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource + '/other', 'capabilities': self.capabilities})
        with self.assertRaises(Http404):
            service.owned_session(
                self.other_node,
                self.session.id,
                service.session_capability(self.session),
                check=False,
            )
        for scope in (None, False, 1, 'true'):
            with self.subTest(scope=scope), self.assertRaises(PermissionDenied):
                invalid_context = {**context, 'all_organizations': scope}
                service.context_identity(self.node, signing.dumps(invalid_context, salt=service.CONTEXT_SALT))
        invalid_context = {key: value for key, value in context.items() if key != 'all_organizations'}
        with self.assertRaises(PermissionDenied):
            service.context_identity(self.node, signing.dumps(invalid_context, salt=service.CONTEXT_SALT))
        AgentOAuthBinding.objects.filter(user=self.user).update(user=self.auditor)
        with self.assertRaises(PermissionDenied):
            service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})

    def test_mcp_disable_blocks_existing_clients_and_preserves_audit(self):
        from terminal.api.agent import AgentComponentAPI

        self.native_session()
        AgentAction.objects.create(
            session=self.session, user=self.user, application=self.app, kind='connect_asset',
            idempotency_key='connected', request_hash='2' * 64, status='succeeded',
        )
        body = {'access_token': self.token.token, 'resource': self.resource,
                'capabilities': self.capabilities}
        principal = service.introspect(self.node, body)
        context = {'context_token': principal['context_token']}
        action = {**context, 'session_id': str(self.session.id), 'kind': 'execute_command',
                  'idempotency_key': 'before-disable', 'request': {'command': 'pwd'}}
        accepted = service.create_action(self.node, action)
        with self.settings(MCP_ENABLED=False):
            for name, operation in (
                ('introspect', lambda: service.introspect(self.node, body)),
                ('assets', lambda: AgentComponentAPI.assets(self.node, context)),
                ('action', lambda: service.create_action(self.node, {**action, 'idempotency_key': 'disabled'})),
            ):
                with self.subTest(operation=name):
                    with self.assertRaises(APIException) as raised:
                        operation()
                    self.assertEqual(raised.exception.status_code, 503)
                    self.assertEqual(raised.exception.get_codes(), 'mcp_disabled')
            capability = service.session_capability(self.session)
            claimed = AgentComponentAPI(operation='claim').action_operation(
                self.node, accepted['id'], {'session_token': capability},
            )
            self.assertTrue(claimed['claimed'])
            result = AgentComponentAPI(operation='events').action_operation(
                self.node, accepted['id'], {
                    'session_token': capability,
                    'event_id': str(uuid.uuid4()), 'sequence': 1,
                    'state': 'succeeded', 'payload': {'exit_code': 0},
                },
            )
            self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(service.introspect(self.node, body)['user_id'], str(self.user.pk))
        self.assertEqual(service.context_identity(self.node, context['context_token'])[1], self.user)

    def test_node_capabilities_are_validated_and_bound_to_the_context(self):
        body = {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities}
        capabilities = {'version': 1, 'protocols': {'ssh': 'shell', 'sqlserver': 'database'}}
        principal = service.introspect(self.node, {**body, 'capabilities': capabilities})
        context, _ = service.context_identity(self.node, principal['context_token'])
        self.assertEqual(service.context_protocols(context), capabilities['protocols'])
        with self.assertRaises(ValidationError):
            service.introspect(
                self.node, {'access_token': self.token.token, 'resource': self.resource}
            )
        context.pop('capabilities')
        with self.assertRaises(PermissionDenied):
            service.context_identity(self.node, signing.dumps(context, salt=service.CONTEXT_SALT))
        for invalid in (None, {}, {**capabilities, 'version': True}, {**capabilities, 'version': 2},
                        {**capabilities, 'protocols': {}}, {**capabilities, 'protocols': {'ssh': 'unrestricted'}},
                        {**capabilities, 'protocols': {'invalid/protocol': 'shell'}},
                        {**capabilities, 'protocols': {str(i): 'database' for i in range(33)}}):
            with self.subTest(capabilities=invalid), self.assertRaises(ValidationError):
                service.introspect(self.node, {**body, 'capabilities': invalid})
        with self.assertRaises(PermissionDenied):
            service.context_identity(self.other_node, principal['context_token'])

    def test_declared_protocols_intersect_permissions_and_remain_auditable(self):
        from terminal.api.agent import AgentComponentAPI
        asset, account, permission = self.handoff_asset()
        asset.platform.protocols.create(name='sqlserver', port=1433)
        asset.protocols.create(name='sqlserver', port=1433)
        permission.protocols = ['ssh', 'sqlserver']
        permission.save(update_fields=['protocols'])
        principal = service.introspect(self.node, {
            'access_token': self.token.token, 'resource': self.resource,
            'capabilities': {'version': 1, 'protocols': {'sqlserver': 'database'}},
        })
        body = {'context_token': principal['context_token'], 'asset_id': str(asset.id)}
        discovered = AgentComponentAPI.assets(self.node, body)['results'][0]
        self.assertEqual(discovered['protocols'], ['sqlserver'])
        self.assertEqual(discovered['accounts'][0]['protocols'], ['sqlserver'])
        body.update(account=str(account.id), protocol='sqlserver', idempotency_key='declared-protocol')
        created = service.create_session(self.node, body)
        session = AgentSession.objects.get(pk=created['id'])
        self.assertEqual(session.requested['execution_mode'], 'database')
        self.assertEqual(set(created['capabilities']['allowed_actions']), {'execute_command', 'open_terminal'})
        self.assertEqual(self.audit_api('sessions', {'protocol': 'sqlserver'})['results'][0]['id'], created['id'])
        self.assertEqual(self.audit_api('sessions', {'protocol__in': 'ssh,sqlserver'})['count'], 2)
        with self.assertRaises(ValidationError):
            service.create_session(self.node, {**body, 'protocol': 'ssh'})
        permission.protocols = ['ssh']
        permission.save(update_fields=['protocols'])
        self.assertEqual(AgentComponentAPI.assets(self.node, {'context_token': principal['context_token']})['results'], [])
        with self.assertRaises(PermissionDenied):
            service.create_session(self.node, {**body, 'idempotency_key': 'not-authorized'})

    def test_capability_changes_cannot_reinterpret_session_replays(self):
        asset, account, _ = self.handoff_asset()
        body = {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities}
        principal = service.introspect(self.node, body)
        request = {'context_token': principal['context_token'], 'asset_id': str(asset.id),
                   'account': str(account.id), 'protocol': 'ssh', 'idempotency_key': 'capability-replay'}
        created = service.create_session(self.node, request)
        session = AgentSession.objects.get(pk=created['id'])
        original_hash = session.request_hash
        principal = service.introspect(self.node, {**body, 'capabilities': {'version': 1, 'protocols': {'ssh': 'shell'}}})
        self.assertEqual(service.create_session(self.node, {**request, 'context_token': principal['context_token']})['id'], created['id'])
        session.refresh_from_db()
        self.assertEqual(session.request_hash, original_hash)
        self.assertEqual(session.requested['execution_mode'], 'shell')
        changed = service.introspect(self.node, {**body, 'capabilities': {'version': 1, 'protocols': {'ssh': 'database'}}})
        with self.assertRaises(service.Conflict):
            service.create_session(self.node, {**request, 'context_token': changed['context_token']})
        with self.assertRaises(ValidationError):
            service.execution_mode({'protocol': 'ssh'})
        with self.assertRaises(ValidationError):
            service.execution_mode({'protocol': 'ssh', 'execution_mode': 'unknown'})

    def test_pipeline_declaration_is_bound_to_session_and_permissions(self):
        from terminal.api.agent import AgentComponentAPI
        asset, account, permission = self.handoff_asset()
        asset.platform.protocols.create(name='winrm', port=5985)
        asset.protocols.create(name='winrm', port=5985)
        permission.protocols = ['winrm']
        permission.save(update_fields=['protocols'])
        body = {'access_token': self.token.token, 'resource': self.resource,
                'capabilities': {'version': 1, 'protocols': {'winrm': 'pipeline'}}}
        principal = service.introspect(self.node, body)
        discovered = AgentComponentAPI.assets(self.node, {'context_token': principal['context_token']})['results'][0]
        self.assertEqual(discovered['protocols'], ['winrm'])
        request = {'context_token': principal['context_token'], 'asset_id': str(asset.id),
                   'account': str(account.id), 'protocol': 'winrm', 'idempotency_key': 'pipeline-session'}
        created = service.create_session(self.node, request)
        session = AgentSession.objects.get(pk=created['id'])
        self.assertEqual(session.requested['execution_mode'], 'pipeline')
        self.assertEqual(set(created['capabilities']['allowed_actions']), {'execute_command', 'open_terminal'})
        self.assertFalse(created['capabilities']['command_context_requires_review'])
        action = {'context_token': principal['context_token'], 'session_id': created['id'], 'idempotency_key': 'pipeline-action'}
        with self.assertRaisesMessage(ValidationError, 'SFTP'):
            service.create_action(self.node, {**action, 'kind': 'file_read', 'request': {'path': '/file'}})
        for context in ({'cwd': '/tmp'}, {'env': {'PATH': '/tmp'}}):
            with self.subTest(context=context), self.assertRaisesMessage(ValidationError, 'only to SSH'):
                service.create_action(self.node, {**action, 'kind': 'execute_command', 'request': {'command': 'Get-Location', **context}})
        changed = service.introspect(self.node, {**body, 'capabilities': {'version': 1, 'protocols': {'winrm': 'shell'}}})
        with self.assertRaises(service.Conflict):
            service.create_session(self.node, {**request, 'context_token': changed['context_token']})

    def test_rotation_preserves_session_but_revocation_blocks_execution(self):
        self.refresh.revoked = timezone.now()
        self.refresh.save(update_fields=['revoked'])
        access = get_access_token_model().objects.create(
            user=self.user, application=self.app, token=uuid.uuid4().hex,
            scope=service.SCOPE, resource=[self.resource], expires=timezone.now() + timedelta(minutes=5),
        )
        replacement = get_refresh_token_model().objects.create(
            user=self.user, application=self.app, access_token=access, token=uuid.uuid4().hex,
            token_family=self.refresh.token_family, resource=[self.resource],
        )
        self.token.delete()
        self.session.refresh_from_db()
        service.check_session_authority(self.session, connection=False)
        replacement.revoke()
        with self.assertRaises(PermissionDenied):
            service.check_session_authority(self.session, connection=False)
        # The signed receipt capability still permits delayed, bounded evidence.
        self.session.date_closed = timezone.now()
        self.session.save(update_fields=['date_closed'])
        receipt = service.owned_session(
            self.node, self.session.id, service.session_capability(self.session), check=False
        )
        event = {
            'session_token': service.session_capability(receipt),
            'event_id': str(uuid.uuid4()),
            'sequence': 1,
            'state': 'failed',
            'payload': {'error': 'connection lost'},
        }
        service.append_event(self.action, event)
        service.append_event(self.action, event)
        self.assertEqual(AgentEvent.objects.filter(action=self.action).count(), 1)
        with self.assertRaises(service.Conflict):
            service.append_event(self.action, {**event, 'payload': {'error': 'different'}})

    def test_evidence_sequence_terminal_state_and_stop_confirmation(self):
        event = {'session_token': 'receipt', 'event_id': str(uuid.uuid4()), 'sequence': 2,
                 'state': 'running', 'payload': {}}
        with self.assertRaises(service.Conflict):
            service.append_event(self.action, event)
        event['sequence'] = 1
        service.append_event(self.action, event)
        with self.assertRaises(ValidationError):
            service.append_event(
                self.action,
                {**event, 'event_id': str(uuid.uuid4()), 'sequence': 2, 'state': 'cancelled'},
            )
        service.append_event(self.action, {**event, 'event_id': str(uuid.uuid4()), 'sequence': 2,
                                          'state': 'unknown', 'payload': {'stop_confirmed': False}})
        service.append_event(self.action, {**event, 'event_id': str(uuid.uuid4()), 'sequence': 3})
        self.action.refresh_from_db()
        self.assertEqual(self.action.status, 'unknown')
        self.assertEqual(self.action.last_sequence, 3)

    def test_process_exit_modes_cannot_use_pipeline_evidence_instead_of_exit_code(self):
        for mode in ('shell', 'process'):
            self.session.requested = {**self.session.requested, 'execution_mode': mode}
            self.session.save(update_fields=['requested'])
            action = AgentAction.objects.create(session=self.session, user=self.user, application=self.app,
                kind='execute_command', idempotency_key=mode, request={'command': 'command'},
                request_hash='8' * 64, status='dispatching')
            event = {'session_token': 'receipt', 'event_id': str(uuid.uuid4()), 'sequence': 1, 'state': 'succeeded'}
            for payload in ({}, {'exit_code': None}, {'exit_code': False}, {'exit_code': 0.0}, {'exit_code': 1},
                            {'pipeline_state': 'Completed', 'had_errors': False, 'exit_code': None}):
                with self.subTest(mode=mode, payload=payload), self.assertRaises(ValidationError):
                    service.append_event(action, {**event, 'payload': payload})
            self.assertFalse(action.events.exists())
            service.append_event(action, {**event, 'payload': {'exit_code': 0}})
            action.refresh_from_db()
            self.assertEqual(action.status, 'succeeded')

    def test_kubernetes_process_session_preserves_authorization_boundaries(self):
        from accounts.models import Account
        from assets.models import Asset, Platform
        from perms.models import AssetPermission
        from terminal.api.agent import AgentComponentAPI
        platform = Platform.objects.create(name='Agent Kubernetes', category='cloud', type='k8s')
        platform.protocols.create(name='k8s', port=443)
        asset = Asset.objects.create(name='Agent Kubernetes', address='https://192.0.2.2:6443', platform=platform)
        asset.protocols.create(name='k8s', port=443)
        account = Account.objects.create(name='reader', username='reader', asset=asset, secret_type='token', secret='test-only-token')
        permission = AssetPermission.objects.create(name='Agent Kubernetes access', accounts=['reader'], protocols=['k8s'])
        permission.users.add(self.user)
        permission.assets.add(asset)
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource,
            'capabilities': {'version': 1, 'protocols': {'k8s': 'process'}}})
        context = {'context_token': principal['context_token']}
        self.assertEqual(AgentComponentAPI.assets(self.node, context)['results'][0]['protocols'], ['k8s'])
        created = service.create_session(self.node, {**context, 'asset_id': str(asset.id), 'account': str(account.id),
            'protocol': 'k8s', 'idempotency_key': 'kubernetes-session'})
        session = AgentSession.objects.get(pk=created['id'])
        self.assertEqual(session.requested['execution_mode'], 'process')
        self.assertEqual(set(created['capabilities']['allowed_actions']), {'execute_command', 'open_terminal'})
        for kind, request in (('file_read', {'path': '/file'}),
                              ('execute_command', {'command': 'kubectl get pods', 'cwd': '/tmp'}),
                              ('execute_command', {'command': 'kubectl get pods', 'env': {'PATH': '/tmp'}})):
            with self.subTest(kind=kind, request=request), self.assertRaises(ValidationError):
                service.create_action(self.node, {**context, 'session_id': created['id'],
                    'kind': kind, 'request': request, 'idempotency_key': 'kubernetes-action'})
        session.status, session.credentials_released = 'ready', True
        session.save(update_fields=['status', 'credentials_released'])
        session.actions.filter(kind='connect_asset').update(status='succeeded')
        command = {'command': 'kubectl get pods --chunk-size=100', 'prepared_command': 'kubectl get pods --chunk-size=100'}
        action = service.create_action(self.node, {**context, 'session_id': created['id'],
            'kind': 'execute_command', 'request': command, 'idempotency_key': 'kubernetes-command'})
        saved = AgentAction.objects.get(pk=action['id'])
        self.assertEqual(saved.request, command)
        permission.is_active = False
        permission.save(update_fields=['is_active'])
        self.assertEqual(AgentComponentAPI.assets(self.node, context)['results'], [])
        with self.assertRaises(PermissionDenied):
            service.authorize_action(saved)

    def test_pipeline_success_requires_explicit_completion_without_errors(self):
        from terminal.api.agent import AgentComponentAPI
        self.session.requested = {**self.session.requested, 'protocol': 'winrm', 'execution_mode': 'pipeline'}
        self.session.save(update_fields=['requested'])
        self.action.kind = 'execute_command'
        self.action.save(update_fields=['kind'])
        event = {'session_token': service.session_capability(self.session), 'event_id': str(uuid.uuid4()),
                 'sequence': 1, 'state': 'succeeded'}
        completed = {'pipeline_state': 'Completed', 'had_errors': False, 'exit_code': None}
        api = AgentComponentAPI(operation='events')
        for payload in ({'exit_code': 0}, {'pipeline_state': 'Completed'},
                        *({**completed, 'pipeline_state': state} for state in ('Running', 'Stopped', 'Failed')),
                        *({**completed, 'had_errors': value} for value in (True, 0, 'false')),
                        *({**completed, 'exit_code': value} for value in (1, False, 0.0))):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                api.action_operation(self.node, self.action.id, {**event, 'payload': payload})
        self.assertFalse(self.action.events.exists())
        for code in (None, 0):
            action = AgentAction.objects.create(session=self.session, user=self.user, application=self.app,
                kind='execute_command', idempotency_key=f'pipeline-{code}', request={'command': 'Get-Location'},
                request_hash='7' * 64, status='dispatching')
            payload = {**completed, 'exit_code': code}
            response = api.action_operation(self.node, action.id, {**event, 'event_id': str(uuid.uuid4()), 'payload': payload})
            action.refresh_from_db()
            self.assertEqual(response['status'], 'succeeded')
            self.assertEqual(action.result, payload)
            self.assertEqual(action.events.count(), 1)

    def test_unclaimed_unknown_receipt_converges_and_cannot_be_replayed(self):
        from terminal.api.agent import AgentComponentAPI
        self.action.status = 'queued'
        self.action.save(update_fields=['status'])
        event = {'session_token': service.session_capability(self.session),
                 'event_id': str(uuid.uuid4()), 'sequence': 1, 'state': 'unknown',
                 'payload': {'error': 'executor restarted before claim acknowledgement'}}
        api = AgentComponentAPI(operation='events')
        with self.assertRaises(service.Conflict):
            api.action_operation(self.node, self.action.id, {**event, 'state': 'running'})
        first = api.action_operation(self.node, self.action.id, event)
        self.assertEqual(first['status'], 'unknown')
        self.assertEqual(
            api.action_operation(self.node, self.action.id, event)['status'], 'unknown'
        )
        self.action.refresh_from_db()
        self.assertEqual(self.action.events.count(), 1)
        self.assertIsNotNone(self.action.date_finished)
        self.assertIsNone(self.action.date_started)
        api.operation = 'claim'
        self.assertFalse(api.action_operation(self.node, self.action.id, {
            'session_token': event['session_token'],
        })['claimed'])

    def test_registered_client_requires_pkce_resource_and_has_no_core_api_access(self):
        validator = AgentOAuth2Validator()
        request = OAuthRequest('https://jumpserver.example/authorize')
        request.client, request.scopes = self.app, [service.SCOPE]
        request.resource, request.code_challenge = [self.resource], 'x' * 43
        request.code_challenge_method = 'plain'
        with self.assertRaises(InvalidRequestError):
            validator.save_authorization_code(self.app.client_id, {'code': 'denied'}, request)
        self.assertFalse(validator.validate_bearer_token(self.token.token, [], request))
        self.assertTrue(self.app.redirect_uri_allowed('http://127.0.0.1:48751/callback'))
        self.assertFalse(self.app.redirect_uri_allowed('http://127.0.0.1:48751/other'))
        self.assertFalse(validator.validate_scopes(self.app.client_id, ['read'], self.app, request))

    def test_authorization_code_exchange_requires_verifier_and_preserves_resource(self):
        for secure, scheme in ((True, 'https'), (False, 'http')):
            with self.subTest(secure=secure):
                self.resource = f'{scheme}://jumpserver.example/koko/mcp'
                AgentApplication.objects.filter(application=self.app).update(resource=self.resource)
                self.check_authorization_code_exchange(secure=secure)

    def test_browser_authorization_returns_registered_loopback_code(self):
        from urllib.parse import parse_qs, urlsplit
        from oauth2_provider.models import get_grant_model
        from authentication.backends.oauth2_provider.agent import AgentAwareAuthorizationView

        self.app.redirect_uris = (
            'http://127.0.0.1/callback/client?channel=pc http://[::1]/callback/client?channel=pc'
        )
        self.app.save(update_fields=['redirect_uris'])
        factory, view = RequestFactory(), AgentAwareAuthorizationView.as_view()
        for secure, host in ((False, '127.0.0.1'), (True, '[::1]')):
            with self.subTest(secure=secure, host=host):
                callback = f'http://{host}:48751/callback/client?channel=pc'
                body = {
                    'client_id': self.app.client_id,
                    'redirect_uri': callback,
                    'response_type': 'code',
                    'scope': service.SCOPE,
                    'resource': self.resource,
                    'state': 'client-state',
                    'code_challenge': 'x' * 43,
                    'code_challenge_method': 'S256',
                }
                request = factory.get('/authorize/', body, secure=secure)
                request.user = self.user
                request.session = SessionStore()
                response = view(request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context_data['form'].initial['redirect_uri'], callback)
                request = factory.post('/authorize/', {**body, 'allow': 'Authorize'}, secure=secure)
                request.user = self.user
                request.session = SessionStore()
                request._dont_enforce_csrf_checks = True
                response = view(request)
                self.assertEqual(response.status_code, 302)
                query = parse_qs(urlsplit(response['Location']).query)
                self.assertEqual(query['state'], ['client-state'])
                self.assertEqual(query['channel'], ['pc'])
                grant = get_grant_model().objects.get(code=query['code'][0])
                self.assertEqual(grant.redirect_uri, callback)
                self.assertEqual(grant.resource, [self.resource])

    def test_loopback_redirect_exception_is_limited_to_registered_agent(self):
        from django.core.exceptions import DisallowedRedirect
        from authentication.backends.oauth2_provider.agent import AgentAwareAuthorizationView

        callback = 'http://127.0.0.1:48751/callback'
        view = AgentAwareAuthorizationView()
        view.oauth2_data = {}
        for requested, target in (
            (callback + '/other', callback + '/other'),
            ('http://remote.example/callback', 'http://remote.example/callback'),
            (callback + '?unregistered=1', callback + '?unregistered=1'),
            (callback, callback.replace(':48751', ':48752')),
            (callback, callback + '/other'),
            (callback, callback + '#fragment'),
        ):
            with self.subTest(requested=requested, target=target):
                view.request = RequestFactory().post('/authorize/', {'redirect_uri': requested})
                with self.assertRaises(DisallowedRedirect):
                    view.redirect(target, self.app)
        view.request = RequestFactory().post('/authorize/', {'redirect_uri': callback})
        AgentApplication.objects.filter(application=self.app).delete()
        with self.assertRaises(DisallowedRedirect):
            view.redirect(callback + '?code=not-issued', self.app)

    def test_removed_registration_rejects_agent_access_without_touching_other_apps(self):
        other = get_application_model().objects.create(
            name='Other OAuth application', client_id='other-oauth', client_type='public',
            authorization_grant_type='authorization-code',
        )
        AgentApplication.objects.filter(application=self.app).delete()
        self.assertTrue(get_application_model().objects.filter(pk=other.pk).exists())
        with self.assertRaises(PermissionDenied):
            service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        with self.assertRaises(PermissionDenied):
            service.check_session_authority(self.session, connection=False)

    def check_authorization_code_exchange(self, *, secure):
        import json
        from oauth2_provider.models import get_grant_model
        from oauth2_provider.views import TokenView, RevokeTokenView
        verifier = 'a' * 64
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip('=')
        )
        grant = get_grant_model().objects.create(
            user=self.user,
            application=self.app,
            code=uuid.uuid4().hex,
            expires=timezone.now() + timedelta(minutes=1),
            redirect_uri='http://127.0.0.1:45678/callback',
            scope=service.SCOPE,
            code_challenge=challenge,
            code_challenge_method='S256',
            resource=[self.resource],
        )
        AgentOAuthBinding.objects.create(user=self.user, application=self.app, grant=grant)
        body = {
            'grant_type': 'authorization_code',
            'code': grant.code,
            'client_id': self.app.client_id,
            'redirect_uri': grant.redirect_uri,
            'resource': self.resource,
            'code_verifier': 'b' * 64,
        }
        factory = RequestFactory()
        view = TokenView.as_view()
        bad = view(factory.post('/token/', body, secure=secure))
        self.assertEqual(bad.status_code, 400)
        body['code_verifier'] = verifier
        response = view(factory.post('/token/', body, secure=secure))
        self.assertEqual(response.status_code, 200, response.content)
        result = json.loads(response.content)
        issued = get_access_token_model().objects.get(
            token_checksum=hashlib.sha256(result['access_token'].encode()).hexdigest()
        )
        self.assertEqual(issued.resource, [self.resource])
        refresh = get_refresh_token_model().objects.get(access_token=issued)
        rotated_response = view(factory.post('/token/', {
            'grant_type': 'refresh_token', 'refresh_token': result['refresh_token'],
            'client_id': self.app.client_id, 'resource': self.resource,
        }, secure=secure))
        self.assertEqual(rotated_response.status_code, 200, rotated_response.content)
        rotated = json.loads(rotated_response.content)
        self.assertTrue(
            service.authority_exists(self.user.id, self.app.id, issued.id, refresh.token_family)
        )
        response = RevokeTokenView.as_view()(
            factory.post(
                '/revoke/',
                {
                    'client_id': self.app.client_id,
                    'token': rotated['refresh_token'],
                    'token_type_hint': 'refresh_token',
                },
                secure=secure,
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            service.authority_exists(self.user.id, self.app.id, issued.id, refresh.token_family)
        )

    def test_organization_scope_matches_stored_session_org_id(self):
        self.assertTrue(
            AgentSession.objects.filter(
                pk=self.session.pk, org_id__in=service.authorized_agent_org_ids(self.user),
            ).exists()
        )

    def test_all_organizations_discovery_pagination_execution_and_membership_revocation(self):
        from accounts.models import Account
        from assets.models import Asset, Platform
        from perms.models import AssetPermission
        from terminal.api.agent import AgentComponentAPI

        second = Organization.objects.create(name='Agent multi second')
        second.add_member(self.user)
        other = Organization.objects.create(name='Agent multi unavailable')
        platform = Platform.objects.create(name='Agent multi Linux', category='host', type='linux')
        platform.protocols.create(name='ssh', port=22)
        assets = []
        accounts = []
        for org in (self.org, second, other):
            with tmp_to_org(org):
                asset = Asset.objects.create(name='Same asset name', address='192.0.2.2', platform=platform)
                asset.protocols.create(name='ssh', port=22)
                account = Account.objects.create(
                    name='root', username='root', asset=asset, secret='test-only-secret'
                )
                permission = AssetPermission.objects.create(name='Agent multi access', accounts=['root'], protocols=['ssh'])
                permission.users.add(self.user)
                permission.assets.add(asset)
                assets.append(asset)
                accounts.append(account)
        with tmp_to_org(second):
            denied = Asset.objects.create(name='Not granted', address='192.0.2.3', platform=platform)
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        query = {'context_token': principal['context_token'], 'limit': 1}
        page = AgentComponentAPI.assets(self.node, query)
        rows = list(page['results'])
        while page['next_offset'] is not None:
            page = AgentComponentAPI.assets(self.node, {**query, 'offset': page['next_offset']})
            rows.extend(page['results'])
        self.assertEqual({row['id'] for row in rows}, {str(asset.pk) for asset in assets[:2]})
        self.assertEqual(len(rows), 2)
        self.assertEqual({row['org_id'] for row in rows}, {str(self.org.pk), str(second.pk)})
        self.assertTrue(all(row['org_name'] for row in rows))
        for asset in (assets[2], denied):
            self.assertEqual(AgentComponentAPI.assets(self.node, {**query, 'asset_id': str(asset.pk)})['results'], [])
        connections = []
        for index, asset in enumerate(assets[:2]):
            body = {'context_token': principal['context_token'], 'asset_id': str(asset.pk),
                    'account': str(accounts[index].pk), 'protocol': 'ssh', 'idempotency_key': 'multi-connect'}
            connection = service.create_session(self.node, body)
            connections.append(connection)
            self.assertEqual(service.create_session(self.node, body)['id'], connection['id'])
            with tmp_to_org(asset.org_id):
                session = AgentSession.objects.get(pk=connection['id'])
                self.assertEqual(session.org_id, str(asset.org_id))
                self.assertEqual(session.actions.get(kind='connect_asset').org_id, str(asset.org_id))
        reader = AgentComponentAPI(operation='get')
        handoff = service.create_action(self.node, {
            'context_token': principal['context_token'], 'session_id': connections[1]['id'],
            'kind': 'open_terminal', 'idempotency_key': 'multi-handoff', 'request': {},
        })
        with tmp_to_org(second):
            self.assertEqual(AgentAction.objects.get(pk=handoff['id']).org_id, str(second.pk))
        self.assertEqual(reader.action_operation(self.node, connections[1]['action_id'], {
            'context_token': principal['context_token'],
        })['id'], connections[1]['action_id'])
        second.members.through.objects_raw.filter(user=self.user, org_id=second.pk).delete()
        self.assertEqual(AgentComponentAPI.assets(self.node, {**query, 'asset_id': str(assets[1].pk)})['results'], [])
        with self.assertRaises(PermissionDenied):
            reader.action_operation(self.node, connections[1]['action_id'], {'context_token': principal['context_token']})
        with self.assertRaises(Http404):
            service.create_session(self.node, {**body, 'idempotency_key': 'removed-org'})

    def test_session_creation_has_no_user_quota_or_two_hour_lifetime(self):
        from accounts.models import Account
        from assets.models import Asset, Platform
        from perms.models import AssetPermission
        from terminal import agent_queries

        platform = Platform.objects.create(name='Agent session lifetime', category='host', type='linux')
        platform.protocols.create(name='ssh', port=22)
        asset = Asset.objects.create(name='Agent session lifetime', address='192.0.2.5', platform=platform)
        asset.protocols.create(name='ssh', port=22)
        account = Account.objects.create(name='root', username='root', asset=asset, secret='test-only-secret')
        permission = AssetPermission.objects.create(name='Agent session lifetime', accounts=['root'], protocols=['ssh'])
        permission.users.add(self.user)
        permission.assets.add(asset)
        now = timezone.now()
        deadline = now + timedelta(days=2)
        AgentOAuthBinding.objects.filter(application=self.app).update(expires_at=deadline)
        AgentSession.objects.bulk_create([
            AgentSession(user=self.user, application=self.app, terminal=self.node,
                resource=self.resource, idempotency_key=f'existing-{index}', request_hash='2' * 64,
                date_expires=deadline)
            for index in range(16)
        ])
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource,
            'capabilities': self.capabilities})
        body = {'context_token': principal['context_token'], 'asset_id': str(asset.id), 'account': str(account.id),
                'protocol': 'ssh', 'idempotency_key': 'unlimited-session'}
        created = service.create_session(self.node, body)
        session = AgentSession.objects.get(pk=created['id'])
        self.assertEqual(session.date_expires, deadline)
        self.assertEqual(service.create_session(self.node, body)['id'], created['id'])

        self.token.expires = deadline + timedelta(hours=1)
        self.token.save(update_fields=['expires'])
        session.credentials_released = True
        session.save(update_fields=['credentials_released'])
        with patch('django.utils.timezone.now', return_value=now + timedelta(hours=3)):
            service.check_session_authority(session)
            principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource,
                'capabilities': self.capabilities})
            recovered = agent_queries.query(self.node, 'sessions/get', {
                'context_token': principal['context_token'], 'session_id': str(session.id),
            })
            self.assertEqual(recovered['session_id'], str(session.id))
        self.refresh.delete()
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource,
            'capabilities': self.capabilities})
        created = service.create_session(self.node, {
            **body, 'context_token': principal['context_token'], 'idempotency_key': 'access-only-session',
        })
        access_session = AgentSession.objects.get(pk=created['id'])
        self.assertEqual(access_session.date_expires, deadline)
        with patch('django.utils.timezone.now', return_value=deadline), self.assertRaises(PermissionDenied):
            service.check_session_authority(access_session, connection=False)

    def test_real_connection_authorization_idempotency_claim_and_permission_revocation(self):
        from accounts.models import Account
        from assets.models import Asset, Platform
        from perms.models import AssetPermission
        from terminal.api.agent import AgentComponentAPI
        from terminal.models import Session
        platform = Platform.objects.create(name='Agent test Linux', category='host', type='linux')
        platform.protocols.create(name='ssh', port=22)
        asset = Asset.objects.create(
            name='Agent test asset', address='192.0.2.1', platform=platform
        )
        asset.protocols.create(name='ssh', port=22)
        account = Account.objects.create(
            name='root', username='root', asset=asset, secret='test-only-secret'
        )
        permission = AssetPermission.objects.create(
            name='Agent test access', accounts=['root'], protocols=['ssh']
        )
        permission.users.add(self.user)
        permission.assets.add(asset)
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        body = {'context_token': principal['context_token'], 'asset_id': str(asset.id), 'account': str(account.id),
                'protocol': 'ssh', 'idempotency_key': 'real-connect', 'remote_addr': '127.0.0.1'}
        first = service.create_session(self.node, body)
        self.assertEqual(service.create_session(self.node, body)['id'], first['id'])
        with self.assertRaises(service.Conflict):
            service.create_session(self.node, {**body, 'account': '@INPUT'})
        cancelled = service.create_session(self.node, {**body, 'idempotency_key': 'cancelled-connect'})
        canceller = AgentComponentAPI(operation='cancel')
        canceller.action_operation(self.node, cancelled['action_id'], {'context_token': principal['context_token']})
        api = AgentComponentAPI(operation='credentials')
        with self.assertRaises(service.Conflict):
            api.session_operation(self.node, cancelled['id'], {'session_token': cancelled['session_token']})
        cancelled_session = AgentSession.objects.get(pk=cancelled['id'])
        self.assertIsNone(cancelled_session.connection_token.date_last_used)
        credentials = api.session_operation(self.node, first['id'], {'session_token': first['session_token']})
        self.assertEqual(credentials['account']['username'], 'root')
        with self.assertRaises(service.Conflict):
            api.session_operation(self.node, first['id'], {'session_token': first['session_token']})
        session = AgentSession.objects.get(pk=first['id'])
        terminal = Session.objects.create(
            terminal=self.node, user_id=str(self.user.id), user=str(self.user), asset_id=str(asset.id),
            asset=str(asset), account_id=str(account.id), account='root(root)', protocol='ssh', login_from='WT',
        )
        api.operation = 'bind'
        api.session_operation(self.node, first['id'], {
            'session_token': first['session_token'], 'terminal_session_id': str(terminal.id),
        })
        terminal.refresh_from_db()
        self.assertEqual(terminal.login_from, 'AG')
        connect = session.actions.get(kind='connect_asset')
        service.append_event(connect, {'session_token': first['session_token'], 'event_id': str(uuid.uuid4()),
                                       'sequence': 1, 'state': 'succeeded', 'payload': {}})
        action_body = {'context_token': principal['context_token'], 'session_id': first['id'],
                       'kind': 'execute_command', 'idempotency_key': 'command', 'request': {'command': 'pwd'}}
        with self.assertRaisesMessage(ValidationError, 'Unsupported action kind'):
            service.create_action(self.node, {**action_body, 'kind': 'terminal_input',
                'request': {'terminal_id': str(terminal.id), 'input': 'pwd\n'}})
        for field, value in (('offset', 1), ('encoding', 'base64')):
            with self.subTest(field=field), self.assertRaisesMessage(ValidationError, 'Unknown or invalid request fields'):
                service.create_action(self.node, {**action_body, 'kind': 'file_read',
                    'request': {'path': '/file', field: value}})
        action = service.create_action(self.node, action_body)
        self.assertEqual(service.create_action(self.node, action_body)['id'], action['id'])
        api.operation = 'claim'
        claim = api.action_operation(self.node, action['id'], {'session_token': first['session_token']})
        self.assertTrue(claim['claimed'])
        self.assertFalse(api.action_operation(self.node, action['id'], {'session_token': first['session_token']})['claimed'])
        from acls.models import CommandFilterACL, CommandGroup
        reviewer = User.objects.create(username='agent-reviewer', name='Agent reviewer')
        self.org.add_member(reviewer)
        rule = CommandFilterACL.objects.create(name='Agent review', action='review', priority=1,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        group = CommandGroup.objects.create(name='Agent review group', content='review-required')
        rule.command_groups.add(group)
        rule.reviewers.add(reviewer)
        review_body = {**action_body, 'idempotency_key': 'reviewed-command',
                       'request': {'command': 'review-required', 'cwd': '/tmp', 'env': {'MODE': 'read'}}}
        reviewed = service.create_action(self.node, review_body)
        self.assertFalse(api.action_operation(self.node, reviewed['id'], {'session_token': first['session_token']})['claimed'])
        frozen = AgentAction.objects.get(pk=reviewed['id'])
        self.assertEqual(frozen.status, 'awaiting_approval')
        self.assertEqual(frozen.ticket.meta['agent_action']['request_hash'], frozen.request_hash)
        frozen.ticket.approve(reviewer)
        self.assertTrue(api.action_operation(self.node, reviewed['id'], {'session_token': first['session_token']})['claimed'])
        other_body = {**review_body, 'idempotency_key': 'other-reviewed-command',
                      'request': {**review_body['request'], 'cwd': '/var'}}
        other = service.create_action(self.node, other_body)
        api.operation = 'authorize'
        api.action_operation(self.node, other['id'], {'session_token': first['session_token']})
        other_action = AgentAction.objects.get(pk=other['id'])
        self.assertNotEqual(other_action.ticket_id, frozen.ticket_id)
        other_action.ticket = frozen.ticket
        other_action.save(update_fields=['ticket'])
        api.operation = 'claim'
        rejected = api.action_operation(self.node, other['id'], {'session_token': first['session_token']})
        self.assertFalse(rejected['claimed'])
        self.assertEqual(rejected['status'], 'rejected')
        from acls.models import LoginAssetACL
        login_rule = LoginAssetACL.objects.create(name='Agent login review', action='accept', priority=1,
            review_enabled=True, users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        login_rule.reviewers.add(reviewer)
        login_body = {**body, 'idempotency_key': 'reviewed-connect'}
        pending = service.create_session(self.node, login_body)
        self.assertEqual(pending['status'], 'awaiting_approval')
        service.create_session(self.node, login_body)
        pending_session = AgentSession.objects.get(pk=pending['id'])
        pending_session.connection_token.from_ticket.approve(reviewer)
        self.assertEqual(service.create_session(self.node, login_body)['status'], 'ready')
        permission.is_active = False
        permission.save(update_fields=['is_active'])
        fresh = AgentSession.objects.select_related('connection_token').get(pk=first['id'])
        with self.assertRaises(PermissionDenied):
            service.check_session_authority(fresh)
        from authentication.tasks import clean_expire_token
        with override_settings(SECURITY_EXPIRED_TOKEN_RECORD_KEEP_DAYS=0):
            clean_expire_token()
            session.refresh_from_db()
            self.assertIsNotNone(session.connection_token_id)
            session.date_expires = timezone.now() - timedelta(seconds=1)
            session.save(update_fields=['date_expires'])
            clean_expire_token()
        session.refresh_from_db()
        self.assertIsNone(session.connection_token_id)
        received = AgentAction.objects.get(pk=action['id'])
        service.append_event(received, {'session_token': 'receipt', 'event_id': str(uuid.uuid4()),
            'sequence': 1, 'state': 'succeeded', 'payload': {'exit_code': 0}})
        self.assertEqual(received.status, 'succeeded')

    def test_close_cancels_unclaimed_handoff_and_preserves_late_evidence(self) -> None:
        from terminal.api.agent import AgentComponentAPI
        from terminal.models import Session
        terminal = Session.objects.create(terminal=self.node, user='test', user_id=str(self.user.id),
            asset='test', asset_id=str(uuid.uuid4()), account='test', account_id='test', protocol='ssh')
        self.session.terminal_session = terminal
        self.session.save(update_fields=['terminal_session'])
        self.action.kind, self.action.status = 'open_terminal', 'awaiting_input'
        self.action.save(update_fields=['kind', 'status'])
        api = AgentComponentAPI(operation='close')
        with override_settings(XPACK_LICENSE_IS_VALID=True, CHANGE_SECRET_AFTER_SESSION_END=True), patch(
            'terminal.serializers.SessionSerializer.enqueue_change_secret_task',
        ) as change_secret:
            for _ in range(2):
                api.session_operation(self.node, self.session.id, {
                    'session_token': service.session_capability(self.session), 'command_amount': 0,
                })
            change_secret.assert_called_once()
        self.action.refresh_from_db()
        terminal.refresh_from_db()
        self.assertEqual(self.action.status, 'cancelled')
        self.assertTrue(terminal.is_finished)
        self.assertEqual(terminal.command_amount, 0)
        for sequence, state in enumerate(('awaiting_input', 'unknown', 'failed'), start=1):
            service.append_event(self.action, {'session_token': 'receipt', 'event_id': str(uuid.uuid4()),
                'sequence': sequence, 'state': state, 'payload': {'error': 'late observation'}})
        self.action.refresh_from_db()
        self.assertEqual(self.action.status, 'cancelled')
        self.assertEqual(self.action.result, {})
        self.assertEqual(self.action.events.count(), 3)

    def handoff_asset(self):
        from accounts.models import Account
        from assets.models import Asset, Platform
        from perms.models import AssetPermission
        platform = Platform.objects.create(name='Agent handoff Linux', category='host', type='linux')
        platform.protocols.create(name='ssh', port=22)
        asset = Asset.objects.create(name='Agent handoff asset', address='192.0.2.2', platform=platform)
        asset.protocols.create(name='ssh', port=22)
        account = Account.objects.create(
            name='root', username='root', asset=asset, secret='test-only-secret'
        )
        permission = AssetPermission.objects.create(name='Agent handoff access', accounts=['root'], protocols=['ssh'])
        permission.users.add(self.user)
        permission.assets.add(asset)
        self.session.requested = {'asset_id': str(asset.id), 'account': str(account.id), 'protocol': 'ssh', 'execution_mode': 'shell'}
        self.session.save(update_fields=['requested'])
        return asset, account, permission

    def native_session(self):
        from terminal.models import Session
        asset, account, _ = self.handoff_asset()
        self.session.connection_token = service.create_connection_token(self.user, self.session.requested)
        self.session.terminal_session = Session.objects.create(
            terminal=self.node, user=str(self.user), user_id=str(self.user.id),
            asset=str(asset), asset_id=str(asset.id), account='root(root)', account_id=str(account.id), protocol='ssh',
        )
        self.session.credentials_released, self.session.status = True, 'ready'
        self.session.save()
        return asset

    def test_command_warning_notifies_once_and_prompt_requires_human_terminal(self):
        from acls.models import CommandFilterACL, CommandGroup
        from terminal.api.agent import AgentComponentAPI
        asset = self.native_session()
        rule = CommandFilterACL.objects.create(name='Agent warning', action='warning', priority=1,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        group = CommandGroup.objects.create(name='Agent warning command', content='whoami')
        rule.command_groups.add(group)
        rule.reviewers.add(self.user)
        for policy in ('accept', 'notify_and_warn'):
            sibling = CommandFilterACL.objects.create(name=f'Agent competing {policy}', action=policy,
                priority=1, users=rule.users, assets=rule.assets, accounts=rule.accounts)
            sibling.command_groups.add(group)
        self.assertEqual(service.command_policy(self.session, 'whoami')[0].id, sibling.id)
        sibling.is_active = False
        sibling.save(update_fields=['is_active'])
        api = AgentComponentAPI(operation='claim')
        with patch('terminal.notifications.CommandWarningMessage.publish_async') as notify:
            for policy in ('warning', 'notify_and_warn', 'accept'):
                rule.action = policy
                rule.save(update_fields=['action'])
                action = AgentAction.objects.create(session=self.session, user=self.user, application=self.app,
                    kind='execute_command', idempotency_key=policy, request={'command': 'whoami'}, request_hash='5' * 64)
                with self.captureOnCommitCallbacks(execute=True):
                    result = api.action_operation(self.node, action.id, {'session_token': service.session_capability(self.session)})
                    repeated = api.action_operation(self.node, action.id, {'session_token': service.session_capability(self.session)})
                self.assertFalse(repeated['claimed'])
                self.assertEqual(result['claimed'], policy != 'notify_and_warn')
                if policy == 'warning':
                    self.assertEqual(result['result']['command_policy']['risk_level'], 4)
                    action.refresh_from_db()
                    service.append_event(action, {'session_token': 'receipt', 'event_id': str(uuid.uuid4()),
                        'sequence': 1, 'state': 'succeeded', 'payload': {'exit_code': 0}})
                    self.assertEqual(action.result['command_policy']['acl_id'], str(rule.id))
                elif policy == 'notify_and_warn':
                    self.assertTrue(result['result']['requires_terminal'])
                    self.assertEqual(result['status'], 'rejected')
            notify.assert_called_once()

    def test_command_context_is_rechecked_before_automatic_dispatch(self):
        from acls.models import CommandFilterACL, CommandGroup
        from terminal.api.agent import AgentComponentAPI
        asset = self.native_session()
        api = AgentComponentAPI(operation='claim')
        capability = {'session_token': service.session_capability(self.session)}

        def register(key, request):
            return AgentAction.objects.create(
                session=self.session, user=self.user, application=self.app, kind='execute_command',
                idempotency_key=key, request=request, request_hash=service.fingerprint(request), status='queued',
            )

        # These benign requests require no target execution to exercise the
        # dispatch authorization boundary, including pre-existing queued work.
        contexts = ({'cwd': '/tmp'}, {'env': {'MODE': 'read'}}, {'cwd': '/tmp', 'env': {'MODE': 'read'}})
        for index, context in enumerate(contexts):
            action = register(f'unfiltered-{index}', {'command': 'pwd', **context})
            self.assertTrue(api.action_operation(self.node, action.id, capability)['claimed'])
        queued = [register(f'filtered-{index}', {'command': 'pwd', **context}) for index, context in enumerate(contexts)]
        rule = CommandFilterACL.objects.create(name='Agent context filter', action='accept', priority=1,
            users={'type': 'ids', 'ids': [str(self.user.id)]}, assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        group = CommandGroup.objects.create(name='Agent context command', content='pwd')
        rule.command_groups.add(group)
        for action in queued:
            result = api.action_operation(self.node, action.id, capability)
            self.assertFalse(result['claimed'])
            self.assertEqual(result['status'], 'rejected')
            self.assertTrue(result['result']['requires_terminal'])
            action.refresh_from_db()
            self.assertIsNone(action.date_started)
            self.assertEqual(action.request_hash, service.fingerprint(action.request))
        for policy, command in (('accept', 'date'), ('warning', 'pwd')):
            rule.action = policy
            rule.save(update_fields=['action'])
            action = register(f'{policy}-context', {'command': command, 'env': {'MODE': 'read'}})
            self.assertFalse(api.action_operation(self.node, action.id, capability)['claimed'])
            plain = register(f'{policy}-plain', {'command': command, 'cwd': '', 'env': {}})
            self.assertTrue(api.action_operation(self.node, plain.id, capability)['claimed'])
        audited = self.audit_api('actions', {'id': str(queued[0].id)})['results'][0]
        self.assertEqual(audited['status'], 'rejected')

    def test_command_review_uses_current_workflow_without_legacy_reviewers(self):
        from acls.models import CommandFilterACL, CommandGroup
        from tickets.models import Workflow
        from tickets.tests.test_workflow import approval_definition
        from tickets.workflow.publication import publish_workflow
        asset = self.native_session()
        reviewer = User.objects.create(username='agent-workflow-reviewer')
        self.org.add_member(reviewer)
        workflow = Workflow.objects.create(name='Agent command workflow', type='command_confirm', enabled=True)
        definition = approval_definition([reviewer])
        publish_workflow(workflow, definition)
        rule = CommandFilterACL.objects.create(name='Agent workflow review', action='review', workflow=workflow,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        rule.command_groups.add(CommandGroup.objects.create(name='Agent workflow command', content='whoami'))
        action = AgentAction.objects.create(session=self.session, user=self.user, application=self.app,
            kind='execute_command', idempotency_key='workflow-review', request={'command': 'whoami'},
            request_hash='7' * 64)
        service.authorize_action(action)
        self.assertEqual(action.status, 'awaiting_approval')
        self.assertEqual(action.ticket.workflow_id, workflow.pk)
        action.ticket.approve(reviewer)
        action.refresh_from_db()
        service.authorize_action(action)
        self.assertEqual(action.status, 'queued')
        publish_workflow(workflow, definition)
        action.refresh_from_db()
        service.authorize_action(action)
        self.assertEqual(action.status, 'rejected')

    def test_final_actions_close_pending_command_reviews(self) -> None:
        from acls.models import CommandFilterACL, CommandGroup
        from terminal.api.agent import AgentComponentAPI
        asset = self.native_session()
        self.action.status = 'succeeded'
        self.action.save(update_fields=['status'])
        rule = CommandFilterACL.objects.create(name='Agent pending review', action='review', priority=1,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        rule.command_groups.add(CommandGroup.objects.create(name='Agent review command', content='whoami'))
        reviewer = User.objects.create(username='agent-pending-reviewer')
        self.org.add_member(reviewer)
        rule.reviewers.add(reviewer)
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        for outcome in ('cancel', 'expired', 'policy_changed', 'close'):
            action = AgentAction.objects.create(session=self.session, user=self.user, application=self.app,
                kind='execute_command', idempotency_key=outcome, request={'command': 'whoami'}, request_hash='6' * 64)
            service.authorize_action(action)
            ticket = action.ticket
            with self.captureOnCommitCallbacks(execute=True):
                if outcome == 'cancel':
                    AgentComponentAPI(operation='cancel').action_operation(self.node, action.id,
                        {'context_token': principal['context_token']})
                elif outcome == 'expired':
                    service.append_event(action, {'session_token': 'receipt', 'event_id': str(uuid.uuid4()),
                        'sequence': 1, 'state': 'expired', 'payload': {}})
                elif outcome == 'policy_changed':
                    rule.priority += 1
                    rule.save(update_fields=['priority'])
                    action = AgentAction.objects.get(pk=action.pk)
                    service.authorize_action(action)
                else:
                    AgentComponentAPI(operation='close').session_operation(self.node, self.session.id,
                        {'session_token': service.session_capability(self.session), 'command_amount': 0})
            ticket.refresh_from_db()
            self.assertEqual(ticket.state, 'closed', outcome)

    def test_cancelled_connection_review_remains_open_for_other_tokens(self):
        from acls.models import LoginAssetACL
        from authentication.models import ConnectionToken
        from terminal.api.agent import AgentComponentAPI
        asset, _, _ = self.handoff_asset()
        rule = LoginAssetACL.objects.create(name='Agent shared login review', action='accept', review_enabled=True,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        reviewer = User.objects.create(username='agent-shared-login-reviewer')
        self.org.add_member(reviewer)
        rule.reviewers.add(reviewer)
        token = service.create_connection_token(self.user, self.session.requested)
        self.session.connection_token = token
        self.session.save(update_fields=['connection_token'])
        service.refresh_connection_status(self.session)
        token = self.session.connection_token
        ticket = token.from_ticket
        shared = ConnectionToken.objects.get(pk=token.pk)
        shared.pk = uuid.uuid4()
        shared.save(force_insert=True)
        self.action.kind, self.action.status = 'connect_asset', 'awaiting_approval'
        self.action.save(update_fields=['kind', 'status'])
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        with self.captureOnCommitCallbacks(execute=True):
            AgentComponentAPI(operation='cancel').action_operation(self.node, self.action.id,
                {'context_token': principal['context_token']})
        ticket.refresh_from_db()
        token.refresh_from_db()
        self.assertEqual(ticket.status, 'open')
        self.assertTrue(token.acl_context['cancelled'])
        with self.captureOnCommitCallbacks(execute=True):
            service.cancel_connection_controls(shared)
        ticket.refresh_from_db()
        self.assertEqual(ticket.state, 'closed')

    def test_cancel_terminal_handoff_preserves_mcp_authorization(self) -> None:
        from django.urls import reverse

        self.native_session()
        self.action.kind, self.action.status = 'open_terminal', 'awaiting_input'
        self.action.interactive_token = service.create_connection_token(self.user, self.session.requested)
        self.action.save()
        self.client.force_login(self.user)
        url = reverse('authentication:agent-session', args=[self.session.id], query={'action': str(self.action.id)})

        response = self.client.post(url, {'operation': 'cancel_terminal'}, follow=True)
        self.assertContains(response, gettext('This terminal connection was cancelled.'), status_code=410)
        self.assertNotContains(response, '<form', status_code=410)
        self.assertEqual(self.client.post(url, {'operation': 'credentials'}).status_code, 410)
        self.action.refresh_from_db()
        self.assertEqual(self.action.status, 'cancelled')
        self.assertFalse(self.action.interactive_token.is_active)
        self.session.connection_token.refresh_from_db()
        self.assertTrue(self.session.connection_token.is_active)
        refreshed = self.client.post(reverse('authentication:oauth2-provider:token'), {
            'grant_type': 'refresh_token', 'refresh_token': self.refresh.token,
            'client_id': self.app.client_id, 'resource': self.resource,
        }, secure=True)
        self.assertEqual(refreshed.status_code, 200)
        principal = service.introspect(self.node, {'access_token': refreshed.json()['access_token'],
            'resource': self.resource, 'capabilities': self.capabilities})
        next_action = service.create_action(self.node, {'context_token': principal['context_token'],
            'session_id': str(self.session.id), 'kind': 'open_terminal', 'idempotency_key': 'next-terminal',
            'request': {}})
        self.assertContains(self.client.get(next_action['handoff_url']), 'value="cancel_terminal"')

    def test_terminal_handoff_polls_until_review_passes(self) -> None:
        from django.urls import reverse
        from acls.models import LoginAssetACL

        asset, _, _ = self.handoff_asset()
        reviewer = User.objects.create(username='handoff-reviewer')
        self.org.add_member(reviewer)
        rule = LoginAssetACL.objects.create(name='Handoff review', action='accept', review_enabled=True,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        rule.reviewers.add(reviewer)
        self.action.kind, self.action.status = 'open_terminal', 'awaiting_input'
        self.action.save(update_fields=['kind', 'status'])
        self.client.force_login(self.user)
        url = reverse('authentication:agent-session', args=[self.session.id], query={'action': str(self.action.id)})

        self.client.post(url, {'operation': 'credentials'})
        self.assertContains(self.client.get(url), f'window.location.replace("{url}")')
        self.action.refresh_from_db()
        self.action.interactive_token.from_ticket.approve(reviewer)
        ready = self.client.get(url)
        self.assertContains(ready, gettext('Continue connection'))
        self.assertNotContains(ready, 'window.location.replace')

    def test_browser_handoff_form_preserves_csrf_origin_checks(self):
        from django.conf import settings
        from django.test import Client
        from django.urls import reverse
        self.handoff_asset()
        self.action.kind, self.action.status = 'open_terminal', 'awaiting_input'
        self.action.save(update_fields=['kind', 'status'])
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        url = reverse('authentication:agent-session', args=[self.session.id]) + f'?action={self.action.id}'
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Referrer-Policy'], 'same-origin')
        self.assertEqual(response['Cache-Control'], 'no-store')
        body = {'operation': 'credentials', 'action': str(self.action.id)}
        response = client.post(url, body, HTTP_ORIGIN='http://testserver')
        self.assertIn('csrf_failure=1', response.url)
        body['csrfmiddlewaretoken'] = client.cookies[settings.CSRF_COOKIE_NAME].value
        for origin in ('null', 'https://other.example'):
            response = client.post(url, body, HTTP_ORIGIN=origin)
            self.assertIn('csrf_failure=1', response.url)
            self.action.refresh_from_db()
            self.assertIsNone(self.action.interactive_token_id)
        response = client.post(url, body, HTTP_ORIGIN='http://testserver')
        self.assertEqual(response.status_code, 302)
        self.action.refresh_from_db()
        self.assertEqual(response.url, '/luna/koko/connect?token=' + str(self.action.interactive_token_id))

    def test_browser_handoff_after_native_failure_uses_fresh_token_and_real_session(self) -> None:
        from accounts.models import Account
        from terminal.agent_views import AgentSessionView
        from terminal.api.agent import AgentComponentAPI
        from terminal.serializers import SessionSerializer
        asset, account, _ = self.handoff_asset()
        # Native exec cannot perform this interactive privilege switch. The
        # standard terminal must receive the original su-from account instead.
        asset.platform.su_enabled = True
        asset.platform.save(update_fields=['su_enabled'])
        account.su_from = Account.objects.create(name='login', username='login', asset=asset, secret='test-only-login')
        account.save(update_fields=['su_from'])
        # The original one-time connection failed and has already been cleaned
        # up. Only the bounded logical Agent session remains.
        self.session.connection_token = service.create_connection_token(self.user, self.session.requested)
        self.session.status = 'failed'
        self.session.save()
        original_token_id = self.session.connection_token_id
        self.session.connection_token.delete()
        self.session.refresh_from_db()
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        data = {'context_token': principal['context_token'], 'session_id': str(self.session.id),
                'kind': 'open_terminal', 'idempotency_key': 'human-fallback', 'request': {}}
        created = service.create_action(self.node, data)
        self.assertEqual(service.create_action(self.node, data)['id'], created['id'])
        with self.assertRaises(service.Conflict):
            service.create_action(self.node, {**data, 'kind': 'execute_command',
                'idempotency_key': 'no-native-command', 'request': {'command': 'pwd'}})
        api = AgentComponentAPI(operation='claim')
        self.assertTrue(api.action_operation(self.node, created['id'], {
            'session_token': service.session_capability(self.session),
        })['claimed'])
        self.action = AgentAction.objects.get(pk=created['id'])
        service.append_event(self.action, {'session_token': 'receipt', 'event_id': str(uuid.uuid4()),
            'sequence': 1, 'state': 'awaiting_input', 'payload': {}})
        request = RequestFactory().post('/core/auth/agent/session/', {'operation': 'credentials', 'action': str(self.action.id)})
        request.user = self.user
        response = AgentSessionView.as_view()(request, session_id=self.session.id)
        self.assertEqual(response.status_code, 302)
        self.action.refresh_from_db()
        self.assertEqual(self.action.status, 'awaiting_input')
        self.assertNotEqual(self.action.interactive_token_id, original_token_id)
        self.assertEqual(response.url, '/luna/koko/connect?token=' + str(self.action.interactive_token_id))
        from authentication.serializers import ConnectionTokenSecretSerializer
        from authentication.services.connection_token import get_connection_token_secret
        secret = get_connection_token_secret(self.action.interactive_token, ConnectionTokenSecretSerializer)
        self.assertEqual(secret['account']['su_from']['username'], 'login')
        connection = {
            'user_id': str(self.user.id), 'asset_id': str(asset.id), 'account_id': str(account.id),
            'account': 'root(root)', 'protocol': 'ssh', 'terminal': self.node, 'org_id': str(self.org.id),
            'token_id': str(self.action.interactive_token_id),
        }
        first_files = SessionSerializer().create({**connection, 'protocol': 'sftp'})
        self.assertEqual(first_files.login_from, 'AH')
        self.action.refresh_from_db()
        self.assertIsNone(self.action.interactive_session_id)
        self.assertEqual(self.action.status, 'awaiting_input')
        terminal = SessionSerializer().create(connection.copy())
        self.action.refresh_from_db()
        self.assertEqual(self.action.status, 'succeeded')
        self.assertEqual(self.action.interactive_session_id, terminal.id)
        self.assertEqual(terminal.login_from, 'AH')
        self.assertEqual(terminal.get_login_from_display(), 'Agent initiated')
        self.assertEqual(SessionSerializer().fields['login_from'].run_validation('AG'), 'AG')
        files = SessionSerializer().create({**connection, 'protocol': 'sftp'})
        self.assertEqual(files.login_from, 'AH')
        self.action.refresh_from_db()
        self.assertEqual(self.action.interactive_session_id, terminal.id)
        from django.db import transaction
        with self.assertRaises(ValidationError), transaction.atomic():
            SessionSerializer().create(connection.copy())
        web_terminal = SessionSerializer().create({
            'user_id': str(self.user.id), 'asset_id': str(asset.id), 'account_id': str(account.id),
            'account': 'root(root)', 'protocol': 'ssh', 'terminal': self.node, 'org_id': str(self.org.id),
            'login_from': 'WT',
        })
        self.assertEqual(web_terminal.login_from, 'WT')
        self.assertEqual(web_terminal.command_amount, 0)

    def test_agent_connections_reject_face_controls(self):
        from acls.models import LoginAssetACL
        asset, account, _ = self.handoff_asset()
        rule = LoginAssetACL.objects.create(name='Agent face policy', action='accept',
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        principal = service.introspect(self.node, {'access_token': self.token.token,
            'resource': self.resource, 'capabilities': self.capabilities})
        for control in ('face_verify_enabled', 'face_online_enabled'):
            rule.face_verify_enabled = control == 'face_verify_enabled'
            rule.face_online_enabled = control == 'face_online_enabled'
            rule.save()
            with self.subTest(control=control), self.assertRaises(PermissionDenied) as raised:
                service.create_session(self.node, {'context_token': principal['context_token'],
                    'asset_id': str(asset.id), 'account': str(account.id), 'protocol': 'ssh',
                    'idempotency_key': control})
            self.assertEqual(raised.exception.get_codes(), 'mcp_face_not_supported')
        from authentication.services.connection_token import ConnectionTokenService
        rule.face_verify_enabled, rule.face_online_enabled = True, False
        rule.save()
        request = RequestFactory().get('/')
        request.user = self.user
        state = ConnectionTokenService.for_request(request)._validate_acl(
            self.user, asset, account, 'web_cli', 'ssh')
        self.assertEqual(state['requirements']['face'], 'pending')

    def test_browser_connection_advances_reason_mfa_and_review(self) -> None:
        from acls.models import LoginAssetACL
        from terminal.agent_views import AgentSessionView
        asset, _, _ = self.handoff_asset()
        reviewer = User.objects.create(username='agent-browser-reviewer')
        self.org.add_member(reviewer)
        rule = LoginAssetACL.objects.create(name='Agent browser controls', action='accept',
            reason_enabled=True, mfa_enabled=True, review_enabled=True,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        rule.reviewers.add(reviewer)
        self.session.connection_token = service.create_connection_token(self.user, self.session.requested)
        self.session.save(update_fields=['connection_token'])
        self.action.kind, self.action.status = 'connect_asset', 'awaiting_approval'
        self.action.save(update_fields=['kind', 'status'])
        initial = service.session_data(self.session)
        self.assertEqual(initial['authorization_url'], f'/core/auth/agent/session/{self.session.id}/')
        self.assertFalse(initial.get('ticket_url'))
        view = AgentSessionView.as_view()

        def request(method='get', data=None):
            req = getattr(RequestFactory(), method)('/core/auth/agent/session/', data or {})
            req.user, req.session = self.user, {}
            return view(req, session_id=self.session.id)

        response = request('post', {'step': 'reason', 'reason': 'Investigate the asset'})
        self.assertContains(response, 'name="mfa_code"')
        with patch('authentication.services.connection_acl.check_mfa') as verify:
            response = request('post', {'step': 'mfa', 'mfa_type': 'otp', 'mfa_code': ''})
            self.assertContains(response, gettext('Please enter MFA code'))
            verify.assert_not_called()
            verify.side_effect = ValidationError('Invalid MFA code')
            response = request('post', {'step': 'mfa', 'mfa_type': 'otp', 'mfa_code': 'invalid'})
            self.assertContains(response, 'Invalid MFA code')
            self.assertContains(response, 'name="mfa_code"')
            verify.reset_mock()
            verify.side_effect = None
            response = request('post', {'step': 'mfa', 'mfa_type': 'otp', 'mfa_code': '123456'})
            verify.assert_called_once()
        self.assertContains(response, 'This page refreshes automatically')
        request()
        self.session.refresh_from_db()
        pending = service.session_data(self.session)
        ticket_url = f'/ui/#/tickets/tickets/{self.session.connection_token.from_ticket_id}?type=login_asset_confirm'
        self.assertEqual(pending['ticket_url'], ticket_url)
        self.assertNotIn('authorization_url', pending)
        other = RequestFactory().get(initial['authorization_url'])
        other.user = reviewer
        with self.assertRaises(Http404):
            view(other, session_id=self.session.id)
        self.session.connection_token.from_ticket.approve(reviewer)
        response = request()
        self.assertContains(response, 'Authorization completed')
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, 'ready')
        self.session.connection_token.expire()
        self.session.credentials_released = True
        self.session.save(update_fields=['credentials_released'])
        self.action.status = 'succeeded'
        self.action.save(update_fields=['status'])
        self.assertContains(request(), 'Connected to the asset')

    def test_connection_ticket_link_survives_multiple_approval_levels(self) -> None:
        from acls.models import LoginAssetACL
        from terminal import agent_queries
        from terminal.api.agent import AgentComponentAPI
        from tickets.models import Workflow
        from tickets.tests.test_workflow import approval_definition
        from tickets.workflow.publication import publish_workflow

        asset, account, _ = self.handoff_asset()
        reviewer = User.objects.create(username='agent-login-reviewer')
        self.org.add_member(reviewer)
        workflow = Workflow.objects.create(name='Agent login workflow', type='login_asset_confirm', enabled=True)
        definition = approval_definition([reviewer], levels=2)
        definition['nodes'][2]['config']['approvers']['value'] = [str(self.auditor.pk)]
        publish_workflow(workflow, definition)
        LoginAssetACL.objects.create(name='Agent login review', action='accept', review_enabled=True,
            workflow=workflow, users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        principal = service.introspect(self.node, {
            'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities,
        })
        created = service.create_session(self.node, {
            'context_token': principal['context_token'], 'asset_id': str(asset.id), 'account': str(account.id),
            'protocol': 'ssh', 'idempotency_key': 'multilevel-review',
        })
        self.assertNotIn('ticket_url', created)
        self.assertNotIn('authorization_url', created)
        session = AgentSession.objects.get(pk=created['id'])
        service.refresh_connection_status(session)
        ticket = session.connection_token.from_ticket
        ticket_url = f'/ui/#/tickets/tickets/{ticket.pk}?type=login_asset_confirm'
        first_level = service.session_data(session)
        ticket.approve(reviewer)
        service.refresh_connection_status(session)
        self.assertTrue(ticket.has_current_assignee(self.auditor))
        query = {'context_token': principal['context_token'], 'session_id': created['id']}
        page = agent_queries.query(self.node, 'sessions/list', {'context_token': principal['context_token']})
        for result in (
            first_level, service.session_data(session),
            next(row for row in page['results'] if row['session_id'] == created['id']),
            agent_queries.query(self.node, 'sessions/get', query),
            agent_queries.query(self.node, 'actions/list', query)['results'][0],
            AgentComponentAPI(operation='get').action_operation(
                self.node, created['action_id'], {'context_token': principal['context_token']},
            ),
        ):
            self.assertEqual(result['ticket_url'], ticket_url)
            self.assertNotIn('authorization_url', result)
        ticket.approve(self.auditor)
        session.refresh_from_db()
        service.refresh_connection_status(session)
        self.assertEqual(session.status, 'ready')
        self.assertNotIn('ticket_url', service.session_data(session))

    def test_browser_failed_connection_hides_pending_controls(self):
        from acls.models import LoginAssetACL
        from terminal.agent_views import AgentSessionView
        asset, _, _ = self.handoff_asset()
        LoginAssetACL.objects.create(name='Agent cancelled MFA', action='accept', mfa_enabled=True,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        self.session.connection_token = service.create_connection_token(self.user, self.session.requested)
        self.session.save(update_fields=['connection_token'])
        service.cancel_connection_controls(self.session.connection_token)
        self.action.kind, self.action.status = 'connect_asset', 'failed'
        self.action.result = {'error': 'Asset connection timed out'}
        self.action.save(update_fields=['kind', 'status', 'result'])
        request = RequestFactory().post('/core/auth/agent/session/',
            {'step': 'mfa', 'mfa_type': 'otp', 'mfa_code': '123456'})
        request.user, request.session = self.user, {}
        with patch('authentication.services.connection_acl.check_mfa') as verify:
            response = AgentSessionView.as_view()(request, session_id=self.session.id)
            verify.assert_not_called()
        self.assertContains(response, 'Asset connection timed out')
        self.assertNotContains(response, 'name="mfa_code"')

    def test_handoff_rechecks_permission_grant_and_logical_session_lifetime(self):
        _, _, permission = self.handoff_asset()
        self.action.kind, self.action.status = 'open_terminal', 'accepted'
        self.action.save(update_fields=['kind', 'status'])
        service.check_handoff_authority(self.session)
        permission.is_active = False
        permission.save(update_fields=['is_active'])
        with self.assertRaises(PermissionDenied):
            service.authorize_action(self.action)
        permission.is_active = True
        permission.save(update_fields=['is_active'])
        for field in ('date_closed', 'date_expires'):
            original = getattr(self.session, field)
            setattr(self.session, field, timezone.now() - timedelta(seconds=1))
            with self.assertRaises(PermissionDenied):
                service.check_handoff_authority(self.session)
            setattr(self.session, field, original)
        self.refresh.revoke()
        with self.assertRaises(PermissionDenied):
            service.check_handoff_authority(self.session)

    def test_shared_connection_service_keeps_web_creation_and_acl_initialization(self):
        from acls.models import LoginAssetACL
        from authentication.api.connection_token import ConnectionTokenViewSet
        from authentication.models import ConnectionToken
        from rest_framework.test import APIRequestFactory, force_authenticate
        asset, account, _ = self.handoff_asset()
        LoginAssetACL.objects.create(name='Agent shared reason', action='accept', reason_enabled=True,
            users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        request = APIRequestFactory().post('/api/v1/authentication/connection-token/?acl_stepwise=1', {
            'asset': str(asset.id), 'account': str(account.id), 'protocol': 'ssh', 'connect_method': 'web_cli',
        }, format='json')
        force_authenticate(request, user=self.user)
        response = ConnectionTokenViewSet.as_view({'post': 'create'}, permission_classes=[])(request)
        self.assertEqual(response.status_code, 201, response.data)
        web = ConnectionToken.objects.get(pk=response.data['id'])
        agent = service.create_connection_token(self.user, self.session.requested)
        self.assertEqual(web.acl_context['requirements'], {'reason': 'pending'})
        for field in ('user_id', 'asset_id', 'account', 'protocol', 'connect_options', 'acl_context', 'is_active'):
            self.assertEqual(getattr(web, field), getattr(agent, field), field)

    @override_settings(TRUSTED_IP_VERIFY_ENABLED=True)
    def test_component_source_ip_reaches_login_policy_with_signed_ip_mode(self):
        from acls.models import LoginAssetACL
        asset, _, _ = self.handoff_asset()
        LoginAssetACL.objects.create(name='Agent verified source', action='accept', reason_enabled=True,
            rules={'ip_group': ['192.0.2.12']}, users={'type': 'ids', 'ids': [str(self.user.id)]},
            assets={'type': 'ids', 'ids': [str(asset.id)]}, accounts=['root'])
        token = service.create_connection_token(self.user, {**self.session.requested, 'remote_addr': '192.0.2.12'})
        self.assertEqual(token.remote_addr, '192.0.2.12')
        self.assertEqual(token.acl_context['requirements'], {'reason': 'pending'})
        with self.assertRaises(ValidationError):
            service.create_connection_token(self.user, {**self.session.requested, 'remote_addr': '192.0.2.12, 127.0.0.1'})

    def test_audit_requires_explicit_permission_even_for_the_owner(self):
        from terminal.api.agent import AgentComponentAPI
        principal = service.introspect(self.node, {'access_token': self.token.token,
            'resource': self.resource, 'capabilities': self.capabilities})
        for kind, item in (('sessions', self.session), ('actions', self.action)):
            self.audit_api(kind, user=self.user, status=403)
            self.audit_api(kind, user=self.user, object_id=item.id, status=403)
        # Runtime polling needs OAuth ownership, without granting audit browsing.
        action = AgentComponentAPI(operation='get').action_operation(
            self.node, self.action.id, {'context_token': principal['context_token']},
        )
        self.assertEqual(action['id'], str(self.action.id))
        self.assertNotIn('audit_url', action)

    def test_session_and_action_audit_permissions_are_independent(self):
        from rbac.models import Role, Permission
        from terminal.models import Session
        terminal = Session.objects.create(terminal=self.node)
        self.action.interactive_session = terminal
        self.action.save(update_fields=['interactive_session'])
        for kind, codename, item, other in (
            ('sessions', 'view_agentsession', self.session, self.action),
            ('actions', 'view_agentaction', self.action, self.session),
        ):
            with self.subTest(kind=kind):
                reader = User.objects.create(username='agent-reader-' + kind)
                role = Role.objects.create(name='Agent reader ' + kind, scope='org')
                role.permissions.add(Permission.objects.get(content_type__app_label='terminal', codename=codename))
                self.org.add_member(reader, role=role)
                data = self.audit_api(kind, user=reader, object_id=item.id)
                other_kind = 'actions' if kind == 'sessions' else 'sessions'
                self.audit_api(other_kind, user=reader, object_id=other.id, status=403)
                if kind == 'sessions':
                    self.assertNotIn('actions', data)
                    self.assertNotIn('result', data)
                else:
                    self.assertEqual(data['terminal_session_id'], str(terminal.id))
                    self.assertEqual(data['asset_id'], self.session.requested['asset_id'])
                    self.assertIn('events', data)

    def test_old_audit_pages_are_removed_and_expired_handoffs_hide_details(self):
        from django.urls import resolve, Resolver404
        from terminal.agent_views import AgentSessionView
        for path in ('sessions/', 'actions/', f'sessions/{self.session.id}/', f'actions/{self.action.id}/'):
            with self.assertRaises(Resolver404):
                resolve('/core/auth/agent/audit/' + path)
        self.handoff_asset()
        self.action.kind, self.action.status = 'open_terminal', 'succeeded'
        self.action.save(update_fields=['kind', 'status'])
        request = RequestFactory().get('/core/auth/agent/session/', {'action': str(self.action.id)})
        request.user, request.session = self.user, {}
        response = AgentSessionView.as_view()(request, session_id=self.session.id)
        self.assertNotContains(response, self.session.requested['asset_id'], status_code=410)
        self.session.date_expires = timezone.now() - timedelta(seconds=1)
        self.session.save(update_fields=['date_expires'])
        request = RequestFactory().get('/core/auth/agent/session/')
        request.user, request.session = self.user, {}
        response = AgentSessionView.as_view()(request, session_id=self.session.id)
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, self.session.requested['asset_id'], status_code=403)
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_manual_credentials_are_completed_only_by_browser_owner(self):
        from assets.models import Asset, Platform
        from perms.models import AssetPermission
        from terminal.agent_views import AgentSessionView
        platform = Platform.objects.create(name='Agent manual Linux', category='host', type='linux')
        platform.protocols.create(name='ssh', port=22)
        asset = Asset.objects.create(name='Agent manual asset', address='192.0.2.3', platform=platform)
        asset.protocols.create(name='ssh', port=22)
        permission = AssetPermission.objects.create(name='Agent manual access', accounts=['@INPUT'], protocols=['ssh'])
        permission.users.add(self.user)
        permission.assets.add(asset)
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        result = service.create_session(self.node, {'context_token': principal['context_token'],
            'asset_id': str(asset.id), 'account': '@INPUT', 'protocol': 'ssh', 'idempotency_key': 'manual'})
        session = AgentSession.objects.get(pk=result['id'])
        self.assertIsNone(session.connection_token_id)
        request = RequestFactory().post('/core/auth/agent/session/', {
            'operation': 'credentials', 'input_username': 'manual', 'input_secret': 'private-to-core',
            'input_secret_type': 'password',
        })
        request.user, request.session = self.user, {}
        response = AgentSessionView.as_view()(request, session_id=session.id)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'private-to-core')
        session.refresh_from_db()
        self.assertEqual(session.status, 'ready')
        self.assertEqual(session.connection_token.input_username, 'manual')
        self.assertEqual(session.connection_token.input_secret, 'private-to-core')

    def test_audit_lists_are_paginated_without_embedding_action_output(self):
        AgentAction.objects.bulk_create([
            AgentAction(session=self.session, user=self.user, application=self.app, kind='file_read',
                        idempotency_key=f'page-{index}', request_hash='4' * 64)
            for index in range(101)
        ])
        first = self.audit_api('actions')
        self.assertEqual(len(first['results']), 100)
        self.assertEqual(first['count'], 102)
        self.assertEqual(first['next_offset'], 100)
        self.assertEqual(len(self.audit_api('actions', {'limit': 10000})['results']), 100)
        second = self.audit_api('actions', {'offset': 100})
        self.assertEqual(len(second['results']), 2)
        self.assertIsNone(second['next_offset'])
        self.assertFalse({item['id'] for item in first['results']} & {item['id'] for item in second['results']})
        session_page = self.audit_api('sessions', object_id=self.session.id)
        self.assertNotIn('actions', session_page)
        for offset in ('invalid', -1, 10000001):
            self.audit_api('actions', {'offset': offset}, status=400)

    def audit_api(self, kind, params=None, method='get', *, user=None, object_id=None, status=200):
        from django.db import transaction
        from rest_framework.test import APIRequestFactory, force_authenticate
        from terminal.api.agent import AgentAuditAPI
        request = getattr(APIRequestFactory(), method)(
            f'/api/v1/terminal/agent/audit/{kind}/', params or {},
        )
        force_authenticate(request, user or self.auditor)
        with transaction.atomic():
            response = AgentAuditAPI.as_view(kind=kind)(request, object_id=object_id)
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def test_audit_metadata_exposes_search_filters_and_sorting(self) -> None:
        for kind, statuses in (
            ('sessions', AgentSessionStatus.values), ('actions', AgentActionStatus.values),
        ):
            data = self.audit_api(kind, method='options')
            self.assertIn('status', data['filters'])
            self.assertIn('account', data['filters'])
            self.assertIn('icontains_any', data['filters']['account']['operators'])
            self.assertEqual([item['value'] for item in data['filters']['status']['choices']], statuses)
            self.assertEqual(data['search']['param'], 'search')
            self.assertEqual('command' in data['filters'], kind == 'actions')
            self.assertEqual('command' in data['actions']['GET'], kind == 'actions')
            self.assertIn('date_created', [field['name'] for field in data['ordering']['fields']])
            for field in ('asset_name', 'asset_address', 'account_name'):
                self.assertIn(field, data['actions']['GET'])
                self.assertEqual(field in data['filters'], kind == 'sessions')
            self.assertNotIn('capability', data['actions']['GET'])
        self.assertIn('kind', data['filters'])
        self.assertIn('session_id', data['filters'])
        self.assertTrue(data['filters']['command']['custom'])
        self.assertEqual(data['filters']['command']['operators'], ['icontains'])
        self.assertEqual([item['value'] for item in data['filters']['kind']['choices']], AgentActionKind.values)
        self.assertEqual(set(AgentActionKind.values), service.ACTION_KINDS | {'connect_asset'})

    def test_session_captures_target_display_without_changing_idempotency(self):
        from accounts.models import Account
        from assets.models import Asset
        asset, account, _ = self.handoff_asset()
        expected = {
            'asset_name': asset.name, 'asset_address': asset.address, 'account_name': account.name,
        }
        principal = service.introspect(self.node, {
            'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities,
        })
        body = {
            'context_token': principal['context_token'], 'asset_id': str(asset.pk),
            'account': str(account.pk), 'protocol': 'ssh', 'idempotency_key': 'display-snapshot',
        }
        created = service.create_session(self.node, body)
        Asset.objects.filter(pk=asset.pk).update(name='Renamed asset', address='192.0.2.9')
        Account.objects.filter(pk=account.pk).update(name='Renamed account')
        self.assertEqual(service.create_session(self.node, body)['id'], created['id'])
        for kind, identifier in (('sessions', created['id']), ('actions', created['action_id'])):
            for data in (
                self.audit_api(kind)['results'][0],
                self.audit_api(kind, object_id=identifier),
            ):
                self.assertEqual({key: data[key] for key in expected}, expected)
                self.assertEqual(data['account'], str(account.pk))
                self.assertEqual(data['asset_id'], str(asset.pk))

    def test_session_captures_virtual_account_name(self):
        from accounts.const import AliasAccount
        asset, _, permission = self.handoff_asset()
        permission.accounts = [AliasAccount.INPUT.value]
        permission.save(update_fields=['accounts'])
        principal = service.introspect(self.node, {
            'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities,
        })
        with override('zh'):
            created = service.create_session(self.node, {
                'context_token': principal['context_token'], 'asset_id': str(asset.pk),
                'account': AliasAccount.INPUT.value, 'protocol': 'ssh', 'idempotency_key': 'virtual-display',
            })
            session = AgentSession.objects.get(pk=created['id'])
            self.assertEqual(session.requested['account_name'], str(AliasAccount.INPUT.label))

    def test_audit_target_displays_use_only_recorded_data(self):
        from terminal.api.agent import AgentAuditAPI
        for recorded in ({}, {
            'asset_name': 'Recorded asset', 'asset_address': '192.0.2.2', 'account_name': 'Recorded account',
        }):
            self.session.requested.update(recorded)
            for item in (self.session, self.action):
                with self.assertNumQueries(0):
                    data = AgentAuditAPI.serialize(item)
                for key in ('asset_name', 'asset_address', 'account_name'):
                    self.assertEqual(data[key], recorded.get(key, ''))

    def test_audit_labels_follow_the_language_without_changing_enum_values(self):
        from terminal.api.agent import AgentAuditAPI
        self.session.status = 'closed'
        self.action.kind, self.action.status = 'execute_command', 'succeeded'
        with override('zh'):
            session = AgentAuditAPI.serialize(self.session)
            action = AgentAuditAPI.serialize(self.action)
            self.assertEqual((session['status'], session['status_display']), ('closed', '已关闭'))
            self.assertEqual((action['status'], action['status_display']), ('succeeded', '成功'))
            self.assertEqual((action['kind'], action['kind_display']), ('execute_command', '执行命令'))
            for kind in ('sessions', 'actions'):
                filters = self.audit_api(kind, method='options')['filters']
                statuses = {choice['value']: choice['label'] for choice in filters['status']['choices']}
                self.assertEqual(statuses['awaiting_approval'], '等待审批')
                self.assertEqual(statuses['rejected'], '已拒绝')
            self.assertEqual(statuses['expired'], '已过期')
            operations = {choice['value']: choice['label'] for choice in filters['kind']['choices']}
            self.assertEqual(operations['execute_command'], action['kind_display'])
        with override('en'):
            action = AgentAuditAPI.serialize(self.action)
            self.assertEqual(action['kind_display'], 'Execute command')
            self.assertEqual(action['status_display'], 'Succeeded')

    def test_audit_action_queries_filter_before_ordering_and_pagination(self):
        older = timezone.now() - timedelta(days=2)
        match = AgentAction.objects.create(
            session=self.session, user=self.user, application=self.app, kind='file_read',
            idempotency_key='audit-match', request_hash='2' * 64, status='succeeded', date_created=older,
        )
        AgentAction.objects.create(
            session=self.session, user=self.user, application=self.app, kind='execute_command',
            idempotency_key='audit-other-kind', request_hash='3' * 64, status='succeeded',
        )
        params = {
            'kind': 'file_read', 'status__in': 'dispatching,succeeded',
            'account__icontains_any': 'oot,deploy', 'protocol__in': 'ssh,sftp',
            'user_display__icontains': self.user.username, 'search': self.app.client_id,
            'session_id': str(self.session.id), 'order': 'date_created', 'limit': 1,
        }
        first = self.audit_api('actions', params)
        self.assertEqual(first['count'], 2)
        self.assertEqual([item['id'] for item in first['results']], [str(match.id)])
        self.assertEqual(first['next_offset'], 1)
        second = self.audit_api('actions', {**params, 'offset': 1})
        self.assertEqual([item['id'] for item in second['results']], [str(self.action.id)])
        self.assertIsNone(second['next_offset'])
        by_date = self.audit_api('actions', {**params, 'date_to': older.isoformat()})
        self.assertEqual(by_date['count'], 1)
        by_search = self.audit_api('actions', {'search': 'execute_command'})
        self.assertEqual(by_search['count'], 1)

    def test_audit_command_search_requires_one_session(self) -> None:
        session_id = str(self.session.id)
        for params in (
            {}, {'session_id': ''}, {'session_id': 'invalid'}, {'session_id__in': session_id},
            {'session_id': [session_id, str(uuid.uuid4())]},
        ):
            self.audit_api('actions', {**params, 'command': 'select'}, status=400)

    def test_audit_command_search_matches_only_command_text_in_session(self) -> None:
        text = 'id, name FROM audit_log | head'
        match = AgentAction.objects.create(
            session=self.session, user=self.user, application=self.app, kind='execute_command',
            idempotency_key='match', request_hash='2' * 64, request={'command': f'SELECT {text}'},
        )
        AgentAction.objects.create(
            session=self.session, user=self.user, application=self.app, kind='execute_command',
            idempotency_key='other', request_hash='3' * 64,
            request={'command': 'SELECT 1', 'env': {'NOTE': text}}, result={'message': text},
        )
        params = {'command': text.lower(), 'session_id': str(self.session.id)}
        data = self.audit_api('actions', params)
        self.assertEqual([item['id'] for item in data['results']], [str(match.id)])
        self.assertNotIn('request', data['results'][0])
        self.assertEqual(self.audit_api('actions', {**params, 'session_id': str(uuid.uuid4())})['count'], 0)
        self.assertEqual(self.audit_api('actions', {'search': 'audit_log'})['count'], 0)

    def test_audit_command_column_requires_an_explicit_single_session(self) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        command = 'SELECT id, name FROM audit_log | head'
        action = AgentAction.objects.create(
            session=self.session, user=self.user, application=self.app, kind='execute_command',
            idempotency_key='display-command', request_hash='2' * 64,
            request={'command': command, 'env': {'NOTE': 'context'}, 'cwd': '/tmp'},
        )
        session_id = str(self.session.id)
        for params in (
            {}, {'include_command': '1'},
            {'include_command': '1', 'session_id': ''},
            {'include_command': '1', 'session_id': [session_id, session_id]},
            {'include_command': '1', 'session_id__in': session_id},
        ):
            rows = self.audit_api('actions', params)['results']
            self.assertTrue(all('command' not in row for row in rows))

        with CaptureQueriesContext(connection) as baseline:
            plain = self.audit_api('actions', {'session_id': session_id})
        self.assertTrue(all('command' not in row for row in plain['results']))
        scoped = {'session_id': session_id, 'include_command': '1'}
        with self.assertNumQueries(len(baseline)):
            rows = {row['id']: row for row in self.audit_api('actions', scoped)['results']}
        self.assertEqual(rows[str(action.id)]['command'], command)
        self.assertNotIn('command', rows[str(self.action.id)])
        self.assertFalse({'request', 'env', 'cwd', 'events'} & rows[str(action.id)].keys())
        matches = self.audit_api('actions', {**scoped, 'command': 'select'})['results']
        self.assertEqual([row['command'] for row in matches], [command])

    def test_audit_session_search_uses_recorded_names_and_address(self) -> None:
        self.session.requested.update(
            asset_name='Production host', asset_address='192.0.2.10',
            account=str(uuid.uuid4()), account_name='Deploy user',
        )
        self.session.save(update_fields=['requested'])
        for field, value, part in (
            ('user_display', self.session.user_display, self.user.username),
            ('asset_name', 'Production host', 'prod'),
            ('asset_address', '192.0.2.10', '192.0.2'),
            ('account_name', 'Deploy user', 'deploy'),
        ):
            with self.subTest(field=field):
                self.assertEqual(self.audit_api('sessions', {field: value})['count'], 1)
                self.assertEqual(self.audit_api('sessions', {field: part})['count'], 0)
                self.assertEqual(self.audit_api('sessions', {f'{field}__icontains': part})['count'], 1)
                self.assertEqual(self.audit_api('sessions', {f'{field}__icontains': 'missing'})['count'], 0)
                self.assertEqual(self.audit_api('sessions', {'search': part})['count'], 1)

    def test_audit_session_queries_filter_requested_fields_and_dates(self):
        older = timezone.now() - timedelta(days=2)
        session = AgentSession.objects.create(
            user=self.user, application=self.app, terminal=self.node, resource=self.resource,
            idempotency_key='audit-sftp', request_hash='5' * 64, status='closed',
            requested={'asset_id': str(uuid.uuid4()), 'protocol': 'sftp', 'execution_mode': 'files', 'account': 'deploy'},
            date_created=older, date_expires=older + timedelta(hours=1),
        )
        params = {
            'protocol__in': 'sftp', 'account__icontains_any': 'deploy,root', 'status': 'closed',
            'asset_id': session.requested['asset_id'], 'search': 'deploy',
            'date_to': older.isoformat(), 'order': 'account', 'limit': 15,
        }
        data = self.audit_api('sessions', params)
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['results'][0]['id'], str(session.id))
        self.assertEqual(self.audit_api('sessions', {**params, 'date_from': timezone.now().isoformat()})['count'], 0)

    def test_auditors_see_other_owners_only_in_their_authorized_organization(self):
        other = User.objects.create(username='agent-audit-other')
        self.org.add_member(other)
        session = AgentSession.objects.create(
            user=other, application=self.app, terminal=self.node, resource=self.resource,
            idempotency_key='audit-other-owner', request_hash='6' * 64,
            date_expires=timezone.now() + timedelta(hours=1),
        )
        AgentAction.objects.create(
            session=session, user=other, application=self.app, kind='file_read',
            idempotency_key='audit-other-owner', request_hash='7' * 64,
        )
        self.assertEqual(self.audit_api('sessions', {'id': str(session.id)})['count'], 1)
        self.assertEqual(self.audit_api('actions', {'session_id': str(session.id)})['count'], 1)
        other_org = Organization.objects.create(name='Agent audit other organization')
        with tmp_to_org(other_org):
            foreign = AgentSession.objects.create(
                user=self.user, application=self.app, terminal=self.node, resource=self.resource,
                idempotency_key='audit-other-org', request_hash='8' * 64,
                date_expires=timezone.now() + timedelta(hours=1),
            )
        self.assertEqual(self.audit_api('sessions', {'id': str(foreign.id)})['count'], 0)
        other_org.add_member(self.auditor)
        with tmp_to_org(other_org):
            self.audit_api('sessions', user=self.auditor, status=403)
        from orgs.utils import tmp_to_root_org
        # Root selection must still filter by audit grants, not org membership.
        with tmp_to_root_org(), override_settings(XPACK_ENABLED=True), patch.object(self.auditor, 'has_perm', return_value=True):
            visible = service.audit_queryset(self.auditor, AgentSession)
            self.assertTrue(visible.filter(pk=self.session.id).exists())
            self.assertFalse(visible.filter(pk=foreign.id).exists())

    def test_access_only_authorization_expires_without_refresh_family(self):
        self.refresh.delete()
        self.session.oauth_family = None
        self.session.save(update_fields=['oauth_family'])
        self.token.expires = timezone.now() - timedelta(seconds=1)
        self.token.save(update_fields=['expires'])
        with self.assertRaises(PermissionDenied):
            service.check_session_authority(self.session, connection=False)

    def test_asset_account_pages_include_all_authorized_accounts_with_bounded_output(self):
        from accounts.models import Account
        from assets.models import Asset, Platform
        from perms.models import AssetPermission
        from terminal.api.agent import AgentComponentAPI
        platform = Platform.objects.create(name='Agent account page Linux', category='host', type='linux')
        platform.protocols.create(name='ssh', port=22)
        asset = Asset.objects.create(name='Agent account page asset', address='192.0.2.4', platform=platform)
        asset.protocols.create(name='ssh', port=22)
        accounts = Account.objects.bulk_create([
            Account(name=f'account-{i:03}', username=f'account-{i:03}', asset=asset) for i in range(101)
        ])
        permission = AssetPermission.objects.create(name='Agent account page access', accounts=['@ALL', '@INPUT'], protocols=['ssh'])
        permission.users.add(self.user)
        permission.assets.add(asset)
        principal = service.introspect(self.node, {'access_token': self.token.token, 'resource': self.resource, 'capabilities': self.capabilities})
        body = {'context_token': principal['context_token'], 'asset_id': str(asset.id)}
        first = AgentComponentAPI.assets(self.node, body)['results'][0]
        self.assertEqual(len(first['accounts']), 100)
        second = AgentComponentAPI.assets(self.node, {**body, 'account_offset': first['accounts_next_offset']})['results'][0]
        self.assertEqual(len(second['accounts']), 2)
        self.assertIsNone(second['accounts_next_offset'])
        returned = [item['id'] for item in first['accounts'] + second['accounts']]
        self.assertEqual(set(returned), {str(account.id) for account in accounts} | {'@INPUT'})
        self.assertEqual(len(returned), len(set(returned)))
        self.assertEqual(AgentComponentAPI.assets(self.node, {**body, 'asset_id': str(uuid.uuid4())})['results'], [])
