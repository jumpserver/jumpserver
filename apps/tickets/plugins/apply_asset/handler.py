from typing import TYPE_CHECKING, Any

from django.utils.translation import gettext
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from assets.models import Asset, Node
from orgs.utils import tmp_to_org
from tickets.workflow.approvers import available_users, user_snapshot
from tickets.workflow.context import snapshot_assets, snapshot_accounts
from tickets.workflow.errors import WorkflowConfigurationError
from .resources import protocol_options, svnc_enabled_since, validate_protocols

if TYPE_CHECKING:
    from tickets.models import Ticket, WorkflowInstance


def requested_users(ticket):
    ids = ticket.request_data.get('apply_users', [str(ticket.applicant_id)])
    users = list(available_users(ticket.org_id).filter(pk__in=ids).order_by('id'))
    if not ids or len(users) != len(set(ids)):
        raise WorkflowConfigurationError(gettext('Select active organization members as authorized users.'))
    return users


def build_context(ticket: "Ticket") -> dict[str, Any]:
    data = ticket.request_data
    context = {'request': {}}
    node_ids = data.get('apply_nodes') or []
    asset_ids = data.get('apply_assets') or []
    nodes = list(Node.objects.filter(pk__in=node_ids, org_id=ticket.org_id))
    if len(nodes) != len(set(node_ids)):
        raise WorkflowConfigurationError(gettext('A requested node was deleted or moved.'))
    ids = set(asset_ids)
    for node in nodes:
        if node.org_id != ticket.org_id:
            raise WorkflowConfigurationError(gettext('A requested node belongs to another organization.'))
        ids.update(str(pk) for pk in node.get_all_assets().values_list('pk', flat=True))
    assets = list(Asset.objects.filter(pk__in=ids, org_id=ticket.org_id))
    accounts = data.get('apply_accounts') or []
    date_start = parse_datetime(data['apply_date_start']) if data.get('apply_date_start') else None
    date_expired = parse_datetime(data['apply_date_expired']) if data.get('apply_date_expired') else None
    pending = bool(data.get('resource_description')) and (not assets or not accounts)
    if len(assets) != len(ids) or (not pending and (not assets or not accounts)):
        raise WorkflowConfigurationError(gettext('Select existing assets and accounts before submitting the request.'))
    if not date_start or not date_expired or date_expired <= date_start:
        raise WorkflowConfigurationError(gettext('A valid access period is required.'))
    if 'apply_protocols' in data:
        validate_protocols(data['apply_protocols'], protocol_options(ids)['available_protocols'])
        context['request']['protocols'] = data['apply_protocols']
    context['nodes'] = [{'id': str(n.pk), 'name': n.value} for n in nodes]
    users = requested_users(ticket)
    context['accounts'] = []
    account_users = users if '@USER' in accounts else users[:1]
    seen = set()
    grant_accounts = []
    for user in ([] if pending else account_users):
        account_snapshots, grant_accounts = snapshot_accounts(accounts, assets, user, ticket.org_id)
        for account in account_snapshots:
            key = tuple(sorted(account.items()))
            if key not in seen:
                seen.add(key)
                context['accounts'].append(account)
    from perms.const import ActionChoices
    actions = data.get('apply_actions')
    if not isinstance(actions, int):
        raise WorkflowConfigurationError(gettext('Select valid asset actions.'))
    context['actions'] = [action.name for action in ActionChoices if action.value & actions]
    context['duration'] = (date_expired - date_start).total_seconds()
    context['request'].update({
        'permission_name': data.get('apply_permission_name') or f'Ticket {ticket.pk}',
        'users': [user_snapshot(user) for user in users],
        'is_on_behalf': len(users) != 1 or users[0].pk != ticket.applicant_id,
        'account_selectors': grant_accounts,
        'actions': actions,
        'date_start': date_start.isoformat(),
        'date_expired': date_expired.isoformat(),
        'expire_soon_notice_minutes': data.get('apply_expire_soon_notice_minutes'),
    })
    context['assets'] = snapshot_assets(assets, ticket.org_id)
    return context


