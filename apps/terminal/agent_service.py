"""Core-owned authorization and state transitions for the Agent executor.

OAuth tokens grant only component introspection and their own subject lookup.
Signed context and session capabilities are bound to the registered execution node.
They never replace the user's asset permission and connection ACL checks.
"""
import hashlib
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext_lazy as _, gettext_noop
from oauth2_provider.models import get_access_token_model, get_refresh_token_model
from rest_framework.exceptions import PermissionDenied, ValidationError, APIException

from orgs.models import Organization
from orgs.utils import get_current_org, tmp_to_org, tmp_to_root_org
from terminal.agent_policy import (
    ACTION_POLICIES,
    allowed_actions,
    context_protocols,
    execution_mode,
    node_capabilities,
)
from terminal.const import AgentActionStatus
from terminal.models import (
    AgentApplication,
    AgentOAuthBinding,
    AgentSession,
    AgentAction,
    AgentEvent,
)
from tickets.const import TICKET_DETAIL_URL, TicketType
from users.models import User

SCOPE = 'agent:access'
CONTEXT_SALT = 'jumpserver.agent.context.v1'
SESSION_SALT = 'jumpserver.agent.session.v1'
CONTEXT_TTL = 300
RESULT_TTL = timedelta(minutes=15)
FINAL_STATES = frozenset((
    AgentActionStatus.succeeded, AgentActionStatus.failed, AgentActionStatus.rejected,
    AgentActionStatus.expired, AgentActionStatus.cancelled, AgentActionStatus.unknown,
))
ACTION_KINDS = frozenset(ACTION_POLICIES)


class Conflict(APIException):
    status_code = 409
    default_code = 'agent_conflict'


class ResultExpired(APIException):
    status_code = 410
    default_code = 'result_expired'
    default_detail = 'Operation result has expired. Do not repeat the operation.'


class MCPDisabled(APIException):
    status_code = 503
    default_code = 'mcp_disabled'
    default_detail = 'MCP access is disabled.'


def check_mcp_enabled():
    if not settings.MCP_ENABLED:
        raise MCPDisabled()


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    )


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def require_keys(data, allowed, required=()):
    if not isinstance(data, dict) or set(data) - set(allowed):
        raise ValidationError('Unknown or invalid request fields')
    if any(key not in data for key in required):
        raise ValidationError('Missing required request fields')


def text_field(value, name, maximum=128, empty=False):
    if not isinstance(value, str) or len(value) > maximum or ('\x00' in value):
        raise ValidationError({name: 'Invalid value'})
    if not empty and not value.strip():
        raise ValidationError({name: 'This field is required'})
    return value


