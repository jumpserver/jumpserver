"""Webhook events raised by business code.

Each function turns one business fact into an event: it picks the organization,
actor, resource and data, the detail link and a dedupe key. Business code calls
the function where the fact becomes true, so payload rules stay in one place.
Every public function is safe to call: errors are logged, never raised.
"""
import functools
from collections import defaultdict
from collections.abc import Callable
from hashlib import sha1
from typing import Any, Iterable

from django.conf import settings
from django.utils import timezone, translation

from common.utils import get_logger, get_request_ip
from common.utils.timezone import local_now
from notifications import webhooks
from . import catalog
from .emit import _emit, resource_party, ui_url, user_party

logger = get_logger(__name__)

MAX_LIST_ITEMS = 100


def _safe[**P](func: Callable[P, None]) -> Callable[P, None]:
    """Building a payload must not break the operation that raised the event."""
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
        # Webhooks are an Enterprise feature; skip the payload work without a license.
        if not webhooks.is_enabled():
            return
        try:
            func(*args, **kwargs)
        except Exception:
            logger.exception('Unable to build webhook event in %s.', func.__name__)
    return wrapper


def _current_request(request: Any = None) -> Any:
    from jumpserver.utils import get_current_request

    return request or get_current_request()


def _request_user(request: Any) -> Any:
    user = getattr(request, 'user', None)
    return user if getattr(user, 'is_authenticated', False) else None


def _request_ip(request: Any) -> str:
    return get_request_ip(request) if request else ''


def _session_party(session: Any) -> dict[str, str]:
    return {'type': 'user', 'id': str(session.user_id or ''), 'username': '', 'name': str(session.user or '')}


def _hour_bucket() -> str:
    return timezone.now().strftime('%Y%m%d%H')


def _today() -> str:
    return local_now().strftime('%Y%m%d')


# Users. Users belong to no organization, so these are system-wide events.

