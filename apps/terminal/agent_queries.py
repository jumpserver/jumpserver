"""Read-only recovery, scoped to the component and current OAuth principal."""
from django.shortcuts import get_object_or_404
from django.db.models import Exists, OuterRef, Prefetch, Q, QuerySet, prefetch_related_objects
from django.utils import timezone
from oauth2_provider.models import get_access_token_model
from rest_framework.exceptions import ValidationError

from authentication.models import ConnectionToken
from authentication.services.agent_clients import active_agent_refresh_tokens
from orgs.utils import tmp_to_root_org
from terminal import agent_service as service
from terminal.models import AgentAction, AgentSession, Terminal
from users.models import User


def scoped_queryset(
    node: Terminal, context: dict, user: User, model: type[AgentSession] | type[AgentAction],
) -> QuerySet:
    with tmp_to_root_org():
        queryset = model.objects.filter(
            user=user, application_id=context['application_id'],
            org_id__in=service.authorized_agent_org_ids(user),
            **{'terminal' if model is AgentSession else 'session__terminal': node},
            **{'resource' if model is AgentSession else 'session__resource': context['resource']},
            application__agent_registration__isnull=False,
        )
        path = '' if model is AgentSession else 'session__'
        refresh = active_agent_refresh_tokens().filter(
            token_family=OuterRef(path + 'oauth_family'), user_id=OuterRef(path + 'user_id'),
            application_id=OuterRef(path + 'application_id'),
        )
        access = get_access_token_model().objects.filter(
            pk=OuterRef(path + 'oauth_token_id'), user_id=OuterRef(path + 'user_id'),
            application_id=OuterRef(path + 'application_id'), expires__gt=timezone.now(),
            agentoauthbinding__user_id=OuterRef(path + 'user_id'),
            agentoauthbinding__application_id=OuterRef(path + 'application_id'),
            agentoauthbinding__expires_at__gt=timezone.now(),
        )
        queryset = queryset.filter(
            (Q(**{path + 'oauth_family__isnull': False}) & Exists(refresh))
            | (Q(**{path + 'oauth_family__isnull': True}) & Exists(access))
        )
        if model is AgentSession:
            queryset = queryset.prefetch_related(
                Prefetch(
                    'actions',
                    queryset=AgentAction.objects.filter(kind='connect_asset'),
                    to_attr='connect_actions',
                )
            )
        else:
            queryset = queryset.select_related('session__user', 'session__application')
    return queryset


def prefetch_pending_tokens(sessions: list[AgentSession]) -> None:
    pending = [s for s in sessions if s.status == 'awaiting_approval' and s.connection_token_id]
    if not pending:
        return
    with tmp_to_root_org():
        tokens = ConnectionToken.objects.only('id', 'from_ticket_id', 'acl_context', 'date_expired')
        prefetch_related_objects(pending, Prefetch('connection_token', queryset=tokens))


def public_session(session: AgentSession, *, capabilities: bool = False) -> dict:
    deadline = service.result_deadline(session)
    actions = getattr(session, 'connect_actions', [])
    result = {
        'session_id': str(session.id),
        'status': session.status,
        'action_id': str(actions[0].id) if actions else None,
        'asset_id': session.requested.get('asset_id'),
        'account': session.requested.get('account'),
        'org_id': session.org_id,
        'protocol': session.requested.get('protocol', ''),
        'expires_at': session.date_expires.isoformat(),
        'closed': bool(session.date_closed),
        'requires_terminal': session.requested.get('requires_terminal', False),
        'terminal_session_id': (
            str(session.terminal_session_id) if session.terminal_session_id else None
        ),
        **service.connection_links(session),
        'result_expires_at': deadline.isoformat() if deadline else None,
    }
    if capabilities:
        result['capabilities'] = service.session_capabilities(session)
    return result


def public_action(action: AgentAction) -> dict:
    result = service.action_data(action, include_connection_links=True)
    # Recovery locates IDs; large results and output have their own paged read.
    result.pop('result', None)
    return result


def query(node: Terminal, operation: str, data: dict) -> dict:
    sessions = operation.startswith('sessions/')
    listing = operation.endswith('/list')
    allowed = ('context_token', 'session_id', 'idempotency_key')
    if listing:
        allowed = ('context_token', 'limit', 'offset', 'status')
        if not sessions:
            allowed += ('session_id',)
    service.require_keys(data, allowed, ('context_token',))
    model = AgentSession if sessions else AgentAction
    context, user = service.context_identity(node, data['context_token'])
    queryset = scoped_queryset(node, context, user, model)
    if not sessions and data.get('session_id'):
        queryset = queryset.filter(session_id=service.identifier(data['session_id']))
    if data.get('idempotency_key'):
        queryset = queryset.filter(
            idempotency_key=service.text_field(data['idempotency_key'], 'idempotency_key')
        )
    if listing:
        now = timezone.now()
        cutoff = now - service.RESULT_TTL
        if sessions:
            queryset = queryset.filter(date_closed__isnull=True, date_expires__gt=now)
        else:
            if not data.get('session_id'):
                raise ValidationError('Action lists require session_id', code='invalid_lookup')
            queryset = queryset.filter(
                (Q(status__in=service.FINAL_STATES) & Q(date_finished__gt=cutoff))
                | (
                    ~Q(status__in=service.FINAL_STATES)
                    & Q(session__date_closed__isnull=True, session__date_expires__gt=now)
                )
            )
        offset = service.integer(data.get('offset', 0), 'offset', 0, 100000)
        limit = service.integer(data.get('limit', 20), 'limit', 1, 100)
        if data.get('status'):
            queryset = queryset.filter(status=service.text_field(data['status'], 'status', 32))
        rows = list(queryset.order_by('-date_created', '-id')[offset:offset + limit + 1])
        page = rows[:limit]
        if sessions:
            prefetch_pending_tokens(page)
        serialize = public_session if sessions else public_action
        return {
            'results': [serialize(row) for row in page],
            'next_offset': offset + limit if len(rows) > limit else None,
            'has_more': len(rows) > limit,
        }
    has_id = sessions and bool(data.get('session_id'))
    if has_id == bool(data.get('idempotency_key')):
        raise ValidationError('Provide either an ID or an idempotency key', code='invalid_lookup')
    if has_id:
        instance = get_object_or_404(queryset, pk=service.identifier(data['session_id']))
    else:
        matches = list(queryset[:2])
        if len(matches) > 1:
            raise service.Conflict(
                'Key matches more than one organization; use a resource ID', code='ambiguous_lookup'
            )
        instance = matches[0] if matches else get_object_or_404(queryset.none())
    service.check_result_read(instance, context)
    return public_session(instance, capabilities=True) if sessions else public_action(instance)
