"""Apply for one asset from Luna using the regular asset approval workflow."""
from datetime import datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from assets.models import Asset
from authentication.models import ConnectionToken
from common.permissions import IsValidLicense
from orgs.utils import current_org, tmp_to_org, tmp_to_root_org
from perms.models import AssetPermission
from perms.utils import PermAssetDetailUtil
from tickets.const import TICKET_DETAIL_URL, TicketState, TicketType
from tickets.models import Ticket, Workflow, WorkflowEvent
from tickets.plugins.apply_asset.resources import protocol_options
from tickets.plugins.resources import RequestSerializer
from tickets.serializers.plugin import PluginTicketApplySerializer
from tickets.serializers.ticket_form import form_organizations
from tickets.workflow.resources import application_assets
from users.models import User


class ConnectionRequestSerializer(RequestSerializer):
    accounts = serializers.ListField(child=serializers.CharField(max_length=128), allow_empty=False, max_length=100)
    protocol = serializers.CharField(max_length=32, required=False, help_text='Single-protocol alternative to protocols.')
    protocols = serializers.ListField(
        child=serializers.CharField(max_length=32), allow_empty=False, max_length=100, required=False,
        help_text='Requested protocols in order of preference. Required unless protocol is supplied.',
    )
    workflow_id = serializers.UUIDField()
    duration = serializers.IntegerField(min_value=1, max_value=999999)
    unit = serializers.ChoiceField(choices=('hour', 'day'))
    comment = serializers.CharField(allow_blank=True, default='', max_length=4096)

    def validate(self, attrs: dict) -> dict:
        protocol = attrs.get('protocol')
        if 'protocols' in attrs:
            attrs['protocols'] = list(dict.fromkeys(attrs['protocols']))
            if protocol and protocol != attrs['protocols'][0]:
                raise ValidationError({'protocol': 'Must match the first item in protocols.'})
        elif protocol:
            attrs['protocols'] = [protocol]
        else:
            raise ValidationError({'protocols': self.fields['protocols'].error_messages['required']})
        return attrs


class ConnectionTicketSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    serial_num = serializers.CharField()
    protocol = serializers.CharField()
    protocols = serializers.ListField(child=serializers.CharField())
    accounts = serializers.ListField(child=serializers.CharField())
    date_start = serializers.DateTimeField()
    date_expired = serializers.DateTimeField()
    assignees = serializers.ListField(child=serializers.CharField())
    reason = serializers.CharField(allow_blank=True)
    url = serializers.CharField()
    reapply = ConnectionRequestSerializer(required=False)


class ConnectionResultSerializer(serializers.Serializer):
    state = serializers.ChoiceField(choices=('ready', 'pending', 'approved', 'rejected', 'closed', 'failed'))
    asset = serializers.DictField()
    accounts = serializers.ListField(child=serializers.CharField(), required=False)
    protocols = serializers.ListField(child=serializers.CharField(), required=False)
    workflows = serializers.ListField(child=serializers.DictField(), required=False)
    duration = serializers.IntegerField(required=False)
    unit = serializers.CharField(required=False)
    ticket = ConnectionTicketSerializer(required=False)
    can_connect = serializers.BooleanField(required=False)


def connection_accounts(asset: Asset) -> list[str]:
    # Only concrete usernames can be requested here. Never interpret a name as an
    # all-accounts, dynamic-account or exclusion selector.
    return list(asset.all_valid_accounts.exclude(username='').exclude(
        username__startswith='@',
    ).exclude(username__startswith='!').order_by('username').values_list('username', flat=True).distinct())


def connection_workflows(org_id: str) -> list[dict[str, str]]:
    with tmp_to_root_org():
        workflows = Workflow.get_org_related_flows(org_id).filter(
            type=TicketType.apply_asset, is_system=False, enabled=True, active_version__published_at__isnull=False,
        )
        return [{'id': str(flow.pk), 'name': str(flow.display_name)} for flow in workflows]