@_safe
def login_blocked(block_type: str, username: str, ip: str, lock_minutes: int) -> None:
    window = int(timezone.now().timestamp() // max(lock_minutes * 60, 60))
    _emit(
        catalog.USER_LOGIN_BLOCKED, actor=user_party(username) if username else None,
        source={'ip': ip},
        data={'block_type': block_type, 'username': username, 'ip': ip, 'lock_minutes': lock_minutes},
        detail_url=ui_url('/audit/audits/login-logs'),
        dedupe_key=f'{block_type}:{username or ip}:{window}',
    )


@_safe
def login_from_different_city(user: Any, ip: str, city: str, last_city: str) -> None:
    _emit(
        catalog.USER_LOGIN_DIFFERENT_CITY, actor=user_party(user), source={'ip': ip},
        data={'ip': ip, 'city': city, 'last_city': last_city},
        detail_url=ui_url('/audit/audits/login-logs'),
        dedupe_key=f'{user.id}:{city}:{_today()}',
    )


@_safe
def login_rejected_by_acl(user: Any, ip: str, acl: Any) -> None:
    from common.utils import get_ip_city

    _emit(
        catalog.USER_LOGIN_ACL_REJECTED, actor=user_party(user), source={'ip': ip},
        resource=resource_party('login_acl', acl),
        data={'ip': ip, 'city': get_ip_city(ip), 'acl': acl.name},
        detail_url=ui_url('/audit/audits/login-logs'),
    )


@_safe
def password_changed(user: Any, request: Any = None) -> None:
    request = _current_request(request)
    changed_by = _request_user(request)
    _emit(
        catalog.USER_PASSWORD_CHANGED, actor=user_party(changed_by or user),
        resource=resource_party('user', user, name=user.username), source={'ip': _request_ip(request)},
        data={'ip': _request_ip(request), 'self_service': not changed_by or changed_by.id == user.id},
        detail_url=ui_url(f'/console/users/users/{user.id}'),
    )


@_safe
def mfa_reset(user: Any, reset_by: Any, request: Any = None) -> None:
    _emit(
        catalog.USER_MFA_RESET, actor=user_party(reset_by),
        resource=resource_party('user', user, name=user.username), source={'ip': _request_ip(request)},
        data={'reset_by': str(reset_by)},
        detail_url=ui_url(f'/console/users/users/{user.id}'),
    )


@_safe
def password_expiring(user: Any) -> None:
    _emit(
        catalog.USER_PASSWORD_EXPIRING, actor=user_party(user),
        resource=resource_party('user', user, name=user.username),
        data={'days_left': user.password_expired_remain_days, 'date_expired': user.date_password_expired},
        detail_url=ui_url(f'/console/users/users/{user.id}'),
        dedupe_key=f'{user.id}:{_today()}',
    )


# Sessions

def _session_data(session: Any) -> dict[str, Any]:
    return {
        'session_id': str(session.id), 'asset': str(session.asset or ''),
        'account': str(session.account or ''), 'protocol': session.protocol,
        'login_from': session.login_from, 'remote_addr': session.remote_addr,
        'date_start': session.date_start,
    }


def _emit_session(event_type: Any, session: Any, **extra: Any) -> None:
    data = _session_data(session)
    data.update(extra.pop('data', {}))
    _emit(
        event_type, org_id=session.org_id, actor=extra.pop('actor', None) or _session_party(session),
        resource=resource_party('session', session, name=session.asset),
        source={'ip': session.remote_addr},
        data=data, detail_url=ui_url(f'/audit/sessions/sessions/{session.id}', session.org_id),
        dedupe_key=str(session.id),
    )


@_safe
def session_started(session: Any) -> None:
    _emit_session(catalog.SESSION_STARTED, session)


@_safe
def session_finished(session: Any) -> None:
    duration = None
    if session.date_start and session.date_end:
        duration = int((session.date_end - session.date_start).total_seconds())
    _emit_session(catalog.SESSION_FINISHED, session, data={'date_end': session.date_end, 'duration': duration})


@_safe
def session_terminated(session: Any, terminated_by: Any) -> None:
    _emit_session(
        catalog.SESSION_TERMINATED, session, actor=user_party(terminated_by),
        data={'terminated_by': str(terminated_by)},
    )


# Commands

@_safe
def insecure_command(command: dict[str, Any], session: Any = None) -> None:
    from terminal.const import RiskLevelChoices

    event_types: dict[Any, Any] = {
        RiskLevelChoices.reject: catalog.COMMAND_REJECTED,
        RiskLevelChoices.review_reject: catalog.COMMAND_REVIEW_REJECTED,
        RiskLevelChoices.warning: catalog.COMMAND_WARNING,
    }
    event_type = event_types.get(command.get('risk_level'))
    if not event_type:
        return
    acl = command.get('_cmd_filter_acl')
    org_id = session.org_id if session else command.get('org_id')
    session_id = str(command.get('session') or '')
    actor = _session_party(session) if session else user_party(str(command.get('user') or ''))
    digest = sha1(str(command.get('input', '')).encode()).hexdigest()
    _emit(
        event_type, org_id=org_id, actor=actor,
        resource=resource_party('session', id=session_id, name=command.get('asset', '')),
        source={'ip': command.get('_remote_addr', '')},
        data={
            'session_id': session_id, 'asset': command.get('asset', ''),
            'account': str(command.get('_account') or ''), 'command': command.get('input', ''),
            'rule': acl.name if acl else '', 'risk_level': command.get('risk_level'),
            'timestamp': command.get('timestamp'),
        },
        detail_url=ui_url(f'/audit/sessions/sessions/{session_id}', org_id) if session_id else '',
        dedupe_key=f"{session_id}:{command.get('timestamp')}:{digest}:{command.get('risk_level')}",
    )


# File transfers

@_safe
def file_transfer_failed(ftp_log: Any) -> None:
    _emit(
        catalog.FILE_TRANSFER_FAILED, org_id=ftp_log.org_id, actor=user_party(str(ftp_log.user or '')),
        resource=resource_party('ftp_log', ftp_log, name=ftp_log.asset), source={'ip': ftp_log.remote_addr},
        data={
            'asset': ftp_log.asset, 'account': ftp_log.account, 'operate': ftp_log.operate,
            'filename': ftp_log.filename, 'session_id': str(ftp_log.session or ''),
        },
        detail_url=ui_url('/audit/sessions/ftp', ftp_log.org_id),
        dedupe_key=str(ftp_log.id),
    )


# Tickets

@_safe
def ticket_event(ticket: Any, workflow_event: Any) -> None:
    """Map a ticket workflow event. Approval steps inside a ticket are not events."""
    if workflow_event.type == 'workflow.started':
        event_type = catalog.TICKET_CREATED
    elif workflow_event.type in ('workflow.completed', 'workflow.cancelled', 'workflow.expired', 'workflow.error'):
        state = workflow_event.instance.state
        event_type = {
            'approved': catalog.TICKET_APPROVED, 'rejected': catalog.TICKET_REJECTED,
        }.get(state, catalog.TICKET_CLOSED)
    else:
        return
    actor = workflow_event.actor or ticket.applicant
    _emit(
        event_type, org_id=ticket.org_id, actor=user_party(actor),
        resource=resource_party('ticket', ticket, name=ticket.title),
        data={
            'title': ticket.title, 'serial_num': ticket.serial_num, 'ticket_type': ticket.get_type_display(),
            'applicant': str(ticket.applicant or ''), 'state': workflow_event.instance.state,
        },
        detail_url=ui_url(f'/tickets/tickets/{ticket.id}?type={ticket.type}', ticket.org_id),
        dedupe_key=str(workflow_event.id),
    )


# Asset permissions

def _permission_data(perm: Any) -> dict[str, Any]:
    return {'name': perm.name, 'date_start': perm.date_start, 'date_expired': perm.date_expired}


@_safe
def permission_changed(perm: Any, created: bool, request: Any = None) -> None:
    request = _current_request(request)
    event_type = catalog.PERMISSION_CREATED if created else catalog.PERMISSION_DELETED
    path = f'/console/perms/asset-permissions/{perm.id}' if created else '/console/perms/asset-permissions'
    _emit(
        event_type, org_id=perm.org_id, actor=user_party(_request_user(request)),
        resource=resource_party('asset_permission', perm, name=perm.name),
        source={'ip': _request_ip(request)},
        data=_permission_data(perm), detail_url=ui_url(path, perm.org_id),
        dedupe_key=str(perm.id),
    )


@_safe
def permission_expiring(perm: Any, days_left: int) -> None:
    _emit(
        catalog.PERMISSION_EXPIRING, org_id=perm.org_id,
        resource=resource_party('asset_permission', perm, name=perm.name),
        data={**_permission_data(perm), 'days_left': days_left},
        detail_url=ui_url(f'/console/perms/asset-permissions/{perm.id}', perm.org_id),
        dedupe_key=f'{perm.id}:{days_left}:{_today()}',
    )


# Accounts

@_safe
def secret_change_failed(record: Any) -> None:
    from accounts.const import AutomationTypes

    # Push automations reuse these records. Resolve the relation only after the license check.
    execution = record.execution
    if execution is None or execution.type != AutomationTypes.change_secret:
        return
    account = record.account
    org_id = getattr(execution, 'org_id', None) or getattr(account, 'org_id', None)
    path = f'/pam/security/account-change-secret/executions/{execution.id}'
    _emit(
        catalog.ACCOUNT_SECRET_CHANGE_FAILED, org_id=org_id,
        resource=resource_party('account', account, name=getattr(account, 'username', '')),
        data={
            'asset': str(record.asset or ''), 'account': getattr(account, 'username', ''),
            'error': (record.error or '')[:1000], 'execution_id': str(execution.id),
        },
        detail_url=ui_url(path, org_id),
        dedupe_key=str(record.id),
    )


@_safe
def account_risks_detected(risks: Iterable[Any], execution_id: Any = '') -> None:
    """One event per organization for the risks a scan found, not one per risk."""
    by_org: dict[str, list[Any]] = defaultdict(list)
    for risk in risks:
        by_org[str(risk.org_id)].append(risk)
    with translation.override(settings.LANGUAGE_CODE):
        for org_id, items in by_org.items():
            first = items[0]
            _emit(
                catalog.ACCOUNT_RISK_DETECTED, org_id=org_id,
                resource=resource_party('account', id=getattr(first, 'account_id', ''), name=first.username),
                data={
                    'count': len(items),
                    'asset': str(first.asset or ''), 'account': first.username,
                    'risk': str(first.get_risk_display()),
                    'risks': [
                        {'asset': str(r.asset or ''), 'account': r.username, 'risk': str(r.get_risk_display())}
                        for r in items[:MAX_LIST_ITEMS]
                    ],
                },
                detail_url=ui_url('/pam/security/check', org_id),
                dedupe_key=f'{execution_id}:{org_id}:{first.asset_id}:{first.username}:{first.risk}'
                if execution_id else '',
            )


# Jobs

@_safe
def job_execution_failed(execution: Any) -> None:
    # A missing revision may itself have caused the failure. Use the recorded
    # workspace even if the original template has since been deleted.
    job = execution.job_template
    _emit(
        catalog.JOB_EXECUTION_FAILED, org_id=execution.org_id, actor=user_party(execution.creator),
        resource=resource_party('job_execution', execution, name=getattr(job, 'name', '') or ''),
        data={
            'job': getattr(job, 'name', '') or '', 'job_type': execution.job_type, 'status': execution.status,
            'error': str((execution.summary or {}).get('error', ''))[:1000],
            'date_start': execution.date_start, 'date_finished': execution.date_finished,
            # The published template revision that ran; empty for draft runs.
            'revision': getattr(execution.template_revision, 'version', None),
            'draft_run': bool(getattr(execution, 'is_draft_run', False)),
        },
        detail_url=ui_url(
            f'/jobs/executions/{execution.id}?workspace={execution.workspace_id or "personal"}',
            execution.org_id,
        ),
        dedupe_key=str(execution.id),
    )


# System. These events have no organization.

@_safe
def component_performance_alerts(terms_with_errors: Iterable[tuple[Any, list[tuple[Any, dict]]]]) -> None:
    bucket = _hour_bucket()
    with translation.override(settings.LANGUAGE_CODE):
        for term, errors in terms_with_errors:
            for message, kwargs in errors:
                alert = str(message).format(**kwargs)
                _emit(
                    catalog.COMPONENT_PERFORMANCE_ALERT, actor=None,
                    resource=resource_party('terminal', term, name=term.name),
                    data={'component': term.name, 'component_type': term.type, 'alert': alert},
                    detail_url=ui_url('/settings/terminal'),
                    # A problem is checked every few minutes; report it at most hourly.
                    dedupe_key=f'{term.id}:{message}:{bucket}',
                )


@_safe
def storage_connectivity_failed(storage: Any, error: Any) -> None:
    with translation.override(settings.LANGUAGE_CODE):
        storage_type = str(storage.get_type_display())
        error = str(error)
    _emit(
        catalog.STORAGE_CONNECTIVITY_FAILED,
        resource=resource_party('storage', storage, name=storage.name),
        data={'storage': storage.name, 'storage_type': storage_type, 'error': error[:1000]},
        detail_url=ui_url('/settings/storage'),
        dedupe_key=f'{storage.id}:{_today()}',
    )