def identifier(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError('Invalid identifier') from exc


def integer(value, name, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValidationError({name: f'Expected an integer from {minimum} to {maximum}'})
    return value


def available_agent_organizations(user):
    organizations = Organization.objects.exclude(
        id__in=(Organization.ROOT_ID, Organization.SYSTEM_ID)
    )
    if not user.is_valid:
        return organizations.none()
    if not user.is_superuser:
        organizations = organizations.filter(members=user)
    return organizations.distinct().order_by('name', 'id')


def check_agent_organization(user, org_id):
    org_id = str(identifier(org_id))
    if not available_agent_organizations(user).filter(pk=org_id).exists():
        raise PermissionDenied('Organization is not available to this user')
    return org_id


def check_agent_scope(user):
    if not available_agent_organizations(user).exists():
        raise PermissionDenied('No authorized organizations are available')


def authorized_agent_org_ids(user):
    # SQL UUID casts omit hyphens on MySQL; org_id stores the canonical form.
    return [
        str(org_id)
        for org_id in available_agent_organizations(user).values_list('id', flat=True)
    ]


def token_authorization_binding(token, refresh=None):
    bindings = AgentOAuthBinding.objects.filter(
        user_id=token.user_id, application_id=token.application_id
    )
    binding = bindings.filter(access_token=token).first()
    if binding:
        return binding
    if refresh and refresh.token_family:
        return bindings.filter(refresh_family=refresh.token_family).first()
    return None


def agent_token_authority(raw, resource):
    """Validate current MCP token authority for component introspection."""
    from authentication.services.agent_clients import has_other_agent_authorizations

    raw = text_field(raw, 'access_token', 8192)
    token = get_access_token_model().objects.select_related('user', 'application').filter(
        token_checksum=hashlib.sha256(raw.encode()).hexdigest(),
    ).first()
    if not token or not token.is_valid([SCOPE]) or not token.user or not token.user.is_valid:
        raise PermissionDenied('Invalid or expired MCP token', code='invalid_token')
    resource = text_field(resource, 'resource', 512)
    registration = AgentApplication.objects.filter(application=token.application).first()
    if not registration or registration.resource != resource or token.resource != [resource]:
        raise PermissionDenied('Token is not issued for this MCP resource', code='invalid_token')
    refresh = get_refresh_token_model().objects.filter(access_token=token).first()
    binding = token_authorization_binding(token, refresh)
    if not binding or binding.expires_at <= timezone.now():
        raise PermissionDenied('OAuth authorization expired or has no subject binding')
    if has_other_agent_authorizations(token.user_id, token.application_id):
        raise PermissionDenied('OAuth authorization conflicts with another user')
    check_agent_scope(token.user)
    if refresh and refresh.revoked is not None:
        raise PermissionDenied('OAuth authorization revoked')
    return token, refresh, binding.expires_at


def introspect(node, data):
    check_mcp_enabled()
    require_keys(
        data,
        ('access_token', 'resource', 'capabilities'),
        ('access_token', 'resource', 'capabilities'),
    )
    token, refresh, authorization_expires = agent_token_authority(data['access_token'], data['resource'])
    resource = token.resource[0]
    payload = {
        'user_id': str(token.user_id),
        'application_id': token.application_id,
        'client_id': token.application.client_id,
        'all_organizations': True,
        'token_id': token.pk,
        'family': str(refresh.token_family) if refresh and refresh.token_family else '',
        'node_id': str(node.id),
        'resource': resource,
        'capabilities': node_capabilities(data['capabilities']),
    }
    expires = min(token.expires, authorization_expires, timezone.now() + timedelta(seconds=CONTEXT_TTL))
    payload['expires'] = expires.timestamp()
    return {
        'user_id': payload['user_id'], 'client_id': payload['client_id'],
        'all_organizations': payload['all_organizations'],
        'resource': resource, 'scopes': [SCOPE], 'expires_at': expires.isoformat(),
        'context_token': signing.dumps(payload, salt=CONTEXT_SALT),
    }


def context_identity(node, value):
    # Recheck contexts issued before disabling, without blocking accepted work
    # or evidence delivery authorized by a component's session capability.
    check_mcp_enabled()
    try:
        context = signing.loads(
            text_field(value, 'context_token', 8192), salt=CONTEXT_SALT, max_age=CONTEXT_TTL
        )
        if context['node_id'] != str(node.id) or context['expires'] <= timezone.now().timestamp():
            raise PermissionDenied('Execution context expired or belongs to another node')
        user = User.objects.get(pk=context['user_id'])
        if context.get('all_organizations') is not True:
            raise PermissionDenied('Invalid Agent organization scope')
        check_agent_scope(user)
        context['capabilities'] = node_capabilities(context.get('capabilities'))
        if not AgentApplication.objects.filter(
            application_id=context['application_id'], resource=context['resource'],
        ).exists():
            raise PermissionDenied('Agent client registration is no longer available')
        if not authority_exists(
            user.id, context['application_id'], context['token_id'], context['family']
        ):
            raise PermissionDenied('OAuth authorization revoked')
        return context, user
    except (
        signing.BadSignature,
        User.DoesNotExist,
        KeyError,
        TypeError,
        ValueError,
        ValidationError,
    ) as exc:
        raise PermissionDenied('Invalid execution context') from exc


def authority_exists(user_id, application_id, token_id, family):
    from authentication.services.agent_clients import active_agent_refresh_tokens, has_other_agent_authorizations

    if has_other_agent_authorizations(user_id, application_id):
        return False
    if family:
        return active_agent_refresh_tokens().filter(
            token_family=family, user_id=user_id, application_id=application_id,
        ).exists()
    return get_access_token_model().objects.filter(
        pk=token_id, user_id=user_id, application_id=application_id, expires__gt=timezone.now(),
        agentoauthbinding__user_id=user_id, agentoauthbinding__application_id=application_id,
        agentoauthbinding__expires_at__gt=timezone.now(),
    ).exists()


def session_capability(session):
    return signing.dumps(
        {
            'session_id': str(session.id),
            'node_id': str(session.terminal_id),
            'capability': str(session.capability),
        },
        salt=SESSION_SALT,
    )


def owned_session(node, session_id, capability, *, lock=False, check=True):
    try:
        decoded = signing.loads(text_field(capability, 'session_token', 8192), salt=SESSION_SALT)
    except signing.BadSignature as exc:
        raise PermissionDenied('Invalid session capability') from exc
    with tmp_to_root_org():
        qs = AgentSession.objects.select_related(
            'user', 'application', 'connection_token__asset', 'terminal_session'
        )
        if lock:
            qs = qs.select_related(None).select_for_update()
        session = get_object_or_404(qs, pk=identifier(session_id), terminal=node)
    expected = {
        'session_id': str(session.id),
        'node_id': str(node.id),
        'capability': str(session.capability),
    }
    if decoded != expected:
        raise PermissionDenied('Session capability mismatch')
    if check:
        check_session_authority(session)
    return session


def check_session_authority(session, *, connection=True):
    check_session_grant(session)
    if session.date_closed or session.date_expires <= timezone.now():
        raise PermissionDenied('Agent session expired or closed')
    if connection and not session.connection_token_id:
        raise Conflict('Complete connection credentials in the browser first')
    if connection:
        with tmp_to_org(session.org_id):
            check_agent_face_controls(session.connection_token)
            session.connection_token.is_valid(check_expiration=not session.credentials_released)


def check_session_grant(session):
    if not session.user_id:
        raise PermissionDenied('Agent session owner no longer exists')
    check_agent_organization(session.user, session.org_id)
    if not AgentApplication.objects.filter(
        application=session.application,
        resource=session.resource,
    ).exists() or not authority_exists(
        session.user_id, session.application_id, session.oauth_token_id, session.oauth_family
    ):
        raise PermissionDenied('OAuth authorization revoked')


def result_deadline(item):
    if isinstance(item, AgentAction):
        return item.date_finished + RESULT_TTL if item.status in FINAL_STATES and item.date_finished else None
    end = min(item.date_expires, item.date_closed) if item.date_closed else item.date_expires
    return end + RESULT_TTL if item.date_closed or item.date_expires <= timezone.now() else None


def check_result_read(item, context):
    """Operational results are bounded separately from retained audit evidence."""
    session = item.session if isinstance(item, AgentAction) else item
    same_principal(context, session)
    if context['node_id'] != str(session.terminal_id) or context['resource'] != session.resource:
        raise PermissionDenied('Operation belongs to another execution context')
    check_session_grant(session)
    deadline = result_deadline(item)
    if isinstance(item, AgentAction) and item.status not in FINAL_STATES:
        if not session.date_closed and session.date_expires > timezone.now():
            return
        raise ResultExpired()
    if isinstance(item, AgentAction) and deadline is None:
        raise ResultExpired()
    if deadline is not None and deadline <= timezone.now():
        raise ResultExpired()


def check_handoff_authority(session):
    """Authorize a fresh human connection independently of the native transport."""
    from assets.models import Asset
    from authentication.models import ConnectionToken
    from perms.utils import PermAssetDetailUtil

    check_session_authority(session, connection=False)
    with tmp_to_org(session.org_id):
        asset = get_object_or_404(Asset, pk=session.requested['asset_id'], is_active=True)
        protocol = session.requested['protocol']
        if execution_mode(session.requested) not in ACTION_POLICIES['open_terminal'].modes:
            raise ValidationError('This operation requires a command session')
        account = PermAssetDetailUtil(session.user, asset).validate_permission(
            session.requested['account'], protocol
        )
        if (
            not ConnectionToken.has_account_permission(account, protocol)
            or account.date_expired <= timezone.now()
        ):
            raise PermissionDenied('Asset account or protocol is not authorized')


def same_principal(context, session):
    if (context['user_id'], context['application_id']) != (str(session.user_id), session.application_id):
        raise PermissionDenied('Operation belongs to another authorization context')
    check_agent_organization(session.user, session.org_id)


def session_capabilities(session):
    """Current permission hints; execution still performs its own authorization."""
    from perms.utils import PermAssetDetailUtil

    result = {'allowed_actions': [], 'command_context_requires_review': False}
    try:
        check_session_authority(session, connection=False)
        mode = execution_mode(session.requested)
        with tmp_to_org(session.org_id):
            account = PermAssetDetailUtil(
                session.user, session.requested['asset_id']
            ).validate_permission(
                session.requested['account'],
                session.requested['protocol'],
            )
            if not account or account.date_expired <= timezone.now():
                return result
            result.update(execution_mode=mode, allowed_actions=allowed_actions(mode, account.actions))
            if session.requested.get('requires_terminal'):
                result['allowed_actions'] = [kind for kind in result['allowed_actions'] if kind == 'open_terminal']
            if mode == 'shell' and session.connection_token_id:
                result['command_context_requires_review'] = bool(session.connection_token.command_filter_acls)
    except (APIException, ObjectDoesNotExist, KeyError):
        pass
    return result


def connection_links(session: AgentSession) -> dict[str, str]:
    if session.status != 'awaiting_approval' or session.date_closed or session.date_expires <= timezone.now():
        return {}
    token = session.connection_token
    context = token.acl_context if token else {}
    if context.get('cancelled') or context.get('error') or (token and token.is_expired):
        return {}
    requirements = context.get('requirements', {})
    if not token or any(requirements.get(step) == 'pending' for step in ('reason', 'mfa')):
        return {'authorization_url': f'/core/auth/agent/session/{session.id}/'}
    if token.from_ticket_id and requirements.get('review') == 'pending':
        return {'ticket_url': TICKET_DETAIL_URL.format(id=token.from_ticket_id, type=TicketType.login_asset_confirm)}
    # The first session check creates the ticket. Account preparation also
    # advances without any input from the owner or a reviewer.
    return {}


def session_data(session: AgentSession, *, include_capabilities: bool = False) -> dict:
    action = session.actions.filter(kind='connect_asset').first()
    result = {
        'id': str(session.id),
        'status': session.status,
        'action_id': str(action.id) if action else None,
        'connection_token_id': (
            str(session.connection_token_id) if session.connection_token_id else None
        ),
        'session_token': session_capability(session),
        'terminal_session_id': (
            str(session.terminal_session_id) if session.terminal_session_id else None
        ),
        **connection_links(session),
        'expires_at': session.date_expires.isoformat(),
        'protocol': session.requested.get('protocol', ''),
        'requires_terminal': session.requested.get('requires_terminal', False),
    }
    if include_capabilities:
        result['capabilities'] = session_capabilities(session)
    return result


def create_session(node, data):
    from assets.models import Asset

    require_keys(
        data,
        ('context_token', 'asset_id', 'account', 'protocol', 'idempotency_key', 'remote_addr'),
        ('context_token', 'asset_id', 'account', 'protocol', 'idempotency_key'),
    )
    context, user = context_identity(node, data['context_token'])
    key = text_field(data['idempotency_key'], 'idempotency_key')
    account = text_field(data['account'], 'account')
    protocol = text_field(data['protocol'], 'protocol', 16)
    mode = context_protocols(context).get(protocol)
    if mode is None:
        raise ValidationError('Protocol does not have an Agent execution adapter')
    requested = {
        'asset_id': str(identifier(data['asset_id'])),
        'account': account,
        'protocol': protocol,
    }
    request_hash = fingerprint(requested)
    with tmp_to_root_org():
        org_id = get_object_or_404(
            Asset.objects.filter(org_id__in=authorized_agent_org_ids(user)),
            pk=requested['asset_id'], is_active=True,
        ).org_id
    with tmp_to_org(org_id), transaction.atomic():
        # Serialize a user's creation requests, including the first request for
        # an idempotency key. Unique constraints remain the final DB boundary.
        User.objects.select_for_update().get(pk=user.pk)
        existing = (
            AgentSession.objects.select_for_update()
            .filter(user=user, application_id=context['application_id'], idempotency_key=key)
            .first()
        )
        if existing:
            if (existing.request_hash != request_hash or existing.terminal_id != node.id
                    or execution_mode(existing.requested) != mode):
                raise Conflict('Connection idempotency key belongs to another request or node')
            check_session_authority(existing, connection=False)
            refresh_connection_status(existing)
            return session_data(existing, include_capabilities=True)
        binding = AgentOAuthBinding.objects.filter(user=user, application_id=context['application_id'])
        if context['family']:
            binding = binding.filter(refresh_family=context['family'])
        else:
            binding = binding.filter(access_token_id=context['token_id'])
        authorization_expires = binding.values_list('expires_at', flat=True).first()
        if authorization_expires is None or authorization_expires <= timezone.now():
            raise PermissionDenied('OAuth authorization expired or has no subject binding')
        asset = get_object_or_404(Asset, pk=requested['asset_id'], is_active=True)
        remote_addr = text_field(data.get('remote_addr', ''), 'remote_addr', 128, empty=True)
        from perms.utils import PermAssetDetailUtil
        permitted = PermAssetDetailUtil(user, asset).validate_permission(account, protocol)
        if not permitted or permitted.date_expired <= timezone.now():
            raise PermissionDenied('Asset account or protocol is not authorized')
        connection_request = {
            **requested, 'execution_mode': mode, 'remote_addr': remote_addr,
            'requires_credentials': not permitted.has_secret,
            'asset_name': asset.name, 'asset_address': asset.address,
            'account_name': str(permitted.name),
        }
        token = None
        # Missing credentials are supplied only by the logged-in owner in
        # Core. Existing managed and cached same-name credentials are reused.
        if permitted.has_secret:
            token = create_connection_token(user, connection_request)
        session = AgentSession.objects.create(
            user=user,
            application_id=context['application_id'],
            terminal=node,
            connection_token=token,
            requested=connection_request,
            oauth_token_id=context['token_id'],
            oauth_family=context['family'] or None,
            resource=context['resource'],
            org_id=asset.org_id,
            idempotency_key=key,
            request_hash=request_hash,
            status='ready' if token and token.acl_ready else 'awaiting_approval',
            date_expires=authorization_expires,
        )
        AgentAction.objects.create(
            session=session,
            user=user,
            application_id=session.application_id,
            org_id=session.org_id,
            kind='connect_asset',
            idempotency_key='connect:' + str(session.id),
            request=requested,
            request_hash=request_hash,
            status='queued' if token and token.acl_ready else 'awaiting_approval',
        )
        return session_data(session, include_capabilities=True)


def refresh_connection_status(session: AgentSession) -> None:
    if not session.connection_token_id:
        return
    token = session.connection_token
    check_agent_face_controls(token)
    if not session.credentials_released and not token.acl_ready:
        from authentication.services.connection_acl import advance_acl
        request = SimpleNamespace(user=session.user, method='GET', data={})
        token = advance_acl(token, request)
        session.connection_token = token
    if token.acl_context.get('cancelled') or token.acl_context.get('error'):
        session.status = 'rejected'
        session.actions.filter(
            kind='connect_asset', status__in=('accepted', 'queued', 'awaiting_approval')
        ).update(
            status='rejected',
            date_finished=timezone.now(),
            result={'error': gettext_noop('Connection controls rejected or cancelled')},
        )
    elif token.acl_ready:
        token.is_valid(check_expiration=not session.credentials_released)
        session.status = 'ready'
    else:
        session.status = 'awaiting_approval'
    session.save(update_fields=['status'])


def check_agent_face_controls(token):
    context = token.acl_context or {}
    if 'face' in context.get('requirements', {}) or context.get('face_online'):
        raise PermissionDenied(
            _('MCP connections do not support face verification or online face monitoring. Use Web Terminal.'),
            code='mcp_face_not_supported',
        )


def create_connection_token(user, requested, credentials=None):
    from authentication.services.connection_token import ConnectionTokenService
    from authentication.serializers import ConnectionTokenSerializer
    request = SimpleNamespace(
        user=user, data={}, query_params={'acl_stepwise': '1'},
        META={'REMOTE_ADDR': requested.get('remote_addr', '')}, headers={},
    )
    values = {
        'asset': requested['asset_id'],
        'account': requested['account'],
        'protocol': requested['protocol'],
        'connect_method': 'web_sftp' if execution_mode(requested) == 'files' else 'web_cli',
    }
    if credentials:
        require_keys(credentials, ('input_username', 'input_secret', 'input_secret_type'))
        # The encrypted serializer field is a transport concern. Validate the
        # remaining fields normally, then supply the browser's TLS-protected
        # secret as an already-decoded value to the existing validation flow.
        values.update({k: v for k, v in credentials.items() if k != 'input_secret'})
    serializer = ConnectionTokenSerializer(data=values, context={'request': request})
    serializer.is_valid(raise_exception=True)
    if credentials and credentials.get('input_secret'):
        serializer.validated_data['input_secret'] = text_field(
            credentials['input_secret'], 'input_secret', 40960
        )
    token = ConnectionTokenService.for_request(
        request, verified_remote_addr=requested.get('remote_addr', ''),
        allow_face_verification=False,
    ).create_token(serializer)
    token.date_expired = timezone.now() + timedelta(minutes=15)
    token.save(update_fields=['date_expired'])
    return token


def validate_action_request(kind, request):
    require_keys(request, ACTION_POLICIES[kind].fields)
    # A 64 KiB text file may expand to six times its size in JSON escapes.
    maximum = 512 * 1024 if kind == 'file_write' else 65536
    try:
        size = len(canonical(request).encode())
    except (UnicodeError, ValueError, TypeError) as exc:
        raise ValidationError('Invalid action encoding', code='invalid_action_request') from exc
    if size > maximum:
        raise ValidationError('Action request exceeds its encoded size limit', code='request_too_large')
    if kind == 'execute_command':
        text_field(request.get('command'), 'command', 4096)
        if 'prepared_command' in request:
            text_field(request['prepared_command'], 'prepared_command', 65536)
        cwd = request.get('cwd', '')
        text_field(cwd, 'cwd', 4096, empty=True)
        if cwd and not cwd.startswith('/'):
            raise ValidationError('Working directory must be absolute')
        env = request.get('env', {})
        if not isinstance(env, dict) or len(env) > 32:
            raise ValidationError('Invalid environment')
        import re
        for name, value in env.items():
            if not isinstance(name, str) or not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', name):
                raise ValidationError('Invalid environment variable name')
            text_field(value, 'env', 8192, empty=True)
    elif kind.startswith('file_'):
        text_field(request.get('path'), 'path', 4096)
        if 'destination' in request:
            text_field(request['destination'], 'destination', 4096)
        if 'size' in request:
            integer(request['size'], 'size', 0, 1024 * 1024 * 1024)
        if kind == 'file_list':
            integer(request.get('limit', 100), 'limit', 1, 200)
            text_field(request.get('cursor', ''), 'cursor', 512, empty=True)
        if kind == 'file_write':
            content = request.get('content')
            if not isinstance(content, str) or len(content.encode()) > 65536:
                raise ValidationError(
                    'Use a file upload operation for content larger than 64 KiB', code='file_content_too_large'
                )
    if 'timeout_seconds' in request:
        integer(request['timeout_seconds'], 'timeout_seconds', 1, 600)


def create_action(node, data):
    require_keys(data, ('context_token', 'session_id', 'kind', 'idempotency_key', 'request'),
                 ('context_token', 'session_id', 'kind', 'idempotency_key', 'request'))
    context, user = context_identity(node, data['context_token'])
    kind = text_field(data['kind'], 'kind', 32)
    if kind not in ACTION_KINDS:
        raise ValidationError('Unsupported action kind')
    key = text_field(data['idempotency_key'], 'idempotency_key')
    validate_action_request(kind, data['request'])
    with tmp_to_root_org():
        org_id = get_object_or_404(
            AgentSession.objects.filter(org_id__in=authorized_agent_org_ids(user)),
            pk=identifier(data['session_id']), terminal=node, user=user, application_id=context['application_id'],
        ).org_id
    with tmp_to_org(org_id), transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        session = get_object_or_404(
            AgentSession.objects.select_for_update(),
            pk=identifier(data['session_id']),
            terminal=node,
        )
        same_principal(context, session)
        if kind == 'open_terminal':
            check_handoff_authority(session)
        else:
            check_session_authority(session)
        mode = execution_mode(session.requested)
        if kind.startswith('file_') and mode not in ACTION_POLICIES[kind].modes:
            raise ValidationError('File operations require an SFTP session', code='sftp_session_required')
        if kind == 'execute_command' and mode != 'shell' and (data['request'].get('cwd') or data['request'].get('env')):
            raise ValidationError(
                'Working directory and environment apply only to SSH execution', code='shell_context_required'
            )
        if kind == 'execute_command' and mode not in ACTION_POLICIES[kind].modes:
            raise ValidationError('This operation requires a command session', code='shell_session_required')
        if kind != 'open_terminal' and (
            session.status != 'ready'
            or not session.credentials_released
            or not session.actions.filter(kind='connect_asset', status='succeeded').exists()
        ):
            raise Conflict('Asset connection is not ready', code='connection_not_ready')
        request_hash = fingerprint(
            {'session_id': str(session.id), 'kind': kind, 'request': data['request']}
        )
        existing = AgentAction.objects.filter(
            user=user, application_id=session.application_id, idempotency_key=key
        ).first()
        if existing:
            if existing.request_hash != request_hash:
                raise Conflict('Idempotency key was already used for different parameters', code='idempotency_conflict')
            check_result_read(existing, context)
            return action_data(existing)
        if session.actions.exclude(status__in=FINAL_STATES).count() >= 32:
            raise Conflict('Agent action queue is full', code='capacity_exceeded')
        action = AgentAction.objects.create(
            session=session,
            user=user,
            application_id=session.application_id,
            org_id=session.org_id,
            kind=kind,
            idempotency_key=key,
            request=data['request'],
            request_hash=request_hash,
        )
        return action_data(action)


def command_policy(session, command):
    # Use the same current connection policy and command groups as terminal
    # execution, rather than accepting a client-supplied ACL or approval ID.
    priorities = {'reject': 0, 'review': 1, 'notify_and_warn': 2, 'warning': 3, 'accept': 4}
    rules = sorted(
        session.connection_token.command_filter_acls,
        key=lambda a: (a.priority, priorities.get(a.action, 5), str(a.id))
    )
    for rule in rules:
        for group in rule.command_groups.all():
            matched, _ = group.match(command)
            if matched:
                digest = fingerprint({
                    'acl': str(rule.id), 'action': rule.action, 'priority': rule.priority,
                    'group': str(group.id), 'type': group.type, 'content': group.content,
                    'ignore_case': group.ignore_case,
                    'reviewers': sorted(str(pk) for pk in rule.reviewers.values_list('pk', flat=True)),
                    'workflow': str(rule.workflow_id),
                    'workflow_version': str(rule.workflow.active_version_id) if rule.workflow_id else None,
                })
                return rule, group, digest
    return None, None, fingerprint({'action': 'accept'})


def authorize_action(action):
    from perms.const import ActionChoices

    if (
        action.cancel_requested or action.status in FINAL_STATES
        or action.status in ('dispatching', 'running', 'awaiting_input')
    ):
        return
    session = action.session
    if action.kind == 'open_terminal':
        check_handoff_authority(session)
    else:
        check_session_authority(session)
        if not session.terminal_session_id:
            raise Conflict('A real terminal session must be registered before executing')
    if action.kind.startswith('file_'):
        required = ACTION_POLICIES[action.kind].permission
        if not ActionChoices.contains(session.connection_token.actions, required):
            raise PermissionDenied('File operation is not permitted')
    if action.kind == 'execute_command':
        rule, group, policy_hash = command_policy(session, action.request['command'])
        action.result.pop('command_policy', None)
        if rule and rule.action == 'reject':
            action.status = 'rejected'
            action.result = {'error': 'Command rejected by current ACL', 'acl_id': str(rule.id)}
            action.date_finished = timezone.now()
        elif rule and rule.action == 'notify_and_warn':
            action.status, action.date_finished = 'rejected', timezone.now()
            action.result = {
                'error': (
                    'Command requires user confirmation; call open_terminal to continue in the controlled terminal'
                ),
                'requires_terminal': True, 'acl_id': str(rule.id),
            }
        elif rule and rule.action == 'review':
            if action.ticket_id and action.policy_hash != policy_hash:
                action.status = 'rejected'
                action.result = {'error': 'Approval policy changed; submit a new operation'}
                action.date_finished = timezone.now()
            elif not action.ticket_id:
                if not rule.workflow_id and not rule.reviewers.exists():
                    raise PermissionDenied('Command approval has no reviewer')
                ticket = rule.create_command_review_ticket(
                    action.request['command'], session.terminal_session, rule, action.org_id,
                )
                # A reviewer must see the exact context, not only the shell text.
                ticket.comment = (
                    'Agent action ' + str(action.id)
                    + '\nRequest SHA256: ' + action.request_hash + '\n' + canonical(action.request)
                )
                ticket.meta = {
                    **ticket.meta, 'agent_action': {'id': str(action.id), 'request_hash': action.request_hash}
                }
                ticket.save(update_fields=['comment', 'meta'])
                action.ticket, action.policy_hash, action.status = ticket, policy_hash, 'awaiting_approval'
            elif (action.ticket.type != 'command_confirm'
                  or action.ticket.meta.get('agent_action') != {
                      'id': str(action.id), 'request_hash': action.request_hash
                  }
                  or action.ticket.request_data.get('apply_run_command') != action.request['command'][:4090]
                  or action.ticket.request_data.get('apply_from_session') != str(session.terminal_session_id)
                  or action.ticket.request_data.get('apply_from_cmd_filter_acl') != str(rule.id)):
                action.status, action.date_finished = 'rejected', timezone.now()
                action.result = {'error': 'Approval does not match the immutable action'}
            elif action.ticket.state == 'approved':
                if timezone.now() - action.date_created > timedelta(minutes=15):
                    action.status, action.date_finished = 'expired', timezone.now()
                else:
                    action.status = 'queued'
            elif action.ticket.state in ('rejected', 'closed'):
                action.status, action.date_finished = 'rejected', timezone.now()
            else:
                action.status = 'awaiting_approval'
        else:
            # A raw-command ACL cannot authorize changes to lookup, interpreter
            # startup or working-directory semantics. Only the full-request
            # review branch above may approve context under command filtering.
            if (
                (action.request.get('cwd') or action.request.get('env'))
                and session.connection_token.command_filter_acls
            ):
                action.status, action.date_finished = 'rejected', timezone.now()
                action.result = {
                    'error': (
                        'Command context requires full-request approval under command filtering; '
                        'use open_terminal or omit cwd/env'
                    ),
                    'requires_terminal': True,
                }
            elif action.ticket_id and action.policy_hash != policy_hash:
                action.status, action.date_finished = 'rejected', timezone.now()
                action.result = {'error': 'Approval policy changed; submit a new operation'}
            else:
                action.status, action.policy_hash = 'queued', policy_hash
                action.result = {}
                if rule and rule.action == 'warning':
                    from terminal.const import RiskLevelChoices
                    action.result['command_policy'] = {
                        'action': rule.action, 'acl_id': str(rule.id), 'group_id': str(group.id),
                        'risk_level': RiskLevelChoices.warning,
                    }
                    action.command_warning = (rule, group)
    else:
        action.status = 'queued'
    action.save(update_fields=['status', 'ticket', 'policy_hash', 'result', 'date_finished'])
    finish_action_controls(action)


def notify_action_warning(action):
    """Publish once at the successful dispatch claim, using existing recipients."""
    warning = getattr(action, 'command_warning', None)
    if not warning:
        return
    from terminal.notifications import CommandWarningMessage
    rule, group = warning
    terminal = action.session.terminal_session
    command = {
        'input': action.request['command'], 'user': terminal.user, 'asset': terminal.asset,
        'session': str(terminal.id), 'org_id': action.org_id,
        'risk_level': action.result['command_policy']['risk_level'],
        '_cmd_filter_acl': rule, '_cmd_group': group, '_account': terminal.account,
        '_org_name': terminal.org.name, '_protocol': terminal.protocol,
        '_remote_addr': terminal.remote_addr, '_login_from': terminal.get_login_from_display(),
        '_time': timezone.now(),
    }
    for reviewer in rule.reviewers.all():
        message = CommandWarningMessage(reviewer, command)
        transaction.on_commit(message.publish_async)


def action_data(action: AgentAction, *, include_connection_links: bool = False) -> dict:
    deadline = result_deadline(action)
    result = {
        'id': str(action.id), 'action_id': str(action.id), 'session_id': str(action.session_id),
        'kind': action.kind, 'status': action.status, 'request_hash': action.request_hash,
        'cancel_requested': action.cancel_requested, 'last_sequence': action.last_sequence,
        'result': action.result,
        'handoff_url': (
            f'/core/auth/agent/session/{action.session_id}/?action={action.id}'
            if action.kind == 'open_terminal' else None
        ),
        'date_created': action.date_created.isoformat(),
        'date_started': action.date_started.isoformat() if action.date_started else None,
        'date_finished': action.date_finished.isoformat() if action.date_finished else None,
        'result_expires_at': deadline.isoformat() if deadline else None,
    }
    if action.kind == 'connect_asset':
        if include_connection_links and action.status == 'awaiting_approval':
            result.update(connection_links(action.session))
    else:
        result['approval_url'] = TICKET_DETAIL_URL.format(
            id=action.ticket_id, type=TicketType.command_confirm,
        ) if action.ticket_id else None
    return result


def cancel_connection_controls(token):
    if token:
        from authentication.services.connection_acl import close_cancelled_review
        token = type(token).objects.select_for_update().get(pk=token.pk)
        token.acl_context = {**token.acl_context, 'cancelled': True}
        token.is_active = False
        token.save(update_fields=['acl_context', 'is_active'])
        if token.from_ticket_id and token.from_ticket.status == 'open':
            transaction.on_commit(lambda: close_cancelled_review(token.from_ticket))


def cancel_action(action: AgentAction) -> None:
    """Cancel a locked action, preserving running work until the executor confirms it stopped."""
    if action.status in FINAL_STATES:
        return
    action.cancel_requested = True
    # A handoff only starts a terminal when Core consumes it under the same action lock.
    if action.kind == 'open_terminal' or action.status not in ('dispatching', 'running'):
        action.status, action.date_finished = 'cancelled', timezone.now()
    action.save(update_fields=['cancel_requested', 'status', 'date_finished'])
    finish_action_controls(action)


def finish_action_controls(action):
    """Finish pending human controls without changing completed approval history."""
    if action.status not in FINAL_STATES:
        return
    if action.ticket_id and action.ticket.status == 'open':
        from authentication.services.connection_acl import close_pending_review
        if action.ticket.meta.get('agent_action') == {'id': str(action.id), 'request_hash': action.request_hash}:
            transaction.on_commit(lambda: close_pending_review(action.ticket))
    if action.status != 'succeeded':
        if action.kind == 'connect_asset':
            cancel_connection_controls(action.session.connection_token)
        elif action.kind == 'open_terminal':
            cancel_connection_controls(action.interactive_token)


def append_event(action, data):
    require_keys(data, ('session_token', 'event_id', 'action_id', 'occurred_at', 'sequence', 'state', 'payload'),
                 ('session_token', 'event_id', 'sequence', 'state', 'payload'))
    if data.get('action_id') and identifier(data['action_id']) != action.id:
        raise ValidationError('Event action mismatch')
    event_id = identifier(data['event_id'])
    sequence = integer(data['sequence'], 'sequence', 1, 1000000)
    state, payload = text_field(data['state'], 'state', 32), data['payload']
    if state not in FINAL_STATES | {'running', 'dispatching', 'awaiting_approval', 'queued', 'awaiting_input'}:
        raise ValidationError('Invalid execution state')
    if not isinstance(payload, dict):
        raise ValidationError('Invalid event payload')
    if data.get('occurred_at'):
        occurred = text_field(data['occurred_at'], 'occurred_at', 64)
        if not parse_datetime(occurred):
            raise ValidationError('Invalid event occurrence time')
        if '_executor_occurred_at' in payload:
            raise ValidationError('Reserved event payload field')
        payload = {**payload, '_executor_occurred_at': occurred}
    encoded = canonical(payload).encode()
    if len(encoded) > 128 * 1024:
        raise ValidationError('Event payload exceeds 128 KiB')
    digest = fingerprint({'sequence': sequence, 'state': state, 'payload': payload})
    existing = AgentEvent.objects.filter(event_id=event_id).first()
    if existing:
        if existing.action_id != action.id or existing.payload_hash != digest:
            raise Conflict('Event ID was already used for different evidence')
        return
    if sequence != action.last_sequence + 1:
        raise Conflict('Events must be delivered in sequence')
    already_final = action.status in FINAL_STATES
    # The executor may deliver its final observation after Core has already
    # cancelled/rejected the action or completed a human handoff. Retain that
    # evidence in order without allowing it to replace Core's terminal state.
    # A crash after the executor's intent may leave its claim undelivered.
    # Unknown closes that uncertainty; it never grants permission to execute.
    if (
        not already_final
        and action.status not in ('dispatching', 'running', 'awaiting_input')
        and state not in ('rejected', 'failed', 'expired', 'cancelled', 'unknown')
    ):
        raise Conflict('Execution has not been claimed')
    if state == 'awaiting_input' and action.kind != 'open_terminal':
        raise ValidationError('Only a controlled terminal handoff can await user input')
    if action.status == 'running' and state not in FINAL_STATES | {'running'}:
        raise Conflict('Execution state cannot move backwards')
    if action.status == 'dispatching' and state not in FINAL_STATES | {'running', 'dispatching', 'awaiting_input'}:
        raise Conflict('Execution state cannot move backwards')
    if (
        state == 'cancelled' and action.status in ('dispatching', 'running')
        and payload.get('stop_confirmed') is not True
    ):
        raise ValidationError('Cancellation requires remote stop confirmation; otherwise report unknown')
    if state == 'succeeded' and action.kind == 'execute_command':
        mode = execution_mode(action.session.requested)
        exit_code = payload.get('exit_code')
        if mode in ('shell', 'process') and (type(exit_code) is not int or exit_code != 0):
            raise ValidationError('Successful process execution requires a confirmed zero exit code')
        if mode == 'pipeline' and (
            payload.get('pipeline_state') != 'Completed' or payload.get('had_errors') is not False
            or (exit_code is not None and (type(exit_code) is not int or exit_code != 0))
        ):
            raise ValidationError('Successful pipeline execution requires confirmed completion without errors')
    evidence_limit = 16 * 1024 * 1024 - (0 if state in FINAL_STATES else 128 * 1024)
    if action.evidence_bytes + len(encoded) > evidence_limit:
        raise Conflict('Action evidence quota exceeded')
    AgentEvent.objects.create(
        event_id=event_id, action=action, sequence=sequence, state=state, payload=payload, payload_hash=digest,
    )
    action.last_sequence = sequence
    if not already_final:
        action.status = state
    action.evidence_bytes += len(encoded)
    if state in FINAL_STATES and not already_final:
        policy = action.result.get('command_policy')
        action.result = {**payload, **({'command_policy': policy} if policy else {})}
        action.date_finished = timezone.now()
    action.save(update_fields=['last_sequence', 'status', 'evidence_bytes', 'result', 'date_finished'])
    finish_action_controls(action)


def audit_queryset(user, model):
    from rbac.models import RoleBinding
    permission = f'terminal.view_{model.__name__.lower()}'
    if not user.has_perm(permission):
        raise PermissionDenied('Agent audit permission is required')
    queryset = model.objects.all()
    if get_current_org().is_root():
        if not user.has_perm('orgs.view_rootorg'):
            raise PermissionDenied('Root organization audit permission is required')
        orgs = RoleBinding.get_user_has_the_perm_orgs(permission, user)
        queryset = queryset.filter(org_id__in=[str(org.id) for org in orgs])
    return queryset


def record_audit_read(item):
    from audits.handler import create_or_update_operate_log
    from audits.const import ActionChoices
    create_or_update_operate_log(ActionChoices.view, item._meta.verbose_name, force=True, resource=item)