def reapply_values(ticket: Ticket) -> dict:
    # Reviewers can amend resources. Use the applicant's original selection for a new request.
    original = WorkflowEvent.objects.filter(
        instance__ticket=ticket, type='resources.adjusted',
    ).values_list('data__before', flat=True).first() or ticket.request_data
    start = datetime.fromisoformat(original['apply_date_start'])
    period = datetime.fromisoformat(original['apply_date_expired']) - start
    unit = ticket.meta.get('connection_unit') or ('hour' if period % timedelta(days=1) else 'day')
    return {
        'accounts': original['apply_accounts'], 'protocol': original['apply_protocols'][0],
        'protocols': original['apply_protocols'],
        'workflow_id': str(ticket.serializable_value('workflow')), 'comment': ticket.comment,
        'duration': period // (timedelta(hours=1) if unit == 'hour' else timedelta(days=1)), 'unit': unit,
    }


def first_connectable_protocol(
    detail: PermAssetDetailUtil, grant: AssetPermission, protocols: list[str],
) -> str | None:
    # Resolve reviewer-selected aliases (including @USER) just as the token service does.
    approved = detail.get_permed_accounts_from_perms([grant], detail.user, detail.asset)
    approved_actions = {account.alias: account.actions for account in approved}
    for protocol in protocols:
        for account in detail.get_permed_accounts_for_user(protocol=protocol):
            # Count only approved actions still effective after exclusions and other grants.
            account.actions &= approved_actions.get(account.alias, 0)
            if ConnectionToken.has_account_permission(account, protocol):
                return protocol
    return None


def connection_status(ticket: Ticket, asset: Asset, user: User) -> dict:
    state = {TicketState.expired: 'closed', TicketState.error: 'failed'}.get(ticket.state, ticket.state)
    reason = ''
    if state == TicketState.rejected:
        reason = ticket.approval_tasks.filter(state='rejected').values_list('comment', flat=True).first() or ''
    data = ticket.request_data
    protocols = data['apply_protocols']
    info: dict = {
        'id': str(ticket.pk), 'serial_num': ticket.serial_num, 'protocol': protocols[0], 'protocols': protocols,
        'accounts': data['apply_accounts'], 'date_start': data['apply_date_start'],
        'date_expired': data['apply_date_expired'],
        'assignees': [str(person) for person in ticket.current_assignees] if state == TicketState.pending else [],
        'reason': reason, 'url': TICKET_DETAIL_URL.format(id=ticket.pk, type=ticket.type),
    }
    can_connect = False
    if state == TicketState.approved:
        # An approval alone is insufficient, e.g. the grant may have expired or an
        # exclusion may still prevent the account from connecting.
        detail = PermAssetDetailUtil(user, asset)
        grant = next((p for p in detail.user_asset_perms if p.from_ticket and p.pk == ticket.pk), None)
        if grant:
            granted = [name for name in protocols if grant.allows_protocol(name)]
            info.update(accounts=grant.accounts, protocols=granted, date_start=grant.date_start.isoformat(),
                        date_expired=grant.date_expired.isoformat())
            if granted:
                protocol = first_connectable_protocol(detail, grant, granted)
                info['protocol'] = protocol or granted[0]
                can_connect = protocol is not None
    elif state in (TicketState.rejected, TicketState.closed, 'failed'):
        info['reapply'] = reapply_values(ticket)
    return {'state': state, 'can_connect': can_connect, 'ticket': info}


