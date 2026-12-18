"""Public setup guide and owner-only human controls for Agent sessions."""
from uuid import UUID

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views import View
from oauth2_provider.compat import login_not_required
from rest_framework.exceptions import APIException, ValidationError

from authentication.models import ConnectionToken
from authentication.services.connection_acl import acl_state, advance_acl
from common.utils.http import is_true
from orgs.utils import tmp_to_org, tmp_to_root_org
from terminal import agent_service as service
from terminal.models import AgentAction, AgentSession


def error_message(detail):
    if isinstance(detail, dict):
        detail = list(detail.values())
    if isinstance(detail, (list, tuple)):
        return '; '.join(error_message(item) for item in detail)
    return str(detail)


def connection_error(token: ConnectionToken | None, connection: AgentAction | None, consumed: bool) -> str:
    if connection and (connection.cancel_requested or (
        connection.status in service.FINAL_STATES and connection.status != 'succeeded'
    )):
        error = connection.result.get('error')
        return _(str(error)) if error else _('Connection is no longer available')
    if token:
        service.check_agent_face_controls(token)
        context = token.acl_context or {}
        if context.get('error'):
            return _(str(context['error']))
        if context.get('cancelled') or (token.is_expired and not consumed):
            return _('Connection is no longer available')
    return ''


@method_decorator(login_not_required, name='dispatch')
class AgentInstallView(View):
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        # This public guide must not depend on user, organization or site settings.
        return HttpResponse(render_to_string('terminal/agent_install.md'),
            content_type='text/markdown; charset=utf-8', headers={
                'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            })


class AgentSessionView(LoginRequiredMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.is_valid:
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    @transaction.atomic
    def get(self, request, session_id):
        return self.handle(request, session_id)

    @transaction.atomic
    def post(self, request, session_id):
        return self.handle(request, session_id)

    def handle(self, request: HttpRequest, session_id: UUID) -> HttpResponse:
        with tmp_to_root_org():
            queryset = AgentSession.objects.filter(user=request.user).select_for_update()
            session = get_object_or_404(queryset, pk=session_id)
        try:
            service.check_session_authority(session, connection=False)
        except APIException as exc:
            return HttpResponse(str(exc.detail), status=exc.status_code, headers={
                'Cache-Control': 'no-store', 'Referrer-Policy': 'same-origin',
            })
        action_id = request.GET.get('action') or request.POST.get('action')
        operation = request.POST.get('operation')
        if operation not in (None, 'credentials', 'cancel_terminal'):
            return HttpResponse(status=400)
        cancel_terminal = request.method == 'POST' and operation == 'cancel_terminal'
        if cancel_terminal and not action_id:
            raise Http404
        error, notice, token, action = '', '', None, None
        connection, blocked, consumed = None, False, False
        with tmp_to_org(session.org_id):
            try:
                if action_id:
                    service.check_handoff_authority(session)
                    actions = (
                        session.actions.select_for_update()
                        if request.method == 'POST'
                        else session.actions
                    )
                    action = get_object_or_404(
                        actions, pk=service.identifier(action_id), kind='open_terminal'
                    )
                    if action.status in service.FINAL_STATES or action.cancel_requested:
                        return HttpResponse(
                            _('This terminal connection was cancelled.') if action.status == 'cancelled'
                            else _('This terminal handoff has finished'),
                            status=410,
                            headers={
                                'Cache-Control': 'no-store',
                                'Referrer-Policy': 'same-origin',
                            },
                        )
                    if cancel_terminal:
                        service.cancel_action(action)
                        return HttpResponseRedirect(reverse(
                            'authentication:agent-session', args=[session.id], query={'action': str(action.id)},
                        ))
                    token = action.interactive_token
                else:
                    token = session.connection_token
                    connection = session.actions.filter(kind='connect_asset').first()
                    consumed = session.credentials_released
                error = connection_error(token, connection, consumed)
                blocked = bool(error)
                if not blocked and not consumed:
                    if operation == 'credentials':
                        if token:
                            raise service.Conflict(_('Credentials have already been supplied'))
                        if action and action.status not in ('dispatching', 'awaiting_input'):
                            raise service.Conflict(_('The terminal action must be authorized first'))
                        credentials = {name: request.POST.get(name, '') for name in (
                            'input_username', 'input_secret', 'input_secret_type',
                        )}
                        credentials['input_secret_type'] = (
                            credentials['input_secret_type'] or 'password'
                        )
                        token = service.create_connection_token(
                            request.user, session.requested, credentials,
                        )
                        if action:
                            action.interactive_token = token
                            action.save(update_fields=['interactive_token'])
                        else:
                            session.connection_token = token
                            session.save(update_fields=['connection_token'])
                    elif token:
                        payload = {k: v for k, v in request.POST.items() if k not in (
                            'csrfmiddlewaretoken', 'action', 'operation',
                        )}
                        if (payload.get('step') == 'mfa' and not is_true(payload.get('mfa_send'))
                                and not payload.get('mfa_code')):
                            raise ValidationError(_('Please enter MFA code'))
                        if is_true(payload.get('mfa_send')) or not payload.get('mfa_code'):
                            payload.pop('mfa_code', None)
                        if not token.acl_ready:
                            token = advance_acl(token, request, data_override=payload)
                            if is_true(payload.get('mfa_send')):
                                notice = _('The verification code has been sent')
                    error = connection_error(token, connection, consumed)
                    blocked = bool(error)
                    if token and token.acl_ready:
                        token.is_valid()
                        if action and request.method == 'POST':
                            return HttpResponseRedirect(f'/luna/koko/connect?token={token.id}')
                        if not action:
                            session.status = 'ready'
                            session.save(update_fields=['status'])
                state = acl_state(token) if token else {}
            except APIException as exc:
                error = error_message(exc.detail)
                if exc.status_code in (403, 409, 410):
                    blocked = True
                state = acl_state(token) if token else {}
            if state.get('error') or state.get('cancelled'):
                blocked = True
                error = error or state.get('error') or _('Connection is no longer available')
            pending_step = next((step for step in state.get('steps', [])
                                 if state.get('requirements', {}).get(step) != 'passed'), '')
            ready = bool(token and token.acl_ready and not blocked)
            poll = not blocked and (pending_step in ('review', 'push_account') or (
                ready and not action and connection and connection.status not in service.FINAL_STATES
            ))
            response = render(
                request,
                'terminal/agent_session.html',
                {
                    'session': session,
                    'action': action,
                    'token': token,
                    'state': state,
                    'error': error,
                    'notice': notice,
                    'controls_available': not blocked and not consumed,
                    'authorization_ready': ready,
                    'connected': bool(connection and connection.status == 'succeeded'),
                    'pending_step': pending_step,
                    'poll': bool(poll),
                },
            )
            response['Cache-Control'] = 'no-store'
            response['Referrer-Policy'] = 'same-origin'
            return response