def permission_resource(permission):
    return {'type': 'asset_permission', 'id': str(permission.pk), 'name': permission.name}


def on_approved(instance: "WorkflowInstance", ticket: "Ticket") -> dict[str, Any] | None:
    from perms.models import AssetPermission
    from perms.utils.expire_soon_notice import sync_expire_soon_notice
    data = instance.context
    requested = data['request']
    legacy = ticket.request_data if 'legacy' in data else None
    snapshots = requested.get('users', [data['applicant']])
    users = list(available_users(instance.org_id).filter(pk__in=[user['id'] for user in snapshots]))
    if len(users) != len(snapshots):
        raise WorkflowConfigurationError(gettext('An authorized user is no longer an active organization member.'))
    if legacy is None and '@USER' in requested['account_selectors']:
        names = {user['id']: user['username'] for user in snapshots}
        if any(user.username != names[str(user.pk)] for user in users):
            raise WorkflowConfigurationError(gettext('A dynamic account username changed. Submit a new request.'))
    ids = (legacy.get('apply_assets', []) if legacy is not None
           else [asset['id'] for asset in data['assets']])
    with tmp_to_org(instance.org_id):
        assets = list(Asset.objects.select_for_update().filter(pk__in=ids, org_id=instance.org_id).order_by('pk'))
        if len(assets) != len(ids):
            raise WorkflowConfigurationError(gettext('A requested asset was deleted or moved. Submit a new request.'))
        if legacy is not None:
            nodes = Node.objects.filter(
                pk__in=legacy.get('apply_nodes', []), org_id=instance.org_id)
            if nodes.count() != len(legacy.get('apply_nodes', [])):
                raise WorkflowConfigurationError(gettext('A requested node was deleted or moved.'))
        if AssetPermission.objects.filter(pk=ticket.pk).exists():
            return
        if requested.get('protocols', ['all']) == ['all']:
            scope_ids = set(ids)
            if legacy is not None:
                for node in nodes:
                    scope_ids.update(str(pk) for pk in node.get_all_assets().values_list('pk', flat=True))
            submitted_at = ticket.date_created if legacy is not None else (instance.date_started or ticket.date_created)
            if svnc_enabled_since(scope_ids, submitted_at):
                raise WorkflowConfigurationError(gettext(
                    'JumpVNC desktop was enabled after this request. Submit a new request and select a connection method.'
                ))
        attrs = {
            'id': ticket.pk, 'from_ticket': True, 'name': requested['permission_name'],
            'accounts': (legacy.get('apply_accounts', []) if legacy is not None
                         else requested['account_selectors']),
            'actions': requested['actions'],
            'date_start': parse_datetime(requested['date_start']),
            'date_expired': parse_datetime(requested['date_expired']),
            'expire_soon_notice_minutes': requested['expire_soon_notice_minutes'],
            'comment': f'Ticket {ticket.serial_num}: {ticket.title}',
            'created_by': requested['permission_name'],
        }
        if 'protocols' in requested:
            validate_protocols(requested['protocols'], protocol_options(ids)['available_protocols'])
            attrs['protocols'] = requested['protocols']
        if attrs['date_expired'] <= timezone.now():
            raise WorkflowConfigurationError(gettext('The requested access period has already expired.'))
        sync_expire_soon_notice(None, attrs, allow_past=True, disable_if_past=True)
        permission = AssetPermission.objects.create(**attrs)
        # Only migrated tickets retain the original live node and account selections.
        if legacy is not None:
            permission.nodes.set(nodes)
        permission.assets.set(assets)
        permission.users.set(users)
    return {'action': ticket.type, 'ticket': str(ticket.pk),
            'resources': [permission_resource(permission)]}