def submit_connection_request(request: Request, asset: Asset, data: dict) -> Ticket:
    accounts = list(dict.fromkeys(data['accounts']))
    if not set(accounts).issubset(connection_accounts(asset)):
        raise ValidationError({'accounts': gettext('Select existing active accounts on the requested assets.')})
    if str(data['workflow_id']) not in {flow['id'] for flow in connection_workflows(asset.org_id)}:
        raise ValidationError({'workflow_id': gettext('Select an enabled, published workflow for this organization and type.')})
    start = timezone.now()
    duration = timedelta(**{data['unit'] + 's': data['duration']})
    payload = {
        'type': TicketType.apply_asset, 'org_id': asset.org_id, 'workflow_id': str(data['workflow_id']),
        'title': f"{gettext('Apply for asset')} - {asset.name}"[:256], 'comment': data['comment'],
        'request_data': {
            'apply_assets': [str(asset.pk)], 'apply_accounts': accounts,
            'apply_protocols': data['protocols'], 'apply_actions': ['connect', 'share'],
            'apply_date_start': start.isoformat(), 'apply_date_expired': (start + duration).isoformat(),
        },
    }
    serializer = PluginTicketApplySerializer(data=payload, context={'request': request})
    serializer.is_valid(raise_exception=True)
    ticket = serializer.save(meta={'connection_asset': str(asset.pk), 'connection_unit': data['unit']})
    ticket.open()
    return ticket


ORG_PARAMETER = OpenApiParameter('org_id', UUID, OpenApiParameter.QUERY)


class ConnectionRequestApi(APIView):
    permission_classes = [IsAuthenticated, IsValidLicense]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]

    def check_permissions(self, request: Request) -> None:
        super().check_permissions(request)
        if not settings.TICKETS_ENABLED:
            self.permission_denied(request)

    @extend_schema(parameters=[ORG_PARAMETER, OpenApiParameter('ticket_id', UUID, OpenApiParameter.QUERY)],
                   responses=ConnectionResultSerializer)
    def get(self, request: Request, asset_id: UUID) -> Response:
        return self._handle(request, asset_id)

    @extend_schema(parameters=[ORG_PARAMETER], request=ConnectionRequestSerializer, responses=ConnectionResultSerializer)
    @transaction.atomic
    def post(self, request: Request, asset_id: UUID) -> Response:
        serializer = ConnectionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self._handle(request, asset_id, serializer.validated_data)

    def _handle(self, request: Request, asset_id: UUID, data: dict | None = None) -> Response:
        org_id = request.query_params.get('org_id') or str(current_org.id)
        if not isinstance(request.user, User) or org_id not in form_organizations(request.user):
            raise NotFound()
        with tmp_to_org(org_id):
            asset = get_object_or_404(application_assets(request, org_id), pk=asset_id, is_active=True)
            tickets = Ticket.objects.filter(
                applicant=request.user, org_id=org_id, type=TicketType.apply_asset, meta__connection_asset=str(asset_id),
            )
            if data is not None:
                if not set(data['protocols']).issubset(protocol_options([asset.pk])['available_protocols']):
                    field = 'protocols' if 'protocols' in request.data else 'protocol'
                    raise ValidationError({field: gettext('Select protocols supported by every selected asset.')})
                # Serialize double clicks across tabs even before the first ticket exists.
                User.objects.select_for_update().only('pk').get(pk=request.user.pk)
            if data is None and 'ticket_id' in request.query_params:
                pk = serializers.UUIDField().run_validation(request.query_params['ticket_id'])
                ticket = get_object_or_404(tickets, pk=pk)
            else:
                ticket = tickets.filter(state=TicketState.pending).first()
                if ticket is None and data is not None:
                    ticket = submit_connection_request(request, asset, data)
            result: dict = {'asset': {'id': str(asset.pk), 'name': asset.name, 'address': asset.address}}
            if ticket is not None:
                result.update(connection_status(ticket, asset, request.user))
            else:
                result.update(
                    state='ready', accounts=connection_accounts(asset),
                    protocols=protocol_options([asset.pk])['available_protocols'],
                    workflows=connection_workflows(org_id), duration=settings.TICKET_AUTHORIZE_DEFAULT_TIME,
                    unit=settings.TICKET_AUTHORIZE_DEFAULT_TIME_UNIT,
                )
            return Response(result, headers={'Cache-Control': 'no-store'})
