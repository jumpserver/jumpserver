from typing import TYPE_CHECKING

from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from ..base import TicketPlugin

if TYPE_CHECKING:
    from tickets.models import Ticket


def login_targets(context: dict) -> list[tuple[str, str]]:
    assets = {asset['id']: asset for asset in context.get('assets', [])}
    targets = []
    for account in context.get('accounts') or []:
        target = account.get('asset_id') or ''
        asset = assets.get(target, {})
        name = asset.get('name') or target
        if asset.get('address'):
            name = f"{name} ({asset['address']})"
        targets.append((name, account['username']))
    return targets


class Plugin(TicketPlugin):
    type = 'login_asset_confirm'
    label = _('Login asset confirm')
    execution_mode = 'automatic'

    def build_context(self, ticket):
        from tickets.workflow.context import snapshot_assets
        from tickets.workflow.errors import WorkflowConfigurationError
        from assets.models import Asset
        data = ticket.request_data
        connections = ticket.meta.get('login_asset_connections') or [{
            'asset_id': data.get('apply_login_asset'), 'account': data.get('apply_login_account', ''),
        }]
        ids = {entry['asset_id'] for entry in connections}
        assets = list(Asset.objects.filter(pk__in=ids, org_id=ticket.org_id))
        if not ids or len(assets) != len(ids):
            raise WorkflowConfigurationError(gettext('The requested asset no longer exists.'))
        return {'assets': snapshot_assets(assets, ticket.org_id),
                'accounts': [{'asset_id': entry['asset_id'], 'username': entry['account']} for entry in connections]}

    def on_approved(self, instance, ticket):
        from ..resources import validate_snapshot_assets
        from authentication.services.connection_acl import get_pending_review_assignees
        from acls.models import LoginAssetACL
        validate_snapshot_assets(instance)
        for token in ticket.connection_tokens.select_for_update().order_by('pk'):
            if token.is_expired or token.acl_context.get('cancelled'):
                continue
            if token.acl_context.get('review_acls'):
                get_pending_review_assignees(token)
            token.complete_acl_requirement('review')
        LoginAssetACL.cache_approved_review(ticket, instance)
        return {'action': self.type, 'ticket': str(ticket.pk)}

    def request_items(self, ticket: 'Ticket') -> list[dict]:
        data = ticket.request_data
        instance = getattr(ticket, 'workflow_instance', None)
        context = instance.context if instance else {}
        accounts = context.get('accounts') or []
        login_user = {'name': 'apply_login_user', 'label': str(_('Login user')),
                      'value': ticket.rel_snapshot.get('apply_login_user') or str(ticket.applicant)}
        if len(accounts) > 1:
            targets = [f"{name} · {_('Account')}: {username}" for name, username in login_targets(context)]
            return [{'name': 'apply_login_asset', 'label': str(_('Login asset')),
                     'value': '\n'.join(targets)}, login_user]

        asset = next(iter(context.get('assets', [])), {})
        name = asset.get('name') or data.get('apply_login_asset')
        if asset.get('address'):
            name = f"{name} ({asset['address']})"
        account = accounts[0].get('username') if accounts else None
        return [
            {'name': 'apply_login_asset', 'label': str(_('Login asset')), 'value': name},
            {'name': 'apply_login_account', 'label': str(_('Login account')),
             'value': account if account is not None else data.get('apply_login_account')},
            login_user,
        ]
